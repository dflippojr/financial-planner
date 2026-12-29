"""A small WSGI app for the tests of the request worker, such as tests/test_request_limits.py.

It shows what the server does before and around an app.
"""
import hashlib
import os
import tempfile
import time
from urllib.parse import parse_qs


def application(environ, start_response):
    path = environ["PATH_INFO"]
    query = parse_qs(environ["QUERY_STRING"])
    seconds, size, missing = (float(query.get(name, ["0"])[0]) for name in ("seconds", "size", "missing"))
    if path == "/upload":
        # In pieces of 64 KiB, as Django's multipart parser reads a file.
        digest, left = hashlib.sha256(), int(environ["CONTENT_LENGTH"])
        while left and (piece := environ["wsgi.input"].read(min(left, 64 * 1024))):
            digest.update(piece)
            left -= len(piece)
        body = digest.hexdigest().encode()
    elif path == "/chunked":
        # To the end of a body whose size is not known in advance.
        body = hashlib.sha256(environ["wsgi.input"].read()).hexdigest().encode()
    elif path == "/stream":
        start_response("200 OK", [("Content-Type", "text/plain")])
        return _pieces(seconds)
    elif path == "/large-stream":
        start_response("200 OK", [("Content-Type", "text/plain")])
        return _large_pieces(body_of(size), seconds)
    elif path == "/file":
        file = tempfile.TemporaryFile()
        file.write(body_of(size - missing))
        file.seek(0)
        start_response("200 OK", [("Content-Type", "text/plain"), ("Content-Length", str(int(size)))])
        return environ["wsgi.file_wrapper"](file)
    elif path == "/page":
        body = body_of(size)
    elif path == "/files":
        body = b"%.2f" % _processor_seconds_without_files(seconds)
    else:
        # /slow answers late, as a page that waits for an AI model does. Neither
        # path reads the body, as a view that refuses a request does not.
        time.sleep(seconds)
        body = b"ok"
    start_response("200 OK", [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))])
    return [body]


def body_of(size):
    """Bytes that differ from place to place, so that a lost or repeated piece shows."""
    return b"".join(b"%015d\n" % number for number in range(int(size) // 16 + 1))[:int(size)]


def _processor_seconds_without_files(seconds):
    """Take every file this process may still open for a while; what it computes meanwhile."""
    files = []
    try:
        while True:
            files.append(os.open(os.devnull, os.O_RDONLY))
    except OSError:
        started = time.process_time()
        time.sleep(seconds)
        return time.process_time() - started
    finally:
        for file in files:
            os.close(file)


def _large_pieces(body, seconds):
    half = len(body) // 2
    for start in range(0, half, 65536):
        yield body[start:min(start + 65536, half)]
    time.sleep(seconds)
    yield body[half:]


def _pieces(seconds):
    for number in range(10):
        yield b"piece %d\n" % number
        time.sleep(seconds / 10)
