"""A server that is told to stop ends uploads soon, tells their senders so, and saves nothing of them.

Most tests run one worker in this process, as tests/test_request_limits.py does. Its
limits, and those of Gunicorn for a stop, go by a clock that the test moves, so none
of them measures how fast this computer is. The last ones run the production start
command. Synthetic data only.
"""
import contextlib
import math
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from tests.production_server import production_server
from tests.test_receipts import PNG
from tests.test_request_limits import (
    APP, UNFINISHED, _answer, _ask, _close, _connect, _digest, _one_answer, _post, _worker_here,
)
from tests.test_slow_answers import HANG_SECONDS, _until
from tests.test_slow_uploads import BOUNDARY, CSRF_TOKEN, app_server, seed

# Docker ends a container 10 seconds after it was told to stop.
SOON = 6
LIMITS = dict.fromkeys(["ARRIVE_SECONDS", "STALL_SECONDS", "TURN_SECONDS", "SEND_SECONDS"], 600)
LARGE = UNFINISHED["a large body"]
BODY = b"synthetic" * 20_000
UNAVAILABLE = "HTTP/1.1 503 Service Unavailable"


class Stop:
    """A worker whose clock stands still, and which the test stops."""

    def __init__(self, port, worker, clock):
        self.port, self.worker, self.clock = port, worker, clock
        self.begun, self.over, self.began_at = threading.Event(), threading.Event(), None
        cap, close = worker._cap_keepalive, worker.method_queue.close

        def noted(deadline):
            cap(deadline)
            self.begun.set()

        def ended():
            close()
            self.over.set()

        # The first is the first step of a stop, the second one of the last.
        worker._cap_keepalive, worker.method_queue.close = noted, ended

    def connect(self, data=b""):
        return _connect(self.port, data, timeout=HANG_SECONDS)

    def begin(self):
        self.began_at = self.clock.now
        self.worker.handle_exit(None, None)
        assert self.begun.wait(HANG_SECONDS)

    def wait(self, seconds):
        self.clock.now += seconds

    def ends(self):
        """The server has ended by itself, soon by the clock; it has until then for the last answers to be taken."""
        from financial_planner.request_worker import LINGER_SECONDS

        # The time of a connection that closes begins a moment after its client has the answer.
        _until(lambda: self.worker.nr_conns == len(self.worker.lingering_conns))
        self.wait(LINGER_SECONDS)
        assert self.over.wait(HANG_SECONDS), "The server did not end."
        assert self.clock.now - self.began_at < SOON


@pytest.fixture
def stop(monkeypatch):
    from gunicorn.workers import gthread

    from financial_planner import request_worker

    for name, value in LIMITS.items():
        monkeypatch.setattr(request_worker, name, value)
    # Ahead of the real one, as Gunicorn's parser compares a time of this clock with that.
    clock = SimpleNamespace(now=time.monotonic() + 100_000)
    held = SimpleNamespace(monotonic=lambda: clock.now, sleep=time.sleep)
    monkeypatch.setattr(request_worker, "time", held)
    monkeypatch.setattr(gthread, "time", held)
    workers = []
    with _worker_here(workers) as port:
        yield Stop(port, workers[0], clock)
        # A test that failed leaves nothing that the worker waits for.
        clock.now += 10_000


def _refused(connection):
    status, body = _answer(connection)
    assert status == UNAVAILABLE
    assert b"The app is stopping or restarting. What you just sent was not saved." in body
    return True


def test_a_stopped_process_ends_soon_with_uploads_in_line(stop):
    held = [stop.connect(LARGE) for _ in range(6)]
    try:
        _until(lambda: stop.worker.reading == 2 and len(stop.worker.waiting_uploads) == 4)
        stop.begin()
        stop.wait(2)
        # Those that a thread reads, and those that wait for one.
        assert all(_refused(connection) for connection in held)
        stop.ends()
    finally:
        _close(held)


def test_uploads_that_arrive_in_time_are_answered_after_the_stop(stop):
    request = _post("/upload", BODY)
    held = [stop.connect(request[:90_000]) for _ in range(3)]
    try:
        _until(lambda: stop.worker.reading == 2 and len(stop.worker.waiting_uploads) == 1)
        stop.begin()
        stop.wait(1.9)
        for connection in held:
            connection.sendall(request[90_000:])
        # The third one still had its turn.
        assert [_answer(connection) for connection in held] == [_digest(BODY)] * 3
        stop.ends()
    finally:
        _close(held)


