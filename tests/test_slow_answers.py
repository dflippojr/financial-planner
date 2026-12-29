"""An answer goes out at the client's pace and ends when the client takes nothing of it.

Every test talks over real sockets, as those in tests/test_request_limits.py do.
The clients take little at a time (see RECEIVE_BYTES), so that an answer does not
disappear into the buffers of the two sockets.
"""
import _socket
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import time

import pytest
from django.urls import reverse

from finance.reauth import RECENT_AUTH_SESSION_KEY
from tests.production_server import ROOT, production_server
from tests.request_limits_app import body_of
from tests.test_receipts import PNG
from tests.test_request_limits import MIB, SHORT, _ask, _worker_here

RECEIVE_BYTES = 16 * 1024
SEND_SECONDS = 1.5
SIZE = 6 * MIB
PATHS = {
    "file": f"/file?size={SIZE}",
    "page": f"/page?size={SIZE}",
    "stream": f"/large-stream?size={SIZE}",
}


def _open(port, *requests):
    connection = socket.socket()
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BYTES)
    connection.settimeout(20)
    connection.connect(("127.0.0.1", port))
    connection.sendall(b"".join(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode() for path in requests))
    return connection


def _body(size):
    return hashlib.sha256(body_of(size)).hexdigest()


def _read(connection, *, seconds=0.0, size=SIZE):
    """Read one answer in even steps over `seconds`: its status and the digest of its body."""
    response = http.client.HTTPResponse(connection)
    response.begin()
    digest, step = hashlib.sha256(), size // 40
    while piece := response.read(step):
        digest.update(piece)
        time.sleep(seconds / 40)
    return response.status, digest.hexdigest()


def _take_everything(connection):
    """The number of bytes until the server ends the connection."""
    received = 0
    try:
        while piece := connection.recv(MIB):
            received += len(piece)
    except ConnectionError:
        pass
    return received


@pytest.fixture(scope="module")
def short():
    from financial_planner import request_worker

    with pytest.MonkeyPatch.context() as patch:
        for name, value in {**SHORT, "SEND_SECONDS": SEND_SECONDS}.items():
            patch.setattr(request_worker, name, value, raising=False)
        with _worker_here() as port:
            yield port


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS.keys())
def test_an_answer_nobody_reads_ends_after_the_limit(short, path):
    with _open(short, path) as connection:
        time.sleep(3 * SEND_SECONDS)
        assert _take_everything(connection) < SIZE


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS.keys())
def test_an_ended_answer_frees_its_place(short, path):
    held = [_open(short, path) for _ in range(8)]
    try:
        assert _ask(short, timeout=10) == ("HTTP/1.1 200 OK", b"ok")
    finally:
        for connection in held:
            connection.close()


@pytest.mark.parametrize("path", PATHS.values(), ids=PATHS.keys())
def test_an_answer_may_take_longer_than_the_limit_to_send(short, path):
    with _open(short, path) as connection:
        started = time.monotonic()
        assert _read(connection, seconds=4 * SEND_SECONDS) == (200, _body(SIZE))
        assert time.monotonic() - started > 3 * SEND_SECONDS


@pytest.mark.parametrize("path", [PATHS["file"], PATHS["stream"]], ids=["file", "stream"])
def test_a_slow_reader_counts_as_one_while_the_queue_of_the_server_is_full(short, path):
    # The kernel calls a full queue writable again only once a good part of it is gone,
    # and at this rate that takes longer than the limit.
    with _open(short, path) as connection:
        received, started = 0, time.monotonic()
        while time.monotonic() - started < 5 * SEND_SECONDS:
            received += len(connection.recv(4096))
            time.sleep(max(0, started + received / 100_000 - time.monotonic()))
        assert received + _take_everything(connection) > SIZE


def test_a_stream_may_pause_longer_than_the_limit_between_large_pieces(short):
    with _open(short, f"/large-stream?size={SIZE}&seconds={3 * SEND_SECONDS}") as connection:
        assert _read(connection) == (200, _body(SIZE))


def test_requests_sent_ahead_are_answered_whole_and_in_order(short):
    sizes = [SIZE, 10, 2 * MIB, 0, SIZE]
    paths = [f"/{kind}?size={size}" for kind, size in zip(["file", "page", "page", "file", "file"], sizes, strict=True)]
    with _open(short, *paths) as connection:
        # One buffered reader for all, as a browser has.
        reader = connection.makefile("rb")
        for size in sizes:
            headers = {}
            assert reader.readline() == b"HTTP/1.1 200 OK\r\n"
            while (line := reader.readline()) != b"\r\n":
                name, _, value = line.decode().partition(":")
                headers[name.lower()] = value.strip()
            assert int(headers["content-length"]) == size
            assert hashlib.sha256(reader.read(size)).hexdigest() == _body(size)
        reader.close()


