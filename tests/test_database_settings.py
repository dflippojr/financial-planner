"""The PostgreSQL connection gives up after about five seconds (issue #909).

Without a connect timeout, an unreachable database leaves each new connection
waiting on the driver's default instead of failing fast. The settings module
is evaluated afresh here, so the test reads the production entry even though
the suite itself runs on the test overlay.
"""

import runpy
from pathlib import Path

import financial_planner
from django.db import ConnectionHandler

SETTINGS_PATH = Path(financial_planner.__file__).resolve().parent / "settings.py"
CONNECT_TIMEOUT_SECONDS = 5


def _production_database(monkeypatch, *, sqlite):
    if sqlite:
        monkeypatch.setenv("FINANCIAL_PLANNER_TEST_SQLITE", "1")
    else:
        monkeypatch.delenv("FINANCIAL_PLANNER_TEST_SQLITE", raising=False)
    return runpy.run_path(str(SETTINGS_PATH))["DATABASES"]["default"]


def test_postgresql_entry_sets_a_five_second_connect_timeout(monkeypatch):
    database = _production_database(monkeypatch, sqlite=False)

    assert database["ENGINE"] == "django.db.backends.postgresql"
    assert database.get("OPTIONS", {}).get("connect_timeout") == CONNECT_TIMEOUT_SECONDS


def test_django_hands_the_connect_timeout_to_psycopg(monkeypatch):
    database = _production_database(monkeypatch, sqlite=False)

    # Builds the backend wrapper with Django's defaults filled in, then its
    # connection parameters; nothing connects to a server.
    connection = ConnectionHandler({"default": database})["default"]
    params = connection.get_connection_params()

    assert params.get("connect_timeout") == CONNECT_TIMEOUT_SECONDS


def test_sqlite_test_configuration_is_unchanged(monkeypatch):
    database = _production_database(monkeypatch, sqlite=True)

    assert database["ENGINE"] == "django.db.backends.sqlite3"
    assert "OPTIONS" not in database