def test_the_app_may_still_work_on_an_upload_that_has_arrived(stop):
    app, arrived, go_on = stop.worker.wsgi, threading.Event(), threading.Event()

    def slow_app(environ, start_response):
        answer = app(environ, start_response)
        arrived.set()
        go_on.wait(HANG_SECONDS)
        return answer

    stop.worker.wsgi = slow_app
    with stop.connect(_post("/upload", BODY)) as connection:
        assert arrived.wait(HANG_SECONDS)
        stop.begin()
        stop.wait(3)
        time.sleep(0.5)
        go_on.set()
        assert _answer(connection) == _digest(BODY)
        stop.ends()


def test_a_client_that_goes_on_sending_does_not_hold_the_stop_up(stop):
    with stop.connect(LARGE) as connection:
        done = threading.Event()

        def send():
            try:
                while not done.is_set():
                    connection.sendall(b"x" * 100)
                    time.sleep(0.01)
            except OSError:
                pass

        _until(lambda: stop.worker.reading == 1)
        sender = threading.Thread(target=send)
        sender.start()
        try:
            stop.begin()
            stop.wait(2)
            _until(lambda: stop.worker.lingering_conns)
            stop.ends()
        finally:
            done.set()
            sender.join()
        assert connection.recv(65536).startswith(UNAVAILABLE.encode())


def test_a_client_that_waits_to_be_asked_for_its_body_is_refused_instead(stop):
    held = [stop.connect(LARGE) for _ in range(2)]
    try:
        _until(lambda: stop.worker.reading == 2)
        held.append(stop.connect(_post("/upload", b"").replace(
            b"Content-Length: 0", b"Expect: 100-continue\r\nContent-Length: 100000")))
        _until(lambda: stop.worker.waiting_uploads)
        stop.begin()
        stop.wait(2)
        assert _refused(held[-1])
        stop.ends()
    finally:
        _close(held)


@pytest.mark.parametrize("name", ["half a header", "a small body", "a large body", "a chunked body"])
def test_a_request_that_begins_after_the_stop_does_not_hold_it_up(stop, name):
    with stop.connect(_post("/upload", b"a=1").replace(b"Connection: close\r\n", b"")) as connection:
        assert _one_answer(connection)[1] == "keep-alive"
        _until(lambda: stop.worker.keepalived_conns)
        stop.begin()
        stop.wait(1.9)
        # The app reads each of these bodies.
        connection.sendall(UNFINISHED[name].replace(b"POST / ", b"POST /chunked "))
        _until(lambda: stop.worker.reading or any(conn.collected for conn in list(stop.worker.pending_conns)))
        stop.wait(1.1)
        if name in ("a large body", "a chunked body"):
            assert _refused(connection)
        else:
            assert _answer(connection) == ("", b"")
        stop.ends()


def test_a_look_that_ends_after_the_stop_leads_to_the_same_answer(stop):
    app, begun, go_on = stop.worker.wsgi, threading.Event(), threading.Event()

    def asked(environ, start_response):
        return app(environ, start_response)

    def may_upload(_environ):
        begun.set()
        return go_on.wait(HANG_SECONDS)

    asked.may_upload = may_upload
    stop.worker.wsgi = asked
    held = [stop.connect(LARGE)]
    try:
        assert begun.wait(HANG_SECONDS)
        held.append(stop.connect(LARGE))
        _until(lambda: stop.worker.large_requests)
        stop.begin()
        stop.wait(2)
        # The one that the app has not looked at does not wait for the other's look.
        assert _refused(held[1])
        go_on.set()
        assert _refused(held[0])
        stop.ends()
    finally:
        go_on.set()
        _close(held)


