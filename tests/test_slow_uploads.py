"""The largest receipt and the largest CSV still arrive over a slow line, in the real app.

scripts/start-production.sh starts the app on a SQLite file of its own, with the
worker's limits shortened so that each upload takes longer than all of them.
Synthetic data only.
"""
import http.client
import json
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest
from django.conf import settings

from finance.csv_import.parser import MAX_FILE_BYTES
from scripts import ui_instance
from tests.production_server import ROOT, production_server
from tests.test_request_limits import SHORT
from tests.test_receipts import PNG

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Gunicorn needs a POSIX system")

SEED = """
import json
from django.test import Client
from tests.test_auth_flows import make_member
from tests.test_recurring import make_account, make_transaction
user, person, _household = make_member()
account = make_account(person)
client = Client()
client.force_login(user)
print(json.dumps({"session": client.session.session_key, "account": account.pk,
                  "transaction": make_transaction(person, account).pk}))
"""
CSRF_TOKEN = "s" * 32
BOUNDARY = "synthetic-boundary"
PIECES = 40


def app_environment(directory):
    return {
        "DJANGO_SETTINGS_MODULE": "financial_planner.ui_settings", "FINANCIAL_PLANNER_UI_DIR": str(directory),
        "FINANCIAL_PLANNER_TEST_SQLITE": "1", "DJANGO_SECRET_KEY": "synthetic-key-for-slow-uploads-0123456789-abcdefghij",
        "FIELD_ENCRYPTION_KEY": settings.FIELD_ENCRYPTION_KEY, "DJANGO_DEBUG": "false",
        "DJANGO_ALLOWED_HOSTS": "127.0.0.1,testserver", "DJANGO_SECURE_COOKIES": "false",
        "DJANGO_SECURE_SSL_REDIRECT": "false", "RECEIPTS_DIR": str(directory / "receipts"),
        "CSV_IMPORT_STAGING_DIR": str(directory / "csv-staging"), "OPERATOR_AUDIT_DIR": str(directory / "audit"),
        "AGENT_HARNESS_ALLOWED_ORIGINS": "",
    }


@contextmanager
def app_server(directory, limits, template, **more):
    """The real app on a SQLite file of its own; yields the server's (port, log path) and the environment.

    The start command migrates that file. The first server of a test run starts with none, and a later one with
    a copy of what the first one migrated, still without any rows (see `ui_template`). `more` adds to the environment.
    """
    directory.mkdir()
    env = {**app_environment(directory), **more}
    database, shared = directory / "db.sqlite3", ui_instance.template_path(template)
    copied = ui_instance.copy_template(shared, database)
    with production_server(directory, limits=limits, env=env) as server:
        if not copied:
            ui_instance.publish_template(database, shared)
        yield server, env


def seed(env):
    """Add a member with an account and a transaction to the app's database: the keys of all, and a session."""
    seeded = subprocess.run([sys.executable, "manage.py", "shell", "-v", "0", "-c", SEED], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert seeded.returncode == 0, seeded.stderr
    return json.loads(seeded.stdout.splitlines()[-1])


@pytest.fixture(scope="module")
def app(tmp_path_factory, ui_template):
    directory = tmp_path_factory.mktemp("app") / "financial-planner-ui-slow-uploads"
    with app_server(directory, SHORT, ui_template) as ((port, log), env):
        yield {"port": port, "log": log, **seed(env)}


def _request(app, method, path, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", app["port"], timeout=60)
    connection.request(method, path, body, {
        "Cookie": f"sessionid={app['session']}; csrftoken={CSRF_TOKEN}", "X-CSRFToken": CSRF_TOKEN, **(headers or {})})
    response = connection.getresponse()
    content = response.read()
    connection.close()
    return response, content


def _upload_slowly(app, path, field, name, content):
    """Post one file in pieces with pauses, for longer than every limit of the server."""
    body = (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode() + content + f"\r\n--{BOUNDARY}--\r\n".encode()
    size = -(-len(body) // PIECES)

    def pieces():
        for start in range(0, len(body), size):
            yield body[start:start + size]
            time.sleep(2 * SHORT["STALL_SECONDS"] / PIECES)

    return _request(app, "POST", path, pieces(), {
        "Content-Type": f"multipart/form-data; boundary={BOUNDARY}", "Content-Length": str(len(body))})


def test_the_largest_receipt_arrives_over_a_slow_line_and_comes_back(app):
    receipt = PNG + b"\x5a" * (settings.RECEIPT_MAX_BYTES - len(PNG))
    path = f"/transactions/{app['transaction']}/receipts/"

    response, _content = _upload_slowly(app, path, "receipt", "synthetic.png", receipt)

    assert response.status == 302, app["log"].read_text()[-2000:]
    response, content = _request(app, "GET", f"{path}1/")
    assert response.status == 200
    assert content == receipt


def test_the_largest_csv_arrives_over_a_slow_line(app):
    head, row = "Date,Description,Amount\n", "2026-01-02,SYN SHOP {:06d} {},-1.00\n"
    rows = 2000
    filler = "x" * ((MAX_FILE_BYTES - len(head)) // rows - len(row.format(0, "")))
    document = (head + "".join(row.format(number, filler) for number in range(rows))).encode()
    document += b"\n" * (MAX_FILE_BYTES - len(document))
    assert len(document) == MAX_FILE_BYTES

    response, content = _upload_slowly(app, f"/accounts/{app['account']}/imports/preview/", "csv_file", "synthetic.csv",
                                       document)

    assert response.status == 200, app["log"].read_text()[-2000:]
    # The page that asks which column is which: the app has read the whole file.
    assert b'name="token"' in content
    assert b'value="Description"' in content


@pytest.mark.parametrize("path", ["/health/", "/sign-in/", "/"])
def test_a_damaged_session_cookie_counts_as_signed_out_without_a_traceback(app, path):
    damaged = {"Cookie": 'sessionid="\\000' + "a" * 31 + '"'}

    response, _content = _request(app, "GET", path, headers=damaged)

    assert response.status == (302 if path == "/" else 200)
    assert "Traceback" not in app["log"].read_text()
