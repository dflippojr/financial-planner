"""The server keeps working when it has as many connections as its open files allow.

One worker process, started by the start script, may have OPEN_FILES files open.
"""
import socket
import time

import pytest

from tests.production_server import production_server
from tests.test_request_limits import APP, MIB, _answer, _ask, _close, _connect, _get
from tests.test_slow_answers import _body, _open, _read

OPEN_FILES = 160
OK = ("HTTP/1.1 200 OK", b"ok")
# More than the buffers of the two sockets take.
SIZE = 2 * MIB


@pytest.fixture
def server(tmp_path):
    # Unfinished requests, which are easy to make, may take every place here instead of a part.
    with production_server(tmp_path, app=APP, limits={"UNFINISHED_PART": 1}, env={"GUNICORN_WORKERS": "1"},
                           open_files=OPEN_FILES) as (port, log):
        yield port
        # The process that started is the one that still runs.
        assert "Worker exiting" not in log.read_text()


def test_the_app_can_open_files_while_every_place_for_a_connection_is_taken(server):
    in_work = _connect(server, _get("/slow?seconds=3"))
    kept = _open(server, "/page?size=2")
    assert _read(kept, size=40)[0] == 200
    # Those the process does not accept wait in the queue of the listening socket.
    held = [_connect(server) for _ in range(OPEN_FILES + 50)]
    try:
        # Soon, as the server keeps an answered connection for 2 seconds only.
        time.sleep(0.5)
        kept.sendall(f"GET /file?size={SIZE} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        assert _read(kept, size=SIZE) == (200, _body(SIZE))
        assert _answer(in_work) == OK
    finally:
        _close([in_work, kept, *held])
    assert _ask(server) == OK


def test_visitors_wait_while_no_file_can_be_opened(server):
    with _connect(server, _get("/files?seconds=3")) as taking_files:
        time.sleep(1)
        with _connect(server, _get()) as visitor:
            with pytest.raises(TimeoutError):
                visitor.settimeout(1)
                visitor.recv(1, socket.MSG_PEEK)
            visitor.settimeout(10)
            status, processor_seconds = _answer(taking_files)
            assert status == "HTTP/1.1 200 OK"
            # Waiting costs next to nothing: nobody tries again and again without a pause.
            assert float(processor_seconds) < 0.5
            assert _answer(visitor) == OK


def _log_of_a_start(directory, open_files, threads):
    env = {"GUNICORN_WORKERS": "1", "GUNICORN_THREADS": str(threads)}
    with production_server(directory, app=APP, env=env, open_files=open_files) as (port, log):
        assert _ask(port) == OK
        return log.read_text()


@pytest.mark.parametrize("open_files, threads", [(1024, 124), (64, 4)], ids=["many threads", "few files"])
def test_a_process_that_takes_few_connections_says_so_when_it_starts(tmp_path, open_files, threads):
    text = _log_of_a_start(tmp_path, open_files, threads)

    [line] = [line for line in text.splitlines() if "connections at a time" in line]
    assert f"{open_files} open files" in line
    assert f"{threads} threads" in line


def test_a_process_with_the_usual_settings_says_nothing_of_the_kind(tmp_path):
    assert "connections at a time" not in _log_of_a_start(tmp_path, 1024, 4)
