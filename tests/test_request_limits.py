"""A request has a limited time to arrive; its answer has all the time it needs.

Every test talks over real sockets. The first ones, with the real limits, talk
to a server started by scripts/start-production.sh. Those that would have to
wait for a limit talk to one worker with shortened limits (see SHORT) that runs
in this process; tests/test_slow_uploads.py uses SHORT with the start script.
"""
import hashlib
import os
import select
import selectors
import socket
import sys
import threading
import time
from contextlib import contextmanager

import pytest

from tests.production_server import production_server
from tests.request_limits_app import application

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Gunicorn needs a POSIX system")

APP = "tests.request_limits_app:application"
MIB = 1024 * 1024
SHORT = {"ARRIVE_SECONDS": 1.5, "STALL_SECONDS": 1.5, "TURN_SECONDS": 15}
LONGER_THAN_EVERY_LIMIT = 4
UNFINISHED = {
    "nothing": b"",
    "half a header": b"GET / HTTP/1.1\r\nHost: localhost\r\nX-Unfinished: ",
    "a small body": b"POST /upload HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\nusername=",
    "a large body": b"POST /upload HTTP/1.1\r\nHost: localhost\r\nContent-Length: 10485760\r\n\r\n" + b"x" * 4000,
    "a large body nobody reads": b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 10485760\r\n\r\n",
    "a chunked body": b"POST / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab",
}


def _connect(port, data=b"", timeout=10):
    connection = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    connection.sendall(data)
    return connection


def _answer(connection):
    received = b""
    while piece := connection.recv(65536):
        received += piece
    head, _, body = received.partition(b"\r\n\r\n")
    return head.split(b"\r\n", 1)[0].decode(), body


def _get(path="/"):
    return f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode()


def _ask(port, request=None, timeout=10):
    with _connect(port, request or _get(), timeout) as connection:
        return _answer(connection)


def _post(path, body):
    return (f"POST {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
            f"Content-Length: {len(body)}\r\n\r\n").encode() + body


def _digest(body):
    return "HTTP/1.1 200 OK", hashlib.sha256(body).hexdigest().encode()


def _close(connections):
    for connection in connections:
        connection.close()


def _seconds_until_ended(connections, limit):
    """When the server ended each connection, in seconds from now; None if it had not by the limit."""
    started, ended = time.monotonic(), dict.fromkeys(connections)
    while time.monotonic() - started < limit and None in ended.values():
        waiting = [connection for connection, seconds in ended.items() if seconds is None]
        for connection in select.select(waiting, [], [], 0.2)[0]:
            try:
                over = not connection.recv(65536)
            except ConnectionError:
                over = True
            if over:
                ended[connection] = time.monotonic() - started
    return list(ended.values())


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with production_server(tmp_path_factory.mktemp("server"), app=APP) as (port, _log):
        yield port


@pytest.mark.parametrize("count", [12, 24])
@pytest.mark.parametrize("unfinished", UNFINISHED.values(), ids=UNFINISHED.keys())
def test_visitors_are_served_while_unfinished_requests_are_open(server, unfinished, count):
    held = [_connect(server, unfinished) for _ in range(count)]
    try:
        for _visit in range(8):
            time.sleep(0.2)
            assert _ask(server, timeout=2) == ("HTTP/1.1 200 OK", b"ok")
        # A small form goes through as well.
        assert _ask(server, _post("/upload", b"a=1"), timeout=2) == _digest(b"a=1")
    finally:
        _close(held)


def test_unfinished_requests_end_after_twenty_seconds(server):
    kinds = [UNFINISHED[name] for name in ("nothing", "half a header", "a small body")]
    held = [_connect(server, kind) for kind in kinds for _ in range(4)]
    held.append(_connect(server, UNFINISHED["a large body"]))
    try:
        ended = _seconds_until_ended(held, 30)
    finally:
        _close(held)

    assert all(seconds is not None and 15 < seconds < 25 for seconds in ended), ended


