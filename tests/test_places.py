"""Requests that wait for their client take only a part of the server from the others.

One worker with few connections runs in this process, as in
tests/test_request_limits.py. Every test talks over real sockets. The limits of
the worker are far longer than AT_ONCE, which leaves room for a busy computer:
nothing here comes free because its time is up.
"""
import sys
import threading
import time
from functools import lru_cache
from types import SimpleNamespace

import pytest

from tests import request_limits_app
from tests.test_request_limits import (
    UNFINISHED, _ask, _close, _connect, _digest, _post, _seconds_until_ended, _upload_steadily, _worker_here,
)
from tests.test_slow_answers import PATHS, SIZE, _body, _open, _read, _wait_until

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Gunicorn needs a POSIX system")

CONNECTIONS = 100
# What each kind of unfinished request may take of them.
PART = 20
OK = ("HTTP/1.1 200 OK", b"ok")
AT_ONCE = 10
LIMITS = dict.fromkeys(["ARRIVE_SECONDS", "STALL_SECONDS", "TURN_SECONDS", "SEND_SECONDS", "LINGER_SECONDS"], 90)
SMALL, LARGE, UNREAD = "a small body", "a large body", "a large body nobody reads"
CROWDED = "An answer ended early, as too many answers waited for their clients: GET "
ready_body = lru_cache(request_limits_app.body_of)


@pytest.fixture
def worker(monkeypatch):
    """A worker of its own for one test: (port, worker, what it warned of)."""
    from financial_planner import request_worker

    for name, value in LIMITS.items():
        monkeypatch.setattr(request_worker, name, value)
    # Large answers are ready, as a receipt on the disk is. The app would make them one
    # after another, and on a busy computer that takes longer than what is tested here.
    monkeypatch.setattr(request_limits_app, "body_of", ready_body)
    ready_body(SIZE)
    workers, warnings = [], []
    with _worker_here(workers, connections=CONNECTIONS) as port:
        monkeypatch.setattr(workers[0].log, "warning", lambda message, *values: warnings.append(message % values))
        yield port, workers[0], warnings


# --- unfinished requests

@pytest.mark.parametrize("unfinished", UNFINISHED.values(), ids=UNFINISHED.keys())
def test_a_visitor_is_answered_at_once_while_unfinished_requests_take_all_they_may(worker, unfinished):
    port, _running, _warnings = worker
    held = [_connect(port, unfinished) for _ in range(CONNECTIONS + 40)]
    try:
        for _visit in range(5):
            assert _ask(port, timeout=AT_ONCE) == OK
        # A small form goes through as well.
        assert _ask(port, _post("/upload", b"a=1"), timeout=AT_ONCE) == _digest(b"a=1")
    finally:
        _close(held)


@pytest.mark.parametrize("name, ended", [
    (SMALL, [True] * 5 + [False] * PART),
    # Two are read by threads; the ones that came first keep their place in the line.
    (LARGE, [False] * (2 + PART) + [True] * 3),
], ids=["small: the oldest end", "large: the newest end"])
def test_who_ends_when_there_are_too_many_unfinished_requests(worker, name, ended):
    port, running, _warnings = worker
    held = [_connect(port, UNFINISHED[name]) for _ in range(5 + PART)]
    try:
        # All were accepted, in this order, and those that end have ended.
        last = held[-1].getsockname()
        assert _wait_until(lambda: running.nr_conns == ended.count(False) and (
            name == LARGE or running.pending_conns[-1].client == last), AT_ONCE)
        assert _wait_until(
            lambda: [seconds is not None for seconds in _seconds_until_ended(held, 0.2)] == ended, AT_ONCE)
    finally:
        _close(held)


