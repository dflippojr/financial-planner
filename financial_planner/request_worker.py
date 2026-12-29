"""Gunicorn's gthread worker, with a limit on how long a request may take to arrive.

The main loop, which waits for all connections at once, collects each request
before a thread gets it:

- A request of up to COLLECT_BYTES, header and body together, gets a thread
  when all of it has arrived. It has ARRIVE_SECONDS for that.
- A larger one is read by a thread while it arrives, so that no upload is held
  in memory twice. So is one whose size is not known in advance (chunked), or
  that asks before it sends its body (Expect). Half of the threads may do that
  at a time; the others take requests that are complete. The client may take
  STALL_SECONDS in all plus one second for every BYTES_PER_SECOND it has sent,
  and never more than STALL_SECONDS between two pieces.

An answer is sent by its thread. It ends when the client takes nothing of it for
SEND_SECONDS. As long as it takes something, sending may last as long as it needs.

Only waiting for the client counts. Once a request has arrived, nothing here
limits how long the app takes to answer it.

A process accepts only as many connections as leave some of the files it may
have open to the app.

The number of processes and threads is gthread's. This builds on the internals
of the Gunicorn version in requirements.lock; tests/test_request_limits.py runs
the production start command against it.
"""
import errno
import fcntl
import math
import os
import resource
import select
import socket
import struct
import termios
import time
from collections import deque
from functools import partial
from selectors import EVENT_READ
from urllib.parse import unquote

from gunicorn import http
from gunicorn.http.errors import NoMoreData
from gunicorn.http.unreader import SocketUnreader
from gunicorn.workers.gthread import TConn, ThreadWorker

COLLECT_BYTES = 16 * 1024
ARRIVE_SECONDS = 20
STALL_SECONDS = 20
BYTES_PER_SECOND = 4096
# The largest body Django accepts (DATA_UPLOAD_MAX_MEMORY_SIZE). Bytes beyond it
# earn no more time.
LARGEST_BODY_BYTES = 13 * 1024 * 1024
# The most a thread receives at once, when Gunicorn says how much it wants. The
# same as Gunicorn's own limit.
LARGEST_PIECE = 1024 * 1024
# How long an upload waits for one of the threads that read uploads.
TURN_SECONDS = 60
# How long an answered connection may take to close its side. What is left of a
# body the app did not read is thrown away meanwhile, so that the client gets to
# the answer.
LINGER_SECONDS = 2
LINGER_PIECE = 64 * 1024
# How long a client may take nothing of its answer.
SEND_SECONDS = 60
# A file is read and sent in pieces of this size.
FILE_PIECE = 256 * 1024
# The open files that connections leave to the process itself, and to each of its
# threads: a database connection, an uploaded file and the like.
SPARE_FILES = 32
SPARE_FILES_PER_THREAD = 8
# How long the process accepts nothing after it could not open a file for a connection.
ACCEPT_PAUSE_SECONDS = 1


class RequestTooSlow(NoMoreData):
    def __str__(self):
        return "The client took too long to send its request."


class LimitedUnreader(SocketUnreader):
    """Reads from the client only while `may_wait`, and only for a limited time."""

    def __init__(self, sock):
        super().__init__(sock)
        self.start(0)

    def start(self, received):
        self.may_wait = False
        self.received = received
        self.waited = 0.0

    def chunk(self, size_hint=None):
        if not self.may_wait:
            # The request looked complete but is not, so it is malformed.
            raise NoMoreData()
        earned = min(self.received, LARGEST_BODY_BYTES) / BYTES_PER_SECOND
        left = min(STALL_SECONDS, STALL_SECONDS + earned - self.waited)
        if left <= 0:
            raise RequestTooSlow()
        started = time.monotonic()
        self.sock.settimeout(left)
        try:
            data = self.sock.recv(max(self.mxchunk, min(size_hint or 0, LARGEST_PIECE)))
        except TimeoutError:
            raise RequestTooSlow() from None
        finally:
            self.sock.settimeout(None)
            self.waited += time.monotonic() - started
        self.received += len(data)
        return data


