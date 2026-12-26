"""Exercise the UI server lifecycle without requiring Chromium."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import uuid

import pytest
import requests

from scripts import ui_instance
from tests.test_ui_instance import ui_process
from tests.ui_diagnostics import diagnostic_summary


@pytest.fixture(scope="session")
def ui_template(tmp_path_factory):
    """The key under which the first real launch publishes its migrated, unseeded database (#887).

    Later launches copy it instead of rendering the whole migration history
    again. The key comes from the base temp that xdist workers share, so each
    run migrates about once; a worker that starts before the copy exists just
    migrates itself.
    """
    root = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        root = root.parent
    key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:32]
    yield key
    # A worker that finishes first may remove it early; a later launch then migrates again.
    ui_instance.template_path(key).unlink(missing_ok=True)


def test_idle_browser_preconnection_does_not_block_shutdown():
    accepted = threading.Event()
    idle_limits = []

    class ObservedServer(ui_instance.ThreadedServer):
        def get_request(self):
            result = super().get_request()
            # The launcher's own bound on an idle connection is what lets shutdown finish.
            idle_limits.append(result[0].gettimeout())
            accepted.set()
            return result

    server = ui_instance.make_server("127.0.0.1", 0, lambda _env, _start: [], server_class=ObservedServer)
    serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    serving.start()
    connection = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
    try:
        assert accepted.wait(timeout=5)
        assert idle_limits and idle_limits[0] is not None
        closing = threading.Thread(target=lambda: (server.shutdown(), server.server_close()))
        closing.start()
        # Closing joins the idle request thread, so it may take up to the launcher's idle limit.
        closing.join(timeout=idle_limits[0] + 5)
        assert not closing.is_alive()
        serving.join(timeout=1)
        assert not serving.is_alive()
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        serving.join(timeout=5)


def test_cancel_before_readiness_removes_partial_storage_and_exits(tmp_path):
    handle = tmp_path / "startup.json"
    code = """
import sys, time
from scripts import ui_instance
ui_instance.build_css = lambda: None
def slow_start(directory, template=None):
    (directory / 'db.sqlite3').write_text('synthetic partial startup')
    while True:
        time.sleep(0.1)
ui_instance.serve = slow_start
sys.argv = ['ui_instance.py', '--startup-handle', sys.argv[1]]
ui_instance.main()
"""
    child = subprocess.Popen([sys.executable, "-c", code, str(handle)], cwd=ui_instance.ROOT,
                             env=ui_instance.isolated_environment(tmp_path),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    directory = None
    try:
        deadline = time.monotonic() + 10
        while not handle.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert handle.exists(), "Cleanup handle missing before readiness"
        value = json.loads(handle.read_text())
        assert set(value) == {"directory"}  # Never publish credentials or tokens.
        directory = ui_instance.disposable_directory(value["directory"])
        assert not (directory / "instance.json").exists()
        ui_instance.teardown(directory)
        stdout, stderr = child.communicate(timeout=10)
        assert child.returncode == 0, stderr.decode()
        assert not stdout
        assert not directory.exists()
    finally:
        if child.poll() is None:
            if directory:
                ui_instance.teardown(directory)
            child.communicate(timeout=10)


def test_serve_imports_urlconf_and_chat_runner_before_starting_threads(tmp_path, ui_template):
    # #818: the chat worker thread imported finance.chat_runner (which imports
    # finance.forms.planning submodule-first) while the first request thread
    # loaded the URLconf (finance.forms package-first). On Python 3.14, which
    # locks a submodule before its parent, that opposite order deadlocked.
    # The launcher must finish both imports on the main thread before any of
    # its threads start, whatever the interpreter's import locking.
    report = tmp_path / "imports.json"
    directory = tmp_path / (ui_instance.PREFIX + "imports")
    directory.mkdir()
    code = """
import json, sys, threading
from scripts import ui_instance

report, directory, template = sys.argv[1], sys.argv[2], sys.argv[3]
seen = []
original_start = threading.Thread.start

class Stop(Exception):
    pass

def loaded(name):
    module = sys.modules.get(name)
    return module is not None and not getattr(module.__spec__, "_initializing", False)

def observed_start(thread):
    from django.conf import settings
    seen.append({"thread": thread.name, "urlconf": loaded(settings.ROOT_URLCONF),
                 "chat_runner": loaded("finance.chat_runner")})
    raise Stop()

threading.Thread.start = observed_start
try:
    ui_instance.serve(__import__("pathlib").Path(directory), ui_instance.template_path(template))
except Stop:
    pass
finally:
    threading.Thread.start = original_start
    with open(report, "w") as handle:
        json.dump(seen, handle)
"""
    child = subprocess.run([sys.executable, "-c", code, str(report), str(directory), str(ui_template)],
                           cwd=ui_instance.ROOT, env=ui_instance.isolated_environment(directory),
                           capture_output=True, text=True, timeout=120)
    assert child.returncode == 0, child.stderr[-2000:]
    seen = json.loads(report.read_text())
    assert seen, "serve() started no thread"
    assert seen[0]["urlconf"] and seen[0]["chat_runner"], seen[0]


def test_preload_thread_imports_loads_the_sign_in_route_and_chat_runner():
    from django.urls import Resolver404, resolve

    patterns = ui_instance.preload_thread_imports()
    assert patterns
    assert "finance.chat_runner" in sys.modules
    try:
        resolve("/sign-in/")
    except Resolver404:
        pytest.fail("The preloaded URLconf does not route /sign-in/")


def test_http_lifecycle_seeds_sign_in_chat_and_authenticated_teardown(monkeypatch, tmp_path, ui_template):
    # Run the real launcher in a separate interpreter: pytest's initialized
    # Django settings must never replace its fresh file-backed SQLite database.
    with ui_process(tmp_path, template_key=ui_template) as instance:
        directory = ui_instance.disposable_directory(instance["directory"])
        base = instance["url"]
        assert (directory / "db.sqlite3").is_file()
        state = json.loads((directory / "instance.json").read_text())
        try:
            with requests.Session() as client:
                client.trust_env = False
                login = client.get(base + "/sign-in/", timeout=5)
                assert login.status_code == 200
                response = client.post(base + "/sign-in/", timeout=5, data={
                    "username": instance["username"], "password": instance["password"],
                    "csrfmiddlewaretoken": client.cookies["csrftoken"],
                })
                assert response.status_code == 200
                if "Cash flow" not in response.text:
                    pytest.fail("Sign-in did not show Cash flow")
                assert response.url == base + "/"
                for path in ["/transactions/", "/planning/budgets/", "/settings/security/"]:
                    assert client.get(base + path, timeout=5).status_code == 200
                response = client.post(base + "/chat/send/", timeout=5, allow_redirects=False, data={
                    "prompt": "A synthetic lifecycle question",
                    "csrfmiddlewaretoken": client.cookies["csrftoken"],
                })
                assert response.status_code == 302, "Chat send must redirect before polling"
                location = response.headers.get("Location", "")
                if not re.fullmatch(r"/chat/\?c=[1-9][0-9]*#turn-[1-9][0-9]*", location):
                    pytest.fail("Chat send did not redirect to a conversation")
                conversation_url = base + location
                answer = "Synthetic UI reply. No real provider was contacted."
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    response = client.get(conversation_url, timeout=5)
                    assert response.status_code == 200
                    if answer in response.text:
                        break
                    time.sleep(0.1)
                if answer not in response.text:
                    pytest.fail("Conversation did not show the synthetic reply within ten seconds")
                persisted = client.get(conversation_url, timeout=5)
                assert persisted.status_code == 200
                if answer not in persisted.text or "A synthetic lifecycle question" not in persisted.text:
                    pytest.fail("Reload did not preserve the synthetic question and reply")
                assert client.post(base + "/__ui_teardown__/", timeout=5).status_code == 403
                assert client.get(base + "/__ui_teardown__/", timeout=5,
                                  headers={"Authorization": "Bearer " + state["token"]}).status_code == 403
        except (AssertionError, pytest.fail.Exception):
            # Report database exception types and operation frames only, never
            # debug HTML, SQL values, readiness credentials or teardown tokens.
            print(diagnostic_summary((tmp_path / "ui-instance.log").read_text()))
            raise
        finally:
            # The fixture's authenticated teardown must bypass configured proxies.
            monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
            monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
            monkeypatch.setenv("NO_PROXY", "")
            monkeypatch.setenv("no_proxy", "")
    assert not directory.exists()
    with socket.socket() as client:
        client.settimeout(1)
        assert client.connect_ex(("127.0.0.1", state["port"])) != 0


def test_instance_state_is_visible_only_after_the_write_finishes(monkeypatch, tmp_path):
    opened = threading.Event()
    finish = threading.Event()
    original_write = Path.write_text
    errors = []

    def paused_write(path, content):
        path.touch()
        opened.set()
        assert finish.wait(timeout=5)
        return original_write(path, content)

    def publish():
        try:
            ui_instance.publish_instance_state(tmp_path, {"port": 12345, "token": "synthetic"})
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(Path, "write_text", paused_write)
    thread = threading.Thread(target=publish)
    thread.start()
    try:
        assert opened.wait(timeout=5)
        assert not (tmp_path / "instance.json").exists()
    finally:
        finish.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert not errors
    assert json.loads((tmp_path / "instance.json").read_text()) == {"port": 12345, "token": "synthetic"}


def test_ui_settings_force_temporary_sqlite_and_disable_email(monkeypatch, tmp_path):
    from financial_planner import settings as production_settings
    directory = tmp_path / (ui_instance.PREFIX + "settings")
    monkeypatch.setenv("FINANCIAL_PLANNER_UI_DIR", str(directory))
    values = runpy.run_module("financial_planner.ui_settings")
    assert values["DATABASES"]["default"]["ENGINE"] == "django.db.backends.sqlite3"
    assert values["DATABASES"]["default"]["NAME"] == directory / "db.sqlite3"
    assert values["EMAIL_BACKEND"] == "django.core.mail.backends.locmem.EmailBackend"
    assert values["EMAIL_HOST"] == ""
    assert values["LOGGING"]["handlers"]["console"]["stream"] == "ext://sys.stderr"
    assert values["LOGGING"] is not production_settings.LOGGING
    assert production_settings.LOGGING["handlers"]["console"]["stream"] == "ext://sys.stdout"
    monkeypatch.setenv("FINANCIAL_PLANNER_UI_DIR", "relative-directory")
    with pytest.raises(RuntimeError, match="disposable UI directory"):
        runpy.run_module("financial_planner.ui_settings")


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_main_removes_storage_on_interruption_and_startup_failure(monkeypatch, error):
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(sys, "argv", ["ui_instance.py"])
    monkeypatch.setattr(ui_instance, "build_css", lambda: None)
    created = []

    def fail(directory, template=None):
        created.append(directory)
        (directory / "synthetic.txt").write_text("synthetic")
        raise error()

    monkeypatch.setattr(ui_instance, "serve", fail)
    if error is RuntimeError:
        with pytest.raises(RuntimeError):
            ui_instance.main()
    else:
        ui_instance.main()
    assert len(created) == 1
    assert not created[0].exists()


def test_teardown_cli_does_not_start_a_database(monkeypatch):
    monkeypatch.setattr(os, "environ", {"DATABASE_URL": "synthetic-configured-db"})
    monkeypatch.setattr(sys, "argv", ["ui_instance.py", "--teardown", "synthetic-directory"])
    stopped = []
    monkeypatch.setattr(ui_instance, "teardown", stopped.append)
    ui_instance.main()
    assert stopped == ["synthetic-directory"]


def test_missing_css_requires_bash_and_runs_the_pinned_builder(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_instance, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ui_instance.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="Install Bash"):
        ui_instance.build_css()
    monkeypatch.setattr(ui_instance.shutil, "which", lambda _name: "/synthetic/bash")
    calls = []
    monkeypatch.setattr(ui_instance, "run_css_builder", calls.append)
    ui_instance.build_css()
    assert calls == [["/synthetic/bash", "scripts/build_css.sh"]]
    css = tmp_path / "static/dist/app.css"
    css.parent.mkdir(parents=True)
    css.write_text("synthetic CSS")
    ui_instance.build_css()
    assert len(calls) == 1


def test_chat_poll_survives_a_database_lock_and_closes_connections(monkeypatch):
    from django import db
    from django.db import OperationalError
    from finance import chat_runner

    stop = threading.Event()
    attempts = []
    recoveries = []
    closed = []
    monkeypatch.setattr(db, "close_old_connections", lambda: None)
    monkeypatch.setattr(db.connections, "close_all", lambda: closed.append(True))
    monkeypatch.setattr(chat_runner, "recover_stale_turns", lambda: recoveries.append(True))

    def poll(**_kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            raise OperationalError("database is locked")
        stop.set()

    monkeypatch.setattr(chat_runner, "process_pending_turns", poll)
    ui_instance.poll_chat(stop)
    assert len(attempts) == 2
    assert len(recoveries) == 2
    assert closed == [True]


@pytest.mark.parametrize("tree_reaped", [True, False])
def test_windows_builder_shutdown_stops_only_its_owned_process_tree(monkeypatch, tree_reaped):
    class Builder:
        pid = 123456789  # Synthetic: every OS operation is replaced below.
        alive = True
        forced = False

        def poll(self):
            return None if self.alive else 0

        def wait(self, timeout):
            if self.alive:
                raise subprocess.TimeoutExpired("synthetic builder", timeout)
            return 0

    builder = Builder()
    class OwnedJob:
        name = "synthetic-job"

        def pids(self):
            return [builder.pid, builder.pid + 1]

        def active(self):
            return 2 if builder.alive else 0

        def terminate(self):
            builder.forced = True
            builder.alive = False

    commands = []

    def stop_tree(command, **options):
        commands.append(command)
        assert options["timeout"] == 5
        builder.alive = not tree_reaped

    monkeypatch.setattr(ui_instance, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ui_instance.subprocess, "run", stop_tree)
    ui_instance.stop_css_builder(builder, OwnedJob())
    assert not builder.alive
    assert builder.forced is (not tree_reaped)
    assert commands == [["taskkill", "/PID", str(builder.pid), "/T", "/F"]]


def test_disposable_diagnostics_report_operation_without_values_or_tokens():
    log = '''{"url": "http://127.0.0.1:1234", "password": "synthetic-secret"}
  File "/checkout/finance/chat_services.py", line 42, in send_message
    create(prompt="synthetic-private-prompt")
  File "C:\\checkout\\.venv\\Lib\\site-packages\\django\\db\\models\\query.py", line 99, in create
    self.save(token="synthetic-token")
django.db.utils.OperationalError: database is locked
<html>synthetic-sensitive-html</html>
'''
    summary = diagnostic_summary(log)
    assert "finance/chat_services.py:42 in send_message" in summary
    assert "django/db/models/query.py:99 in create" in summary
    assert "OperationalError" in summary
    assert "SQLite lock" in summary
    for value in ["synthetic-secret", "synthetic-private-prompt", "synthetic-token", "synthetic-sensitive-html"]:
        assert value not in summary


def test_http_instance_cleanup_on_assertion_failure(tmp_path, ui_template):
    with pytest.raises(AssertionError, match="Synthetic journey failure"):
        with ui_process(tmp_path, template_key=ui_template) as instance:
            directory = ui_instance.disposable_directory(instance["directory"])
            port = json.loads((directory / "instance.json").read_text())["port"]
            raise AssertionError("Synthetic journey failure")
    assert not directory.exists()
    with socket.socket() as client:
        client.settimeout(1)
        assert client.connect_ex(("127.0.0.1", port)) != 0


def test_http_instance_cleanup_on_startup_failure(tmp_path):
    allocation = tmp_path / "allocation.json"
    code = """
import json, sys
from scripts import ui_instance
ui_instance.build_css = lambda: None
from pathlib import Path
allocation = Path(sys.argv[1])
def fail_start(directory, template=None):
    allocation.write_text(json.dumps({"directory": str(directory)}))
    (directory / 'db.sqlite3').write_text('synthetic partial startup')
    raise RuntimeError('synthetic-startup-secret')
ui_instance.serve = fail_start
sys.argv = ['ui_instance.py', *sys.argv[2:]]
ui_instance.main()
"""
    with pytest.raises(AssertionError, match="RuntimeError") as failure:
        with ui_process(tmp_path, command=[sys.executable, "-c", code, str(allocation)]):
            pytest.fail("Failed startup unexpectedly reported readiness")
    assert "synthetic-startup-secret" not in str(failure.value)
    directory = ui_instance.disposable_directory(json.loads(allocation.read_text())["directory"])
    assert not directory.exists()


def _schema(path, logins=0):
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE auth_user (username TEXT)")
        database.executemany("INSERT INTO auth_user VALUES (?)", [("synthetic_alex",)] * logins)
    database.close()


@pytest.fixture
def owned_by_this_user(tmp_path, monkeypatch):
    """A simulated owner check, so the reuse cases run the same where os.getuid is missing (Windows)."""
    owner = os.stat(tmp_path).st_uid
    monkeypatch.setattr(ui_instance.os, "getuid", lambda: owner, raising=False)
    return owner


def test_template_copy_is_missing_until_a_launch_publishes_one(tmp_path):
    assert ui_instance.copy_template(tmp_path / "absent.sqlite3", tmp_path / "db.sqlite3") is False
    assert not (tmp_path / "db.sqlite3").exists()


def test_template_publish_then_copy_round_trips_the_migrated_schema(tmp_path, owned_by_this_user):
    instance = tmp_path / (ui_instance.PREFIX + "publisher")
    instance.mkdir()
    _schema(instance / "db.sqlite3")
    template = tmp_path / "template.sqlite3"
    ui_instance.publish_template(instance / "db.sqlite3", template)
    assert not (instance / "template.sqlite3.pending").exists()
    assert ui_instance.copy_template(template, tmp_path / "db.sqlite3") is True
    with sqlite3.connect(tmp_path / "db.sqlite3") as copy:
        assert copy.execute("SELECT COUNT(*) FROM auth_user").fetchone() == (0,)
    copy.close()


def test_template_publish_tolerates_another_file_system(tmp_path, monkeypatch, owned_by_this_user):
    _schema(tmp_path / "db.sqlite3")
    warnings = []

    def cross_device(_source, _target):
        raise OSError("synthetic cross-device move")

    monkeypatch.setattr(ui_instance.os, "replace", cross_device)
    monkeypatch.setattr(ui_instance.logger, "warning", warnings.append)
    ui_instance.publish_template(tmp_path / "db.sqlite3", tmp_path / "template.sqlite3")
    assert not (tmp_path / "template.sqlite3").exists()
    # The partial copy stays beside the instance database, where teardown removes it.
    assert (tmp_path / "template.sqlite3.pending").exists()
    assert warnings == ["Could not publish the template database; later launches migrate again"]


@pytest.mark.parametrize("key", ["", "abc", "../" + "a" * 16, "A" * 16, "a" * 65])
def test_template_key_never_names_a_path(key):
    with pytest.raises(RuntimeError, match="template key"):
        ui_instance.template_path(key)


def test_template_key_names_a_file_in_the_system_temp_folder():
    template = ui_instance.template_path("0123456789abcdef")
    assert template.parent == Path(ui_instance.tempfile.gettempdir()).resolve()
    assert template.name == "financial-planner-template-0123456789abcdef.sqlite3"
    assert not template.name.startswith(ui_instance.PREFIX)


def test_template_copy_refuses_a_file_swapped_after_the_check(tmp_path, monkeypatch, owned_by_this_user):
    template = tmp_path / "template.sqlite3"
    _schema(template)
    _schema(tmp_path / "other.sqlite3")
    checked = os.lstat(tmp_path / "other.sqlite3")
    # Undone before the test ends: pytest itself calls os.lstat when it removes tmp_path.
    with monkeypatch.context() as patched:
        patched.setattr(ui_instance.os, "lstat", lambda _path: checked)
        with pytest.raises(RuntimeError, match="Refusing the template database"):
            ui_instance.copy_template(template, tmp_path / "db.sqlite3")
    assert not (tmp_path / "db.sqlite3").exists()


# A named pipe exists only where os.mkfifo does; the other kinds run everywhere.
REFUSED_TEMPLATES = ["seeded", "not-a-database", "symlink", "directory"] + (["pipe"] if hasattr(os, "mkfifo") else [])


@pytest.mark.parametrize("kind", REFUSED_TEMPLATES)
def test_template_copy_refuses_anything_but_an_empty_migrated_schema(tmp_path, kind, owned_by_this_user):
    template = tmp_path / "template.sqlite3"
    if kind == "seeded":
        _schema(template, logins=1)
    elif kind == "not-a-database":
        template.write_text("synthetic text, not SQLite")
    elif kind == "symlink":
        _schema(tmp_path / "elsewhere.sqlite3")
        template.symlink_to(tmp_path / "elsewhere.sqlite3")
    elif kind == "pipe":
        os.mkfifo(template)  # Opening it for reading would block until a writer came.
    else:
        template.mkdir()
    with pytest.raises(RuntimeError, match="Refusing the template database"):
        ui_instance.copy_template(template, tmp_path / "db.sqlite3")


def test_template_copy_refuses_a_file_another_user_owns(tmp_path, monkeypatch, owned_by_this_user):
    _schema(tmp_path / "template.sqlite3")
    monkeypatch.setattr(ui_instance.os, "getuid", lambda: owned_by_this_user + 1, raising=False)
    with pytest.raises(RuntimeError, match="Refusing the template database"):
        ui_instance.copy_template(tmp_path / "template.sqlite3", tmp_path / "db.sqlite3")
    assert not (tmp_path / "db.sqlite3").exists()


def test_template_is_neither_reused_nor_published_where_ownership_cannot_be_checked(
        tmp_path, monkeypatch, owned_by_this_user):
    # Windows has no os.getuid: a template another account left in a shared
    # temp folder must not be trusted, so the launch migrates a fresh database.
    instance = tmp_path / (ui_instance.PREFIX + "publisher")
    instance.mkdir()
    _schema(instance / "db.sqlite3")
    template = tmp_path / "template.sqlite3"
    ui_instance.publish_template(instance / "db.sqlite3", template)
    assert template.is_file()
    monkeypatch.delattr(ui_instance.os, "getuid", raising=False)
    assert ui_instance.copy_template(template, tmp_path / "db.sqlite3") is False
    assert not (tmp_path / "db.sqlite3").exists()
    ui_instance.publish_template(instance / "db.sqlite3", tmp_path / "unpublished.sqlite3")
    assert not (tmp_path / "unpublished.sqlite3").exists()


@contextmanager
def _published_template(source):
    """Publish `source` under a key no other run shares; yield (key, path) and always remove it."""
    key = uuid.uuid4().hex
    template = ui_instance.template_path(key)
    try:
        # Written inside the try, so a failed or partial write is removed too.
        template.write_bytes(source.read_bytes())
        yield key, template
    finally:
        template.unlink(missing_ok=True)


def test_published_template_is_removed_when_its_write_fails(tmp_path, monkeypatch):
    _schema(tmp_path / "published.sqlite3")
    written = []
    original = Path.write_bytes

    def partial_write(path, data):
        original(path, data[:16])
        written.append(path)
        raise OSError("synthetic disk full")

    monkeypatch.setattr(Path, "write_bytes", partial_write)
    with pytest.raises(OSError, match="synthetic disk full"):
        with _published_template(tmp_path / "published.sqlite3"):
            pytest.fail("A failed write must not yield a template")
    assert written and not written[0].exists()


def test_published_templates_never_share_a_path(tmp_path):
    _schema(tmp_path / "published.sqlite3")
    with _published_template(tmp_path / "published.sqlite3") as (first_key, first):
        with _published_template(tmp_path / "published.sqlite3") as (second_key, second):
            assert first_key != second_key and first != second
        # Finishing the second run leaves the first run's template in place.
        assert first.is_file()
    assert not first.exists()


def test_serve_migrates_a_fresh_database_where_ownership_cannot_be_checked(tmp_path):
    # The launcher itself, with a valid published template beside it and no
    # os.getuid: migrate runs on a database the launch created, not on a copy.
    directory = tmp_path / (ui_instance.PREFIX + "no-owner-check")
    directory.mkdir()
    _schema(directory / "published.sqlite3")
    report = tmp_path / "migrate.json"
    code = """
import json, os, sys
from pathlib import Path
from scripts import ui_instance

report, directory, key = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
if hasattr(os, "getuid"):
    del os.getuid

class Stop(Exception):
    pass

def migrate(*_args, **_kwargs):
    report.write_text(json.dumps({"copied": (directory / "db.sqlite3").exists()}))
    raise Stop()

import django.core.management
django.core.management.call_command = migrate
try:
    ui_instance.serve(directory, ui_instance.template_path(key))
except Stop:
    pass
"""
    with _published_template(directory / "published.sqlite3") as (key, _template):
        child = subprocess.run([sys.executable, "-c", code, str(report), str(directory), key],
                               cwd=ui_instance.ROOT, env=ui_instance.isolated_environment(directory),
                               capture_output=True, text=True, timeout=120)
    assert child.returncode == 0, child.stderr[-2000:]
    assert json.loads(report.read_text()) == {"copied": False}
