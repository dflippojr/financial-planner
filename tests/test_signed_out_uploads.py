"""Whoever is not signed in never waits for, or holds, a thread that reads uploads.

scripts/start-production.sh starts the real app with one process on a new SQLite
file. The limits of the worker are far longer than AT_ONCE, so an answer that
comes within it did not wait for a limit. Synthetic data only.
"""
import json
import socket
import subprocess
import sys

import pytest

from tests.production_server import ROOT, production_server
from tests.test_request_limits import _answer, _close
from tests.test_slow_uploads import CSRF_TOKEN, SEED, app_environment

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Gunicorn needs a POSIX system")

AT_ONCE = 20
LIMITS = dict.fromkeys(["ARRIVE_SECONDS", "STALL_SECONDS", "TURN_SECONDS", "SEND_SECONDS"], 90)
MIB = 1024 * 1024
PADDING = "".join(f"X-Padding-{number}: {'x' * 4000}\r\n" for number in range(4))


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    directory = tmp_path_factory.mktemp("app") / "financial-planner-ui-signed-out"
    directory.mkdir()
    env = {**app_environment(directory), "GUNICORN_WORKERS": "1"}
    with production_server(directory, limits=LIMITS, env=env) as (port, log):
        seeded = subprocess.run([sys.executable, "manage.py", "shell", "-v", "0", "-c", SEED], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=120)
        assert seeded.returncode == 0, seeded.stderr
        yield {"port": port, "log": log, **json.loads(seeded.stdout.splitlines()[-1])}


def _begin(app, path, size, *, more="", session="", host="127.0.0.1", body=b"name="):
    """Send a form's header and the first bytes of its body, and no more."""
    connection = socket.create_connection(("127.0.0.1", app["port"]), timeout=AT_ONCE)
    cookies = f"csrftoken={CSRF_TOKEN}" + (f"; sessionid={session}" if session else "")
    connection.sendall((f"POST {path} HTTP/1.1\r\nHost: {host}\r\nCookie: {cookies}\r\nX-CSRFToken: {CSRF_TOKEN}\r\n"
                        f"Content-Type: application/x-www-form-urlencoded\r\n{more}"
                        f"Content-Length: {size}\r\n\r\n").encode() + body)
    return connection


def _member_uploads(app):
    """A member sends a form of 100 KB: its status."""
    body = b"name=" + b"x" * 100_000
    with _begin(app, "/accounts/", len(body), session=app["session"], more="Connection: close\r\n",
                body=body) as connection:
        return _answer(connection)[0]


@pytest.mark.parametrize("session", ["", "a" * 32], ids=["no session", "a made-up session"])
@pytest.mark.parametrize("path, host, status", [
    ("/sign-in/", "127.0.0.1", 413), ("/accounts/", "127.0.0.1", 302), ("/no-such-page/", "127.0.0.1", 404),
    ("/sign-in", "127.0.0.1", 301), ("/sign-in/", "elsewhere.invalid", 400),
], ids=["public page", "page for members", "unknown path", "missing slash", "wrong host"])
def test_a_large_body_is_refused_before_it_arrives(app, path, host, status, session):
    with _begin(app, path, 10 * MIB, session=session, host=host) as connection:
        assert connection.recv(65536).startswith(b"HTTP/1.1 %d " % status)


def test_a_member_may_send_a_large_body_in_parts(app):
    size = 100_000
    with _begin(app, "/accounts/", size, session=app["session"], more="Connection: close\r\n") as connection:
        connection.settimeout(1)
        # Whoever is refused has the answer by now or gets it below, instead of the page.
        with pytest.raises(TimeoutError):
            connection.recv(1, socket.MSG_PEEK)
        connection.settimeout(AT_ONCE)
        connection.sendall(b"x" * (size - len(b"name=")))
        assert _answer(connection)[0] == "HTTP/1.1 200 OK"


@pytest.mark.parametrize("more, size", [
    (PADDING, 16_000), ("Expect: 100-continue\r\n", 1000), (PADDING + "Expect: 100-continue\r\n", 16_000),
], ids=["long header", "asks first", "both"])
def test_small_bodies_that_do_not_arrive_leave_the_upload_threads_to_members(app, more, size):
    held = [_begin(app, "/sign-in/", size, more=more) for _ in range(12)]
    try:
        assert _member_uploads(app) == "HTTP/1.1 200 OK"
    finally:
        _close(held)


def test_a_header_without_an_end_is_refused(app):
    with socket.create_connection(("127.0.0.1", app["port"]), timeout=AT_ONCE) as connection:
        connection.sendall(f"POST /sign-in/ HTTP/1.1\r\nHost: 127.0.0.1\r\n{PADDING * 3}X-Unfinished: ".encode())
        assert connection.recv(65536).startswith(b"HTTP/1.1 431 ")


def test_a_large_body_is_refused_while_members_uploads_hold_both_threads(app):
    held = [_begin(app, "/accounts/", 10 * MIB, session=app["session"]) for _ in range(4)]
    try:
        # More than the threads there are.
        for _ in range(6):
            with _begin(app, "/no-such-page/", 10 * MIB) as connection:
                assert connection.recv(65536).startswith(b"HTTP/1.1 404 ")
    finally:
        _close(held)
    assert _member_uploads(app) == "HTTP/1.1 200 OK"


@pytest.mark.parametrize("session, first", [("", b"HTTP/1.1 302 "), ("member", b"HTTP/1.1 100 Continue\r\n\r\n")],
                         ids=["signed out", "member"])
def test_only_a_member_is_asked_for_a_large_body(app, session, first):
    size = 100_000
    with _begin(app, "/accounts/", size, session=session and app["session"], body=b"",
                more="Connection: close\r\nExpect: 100-continue\r\n") as connection:
        assert connection.recv(65536).startswith(first)
        if session:
            connection.sendall(b"x" * size)
            assert _answer(connection)[0] == "HTTP/1.1 200 OK"


def test_bodies_of_unknown_size_leave_the_upload_threads_to_members(app):
    held = []
    try:
        for _ in range(6):
            held.append(socket.create_connection(("127.0.0.1", app["port"]), timeout=AT_ONCE))
            held[-1].sendall(b"POST /accounts/ HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                             b"Transfer-Encoding: chunked\r\n\r\n5\r\nname=\r\n")
        assert _member_uploads(app) == "HTTP/1.1 200 OK"
        for connection in held:
            assert connection.recv(65536).startswith((b"HTTP/1.1 302 ", b"HTTP/1.1 403 "))
    finally:
        _close(held)