class ArrivingBody:
    """The body reader of one request, which knows whether the body has been read to its end."""

    def __init__(self, reader, finished):
        self.reader = reader
        self.finished = finished
        self.unread = True

    def read(self, size):
        data = self.reader.read(size)
        if self.unread and (len(data) < size or getattr(self.reader, "length", None) == 0):
            self.unread = False
            self.finished()
        return data


class ClientTakesNothing(BrokenPipeError):
    """Gunicorn handles it like a client that has gone."""


class AnswerSocket(socket.socket):
    """A client's socket that waits for the client only as long as it takes something."""

    def __init__(self, sock):
        super().__init__(sock.family, sock.type, sock.proto, fileno=sock.detach())

    def send(self, data, flags=0):
        """Send all of it, as Gunicorn does not look at how much was sent."""
        self.sendall(data, flags)
        return len(data)

    def sendall(self, data, flags=0):
        rest = memoryview(data)
        most, end, room = -math.inf, 0.0, False
        while rest:
            try:
                rest, room = rest[super().send(rest, flags | socket.MSG_DONTWAIT):], False
            except BlockingIOError:
                if self.gettimeout() == 0:
                    # Gunicorn's short answer to a request it refuses: now or not at all.
                    raise
                if (taken := len(data) - len(rest) - self.queued()) > most:
                    most, end = taken, time.monotonic() + SEND_SECONDS
                elif time.monotonic() >= end:
                    raise ClientTakesNothing(errno.EPIPE, "The client takes nothing of its answer.") from None
                if room:
                    # The kernel promised room and then had none, as when its memory is short.
                    time.sleep(0.1)
                room = self.has_room()

    def sendfile(self, file, offset=0, count=None):
        start, end = offset, math.inf if count is None else offset + count
        while piece := os.pread(file.fileno(), int(min(FILE_PIECE, end - offset)), offset):  # pyright: ignore[reportAttributeAccessIssue] - Gunicorn passes only files that have one
            self.sendall(piece)
            offset += len(piece)
        if count is not None and offset < end:
            # The next answer on this connection would be read as the rest of the file.
            raise OSError(errno.EIO, "The file is shorter than its answer said.")
        return offset - start

    def has_room(self):
        """Wait up to a second until the kernel says that it takes more of the answer."""
        poll = select.poll()
        poll.register(self, select.POLLOUT)
        return bool(poll.poll(1000))

    def queued(self):
        """The bytes in the kernel's queue that the client has not taken yet.

        A large queue counts as full until about a third of it is gone. On a slow
        line that takes minutes, so a full queue alone does not mean a client that
        takes nothing. At a few KiB a second even this number can stand still for
        SEND_SECONDS, since the client's kernel makes room in large steps.
        """
        return struct.unpack("i", fcntl.ioctl(self, termios.TIOCOUTQ, b"\0" * 4))[0]


class Connection(TConn):
    timeout: float

    def __init__(self, cfg, sock, client, server):
        super().__init__(cfg, sock, client, server)
        self.parser = http.get_parser(cfg, sock, client)
        self.unreader = self.parser.unreader = LimitedUnreader(sock)
        # Tells gthread not to make a parser of its own, nor to wait for data.
        self.initialized = self.data_ready = True
        self.start_request()

    def start_request(self):
        # An earlier read may have brought the start of this request along.
        self.collected = bytearray(self.unreader.take_buffered())  # pyright: ignore[reportAttributeAccessIssue] - pyright's stubs are for an older Gunicorn
        self.size = None
        self.reading = False
        self.lingered = 0
        self.sock.setblocking(False)

    def needs(self):
        """What the request needs next: "bytes", a "thread", or a "reading thread".

        This only decides where the request is read. Gunicorn's parser reads the
        same bytes afterwards and decides what they mean.
        """
        if self.size is None:
            end = self.collected.find(b"\r\n\r\n")
            if end >= 0:
                self.size = _announced_size(bytes(self.collected[:end]), end + 4)
        if self.size is not None and len(self.collected) >= self.size:
            return "thread"
        if len(self.collected) >= COLLECT_BYTES or (self.size or 0) > COLLECT_BYTES:
            return "reading thread"
        return "bytes"

    def hand_over(self, *, reading):
        self.unreader.start(len(self.collected))
        self.unreader.may_wait = self.reading = reading
        self.unreader.unread(bytes(self.collected))
        self.collected = bytearray()


