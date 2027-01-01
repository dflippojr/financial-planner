"""Gunicorn's gthread worker, with a limit on how long a request may take to arrive.

The main loop, which waits for all connections at once, collects the header of each
request, and a small body, before a thread gets it. The header may have HEADER_BYTES;
a longer one is refused.

- A request whose body has up to SMALL_BODY_BYTES gets a thread when all of it has
  arrived. It has ARRIVE_SECONDS for that.
- A larger body is read by a thread while it arrives, and so is one whose size is not
  known in advance (chunked). Half of the threads, or one, may do that at a time; the
  others do not wait for a body to arrive. The client may take STALL_SECONDS in all plus
  one second for every BYTES_PER_SECOND it has sent, and at most STALL_SECONDS between
  two pieces.
- Before such a request gets in line for one of those threads, the app says by its
  header whether it may send that much: `application.may_upload(environ)`. If not, the
  app answers it without waiting for the body. One request at a time is looked at. When a look
  takes longer than LOOK_SECONDS, the next one may begin beside it, in the place of
  an upload: at most half of the threads look, and together with the uploads at most
  half and one. If the look fails, the request gets in line: the
  app decides again before it reads the body. An app that has no `may_upload` takes
  them all.
- A client that asks before it sends its body (Expect) is told to go on when its
  body is awaited: at once, or when a large one has its turn.

Requests that are not complete get a part of the connections of a process. One
part each is for requests that are arriving, for large ones that the app has not
looked at, for those that wait for a thread to read them, and for connections that
have their answer and wait for the client to close, as after a body the app did not
read. When the first part is full, the request that began to arrive first ends, as an
ordinary page has usually just begun. When a line is full, the newest ends, so that the
others keep their turn. Of the answered connections the oldest is closed first. An
upload that a thread reads is not ended to make room.

An answer is sent by its thread. It ends when its client seems to take nothing of it
for SEND_SECONDS. When requests wait for a thread, answers that wait for their clients
can end sooner, until they hold at most half of the threads (but one may stay), and
with 3 threads or more, together with the uploads, all but one:

- One that seems not to be read can end soon. Its client took nothing for READS_SECONDS,
  or hardly anything since the answer had to wait. For a new answer that counts after a
  moment (NEW_SECONDS). The one that was idle longest, or else has taken least, is first.
- If there is none, the one that seems slowest ends when a request has waited
  MAKE_ROOM_SECONDS for a thread, or a moment longer beside a new answer. At most one
  ends for each such request.

A client can seem not to read although it does: a proxy may take an answer in large steps.

Threads in which the app itself is working do not count here, nor do looks that hang.
So a request can still wait for a thread, for example while the app makes long chat
answers in the others. Slow clients can make requests wait too, again for each request.

Once a request has arrived, nothing here limits how long the app takes to answer it.

When the process is told to stop, requests that are still arriving get as long as Gunicorn
gives kept connections, 2 seconds. After that a request with a larger body that has not
been read to its end gets a short answer (STOPPING) instead, whether a thread reads it, it
waits for one, or the app has not looked at it. The app never gets a part of its body as
if it were all. The others end without an answer, also those with a small body. A request
that begins on a kept connection meanwhile has at least LATE_SECONDS. The process still
waits for what the app itself does, also for a look that hangs, and for answers that are
being sent, up to Gunicorn's limit for a stop.

A process accepts as many connections as leave some of the files it may have open to
the app, but at least one. It says so when it starts if that leaves only a few.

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
import threading
import time
from bisect import insort
from collections import deque
from functools import partial
from selectors import EVENT_READ
from urllib.parse import unquote

from gunicorn import http, util
from gunicorn.http import wsgi
from gunicorn.http.errors import NoMoreData
from gunicorn.http.unreader import SocketUnreader
from gunicorn.workers.gthread import TConn, ThreadWorker

# No request of the app comes near this: Gunicorn takes an address of 4 KiB, and the
# app's cookies have a few hundred bytes.
HEADER_BYTES = 32 * 1024
# At least what the app takes from somebody who is not signed in (SIGNED_OUT_MAX_BODY_BYTES).
SMALL_BODY_BYTES = 16 * 1024
ARRIVE_SECONDS = 20
STALL_SECONDS = 20
BYTES_PER_SECOND = 4096
# The largest file, and the largest form without its files, that the app takes in
# (settings.py). Bytes beyond it earn no more time.
LARGEST_BODY_BYTES = 13 * 1024 * 1024
# The most a thread receives at once, when Gunicorn says how much it wants. The
# same as Gunicorn's own limit.
LARGEST_PIECE = 1024 * 1024
# How long an upload may wait in all, for the look at its header and for one of the
# threads that read uploads. A look that has begun, or that waits for a thread, is not
# cut short.
TURN_SECONDS = 60
# When a look at a header takes longer than this, the next one may begin beside it. A
# database that can't be reached fails sooner: settings.py gives connecting 5 seconds.
LOOK_SECONDS = 10
# How long an answered connection may take to close its side. What is left of a
# body the app did not read is thrown away meanwhile, so that the client gets to
# the answer.
LINGER_SECONDS = 2
LINGER_PIECE = 64 * 1024
# How long a client may take nothing of its answer.
SEND_SECONDS = 60
# An answer seems not to be read when its client took nothing of it for this long.
READS_SECONDS = 2
# The same when its client took no more than this since the answer had to wait: a system
# can take that much by itself, also when nobody reads.
READS_BYTES = 64 * 1024
# How long a new answer has to show that its client reads it. The requests that have
# waited this long for a thread share that time: a crowd can't wait that long for each.
NEW_SECONDS = 1
# How long a request waits for a thread before an answer that seems to be read can end for it.
MAKE_ROOM_SECONDS = 5
# A file is read and sent in pieces of this size.
FILE_PIECE = 256 * 1024
# The open files that connections leave to the process itself, and to each of its
# threads: a database connection, an uploaded file and the like.
SPARE_FILES = 32
SPARE_FILES_PER_THREAD = 8
# Requests that are arriving, large ones the app has not looked at, uploads that wait
# for a thread, and answered connections that are closing may each take one in so many
# connections. The first kind keeps up to HEADER_BYTES and SMALL_BODY_BYTES of each in
# memory, the next two HEADER_BYTES. With the answered ones that was measured as about
# 35 MiB for a process of 960. Complete requests that wait for a busy app are not
# limited by this.
UNFINISHED_PART = 5
# The log says at most this often that unfinished requests ended to make room, and
# that a look at a header failed.
ROOM_LOG_SECONDS = 60
# A process that takes fewer connections than this, or than four for each thread, says so.
FEW_CONNECTIONS = 64
# While the process stops, it looks this often for connections whose time is over.
STOP_LOOK_SECONDS = 0.1
# How soon a thread that waits for a piece of an upload notices that the process stops. It
# has to be less than the time that uploads still get then.
NOTICE_SECONDS = 1
# How long a request may take to arrive that begins on a kept connection while the process
# stops, if the time of the others is over sooner.
LATE_SECONDS = 1
# What the sender of an upload reads that ended because the process stops.
STOPPING = b"The app is stopping or restarting. What you just sent was not saved. Please send it again in a few minutes."
# How long the process accepts nothing after it could not open a file for a connection.
ACCEPT_PAUSE_SECONDS = 1


class RequestTooSlow(NoMoreData):
    def __str__(self):
        return "The client took too long to send its request."


class ProcessStops(BaseException):
    """The process stops before a body has been read to its end.

    Not an Exception, so that the app can't take the part that arrived for all of it,
    or answer something else, as Django does when a form can't be read.
    """


class LimitedUnreader(SocketUnreader):
    """Reads from the client only while `may_wait`, for a limited time, and not after `stops_at()`."""

    def __init__(self, sock, stops_at=lambda: math.inf):
        super().__init__(sock)
        self.stops_at = stops_at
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
        try:
            data = self.receive(max(self.mxchunk, min(size_hint or 0, LARGEST_PIECE)), started + left)
        finally:
            self.sock.settimeout(None)
            self.waited += time.monotonic() - started
        self.received += len(data)
        return data

    def receive(self, size, too_slow_at):
        while True:
            now, stops_at = time.monotonic(), self.stops_at()
            if now >= stops_at:
                raise ProcessStops()
            if now >= too_slow_at:
                raise RequestTooSlow()
            self.sock.settimeout(min(too_slow_at - now, stops_at - now, NOTICE_SECONDS))
            try:
                return self.sock.recv(size)
            except TimeoutError:
                pass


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


class WaitingAnswers:
    """The answers whose threads wait for the client.

    `most` says how many there may be now, and `requests` since when each request waits
    for a thread. They get one in this order.
    """

    def __init__(self, most, requests=(-math.inf,)):
        self.most, self.requests = most, requests
        self.lock = threading.Lock()
        self.sockets: set[AnswerSocket] = set()
        # Those that ended, until their threads are free.
        self.ended: set[AnswerSocket] = set()

    def add(self, sock):
        with self.lock:
            sock.look()
            # The wait starts now, however long ago the client took an earlier answer.
            sock.seen_at = time.monotonic()
            if sock.seen_first is None:
                sock.seen_first, sock.waits_since = sock.seen, sock.seen_at
                sock.window, sock.last_pace = (sock.seen_at, sock.seen), None
            self.sockets.add(sock)
        self.make_room()

    def remove(self, sock):
        with self.lock:
            self.sockets.discard(sock)

    def make_room(self):
        """End answers that others need the threads of. The threads that wait ask for this again and again."""
        # Under the lock a socket in the set is open: its thread takes it out before it goes on.
        with self.lock:
            while len(self.sockets) > self.most():
                for sock in self.sockets:
                    sock.look()
                now = time.monotonic()
                new = NEW_SECONDS / max(1, sum(now - since >= NEW_SECONDS for since in self.requests))
                unread = [sock for sock in self.sockets if now - sock.seen_at >= READS_SECONDS
                          or sock.progress <= READS_BYTES and now - sock.waits_since >= new]
                if unread:
                    last = min(unread, key=lambda sock: (
                        -max(now - sock.seen_at, READS_SECONDS), max(sock.progress, READS_BYTES), sock.waits_since))
                else:
                    # With a new one among them, it takes a moment more to know which is the slowest.
                    moment = new if any(now - sock.waits_since < new for sock in self.sockets) else 0
                    late = [since for since in self.requests if now - since >= MAKE_ROOM_SECONDS + moment]
                    if len(late) <= len(self.ended):
                        break
                    last = min(self.sockets, key=lambda sock: (sock.pace(now), sock.waits_since))
                self.sockets.remove(last)
                self.ended.add(last)
                last.end()


class AnswerSocket(socket.socket):
    """A client's socket that gives up when the client takes nothing for too long, or when others need the thread."""

    def __init__(self, sock, waiting=None):
        super().__init__(sock.family, sock.type, sock.proto, fileno=sock.detach())
        self.waiting = waiting or WaitingAnswers(lambda: math.inf)
        self.ended = False
        self.sent = 0
        # How much the client had taken when it was last seen to take something, and when
        # that was, or when this answer began to wait if that was later.
        self.seen, self.seen_at = -1, 0.0
        # The same when the present answer first had to wait.
        self.seen_first: int | None = None
        self.waits_since = 0.0
        # When the pace was last taken and how much the client had then, and that pace.
        self.window, self.last_pace = (0.0, 0), None

    @property
    def progress(self):
        """What the client has taken since the present answer first had to wait."""
        return self.seen - (self.seen if self.seen_first is None else self.seen_first)

    def pace(self, now):
        """The bytes a second that the client took of this answer lately."""
        return self.last_pace if self.last_pace is not None else self.progress / max(now - self.waits_since, NEW_SECONDS)

    def end(self):
        """Called from another thread: the one that sends wakes up and can send no more."""
        self.ended = True
        try:
            self.shutdown(socket.SHUT_WR)
        except OSError:
            # The client has gone, which wakes the thread as well.
            pass

    def send(self, data, flags=0):
        """Send all of it, as Gunicorn does not look at how much was sent."""
        self.sendall(data, flags)
        return len(data)

    def sendall(self, data, flags=0):
        try:
            self.send_all_of(data, flags)
        except BrokenPipeError:
            if self.ended:
                raise ClientTakesNothing(errno.EPIPE, "Too many answers waited for their clients.") from None
            raise
        finally:
            self.waiting.remove(self)

    def send_all_of(self, data, flags):
        rest = memoryview(data)
        waits = room = False
        while rest:
            try:
                size = super().send(rest, flags | socket.MSG_DONTWAIT)
                self.sent += size
                rest, room = rest[size:], False
            except BlockingIOError:
                if self.gettimeout() == 0:
                    # Gunicorn's short answer to a request it refuses: now or not at all.
                    raise
                if not waits:
                    waits = True
                    self.waiting.add(self)
                self.look()
                self.waiting.make_room()
                if time.monotonic() >= self.seen_at + SEND_SECONDS:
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
        """Wait up to a tenth of a second until the kernel says that it takes more of the answer."""
        poll = select.poll()
        poll.register(self, select.POLLOUT)
        return bool(poll.poll(100))

    def look(self):
        """Note whether the client has taken more, counted over all answers on this connection."""
        now = time.monotonic()
        if (taken := self.sent - self.queued()) > self.seen:
            self.seen, self.seen_at = taken, now
        since, had = self.window
        if now - since >= READS_SECONDS:
            self.last_pace, self.window = (self.seen - had) / (now - since), (now, self.seen)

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
    sock: AnswerSocket

    def __init__(self, cfg, sock, client, server, stops_at):
        super().__init__(cfg, sock, client, server)
        self.parser = http.get_parser(cfg, sock, client)
        self.unreader = self.parser.unreader = LimitedUnreader(sock, stops_at)
        # Tells gthread not to make a parser of its own, nor to wait for data.
        self.initialized = self.data_ready = True
        self.start_request()

    def start_request(self):
        # An earlier read may have brought the start of this request along.
        self.collected = bytearray(self.unreader.take_buffered())  # pyright: ignore[reportAttributeAccessIssue] - pyright's stubs are for an older Gunicorn
        self.searched = self.body_start = 0
        self.size = None
        # The client waits to be asked for its body; it has been asked.
        self.asks = self.asked = False
        # The app has said that it does not take this body.
        self.refused = False
        self.reading = False
        self.lingered = 0
        self.sock.setblocking(False)

    def needs(self):
        """What the request needs next: "bytes", a "thread", a "reading thread", or a "shorter header".

        This only decides where the request is read. Gunicorn's parser reads the
        same bytes afterwards and decides what they mean.
        """
        if self.size is None:
            end = self.collected.find(b"\r\n\r\n", max(0, self.searched - 3))
            if end < 0:
                self.searched = len(self.collected)
                return "bytes" if self.searched < HEADER_BYTES else "shorter header"
            self.body_start = end + 4
            self.size, self.asks = _announced_size(bytes(self.collected[:end]), self.body_start)
        if self.size - self.body_start > SMALL_BODY_BYTES:
            return "reading thread"
        return "thread" if len(self.collected) >= self.size else "bytes"

    def awaits_body(self):
        """Ask a client for its body if it waits for that; False when it can't be told now.

        A client whose body is there already is asked by Gunicorn.
        """
        if self.asks and not self.asked:
            try:
                self.sock.send(b"HTTP/1.1 100 Continue\r\n\r\n")
            except OSError:
                # It has gone, or takes nothing of an earlier answer.
                return False
            self.asked = True
        return True

    def hand_over(self, *, reading):
        self.unreader.start(len(self.collected))
        self.unreader.may_wait = self.reading = reading
        self.unreader.unread(bytes(self.collected))
        self.collected = bytearray()