@contextmanager
def _worker_here(workers=None, connections=None):
    """Run one worker of the start script's kind on a thread of this process.

    A test that looks into the worker passes a list, which gets it. `connections` is
    how many connections the worker takes at a time, if not as many as Gunicorn says.
    """
    from gunicorn.config import Config
    from gunicorn.glogging import Logger

    from financial_planner.request_worker import RequestWorker

    cfg = Config()
    cfg.set("threads", 4)
    if connections:
        cfg.set("worker_connections", connections)
    listener = socket.create_server(("127.0.0.1", 0), backlog=64)
    listener.setblocking(False)
    port = listener.getsockname()[1]
    RequestWorker.check_config(cfg, None)
    worker = RequestWorker(1, os.getppid(), [listener], None, 30, cfg, Logger(cfg))
    # What init_process does, without its signal handlers and its exit at the end.
    worker.wsgi = application
    worker.tpool, worker.poller = worker.get_thread_pool(), selectors.DefaultSelector()
    worker.method_queue.init()
    if workers is not None:
        workers.append(worker)
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        yield port
    finally:
        worker.handle_exit(None, None)
        thread.join(timeout=40)
        worker.tmp.close()
    assert not thread.is_alive()


@pytest.fixture(scope="module")
def short():
    from financial_planner import request_worker

    with pytest.MonkeyPatch.context() as patch:
        for name, value in SHORT.items():
            patch.setattr(request_worker, name, value)
        with _worker_here() as port:
            yield port