def test_answered_connections_that_do_not_close_take_only_a_part(worker):
    port, running, _warnings = worker
    held = []
    try:
        for _ in range(PART + 10):
            held.append(_connect(port, UNFINISHED[UNREAD]))
            # Each has its answer before the next one comes, however slow the threads are.
            assert held[-1].recv(65536).startswith(b"HTTP/1.1 200 OK")
        assert _wait_until(lambda: running.nr_conns == len(running.lingering_conns) == PART, AT_ONCE)
    finally:
        _close(held)


def test_an_upload_that_is_being_read_arrives_while_many_others_begin(worker):
    port, running, _warnings = worker
    body, answers = b"synthetic" * 40_000, []
    upload = threading.Thread(target=lambda: answers.append(_upload_steadily(port, body, 3)))
    upload.start()
    assert _wait_until(lambda: running.reading, AT_ONCE)
    held = [_connect(port, UNFINISHED[name]) for name in (SMALL, LARGE) for _ in range(2 * PART)]
    upload.join(timeout=60)
    _close(held)

    assert answers == [_digest(body)]


def test_a_kept_connection_is_used_again_while_many_requests_are_unfinished(worker):
    port, running, _warnings = worker
    held = [_connect(port, UNFINISHED[SMALL]) for _ in range(2 * PART)]
    try:
        assert _wait_until(lambda: len(running.pending_conns) == PART, AT_ONCE)
        with _open(port, "/page?size=10") as kept:
            assert _read(kept, size=40)[0] == 200
            kept.sendall(b"GET /page?size=20 HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert _read(kept, size=40) == (200, _body(20))
    finally:
        _close(held)


def test_the_log_says_once_in_a_while_that_requests_ended_to_make_room(worker, monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "ROOM_LOG_SECONDS", 1.5)
    port, _running, warnings = worker
    request = b"POST /break-glass/one-time HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\nusername="
    started = time.monotonic()

    def told():
        return sum(int(line.split(": ")[1].split()[0]) for line in warnings)

    held = [_connect(port, request) for _ in range(PART + 10)]
    try:
        assert _wait_until(lambda: told() == 10, AT_ONCE)
        assert len(warnings) <= 1 + (time.monotonic() - started) / 1.5
    finally:
        _close(held)

    for private in ("one-time", "break-glass", "127.0.0.1", "username"):
        assert private not in "".join(warnings)


# --- answers that wait for their client

def _comes_whole(connection):
    received = 0
    while received < SIZE and (piece := connection.recv(1024 * 1024)):
        received += len(piece)
    return received >= SIZE


class Download(threading.Thread):
    """A client that reads one large answer steadily."""

    def __init__(self, port, rate=2 * 1024 * 1024):
        super().__init__()
        self.rate = rate
        self.connection, self.received = _open(port, PATHS["file"]), 0
        self.connection.settimeout(60)
        self.start()

    def run(self):
        started = time.monotonic()
        with self.connection:
            while self.received < SIZE and (piece := self.connection.recv(64 * 1024)):
                self.received += len(piece)
                time.sleep(max(0, started + self.received / self.rate - time.monotonic()))

    def is_whole(self):
        self.join(timeout=60)
        return self.received >= SIZE


def _wait_for_answers_that_wait(running, number):
    assert _wait_until(lambda: len(running.waiting_answers.sockets) == number, AT_ONCE)


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS.keys())
def test_a_visitor_is_answered_at_once_while_nobody_reads_large_answers(worker, path):
    port, _running, _warnings = worker
    held = [_open(port, path) for _ in range(8)]
    try:
        for _visit in range(5):
            assert _ask(port, timeout=AT_ONCE) == OK
    finally:
        _close(held)


def test_a_visitor_who_comes_when_answers_hold_every_thread_is_answered_at_once(worker):
    port, running, warnings = worker
    held = [_open(port, PATHS["file"]) for _ in range(4)]
    try:
        _wait_for_answers_that_wait(running, 4)
        assert warnings == []
        assert _ask(port, timeout=AT_ONCE) == OK
        assert _wait_until(lambda: warnings, AT_ONCE)
    finally:
        _close(held)