def _announced_size(head, body_start):
    """The size of the whole request by its header, and whether the client waits to be asked for the body.

    The size is infinite when it can't be known.
    """
    first, *lines = head.split(b"\r\n")
    lengths, chunked, asks = [], False, False
    for line in lines:
        name, _, value = line.partition(b":")
        name = name.strip().lower()
        if name == b"transfer-encoding":
            chunked = True
        elif name == b"expect" and first.endswith(b"HTTP/1.1"):
            if value.strip().lower() != b"100-continue":
                # Gunicorn refuses it.
                return body_start, False
            asks = True
        elif name == b"content-length":
            lengths.append(value.strip())
    if chunked:
        return math.inf, asks
    # int() refuses a number of thousands of digits; no real length has more than 18.
    if len(lengths) == 1 and lengths[0].isdigit() and len(lengths[0]) <= 18:
        return body_start + int(lengths[0]), asks
    # No body, or a length Gunicorn refuses: nothing more to wait for.
    return body_start, False


class RequestWorker(ThreadWorker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        files = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        if files != resource.RLIM_INFINITY:
            spare = SPARE_FILES + SPARE_FILES_PER_THREAD * self.cfg.threads
            self.worker_connections = max(1, min(self.worker_connections, files - spare))
            self.max_keepalived = self.worker_connections - self.cfg.threads
        if self.worker_connections < max(FEW_CONNECTIONS, 4 * self.cfg.threads):
            self.log.warning(
                "This process takes only %s connections at a time, with %s open files and %s threads. "
                "Visitors may have to wait. Allow it more open files, or give it fewer threads.",
                self.worker_connections, "unlimited" if files == resource.RLIM_INFINITY else files, self.cfg.threads)
        self.accept_again = 0.0
        # When the time of requests that are still arriving is over, once the process stops.
        self.stops_at = math.inf
        self.max_reading = max(1, self.cfg.threads // 2)
        self.reading = 0
        # What the threads have to do or are doing, how many of them look at a large
        # request, and the newest of these until its look takes too long.
        self.in_threads = self.looks = 0
        self.looking: Connection | None = None
        self.look_again = self.say_look_failed_again = 0.0
        self.waiting_answers = WaitingAnswers(self.most_waiting_answers, deque())
        self.max_unfinished = max(1, self.worker_connections // UNFINISHED_PART)
        # Requests that ended to make room since the log last said so.
        self.ended_for_room = 0
        self.say_again = 0.0
        # Collecting their request, large and not looked at, waiting for a reading thread,
        # closing after an answer.
        self.pending_conns: deque[Connection] = deque()
        self.large_requests: deque[Connection] = deque()
        self.waiting_uploads: deque[Connection] = deque()
        self.lingering_conns: deque[Connection] = deque()

    @classmethod
    def check_config(cls, cfg, log):
        super().check_config(cfg, log)
        if cfg.is_ssl or cfg.http2_cleartext != "off" or cfg.protocol != "http":
            raise RuntimeError("RequestWorker serves plain HTTP/1.1 only; a proxy in front does the rest.")

    def most_waiting_answers(self):
        """As many as there are while every request has a thread; otherwise at most half of the threads, or one.

        With 3 threads or more the uploads and these answers then leave one to others,
        unless the app itself is working in it.
        """
        if self.in_threads <= self.cfg.threads:
            return math.inf
        return max(1, min(self.cfg.threads // 2, self.cfg.threads - 1 - self.reading))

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
        self.enqueue_req(Connection(self.cfg, AnswerSocket(sock, self.waiting_answers), client, listener.getsockname(),
                                    lambda: self.stops_at))

    def set_accept_enabled(self, enabled):
        """gthread calls this before it waits for events, as long as the state is not the one it wants."""
        super().set_accept_enabled(enabled and time.monotonic() >= self.accept_again)

    def enqueue_req(self, conn: Connection):
        """gthread calls this for every request that starts, also on a kept connection."""
        conn.start_request()
        if self.send_on(conn):
            return
        if conn.awaits_body():
            seconds = ARRIVE_SECONDS
            if self.stops_at < math.inf:
                # It begins on a kept connection while the process stops.
                seconds = max(self.stops_at - time.monotonic(), LATE_SECONDS)
            self.watch(conn, self.pending_conns, seconds, self.on_request_bytes)
        else:
            self.drop(conn)

    def on_request_bytes(self, conn, _sock):
        data = _receive(conn, (HEADER_BYTES if conn.size is None else conn.size) - len(conn.collected))
        if data is None:
            return
        conn.collected += data
        if not data or conn.needs() != "bytes" or not conn.awaits_body():
            self.unwatch(conn, self.pending_conns)
            if not data or not self.send_on(conn):
                self.drop(conn)

    def send_on(self, conn):
        """Pass a request on when it no longer needs the main loop; False when it does."""
        needs = conn.needs()
        if needs == "thread":
            self.hand_over(conn, reading=False)
        elif needs == "reading thread":
            conn.timeout = min(time.monotonic() + TURN_SECONDS, self.stops_at)
            self.large_requests.append(conn)
            self.look_at_large_requests()
        elif needs == "shorter header":
            try:
                util.write_error(conn.sock, 431, "Request Header Fields Too Large", "")
            except OSError:
                pass
            self.linger(conn)
        return needs != "bytes"

    def look_at_large_requests(self):
        """Ask the app about one after the other, as each needs a thread for a moment."""
        while self.large_requests and not self.looking and (
                not self.looks or self.looks + max(self.reading, 1) <= self.max_reading):
            conn = self.large_requests.popleft()
            if getattr(self.wsgi, "may_upload", None) is None:
                self.get_in_line(conn)
                continue
            self.looking, self.look_again = conn, time.monotonic() + LOOK_SECONDS
            self.looks += 1
            self.take_thread()
            self.tpool.submit(self.may_upload, conn).add_done_callback(
                lambda future, conn=conn: self.method_queue.defer(self.looked_at, conn, future))

    def looked_at(self, conn, future):
        self.looks -= 1
        if self.looking is conn:
            self.looking = None
        if not future.cancelled() and future.result():
            conn.timeout = min(conn.timeout, self.stops_at)
            if conn.timeout > time.monotonic():
                self.get_in_line(conn)
            else:
                self.give_up(conn)
        else:
            # The app answers it, and gets no more of the body than what is there.
            conn.refused = True
            self.hand_over(conn, reading=False)
        self.look_at_large_requests()

    def get_in_line(self, conn):
        # The one whose time is over first stays in front, also after a long look.
        insort(self.waiting_uploads, conn, key=lambda conn: conn.timeout)
        self.start_uploads()

    def give_up(self, conn):
        """End an upload that did not get its turn in time."""
        if time.monotonic() < self.stops_at:
            self.drop(conn)
        else:
            self.say_stopping(conn)
            self.linger(conn)

    @staticmethod
    def say_stopping(conn):
        # Not Gunicorn's write_error(): with Python 3.15 the last line of its header ends without a CR.
        try:
            util.write_nonblock(conn.sock, b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                                           b"Content-Type: text/plain; charset=utf-8\r\n"
                                           b"Content-Length: %d\r\n\r\n%s" % (len(STOPPING), STOPPING))
        except OSError:
            # It has gone, or takes nothing of an earlier answer.
            pass

    def start_uploads(self):
        # Every look but the first has the place of an upload.
        while self.waiting_uploads and self.reading + max(self.looks - 1, 0) < self.max_reading:
            conn = self.waiting_uploads.popleft()
            if conn.awaits_body():
                self.reading += 1
                self.hand_over(conn, reading=True)
            else:
                self.drop(conn)

    def hand_over(self, conn, *, reading):
        conn.hand_over(reading=reading)
        self.take_thread()
        super().enqueue_req(conn)

    def take_thread(self):
        with self.waiting_answers.lock:
            self.in_threads += 1
            if self.in_threads > self.cfg.threads:
                self.waiting_answers.requests.append(time.monotonic())
        self.waiting_answers.make_room()

    def give_thread_back(self, sock=None):
        with self.waiting_answers.lock:
            self.in_threads -= 1
            if self.waiting_answers.requests:
                self.waiting_answers.requests.popleft()
            self.waiting_answers.ended.discard(sock)  # pyright: ignore[reportArgumentType] - None is never in it

    def stop_reading(self, conn):
        if conn.reading:
            conn.reading = False
            self.reading -= 1
            self.start_uploads()

    # --- in a thread

    def handle(self, conn):
        try:
            return super().handle(conn)
        finally:
            self.give_thread_back(conn.sock)

    def may_upload(self, conn):
        """Whether the app wants the large body of this request, by its header alone."""
        try:
            # A parser of its own, as the request itself is parsed when it is handled.
            parser = http.get_parser(self.cfg, conn.sock, conn.client)
            parser.unreader = LimitedUnreader(conn.sock)
            parser.unreader.unread(bytes(conn.collected))
            request = next(parser)
            request._expected_100_continue = False  # pyright: ignore[reportAttributeAccessIssue] - Gunicorn sets it without declaring it
            _response, environ = wsgi.create(request, conn.sock, conn.client, conn.server, self.cfg)
        except Exception:
            # Gunicorn refuses it again when it is handled, without its body.
            self.give_thread_back()
            return False
        try:
            return bool(self.wsgi.may_upload(environ))
        except Exception as error:
            # Nobody knows who sends it. The app finds out again before it reads the body.
            if (now := time.monotonic()) >= self.say_look_failed_again:
                self.say_look_failed_again = now + ROOM_LOG_SECONDS
                self.log.warning("Could not find out by its header who sends a large request (%s).",
                                 type(error).__name__)
            return True
        finally:
            self.give_thread_back()

    def handle_request(self, req, conn: Connection):
        conn.sock.seen_first, sent = None, conn.sock.sent
        if conn.asked or conn.refused:
            # Gunicorn need not ask for the body.
            req._expected_100_continue = False  # pyright: ignore[reportAttributeAccessIssue] - Gunicorn sets it without declaring it
        if (conn.unreader.may_wait or conn.refused) and req.body is not None:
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
        except ProcessStops:
            if conn.sock.sent == sent:
                self.say_stopping(conn)
            return False
        except ClientTakesNothing:
            # No more about the request than the access log has. A one-time link is a secret,
            # also with letters written as %62, which Gunicorn decodes once for the app.
            path = "/break-glass/..." if "break-glass" in unquote(req.path or "").lower() else req.path
            why = ("too many answers waited for their clients" if conn.sock.ended
                   else f"its client took nothing of it for {SEND_SECONDS} seconds")
            self.log.warning("An answer ended early, as %s: %s %r", why, req.method, path)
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
        for conns in (self.large_requests, self.waiting_uploads):
            while conns and conns[0].timeout <= now:
                self.give_up(conns.popleft())
        if self.looking and self.look_again <= now:
            self.looking = None
        self.start_uploads()
        self.look_at_large_requests()
        self.make_room_for_others(now)

    def make_room_for_others(self, now):
        """Close connections beyond the part of their kind.

        Only here, after all events of a round: each request got to read what had
        arrived for it, and no event is left for a connection that is closed now.
        """
        while len(self.pending_conns) > self.max_unfinished:
            conn = self.pending_conns[0]
            self.unwatch(conn, self.pending_conns)
            self.drop(conn)
            self.ended_for_room += 1
        for conns in (self.large_requests, self.waiting_uploads):
            while len(conns) > self.max_unfinished:
                self.drop(conns.pop())
                self.ended_for_room += 1
        while len(self.lingering_conns) > self.max_unfinished:
            # It has its answer, and had the most time to take it.
            conn = self.lingering_conns[0]
            self.unwatch(conn, self.lingering_conns)
            self.drop(conn)
        if self.ended_for_room and now >= self.say_again:
            self.log.warning("Too many unfinished requests at once: %s ended early to leave room for others.",
                             self.ended_for_room)
            self.ended_for_room, self.say_again = 0, now + ROOM_LOG_SECONDS

    def _cap_keepalive(self, deadline):
        """gthread calls this once, when it stops: unfinished requests get as long as kept connections."""
        super()._cap_keepalive(deadline)  # pyright: ignore[reportAttributeAccessIssue] - pyright's stubs are for an older Gunicorn
        self.stops_at = deadline
        for conns in (self.pending_conns, self.large_requests, self.waiting_uploads):
            for conn in conns:
                conn.timeout = min(conn.timeout, deadline)

    def wait_for_and_dispatch_events(self, timeout: float):
        super().wait_for_and_dispatch_events(timeout if self.alive else min(timeout, STOP_LOOK_SECONDS))


def _receive(conn, size):
    """The bytes that are there, b"" when the client is gone, None when there is nothing yet."""
    try:
        return conn.sock.recv(size)
    except (BlockingIOError, InterruptedError):
        return None
    except OSError:
        return b""