def test_a_client_that_leaves_in_the_middle_leaves_nothing_open(short):
    _ask(short)
    before = len(os.listdir("/proc/self/fd"))
    held = [_open(short, PATHS["file"]) for _ in range(6)]
    time.sleep(0.5)
    for connection in held:
        connection.close()
    deadline = time.monotonic() + 10
    while len(os.listdir("/proc/self/fd")) > before and time.monotonic() < deadline:
        time.sleep(0.1)

    assert len(os.listdir("/proc/self/fd")) <= before
    assert _ask(short) == ("HTTP/1.1 200 OK", b"ok")


@pytest.fixture
def worker(monkeypatch):
    """A worker of its own for one test: (port, worker, what it warned of)."""
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "SEND_SECONDS", SEND_SECONDS, raising=False)
    workers, warnings = [], []
    with _worker_here(workers) as port:
        monkeypatch.setattr(workers[0].log, "warning", lambda message, *values: warnings.append(message % values))
        yield port, workers[0], warnings


def _fill(sock):
    """Fill what the two sockets of a connection hold, as answers that nobody read would."""
    quiet = 0
    while quiet < 5:
        try:
            socket.socket.send(sock, b"x" * 65536)
            quiet = 0
        except BlockingIOError:
            quiet += 1
            time.sleep(0.05)


def _wait_until(condition, seconds):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    return condition()


def test_the_log_says_that_an_answer_ended_early_but_not_for_whom(worker):
    port, running, warnings = worker
    with _open(port, PATHS["file"]) as connection:
        assert _wait_until(lambda: warnings, 4 * SEND_SECONDS)
        address = connection.getsockname()[0]

    assert len(warnings) == 1
    assert "GET '/file'" in warnings[0]
    assert "size" not in warnings[0]
    assert address not in warnings[0]


@pytest.mark.parametrize("spelled", ["/break-glass/", "/%62reak-glass/", "/break%2Dglass/", "/break-glass%2F",
                                     "//break-glass/", "/Break-Glass/"])
def test_the_log_leaves_out_a_one_time_link(worker, spelled):
    port, running, warnings = worker
    link = reverse("break-glass", args=["A" * 43]).replace("/break-glass/", spelled)
    assert link.startswith(spelled)
    with _open(port) as connection:
        assert _wait_until(lambda: running.pending_conns, 5)
        _fill(running.pending_conns[0].sock)
        connection.sendall(f"GET {link} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        assert _wait_until(lambda: warnings, 4 * SEND_SECONDS)

    assert len(warnings) == 1
    assert "A" * 43 not in warnings[0]


@pytest.mark.parametrize("kernel_takes", [0, 1], ids=["nothing", "a byte now and then"])
def test_the_limit_holds_when_the_kernel_promises_room_but_the_client_takes_nothing(monkeypatch, kernel_takes):
    from financial_planner import request_worker

    monkeypatch.setattr(request_worker, "SEND_SECONDS", SEND_SECONDS)
    started, tries, queue = time.monotonic(), [], []

    def send(self, data, flags=0):
        assert time.monotonic() - started < 3 * SEND_SECONDS, "The wait has no end."
        tries.append(1)
        if kernel_takes and len(tries) % 2:
            time.sleep(0.05)
            queue.append(data[0])
            return 1
        raise BlockingIOError

    with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname()):
        # Nothing was sent, so the kernel calls the socket writable all the time.
        with request_worker.AnswerSocket(server.accept()[0]) as answers:
            monkeypatch.setattr(socket.socket, "send", send, raising=False)
            monkeypatch.setattr(answers, "queued", lambda: len(queue), raising=False)
            with pytest.raises(request_worker.ClientTakesNothing):
                answers.sendall(b"x" * 1000)

    assert time.monotonic() - started >= SEND_SECONDS
    # It does not try again and again without a pause.
    assert len(tries) < 100


def test_an_answer_that_is_read_to_its_end_leaves_no_warning(worker):
    port, running, warnings = worker
    with _open(port, PATHS["file"]) as connection:
        assert _read(connection, seconds=2 * SEND_SECONDS) == (200, _body(SIZE))

    assert warnings == []


def test_the_word_to_go_on_is_sent_with_the_same_limit(worker):
    port, running, _warnings = worker
    with _open(port) as connection:
        assert _wait_until(lambda: running.pending_conns, 5)
        _fill(running.pending_conns[0].sock)
        connection.sendall(b"POST / HTTP/1.1\r\nHost: localhost\r\nExpect: 100-continue\r\nContent-Length: 0\r\n\r\n")

        # The limit and the short wait before a connection closes.
        assert _wait_until(lambda: running.nr_conns == 0, 3 * SEND_SECONDS + 3)