def test_a_visitor_is_answered_at_once_while_uploads_and_answers_hold_every_thread(worker):
    port, running, _warnings = worker
    held = [_connect(port, UNFINISHED[LARGE]) for _ in range(4)]
    try:
        assert _wait_until(lambda: running.reading == 2, AT_ONCE)
        held += [_open(port, PATHS["stream"]) for _ in range(2)]
        _wait_for_answers_that_wait(running, 2)
        for _visit in range(3):
            assert _ask(port, timeout=AT_ONCE) == OK
    finally:
        _close(held)


def test_three_steady_downloads_arrive_while_a_page_is_read_now_and_then(worker):
    port, _running, warnings = worker
    downloads = [Download(port) for _ in range(3)]
    while any(download.is_alive() for download in downloads):
        assert _ask(port, timeout=AT_ONCE) == OK
        time.sleep(0.3)

    assert [download.is_whole() for download in downloads] == [True] * 3
    assert warnings == []


def test_a_steady_download_arrives_while_others_open_answers_together_and_read_nothing(worker):
    port, running, warnings = worker
    held, download = [], Download(port, rate=512 * 1024)
    # Before that, nobody can tell it from an answer that is not read.
    assert _wait_until(lambda: any(sock.progress > 256 * 1024 for sock in list(running.waiting_answers.sockets)),
                       AT_ONCE)
    try:
        while download.is_alive():
            held += [_open(port, PATHS["page"]) for _ in range(6)]
            time.sleep(0.3)
        assert download.is_whole()
    finally:
        _close(held)

    assert set(warnings) == {CROWDED + "'/page'"}


def test_an_answer_that_is_read_slowly_arrives_while_nobody_reads_others(worker):
    port, _running, warnings = worker
    held, received = [], 0
    with _open(port, PATHS["file"]) as reader:
        try:
            # The size of the header does not matter here.
            while received < SIZE and (piece := reader.recv(128 * 1024)):
                received += len(piece)
                if len(held) < 8 and received > len(held) * SIZE // 16:
                    held.append(_open(port, PATHS["file"]))
                time.sleep(0.03)
        finally:
            _close(held)

    assert received >= SIZE
    assert len(held) == 8
    assert set(warnings) == {CROWDED + "'/file'"}


def test_the_answers_whose_clients_took_nothing_for_longest_end_first(worker, monkeypatch):
    from financial_planner import request_worker

    # Shorter than the pauses here, so that no two of them count as equally long.
    monkeypatch.setattr(request_worker, "READS_SECONDS", 0.2, raising=False)
    port, running, warnings = worker
    held = []
    try:
        for number in range(1, 5):
            held.append(_open(port, PATHS["stream"]))
            _wait_for_answers_that_wait(running, number)
            time.sleep(0.6)
        assert _ask(port, timeout=AT_ONCE) == OK
        assert _wait_until(lambda: len(warnings) == 2, AT_ONCE)
        assert [_comes_whole(connection) for connection in held] == [False, False, True, True]
    finally:
        _close(held)


@pytest.mark.parametrize("threads, reading, most", [
    (4, 0, 2), (4, 1, 2), (4, 2, 1), (8, 0, 4), (8, 4, 3), (3, 1, 1), (2, 1, 1), (1, 0, 1),
])
def test_how_many_answers_may_wait_when_a_request_needs_a_thread(threads, reading, most):
    from financial_planner.request_worker import RequestWorker

    worker = SimpleNamespace(cfg=SimpleNamespace(threads=threads), reading=reading, in_threads=threads + 1)
    assert RequestWorker.most_waiting_answers(worker) == most

    # Every request has a thread.
    worker.in_threads = threads
    assert RequestWorker.most_waiting_answers(worker) >= threads