def _announced_size(head, body_start):
    """The size of the whole request by its header; infinite when that can't be known."""
    lengths = []
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        name = name.strip().lower()
        if name in (b"transfer-encoding", b"expect"):
            # Expect: the client sends the body only once it is asked to.
            return math.inf
        if name == b"content-length":
            lengths.append(value.strip())
    # int() refuses a number of thousands of digits; no real length has more than 18.
    if len(lengths) == 1 and lengths[0].isdigit() and len(lengths[0]) <= 18:
        return body_start + int(lengths[0])
    # No body, or a length Gunicorn refuses: nothing more to wait for.
    return body_start


class RequestWorker(ThreadWorker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        files = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        if files != resource.RLIM_INFINITY:
            spare = SPARE_FILES + SPARE_FILES_PER_THREAD * self.cfg.threads
            self.worker_connections = max(1, min(self.worker_connections, files - spare))
            self.max_keepalived = self.worker_connections - self.cfg.threads
        self.accept_again = 0.0
        self.max_reading = max(1, self.cfg.threads // 2)
        self.reading = 0
        # Collecting their request, waiting for a reading thread, closing after an answer.
        self.pending_conns: deque[Connection] = deque()
        self.waiting_uploads: deque[Connection] = deque()
        self.lingering_conns: deque[Connection] = deque()

    @classmethod
    def check_config(cls, cfg, log):
        super().check_config(cfg, log)
        if cfg.is_ssl or cfg.http2_cleartext != "off" or cfg.protocol != "http":
            raise RuntimeError("RequestWorker serves plain HTTP/1.1 only; a proxy in front does the rest.")

    # --- collecting a request on the main loop

    def accept(self, listener):
        try:
            sock, client = listener.accept()
        except (BlockingIOError, ConnectionAbortedError):
            return
        except OSError as error:
            if error.errno not in (errno.EMFILE, errno.ENFILE):
                raise
            self.log.warning("No open file is left for another connection.")
            self.accept_again = time.monotonic() + ACCEPT_PAUSE_SECONDS
            self.set_accept_enabled(False)
            return
        self.nr_conns += 1
        self.enqueue_req(Connection(self.cfg, AnswerSocket(sock), client, listener.getsockname()))

    def set_accept_enabled(self, enabled):
        """gthread calls this before it waits for events, as long as the state is not the one it wants."""
        super().set_accept_enabled(enabled and time.monotonic() >= self.accept_again)

    def enqueue_req(self, conn: Connection):
        """gthread calls this for every request that starts, also on a kept connection."""
        conn.start_request()
        if not self.send_on(conn):
            self.watch(conn, self.pending_conns, ARRIVE_SECONDS, self.on_request_bytes)

    def on_request_bytes(self, conn, _sock):
        data = _receive(conn, COLLECT_BYTES - len(conn.collected))
        if data is None:
            return
        conn.collected += data
        if not data:
            self.unwatch(conn, self.pending_conns)
            self.drop(conn)
        elif conn.needs() != "bytes":
            self.unwatch(conn, self.pending_conns)
            self.send_on(conn)

    def send_on(self, conn):
        """Pass a request on when it no longer needs the main loop; False when it does."""
        needs = conn.needs()
        if needs == "thread":
            conn.hand_over(reading=False)
            super().enqueue_req(conn)
        elif needs == "reading thread":
            conn.timeout = time.monotonic() + TURN_SECONDS
            self.waiting_uploads.append(conn)
            self.start_uploads()
        return needs != "bytes"

    def start_uploads(self):
        while self.waiting_uploads and self.reading < self.max_reading:
            conn = self.waiting_uploads.popleft()
            self.reading += 1
            conn.hand_over(reading=True)
            super().enqueue_req(conn)

    def stop_reading(self, conn):
        if conn.reading:
            conn.reading = False
            self.reading -= 1
            self.start_uploads()

    # --- in a thread

    def handle_request(self, req, conn: Connection):
        if conn.unreader.may_wait and req.body is not None:
            def finished():
                conn.unreader.may_wait = False
                self.method_queue.defer(self.stop_reading, conn)

            if getattr(req.body.reader, "length", None) == 0:
                finished()
            else:
                req.body.reader = ArrivingBody(req.body.reader, finished)  # pyright: ignore[reportAttributeAccessIssue] - it reads like Gunicorn's own readers
                req.should_close = partial(self.closes_after, req)
        try:
            return super().handle_request(req, conn)
        except ClientTakesNothing:
            # No more about the request than the access log has. A one-time link is a secret,
            # also with letters written as %62, which Gunicorn decodes once for the app.
            path = "/break-glass/..." if "break-glass" in unquote(req.path or "").lower() else req.path
            self.log.warning("An answer ended early, as its client took nothing of it for %s seconds: %s %r",
                             SEND_SECONDS, req.method, path)
            raise

    @staticmethod
    def closes_after(req):
        """Whether the connection ends with this answer; Gunicorn asks when it writes the header.

        It ends when part of the body is still unread by then, so that the thread
        is free again as soon as the answer is out. Gunicorn asks again before it
        reads the next request. By then the connection belongs to that one, so the
        answer comes from this request alone.
        """
        if req.body.reader.unread:
            req.force_close()
        return type(req).should_close(req)

    # --- back on the main loop

    def finish_request(self, conn, fs):
        self.stop_reading(conn)
        if not fs.cancelled() and fs.exception() is None and fs.result():
            super().finish_request(conn, fs)
        else:
            self.linger(conn)

    def linger(self, conn):
        """Close after an answer without cutting it off (RFC 9112 section 9.6)."""
        try:
            conn.sock.shutdown(socket.SHUT_WR)
            conn.sock.setblocking(False)
        except OSError:
            self.drop(conn)
            return
        self.watch(conn, self.lingering_conns, LINGER_SECONDS, self.on_lingering_bytes)

    def on_lingering_bytes(self, conn, _sock):
        data = _receive(conn, LINGER_PIECE)
        if data is None:
            return
        conn.lingered += len(data)
        if not data or conn.lingered >= LARGEST_BODY_BYTES:
            self.unwatch(conn, self.lingering_conns)
            self.drop(conn)

    def watch(self, conn, conns, seconds, callback):
        # Every connection in `conns` gets the same time, so the first is due first.
        conn.timeout = time.monotonic() + seconds
        conns.append(conn)
        self.poller.register(conn.sock, EVENT_READ, partial(callback, conn))

    def unwatch(self, conn, conns):
        conns.remove(conn)
        self.poller.unregister(conn.sock)

    def drop(self, conn):
        self.nr_conns -= 1
        conn.close()

    def murder_pending(self):
        """gthread calls this about once a second, or after every event."""
        now = time.monotonic()
        for conns in (self.pending_conns, self.lingering_conns):
            while conns and conns[0].timeout <= now:
                conn = conns[0]
                self.unwatch(conn, conns)
                self.drop(conn)
        while self.waiting_uploads and self.waiting_uploads[0].timeout <= now:
            self.drop(self.waiting_uploads.popleft())

    def _cap_keepalive(self, deadline):
        # A stopping worker waits as briefly for unfinished requests as for kept connections.
        super()._cap_keepalive(deadline)  # pyright: ignore[reportAttributeAccessIssue] - pyright's stubs are for an older Gunicorn
        for conn in self.pending_conns:
            conn.timeout = min(conn.timeout, deadline)


def _receive(conn, size):
    """The bytes that are there, b"" when the client is gone, None when there is nothing yet."""
    try:
        return conn.sock.recv(size)
    except (BlockingIOError, InterruptedError):
        return None
    except OSError:
        return b""
