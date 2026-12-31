"""A member's large form arrives whole when the server can't find out by its header who sends it.

scripts/start-production.sh starts the real app with one process on a new SQLite
file; only the look at the header is made to fail. Synthetic data only.
"""
import json
import subprocess
import sys

import pytest

from tests.production_server import ROOT, production_server
from tests.test_receipts import PNG
from tests.test_signed_out_uploads import LIMITS, MIB, _begin
from tests.test_slow_uploads import BOUNDARY, CSRF_TOKEN, SEED, _request, app_environment

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Gunicorn needs a POSIX system")


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    directory = tmp_path_factory.mktemp("app") / "financial-planner-ui-failed-look"
    directory.mkdir()
    env = {**app_environment(directory), "GUNICORN_WORKERS": "1"}

    def manage(*command):
        done = subprocess.run([sys.executable, "manage.py", *command], cwd=ROOT, env=env, capture_output=True,
                              text=True, timeout=120)
        assert done.returncode == 0, done.stderr
        return done.stdout

    manage("migrate", "--noinput", "-v", "0")
    seeded = json.loads(manage("shell", "-v", "0", "-c", SEED).splitlines()[-1])
    with production_server(directory, app="tests.failing_look_app:application", limits=LIMITS, env=env) as (port, log):
        yield {"port": port, "log": log, **seeded}


def _upload(app, path, field, name, content, *, token_in_form):
    token = (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="csrfmiddlewaretoken"\r\n\r\n{CSRF_TOKEN}\r\n'
             if token_in_form else "")
    body = (f'{token}--{BOUNDARY}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode() + content + f"\r\n--{BOUNDARY}--\r\n".encode()
    return _request(app, "POST", path, body, {
        "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
        "X-CSRFToken": "" if token_in_form else CSRF_TOKEN})


@pytest.mark.parametrize("token_in_form", [True, False], ids=["token in the form", "token as a header"])
def test_a_receipt_arrives_when_the_look_at_its_header_fails(app, token_in_form):
    receipt = PNG + (b"\x5a" if token_in_form else b"\x5b") * 300_000
    path = f"/transactions/{app['transaction']}/receipts/"

    response, _content = _upload(app, path, "receipt", "synthetic.png", receipt, token_in_form=token_in_form)

    assert response.status == 302
    stored = [_request(app, "GET", f"{path}{number}/") for number in (1, 2)]
    assert receipt in [content for response, content in stored if response.status == 200]


def test_a_csv_arrives_when_the_look_at_its_header_fails(app):
    document = b"Date,Description,Amount\n" + b"2026-01-02,SYN SHOP,-1.00\n" * 9000

    response, content = _upload(app, f"/accounts/{app['account']}/imports/preview/", "csv_file", "synthetic.csv",
                                document, token_in_form=True)

    assert response.status == 200
    # The page that asks which column is which: the app has read the file.
    assert b'name="token"' in content
    assert b'value="Description"' in content


@pytest.mark.parametrize("path, more, status", [
    ("/sign-in/", "", 413), ("/accounts/", "", 302), ("/no-such-page/", "", 404),
    # Gunicorn refuses a request that names both.
    ("/sign-in/", "Transfer-Encoding: chunked\r\n", 400),
], ids=["public page", "page for members", "unknown path", "malformed"])
def test_others_are_refused_as_always_when_the_look_fails(app, path, more, status):
    with _begin(app, path, 10 * MIB, more=more) as connection:
        assert connection.recv(65536).startswith(b"HTTP/1.1 %d " % status)


def test_the_log_says_once_in_a_while_that_the_look_failed(app):
    for _ in range(3):
        _upload(app, "/accounts/", "name", "synthetic", b"x" * 100_000, token_in_form=True)
    lines = [line for line in app["log"].read_text().splitlines() if "by its header" in line]

    # Once a minute, and these tests may take longer than one.
    assert 1 <= len(lines) <= 3
    assert "OperationalError" in lines[0]
    for private in ("Synthetic", "/accounts/", "127.0.0.1", app["session"], CSRF_TOKEN):
        assert private not in "".join(lines)