class _Answer:
    """What WaitingAnswers knows of an answer, without a connection."""

    ended = False

    def __init__(self, idle, kib, began):
        self.seen_at, self.progress, self.waits_since = time.monotonic() - idle, kib * 1024, began

    def look(self):
        pass

    def pace(self, _now):
        return self.progress

    def end(self):
        self.ended = True


@pytest.mark.parametrize("answers, ends", [
    # Each began to wait after the one before it: the seconds since the client took
    # something, and the KiB it has taken since it had to wait.
    ([(30, 900), (0, 500), (0, 0)], 0),
    ([(1.2, 500), (0, 0), (0, 10)], 1),
    ([(0.1, 500), (0.9, 700), (0.4, 100)], 2),
    ([(8, 0), (9, 10), (3, 0)], 1),
    ([(0.5, 500), (0.5, 16), (0, 0)], 1),
], ids=["idle for long", "steady beside new ones", "all take something", "all idle", "new beside unread"])
def test_which_answer_ends(answers, ends):
    from financial_planner.request_worker import WaitingAnswers

    waiting = WaitingAnswers(lambda: len(answers) - 1)
    everyone = [_Answer(*answer, began) for began, answer in enumerate(answers)]
    waiting.sockets = list(everyone)
    waiting.make_room()

    assert [answer.ended for answer in everyone] == [number == ends for number in range(len(answers))]


def test_the_wait_of_an_answer_does_not_count_from_an_earlier_one():
    from financial_planner.request_worker import WaitingAnswers

    class Answer:
        ended = False
        seen, seen_at, seen_first, progress = 5, 0.0, None, 0

        def look(self):
            """The client took all of an earlier answer long ago, and nothing since."""

        def pace(self, _now):
            return 0

        def end(self):
            self.ended = True

    waiting, first, second = WaitingAnswers(lambda: 1), Answer(), Answer()
    waiting.add(first)
    time.sleep(0.01)
    waiting.add(second)

    assert (first.ended, second.ended) == (True, False)


# --- answers that are being read

def _hold_uploads(port, running, number):
    held = [_connect(port, UNFINISHED[LARGE]) for _ in range(number)]
    assert _wait_until(lambda: running.reading == number, AT_ONCE)
    return held


@pytest.mark.parametrize("uploads, downloads", [(0, 6), (1, 4), (2, 2), (2, 4)])
def test_quick_downloads_arrive_together(worker, monkeypatch, uploads, downloads):
    from financial_planner import request_worker

    # Far longer than any of them needs here, also on a busy computer.
    monkeypatch.setattr(request_worker, "MAKE_ROOM_SECONDS", 60, raising=False)
    port, running, warnings = worker
    held = _hold_uploads(port, running, uploads)
    try:
        for _round in range(3):
            quick = [Download(port, rate=16 * 1024 * 1024) for _ in range(downloads)]
            while any(download.is_alive() for download in quick):
                assert _ask(port, timeout=60) == OK
            assert [download.is_whole() for download in quick] == [True] * downloads
    finally:
        _close(held)

    assert warnings == []


def test_the_slowest_makes_room_for_a_visitor_who_has_waited(worker, monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "MAKE_ROOM_SECONDS", 2, raising=False)
    port, _running, warnings = worker
    downloads = [Download(port, rate=rate * 1024) for rate in (900, 900, 300, 900)]
    assert _wait_until(lambda: all(download.received > 512 * 1024 for download in downloads), AT_ONCE)
    started = time.monotonic()
    assert _ask(port, timeout=AT_ONCE) == OK
    waited = time.monotonic() - started

    assert [download.is_whole() for download in downloads] == [True, True, False, True]
    assert warnings == [CROWDED + "'/file'"]
    assert request_worker.MAKE_ROOM_SECONDS <= waited < request_worker.MAKE_ROOM_SECONDS + 1