def test_the_word_to_go_on_is_sent_whole(worker, monkeypatch):
    port, _running, _warnings = worker
    # The kernel may take a part only.
    monkeypatch.setattr(socket.socket, "send", lambda self, data, flags=0: _socket.socket.send(self, data[:7], flags),
                        raising=False)
    with _open(port) as connection:
        connection.sendall(b"POST / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nExpect: 100-continue\r\n"
                           b"Content-Length: 0\r\n\r\n")
        received = b"".join(iter(lambda: connection.recv(65536), b""))

    assert received.startswith(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\n")


def test_nothing_follows_a_file_that_is_shorter_than_its_answer_said(short):
    with _open(short, "/file?size=1000&missing=10", "/page?size=10") as connection:
        received = b"".join(iter(lambda: connection.recv(65536), b""))

    assert received.count(b"HTTP/1.1 200 OK") == 1
    assert received.endswith(body_of(990))


# --- the real app

ROWS = 12_000
SEED = f"""
import json
from datetime import date
from django.test import Client
from django.utils import timezone
from finance.models import Transaction
from tests.test_auth_flows import make_member
from tests.test_recurring import make_account, make_transaction
user, person, _household = make_member()
account = make_account(person)
first = make_transaction(person, account)
rows = []
for number in range({ROWS}):
    row = Transaction.objects.get(pk=first.pk) if not rows else Transaction(**{{
        field.attname: getattr(rows[0], field.attname) for field in Transaction._meta.concrete_fields}})
    row.pk, row.fingerprint = None, f"{{number:064d}}"
    row.description = f"Synthetic row {{number:06d}} " + "x" * 200
    row._state.adding = True
    rows.append(row)
Transaction.objects.bulk_create(rows, batch_size=500)
client = Client()
client.force_login(user)
session = client.session
session[{RECENT_AUTH_SESSION_KEY!r}] = timezone.now().timestamp()
session.save()
print(json.dumps({{"session": session.session_key, "transaction": first.pk}}))
"""


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from tests.test_slow_uploads import app_environment

    directory = tmp_path_factory.mktemp("app") / "financial-planner-ui-slow-answers"
    directory.mkdir()
    env = app_environment(directory)
    with production_server(directory, limits={"SEND_SECONDS": SEND_SECONDS}, env=env) as (port, log):
        seeded = subprocess.run([sys.executable, "manage.py", "shell", "-v", "0", "-c", SEED], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=120)
        assert seeded.returncode == 0, seeded.stderr
        yield {"port": port, "log": log, **json.loads(seeded.stdout.splitlines()[-1])}


def _member_request(app, method, path, body=b"", content_type="application/x-www-form-urlencoded"):
    from tests.test_slow_uploads import CSRF_TOKEN

    connection = _open(app["port"])
    connection.sendall((f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n"
                        f"Cookie: sessionid={app['session']}; csrftoken={CSRF_TOKEN}\r\nX-CSRFToken: {CSRF_TOKEN}\r\n"
                        f"Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body)
    return connection


def _read_slowly(connection, size):
    response = http.client.HTTPResponse(connection)
    response.begin()
    pieces = []
    while piece := response.read(size // 40):
        pieces.append(piece)
        time.sleep(4 * SEND_SECONDS / 40)
    connection.close()
    return response, b"".join(pieces)


def test_the_largest_receipt_goes_out_over_a_slow_line(app):
    from django.conf import settings

    receipt = PNG + b"\x5a" * (settings.RECEIPT_MAX_BYTES - len(PNG))
    path = f"/transactions/{app['transaction']}/receipts/"
    form = (b'--b\r\nContent-Disposition: form-data; name="receipt"; filename="synthetic.png"\r\n'
            b"Content-Type: application/octet-stream\r\n\r\n") + receipt + b"\r\n--b--\r\n"
    with _member_request(app, "POST", path, form, "multipart/form-data; boundary=b") as connection:
        assert connection.recv(MIB).startswith(b"HTTP/1.1 302"), app["log"].read_text()[-2000:]

    response, content = _read_slowly(_member_request(app, "GET", f"{path}1/"), len(receipt))

    assert response.status == 200
    assert content == receipt


def test_a_large_export_goes_out_over_a_slow_line(app):
    started = time.monotonic()
    response, content = _read_slowly(_member_request(app, "POST", "/transactions/export/"), 4 * MIB)

    assert response.status == 200, app["log"].read_text()[-2000:]
    assert time.monotonic() - started > 2 * SEND_SECONDS
    assert content.count(b"Synthetic row") == ROWS + 1
    assert content.endswith(b"\n")