def test_an_answer_that_has_begun_gets_no_second_one(stop):
    def early(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        yield b"begun"
        environ["wsgi.input"].read()
        yield b"finished"

    stop.worker.wsgi = early
    with stop.connect(LARGE) as connection:
        _until(lambda: stop.worker.reading == 1)
        stop.begin()
        stop.wait(2)
        received = b"".join(iter(lambda: connection.recv(65536), b""))
        stop.ends()

    assert received.count(b"HTTP/1.1") == 1
    # Without the last chunk, so the client can tell that it was cut off.
    assert received.endswith(b"5\r\nbegun\r\n")


def test_a_thread_that_waits_for_a_piece_notices_the_stop_in_time(monkeypatch):
    """The other tests can't see this wait: it takes real seconds while their clock stands still. Here it moves the clock."""
    from gunicorn.workers.gthread import STOP_KEEPALIVE_LINGER

    from financial_planner import request_worker

    clock = SimpleNamespace(now=1000.0, stops_at=math.inf)

    class SilentClient:
        def settimeout(self, seconds):
            self.seconds = seconds

        def recv(self, _size):
            # The stop comes as soon as the thread has begun to wait.
            clock.stops_at = min(clock.stops_at, clock.now + STOP_KEEPALIVE_LINGER)
            clock.now += self.seconds
            raise TimeoutError

    monkeypatch.setattr(request_worker, "time", SimpleNamespace(monotonic=lambda: clock.now))
    unreader = request_worker.LimitedUnreader(SilentClient(), lambda: clock.stops_at)
    unreader.may_wait = True
    with pytest.raises(request_worker.ProcessStops):
        unreader.chunk()

    assert clock.now == pytest.approx(1000 + STOP_KEEPALIVE_LINGER)


# --- the production start command

def test_the_start_command_ends_by_itself_with_uploads_in_line(tmp_path):
    # Python waits for the threads of a process before that ends. Neither the server's limits nor
    # Gunicorn's own for a stop are over in time to help here.
    env = {"GUNICORN_WORKERS": "1", "GUNICORN_CMD_ARGS": f"--graceful-timeout {LIMITS['STALL_SECONDS']}"}
    with production_server(tmp_path, app=APP, limits=LIMITS, env=env) as (port, log):
        held = [_connect(port, LARGE) for _ in range(6)]
        # The server has them all, as it accepts one after the other.
        assert _ask(port, timeout=HANG_SECONDS)[1] == b"ok"
    try:
        assert "Shutting down: Master" in log.read_text()
        assert all(_refused(connection) for connection in held)
    finally:
        _close(held)


CSV = b"Date,Description,Amount\n" + b"2026-01-02,SYN SHOP,-1.00\n" * 9000


def _saved(directory):
    """How many receipts, imports and transactions the app has, and the files it keeps."""
    with contextlib.closing(sqlite3.connect(directory / "db.sqlite3")) as database:
        rows = [database.execute(f"SELECT count(*) FROM finance_{table}").fetchone()[0]  # noqa: S608 - the names stand here
                for table in ("receipt", "importbatch", "transaction")]
    return rows, [path for folder in ("receipts", "csv-staging") for path in (directory / folder).rglob("*")
                  if path.is_file()]


@pytest.mark.parametrize("token_in_form", [True, False], ids=["token in the form", "token as a header"])
def test_nothing_of_a_half_read_file_is_saved(tmp_path_factory, ui_template, token_in_form):
    directory = tmp_path_factory.mktemp("app") / "financial-planner-ui-stopping"
    token = (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="csrfmiddlewaretoken"\r\n\r\n{CSRF_TOKEN}\r\n'
             if token_in_form else "")

    def begin(port, app, path, field, content):
        body = (f'{token}--{BOUNDARY}\r\nContent-Disposition: form-data; name="{field}"; filename="synthetic"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n").encode() + content + f"\r\n--{BOUNDARY}--\r\n".encode()
        connection = _connect(port, (
            f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nExpect: 100-continue\r\n"
            f"Cookie: sessionid={app['session']}; csrftoken={CSRF_TOKEN}\r\n"
            + ("" if token_in_form else f"X-CSRFToken: {CSRF_TOKEN}\r\n")
            + f"Content-Type: multipart/form-data; boundary={BOUNDARY}\r\nContent-Length: {len(body)}\r\n\r\n").encode(),
            timeout=HANG_SECONDS)
        # The server asks for the body when a thread reads it.
        assert connection.recv(65536) == b"HTTP/1.1 100 Continue\r\n\r\n"
        connection.sendall(body[:-100])
        return connection

    with app_server(directory, LIMITS, ui_template, GUNICORN_WORKERS="1") as ((port, log), env):
        app, before = seed(env), _saved(directory)
        held = [begin(port, app, f"/transactions/{app['transaction']}/receipts/", "receipt", PNG + b"\x5a" * 300_000),
                begin(port, app, f"/accounts/{app['account']}/imports/preview/", "csv_file", CSV)]
    try:
        assert all(_refused(connection) for connection in held)
    finally:
        _close(held)

    assert "Traceback" not in log.read_text()
    assert _saved(directory) == before