def test_answers_that_nobody_reads_end_together_soon(worker, monkeypatch):
    from financial_planner import request_worker

    # Long enough that this does not help the visitor here.
    monkeypatch.setattr(request_worker, "MAKE_ROOM_SECONDS", 90, raising=False)
    port, running, _warnings = worker
    waited, end = [], request_worker.AnswerSocket.end

    def noted(answer):
        waited.append(time.monotonic() - answer.waits_since)
        end(answer)

    monkeypatch.setattr(request_worker.AnswerSocket, "end", noted)
    held = [_open(port, PATHS["page"]) for _ in range(60)]
    try:
        assert _wait_until(lambda: running.in_threads > 8, AT_ONCE)
        assert _ask(port, timeout=60) == OK
    finally:
        _close(held)

    # If each had the whole moment for itself, none would end before it is over, however
    # fast or slow the computer is. They share it, so most do.
    assert sum(seconds < request_worker.NEW_SECONDS for seconds in waited) > len(held) / 2


def test_a_download_that_has_just_begun_arrives_while_a_page_with_many_files_opens(worker):
    port, _running, warnings = worker
    downloads = [Download(port, rate=1024 * 1024) for _ in range(2)]
    assert _wait_until(lambda: all(download.received > 256 * 1024 for download in downloads), AT_ONCE)
    with _open(port, PATHS["file"]) as begun:
        time.sleep(0.1)
        page = [_connect(port, b"GET /slow?seconds=0.02 HTTP/1.1\r\nHost: localhost\r\n\r\n") for _ in range(20)]
        # The first bytes take a moment to its client, as on a slow line.
        time.sleep(0.4)
        whole = _comes_whole(begun)
        _close(page)

    assert whole
    assert [download.is_whole() for download in downloads] == [True, True]
    assert warnings == []


def test_who_waits_for_a_turn_and_not_for_a_thread_ends_no_download(worker, monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "MAKE_ROOM_SECONDS", 0.5, raising=False)
    port, running, warnings = worker
    held = _hold_uploads(port, running, 2)
    downloads = [Download(port) for _ in range(2)]
    try:
        held += [_connect(port, UNFINISHED[LARGE]) for _ in range(5)]
        assert [download.is_whole() for download in downloads] == [True, True]
    finally:
        _close(held)

    assert warnings == []


def test_the_wait_of_a_request_counts_while_others_get_threads(worker, monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "MAKE_ROOM_SECONDS", 1, raising=False)
    port, _running, warnings = worker
    downloads = [Download(port, rate=512 * 1024) for _ in range(3)]
    assert _wait_until(lambda: all(download.received > 256 * 1024 for download in downloads), AT_ONCE)
    # The one free thread changes hands every 0.3 seconds, so the last of these waits for 1.5.
    held = [_connect(port, b"GET /slow?seconds=0.3 HTTP/1.1\r\nHost: localhost\r\n\r\n") for _ in range(6)]
    try:
        assert _wait_until(lambda: warnings, AT_ONCE)
    finally:
        _close(held)

    assert [download.is_whole() for download in downloads].count(False) == 1


class _Reader(_Answer):
    """An answer that has waited for its client for `age` seconds, and whose client takes `kib_a_second`."""

    def __init__(self, idle, kib, age, kib_a_second):
        super().__init__(idle, kib, time.monotonic() - age)
        self.kib_a_second = kib_a_second

    def pace(self, _now):
        return self.kib_a_second * 1024


# As _Reader takes them: idle, KiB taken, age, KiB a second.
STEADY, SLOW = (0.1, 9000, 9, 900), (1.5, 9000, 30, 300)
IGNORED, JUST_BEGUN = (1.1, 64, 1.1, 100), (0.1, 0, 0.1, 0)


