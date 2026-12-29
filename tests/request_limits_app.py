"""A small WSGI app for tests/test_request_limits.py: what the server does before and around an app."""
import hashlib
import time
from urllib.parse import parse_qs


def application(environ, start_response):
    path = environ["PATH_INFO"]
    seconds = float(parse_qs(environ["QUERY_STRING"]).get("seconds", ["0"])[0])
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
    else:
        # /slow answers late, as a page that waits for an AI model does. Neither
        # path reads the body, as a view that refuses a request does not.
        time.sleep(seconds)
        body = b"ok"
    start_response("200 OK", [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))])
    return [body]


def _pieces(seconds):
    for number in range(10):
        yield b"piece %d\n" % number
        time.sleep(seconds / 10)