def _upload_steadily(port, body, seconds, pieces=40):
    request = _post("/upload", body)
    size = -(-len(body) // pieces)
    with _connect(port, request[:-len(body)], timeout=30) as connection:
        for start in range(0, len(body), size):
            connection.sendall(body[start:start + size])
            time.sleep(seconds / pieces)
        return _answer(connection)


def test_an_answer_may_take_longer_than_every_limit(short):
    # A page that waits for a chat answer may take 10 minutes.
    started = time.monotonic()

    assert _ask(short, _get(f"/slow?seconds={LONGER_THAN_EVERY_LIMIT}")) == ("HTTP/1.1 200 OK", b"ok")
    assert time.monotonic() - started >= LONGER_THAN_EVERY_LIMIT


def test_a_streamed_answer_may_take_longer_than_every_limit(short):
    status, body = _ask(short, f"GET /stream?seconds={LONGER_THAN_EVERY_LIMIT} HTTP/1.0\r\n\r\n".encode())

    assert status.endswith("200 OK")
    assert body == b"".join(b"piece %d\n" % number for number in range(10))


@pytest.mark.parametrize(("size", "seconds"), [(1000, 1), (100_000, LONGER_THAN_EVERY_LIMIT),
                                               (13 * MIB, LONGER_THAN_EVERY_LIMIT)],
                         ids=["form", "long text", "largest upload"])
def test_a_slow_but_steady_upload_arrives(short, size, seconds):
    # The form has to arrive within the first limit; a larger body earns time as it comes.
    body = (bytes(range(256)) * (size // 256 + 1))[:size]

    assert _upload_steadily(short, body, seconds) == _digest(body)


def test_more_uploads_than_reading_threads_all_arrive(short):
    body, answers = b"synthetic" * 40_000, []
    threads = [threading.Thread(target=lambda: answers.append(_upload_steadily(short, body, 1))) for _ in range(9)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert answers == [_digest(body)] * 9


def test_an_upload_waits_for_its_turn(short):
    held = [_connect(short, UNFINISHED["a large body"]) for _ in range(12)]
    body = b"z" * 200_000
    try:
        assert _upload_steadily(short, body, 0) == _digest(body)
    finally:
        _close(held)


def test_an_upload_that_stops_half_way_ends_whatever_it_has_sent(short):
    # 8 MiB earn many minutes in all, but no pause longer than the limit.
    connection = _connect(short, _post("/upload", b"x" * (10 * MIB))[:8 * MIB])
    try:
        ended = _seconds_until_ended([connection], 10)
    finally:
        connection.close()

    assert ended[0] is not None and ended[0] < 6


def test_an_upload_below_the_smallest_rate_ends(short):
    connection, started = _connect(short, UNFINISHED["a large body"]), time.monotonic()
    try:
        with pytest.raises(ConnectionError):
            while time.monotonic() - started < 15:
                connection.sendall(b"x" * 20)
                time.sleep(0.05)
    finally:
        connection.close()

    assert time.monotonic() - started < 10


def test_no_body_earns_more_time_than_the_largest_upload(monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "LARGEST_BODY_BYTES", 2 * request_worker.BYTES_PER_SECOND)
    here, there = socket.socketpair()
    with here, there:
        there.sendall(b"x")
        unreader = request_worker.LimitedUnreader(here)
        unreader.start(10 ** 9)
        unreader.may_wait = True
        unreader.waited = request_worker.STALL_SECONDS + 1.9
        assert unreader.chunk() == b"x"
        unreader.waited = request_worker.STALL_SECONDS + 2
        with pytest.raises(request_worker.RequestTooSlow):
            unreader.chunk()


def test_the_limit_for_the_largest_upload_covers_what_the_app_accepts(settings):
    from financial_planner.request_worker import LARGEST_BODY_BYTES

    assert LARGEST_BODY_BYTES >= max(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, settings.FILE_UPLOAD_MAX_MEMORY_SIZE)


def test_a_connection_left_open_after_its_answer_delays_no_visitor(short):
    held = [_connect(short, _get()) for _ in range(24)]
    try:
        assert _ask(short, timeout=1) == ("HTTP/1.1 200 OK", b"ok")
    finally:
        _close(held)


def test_a_connection_is_used_again_also_for_requests_sent_ahead(short):
    ask = b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n"
    form = b"POST /upload HTTP/1.1\r\nHost: localhost\r\nContent-Length: 3\r\n\r\na=1"
    with _connect(short, ask) as connection:
        first = connection.recv(65536)
        while not first.endswith(b"\r\n\r\nok"):
            first += connection.recv(65536)
        # The second one's body is for a page that does not read it.
        connection.sendall(form + form.replace(b"/upload", b"/") + form[:40])
        time.sleep(0.5)
        connection.sendall(form[40:] + _get())
        received = b""
        while piece := connection.recv(65536):
            received += piece

    assert received.count(b"HTTP/1.1 200 OK") == 4
    assert received.count(hashlib.sha256(b"a=1").hexdigest().encode()) == 2


LONG_HEADER = "X-Long: " + "\r\nX-Long: ".join(["x" * 4000] * 5)


def _one_answer(connection):
    """Read one answer with a Content-Length: its status, its Connection header and its body.

    It takes no byte more, since the next answer may have arrived with this one.
    """
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        piece = connection.recv(1)
        assert piece, "the connection was closed without an answer"
        head += piece
    status, *lines = head.decode().split("\r\n")
    headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
    body = b""
    while len(body) < int(headers["content-length"]):
        piece = connection.recv(int(headers["content-length"]) - len(body))
        assert piece, "the connection was closed in the middle of an answer"
        body += piece
    return status, headers["connection"].lower(), body


@pytest.mark.parametrize("request_bytes, expected", [
    (b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 20000\r\n\r\n" + b"x" * 20_000, "close"),
    (b"POST / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n3\r\na=1\r\n0\r\n\r\n", "close"),
    (b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 3\r\n\r\na=1", "keep-alive"),
    (b"POST /upload HTTP/1.1\r\nHost: localhost\r\nContent-Length: 20000\r\n\r\n" + b"x" * 20_000, "keep-alive"),
    (f"GET / HTTP/1.1\r\nHost: localhost\r\n{LONG_HEADER}\r\n\r\n".encode(), "keep-alive"),
], ids=["larger body unread", "chunked body unread", "small body unread", "larger body read", "long header"])
def test_the_connection_header_of_an_answer_is_true(short, request_bytes, expected):
    with _connect(short, request_bytes) as connection:
        status, promise, _body = _one_answer(connection)
        assert (status, promise) == ("HTTP/1.1 200 OK", expected)
        if promise == "close":
            assert connection.recv(65536) == b""
        else:
            connection.sendall(_post("/upload", b"a=1"))
            assert _one_answer(connection)[2] == _digest(b"a=1")[1]


LARGE, SMALL = b"x" * 20_000, b"a=1"


def _kept_post(body, path="/upload"):
    return _post(path, body).replace(b"Connection: close\r\n", b"")


@pytest.mark.parametrize("ahead", [False, True], ids=["one after another", "sent ahead"])
@pytest.mark.parametrize("bodies", [
    [LARGE, LARGE], [LARGE, LARGE, LARGE], [LARGE, SMALL, LARGE], [SMALL, LARGE, LARGE, SMALL], [SMALL, SMALL, SMALL],
], ids=lambda bodies: " ".join("large" if body is LARGE else "small" for body in bodies))
def test_every_upload_on_a_kept_connection_gets_its_answer(short, bodies, ahead):
    with _connect(short) as connection:
        if ahead:
            connection.sendall(b"".join(_kept_post(body) for body in bodies))
        for body in bodies:
            if not ahead:
                connection.sendall(_kept_post(body))
            status, promise, answer = _one_answer(connection)
            assert (status, promise) == ("HTTP/1.1 200 OK", "keep-alive")
            assert answer == _digest(body)[1]


@pytest.mark.parametrize("ahead", [False, True], ids=["one after another", "sent ahead"])
def test_chunked_uploads_and_forms_the_app_does_not_read_take_turns_on_a_kept_connection(short, ahead):
    chunked = (b"POST /chunked HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n"
               b"4e20\r\n" + LARGE + b"\r\n0\r\n\r\n")
    requests = [(chunked, _digest(LARGE)[1]), (_kept_post(LARGE), _digest(LARGE)[1]), (_kept_post(SMALL, "/"), b"ok"),
                (chunked, _digest(LARGE)[1]), (chunked, _digest(LARGE)[1])]
    with _connect(short) as connection:
        if ahead:
            connection.sendall(b"".join(request for request, _expected in requests))
        for request, expected in requests:
            if not ahead:
                connection.sendall(request)
            assert _one_answer(connection) == ("HTTP/1.1 200 OK", "keep-alive", expected)
        # Only the one whose body stays unread ends the connection.
        connection.sendall(_kept_post(LARGE, "/"))
        assert _one_answer(connection) == ("HTTP/1.1 200 OK", "close", b"ok")
        assert connection.recv(65536) == b""


def test_uploads_on_many_kept_connections_all_arrive_and_give_their_places_back():
    workers, results = [], {}

    def client(port, number):
        with _connect(port, timeout=30) as connection:
            for turn in range(6):
                body = b"%d %d " % (number, turn) * 6000
                request = _kept_post(body)
                # Half of the clients send in two parts, so that a thread reads and waits.
                connection.sendall(request[:9000])
                time.sleep(0.02 * (number % 2))
                connection.sendall(request[9000:])
                results[number, turn] = _one_answer(connection)[2] == _digest(body)[1]

    with _worker_here(workers) as port:
        [worker] = workers
        assert worker.max_reading == 2
        clients = [threading.Thread(target=client, args=(port, number)) for number in range(10)]
        for thread in clients:
            thread.start()
        most = 0
        while any(thread.is_alive() for thread in clients):
            most = max(most, worker.reading)
            assert worker.reading >= 0
            time.sleep(0.001)
        for thread in clients:
            thread.join()
        deadline = time.monotonic() + 5
        while (worker.reading or worker.nr_conns) and time.monotonic() < deadline:
            time.sleep(0.05)

        assert len(results) == 60
        assert all(results.values())
        assert most <= 2
        assert (worker.reading, len(worker.waiting_uploads), worker.nr_conns) == (0, 0, 0)


def test_an_upload_the_app_does_not_read_still_gets_its_answer(short):
    assert _ask(short, _post("/", b"x" * (10 * MIB))) == ("HTTP/1.1 200 OK", b"ok")


def _seconds_for_an_upload_beside(port, requests):
    held = [_connect(port, request) for request in requests]
    time.sleep(0.3)
    started, body = time.monotonic(), b"z" * 20_000
    try:
        assert _ask(port, _post("/upload", body)) == _digest(body)
        return time.monotonic() - started
    finally:
        _close(held)


def test_a_request_without_a_body_takes_no_upload_place(short):
    slow = f"GET /slow?seconds=2 HTTP/1.1\r\nHost: localhost\r\n{LONG_HEADER}\r\n\r\n".encode()

    assert _seconds_for_an_upload_beside(short, [slow, slow]) < 1


def test_an_answered_request_gives_its_upload_place_back_at_once(short):
    assert _seconds_for_an_upload_beside(short, [UNFINISHED["a large body nobody reads"]] * 4) < 1


def test_a_client_that_waits_to_be_asked_for_the_body_is_asked(short):
    head = _post("/upload", b"a=1")[:-7] + b"\r\nExpect: 100-continue\r\n\r\n"
    with _connect(short, head) as connection:
        assert connection.recv(65536) == b"HTTP/1.1 100 Continue\r\n\r\n"
        connection.sendall(b"a=1")
        assert _answer(connection) == _digest(b"a=1")


def test_an_upload_whose_turn_does_not_come_is_closed(short, monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "TURN_SECONDS", 0.5)
    monkeypatch.setattr(request_worker, "STALL_SECONDS", 4)
    held = [_connect(short, UNFINISHED["a large body"]) for _ in range(3)]
    try:
        ended = _seconds_until_ended(held, 10)
    finally:
        _close(held)

    assert None not in ended
    # Two have a thread and its full time; the third gives up its place in the queue.
    first, second, third = sorted(ended)
    assert first < 2.5
    assert 3 < second <= third


def test_the_worker_refuses_settings_it_does_not_serve():
    from gunicorn.config import Config

    from financial_planner.request_worker import RequestWorker

    cfg = Config()
    cfg.set("certfile", __file__)
    with pytest.raises(RuntimeError, match="plain HTTP"):
        RequestWorker.check_config(cfg, None)


@pytest.mark.parametrize("header", [
    "Content-Length: many", "Content-Length: -5", "Content-Length: 3\r\nContent-Length: 4", "Content-Length : 3",
    "Content-Length: " + "9" * 5000, "X-Long: " + "x" * 20_000,
], ids=["not a number", "negative", "twice", "space before the colon", "endless number", "too long"])
def test_a_malformed_header_is_refused_at_once(short, header):
    status, _body = _ask(short, f"POST /upload HTTP/1.1\r\nHost: localhost\r\n{header}\r\n\r\n".encode() + b"a=1",
                         timeout=1.4)

    assert status.startswith("HTTP/1.1 4")


@contextmanager
def _started_by_script(directory):
    # One worker, so that the one that answers is all there is: a worker that is
    # told to stop while it still boots never hears it, and Gunicorn waits 30 s.
    with production_server(directory, app=APP, env={"GUNICORN_WORKERS": "1"}) as (port, _log):
        yield port


@pytest.mark.parametrize("start", [_started_by_script, lambda _directory: _worker_here()],
                         ids=["start script", "worker"])
def test_the_server_stops_soon_with_unfinished_requests_open(tmp_path, start):
    with start(tmp_path) as port:
        held = [_connect(port, UNFINISHED[name]) for name in ("nothing", "half a header", "a small body")]
        _ask(port)
        stopping = time.monotonic()
    stopped = time.monotonic()
    _close(held)

    # Docker kills a container that still runs 10 seconds after it was told to stop.
    assert stopped - stopping < 6