@pytest.mark.parametrize("answers, waited, ends", [
    ([STEADY, SLOW, STEADY], [1.9], []),
    ([STEADY, SLOW, STEADY], [2.1], [1]),
    ([STEADY, SLOW, STEADY], [2.1, 2.1], [0, 1]),
    ([STEADY, SLOW, STEADY], [2.1, 1.9], [1]),
    ([SLOW, IGNORED, STEADY], [0], [1]),
    ([IGNORED, IGNORED, SLOW], [0], [0, 1]),
    ([SLOW, JUST_BEGUN, STEADY], [0], []),
    ([SLOW, JUST_BEGUN, STEADY], [2.1], []),
    ([SLOW, JUST_BEGUN, STEADY], [3.1], [1]),
    ([SLOW, JUST_BEGUN, STEADY], [1.1] * 12, [1]),
    ([SLOW, JUST_BEGUN, STEADY], [0.9] * 40, []),
], ids=["not yet", "the slowest", "one for each request", "not for one that came later", "nobody reads it",
        "nobody reads these", "a new one", "too new to tell", "not for ever",
        "a crowd can't wait for each of them", "many that came just now"])
def test_an_answer_that_is_read_ends_only_for_a_request_that_has_waited(monkeypatch, answers, waited, ends):
    # `waited`: the seconds each request has waited for a thread, the first one first.
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "MAKE_ROOM_SECONDS", 2, raising=False)
    everyone = [_Reader(*answer) for answer in answers]
    waiting = request_worker.WaitingAnswers(lambda: 1, [time.monotonic() - seconds for seconds in waited])
    waiting.sockets = set(everyone)
    waiting.make_room()
    # Until the threads of those that ended are free, their requests count as served.
    waiting.make_room()

    assert [number for number, answer in enumerate(everyone) if answer.ended] == ends


def test_a_request_counts_as_served_as_soon_as_a_thread_is_free(worker, monkeypatch):
    from financial_planner import request_worker

    clock = [100.0]
    _port, running, _warnings = worker
    with monkeypatch.context() as patch:
        patch.setattr(request_worker, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        for _request in range(6):
            clock[0] += 1
            running.take_thread()
        # Four have a thread; the fifth has waited since 105 and the sixth since 106.
        waits = []
        for _thread in range(6):
            waits.append(list(running.waiting_answers.requests))
            running.give_thread_back()

    assert waits == [[105, 106], [106], [], [], [], []]
    assert running.in_threads == 0


def test_the_pace_is_that_of_the_last_seconds(monkeypatch):
    import socket

    from financial_planner import request_worker

    clock = [100.0]
    monkeypatch.setattr(request_worker.time, "monotonic", lambda: clock[0])
    ours, theirs = socket.socketpair()
    with theirs, request_worker.AnswerSocket(ours) as answer:
        monkeypatch.setattr(answer, "queued", lambda: 0, raising=False)
        answer.waiting.add(answer)
        paces = []
        for taken in [1_000_000] * 30 + [100] * 60:
            clock[0] += 0.1
            answer.sent += taken
            answer.look()
            paces.append(answer.pace(clock[0]))

    # At first, while the client reads fast, and once it only pretends to read.
    assert paces[0] >= 1_000_000
    assert paces[29] == pytest.approx(10_000_000, rel=0.1)
    assert paces[-1] == pytest.approx(1000, rel=0.1)


# --- the look at the header of a large request

LARGE_FORM = b"x" * 100_000


@pytest.fixture
def looks(worker):
    """Stops the first look at a header until it is told to go on: (port, worker, begun, go on)."""
    port, running, _warnings = worker
    app, begun, go_on, places = running.wsgi, threading.Event(), threading.Event(), running.max_reading

    def application(environ, start_response):
        return app(environ, start_response)

    def may_upload(_environ):
        if not begun.is_set():
            begun.set()
            go_on.wait(60)
        return True

    application.may_upload = may_upload
    running.wsgi = application
    yield port, running, begun, go_on
    go_on.set()
    # A stopping worker waits for uploads in line.
    running.max_reading = places


def test_the_time_in_both_lines_counts_together(looks):
    from financial_planner import request_worker

    port, running, begun, go_on = looks
    running.max_reading = 0
    with _connect(port, UNFINISHED[LARGE]):
        assert begun.wait(AT_ONCE)
        seen = time.monotonic()
        go_on.set()
        assert _wait_until(lambda: running.waiting_uploads, AT_ONCE)
        assert running.waiting_uploads[0].timeout <= seen + request_worker.TURN_SECONDS


def test_a_look_that_hangs_does_not_stop_other_uploads(looks, monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "LOOK_SECONDS", 1, raising=False)
    port, running, begun, go_on = looks
    with _connect(port, _post("/upload", LARGE_FORM), timeout=AT_ONCE) as first:
        assert begun.wait(AT_ONCE)
        assert _ask(port, _post("/upload", LARGE_FORM), timeout=AT_ONCE) == _digest(LARGE_FORM)
        go_on.set()
        assert _read(first)[0] == 200
    assert _wait_until(lambda: running.looking is None and running.in_threads == 0, AT_ONCE)


@pytest.mark.parametrize("uploads", [0, 1, 2])
def test_looks_that_hang_leave_a_thread_to_pages(looks, monkeypatch, uploads):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "LOOK_SECONDS", 0.3)
    port, running, _begun, go_on = looks
    hang, hanging = threading.Event(), []

    def may_upload(_environ):
        if hang.is_set():
            hanging.append(1)
            go_on.wait(60)
        return True

    running.wsgi.may_upload = may_upload
    held = [_connect(port, UNFINISHED[LARGE]) for _ in range(uploads)]
    try:
        assert _wait_until(lambda: running.reading == uploads, AT_ONCE)
        hang.set()
        waiting = [_connect(port, _post("/upload", LARGE_FORM), timeout=AT_ONCE) for _ in range(6)]
        held += waiting
        # Long enough for each of them to get a look, one after the other.
        for _ in range(6):
            assert _ask(port, timeout=AT_ONCE) == OK
            time.sleep(1)
        # Half of the threads, and fewer when uploads are being read.
        assert len(hanging) == (1 if uploads == 2 else 2)
        go_on.set()
        if uploads < 2:
            assert [_read(connection)[0] for connection in waiting] == [200] * 6
    finally:
        _close(held)
    assert _wait_until(lambda: (running.reading, running.in_threads) == (0, 0), AT_ONCE)


def test_a_request_whose_time_is_over_after_its_look_ends(looks, monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "TURN_SECONDS", 0.5)
    port, running, begun, go_on = looks
    with _connect(port, UNFINISHED[LARGE]) as connection:
        assert begun.wait(AT_ONCE)
        time.sleep(0.6)
        # Nothing ends the look itself.
        assert running.nr_conns == 1
        go_on.set()
        assert _seconds_until_ended([connection], AT_ONCE) != [None]


def test_a_request_whose_time_is_over_ends_wherever_it_waits(looks, monkeypatch):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "LOOK_SECONDS", 0.3)
    monkeypatch.setattr(request_worker, "TURN_SECONDS", 6)
    port, running, begun, go_on = looks
    with _connect(port, UNFINISHED[LARGE]) as early:
        assert begun.wait(AT_ONCE)
        monkeypatch.setattr(request_worker, "TURN_SECONDS", 90)
        look = running.wsgi.may_upload

        def may_upload(environ):
            # No thread reads an upload from now on, so this one waits in line.
            running.max_reading = 0
            return look(environ)

        running.wsgi.may_upload = may_upload
        with _connect(port, UNFINISHED[LARGE]) as late:
            assert _wait_until(lambda: running.waiting_uploads, AT_ONCE)
            go_on.set()
            # The early one comes behind the late one, but its time is over first.
            assert _seconds_until_ended([early], AT_ONCE) != [None]
            assert _seconds_until_ended([late], 0.5) == [None]
