import json
import os
import re
import runpy
import shlex
import subprocess
import sys
import traceback
from pathlib import Path
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, connections
from django.test import override_settings
from django.urls import reverse

from financial_planner.healthcheck import probe_host
from finance import auth_services
from finance.simplefin_schedule import parse_five_field_cron
from financial_planner.settings import allowed_hosts_from_env, git_revision_from_env
from tests.helpers import COMPOSE_PATH, compose_service
from tests.backup_cron_cases import CASES as BACKUP_CRON_CASES


@pytest.mark.django_db
def test_health_is_public_and_reports_database_readiness(client):
    response = client.get(reverse("health"))

    assert response.status_code == 200
    assert response.content == b"ok\n"
    assert response.headers["Cache-Control"] == "max-age=0, no-cache, no-store, must-revalidate, private"


@pytest.mark.django_db
def test_health_failure_reveals_no_database_details(client):
    with patch.object(connections["default"], "cursor", side_effect=DatabaseError("secret detail")):
        response = client.get(reverse("health"))

    assert response.status_code == 503
    assert response.content == b"unavailable\n"
    assert b"secret" not in response.content


@pytest.mark.django_db
@override_settings(GIT_REVISION="0123456789ab")
def test_health_reports_the_short_revision_in_a_header_only(client):
    response = client.get(reverse("health"))

    assert response.headers["X-App-Revision"] == "0123456789ab"
    assert response.content == b"ok\n"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("expression", "message"),
    [("30 6 * * MON-FRI", "numbers only"), ("60 6 * * *", "minute outside 0-59")],
)
def test_health_stays_ok_and_names_a_schedule_background_refuses(client, settings, expression, message):
    # app does not wait for config-check (#560), so its health page is where
    # the refusal shows without reading container logs.
    settings.SIMPLEFIN_SYNC_CRON = expression

    response = client.get(reverse("health"))

    assert response.status_code == 200
    first, second = response.content.decode().splitlines()
    assert first == "ok"
    assert second.startswith("background not started: SIMPLEFIN_SYNC_CRON ")
    assert message in second
    assert second.endswith("(docker compose logs config-check)")


@pytest.mark.parametrize(
    ("git_sha", "expected"),
    [
        ("0123456789abcdef0123456789abcdef01234567", "0123456789ab"),
        (" ABCDEF1\n", "abcdef1"),
        ("", "unknown"),
        ("unknown", "unknown"),
        ("abc123", "unknown"),
        ("0123456789abcdef; rm -rf /", "unknown"),
    ],
)
def test_git_revision_is_a_short_hex_sha_or_unknown(git_sha, expected):
    assert git_revision_from_env(git_sha) == expected


def test_every_built_image_records_the_git_sha():
    for service in ("app", "background", "backup"):
        assert "GIT_SHA: ${GIT_SHA:-unknown}" in compose_service(service)
    for dockerfile in ("Dockerfile", "ops/backup/Dockerfile"):
        text = (Path(settings.BASE_DIR) / dockerfile).read_text(encoding="utf-8")
        assert "ARG GIT_SHA=unknown" in text
        assert "LABEL org.opencontainers.image.revision=$GIT_SHA" in text


@pytest.mark.django_db
@override_settings(
    SECURE_SSL_REDIRECT=True,
    SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
)
def test_tailscale_proxy_header_marks_request_secure(client):
    redirected = client.get(reverse("health"))
    proxied = client.get(reverse("health"), HTTP_X_FORWARDED_PROTO="https")

    assert redirected.status_code == 301
    assert redirected.headers["Location"].startswith("https://")
    assert proxied.status_code == 200


@pytest.mark.parametrize(
    ("allowed_hosts", "expected"),
    [
        ("tailnet.example", "tailnet.example"),
        ("tailnet.example,localhost", "tailnet.example"),
        (" .example.ts.net ", "example.ts.net"),
        ("*,real.example", "real.example"),
        ("", "localhost"),
        (",,*", "localhost"),
    ],
)
def test_health_probe_uses_a_host_the_deployment_allows(allowed_hosts, expected):
    assert probe_host(allowed_hosts) == expected


@pytest.mark.django_db
def test_health_probe_succeeds_when_allowed_hosts_env_has_leading_space(client, monkeypatch):
    # A wrapped env file can leave a space after DJANGO_ALLOWED_HOSTS=. The
    # probe already strips it; Django's ALLOWED_HOSTS must too, or validate_host
    # answers 400 and the container is unhealthy while the app is reachable.
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", " tailnet.example")
    raw = os.environ["DJANGO_ALLOWED_HOSTS"]
    hosts = allowed_hosts_from_env(raw)
    probed = probe_host(raw)

    assert hosts == [probed] == ["tailnet.example"]
    with override_settings(ALLOWED_HOSTS=hosts):
        response = client.get(reverse("health"), HTTP_HOST=probed, HTTP_X_FORWARDED_PROTO="https")

    assert response.status_code == 200


@pytest.mark.django_db
def test_health_probe_succeeds_when_only_the_tailnet_name_is_allowed(client):
    # The documented configuration allows only the MagicDNS name, so the old
    # probe's "Host: 127.0.0.1" was rejected with 400 and the container stayed
    # unhealthy even though the app and database were fine.
    allowed = "tailnet.example"
    with override_settings(ALLOWED_HOSTS=[allowed]):
        rejected = client.get(reverse("health"), HTTP_HOST="127.0.0.1", HTTP_X_FORWARDED_PROTO="https")
        probed = client.get(reverse("health"), HTTP_HOST=probe_host(allowed), HTTP_X_FORWARDED_PROTO="https")

    assert rejected.status_code == 400
    assert probed.status_code == 200


def test_public_and_tailnet_hosts_load_from_environment_with_secure_defaults():
    tailnet_host = "tailnet.example"
    public_host = "public.example"
    environment = os.environ.copy()
    environment.update(
        {
            "DJANGO_SETTINGS_MODULE": "financial_planner.settings",
            "DJANGO_ALLOWED_HOSTS": f"{tailnet_host},{public_host}",
            "DJANGO_CSRF_TRUSTED_ORIGINS": f"https://{tailnet_host},https://{public_host}",
        }
    )
    environment.pop("DJANGO_SECURE_COOKIES", None)
    environment.pop("DJANGO_SECURE_HSTS_SECONDS", None)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json
from django.conf import settings
print(json.dumps({
    "allowed_hosts": settings.ALLOWED_HOSTS,
    "csrf_trusted_origins": settings.CSRF_TRUSTED_ORIGINS,
    "session_cookie_secure": settings.SESSION_COOKIE_SECURE,
    "csrf_cookie_secure": settings.CSRF_COOKIE_SECURE,
    "hsts_seconds": settings.SECURE_HSTS_SECONDS,
}))
""",
        ],
        cwd=Path(__file__).resolve().parent.parent,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    configured = json.loads(result.stdout)

    assert configured["allowed_hosts"] == [tailnet_host, public_host]
    assert configured["csrf_trusted_origins"] == [f"https://{tailnet_host}", f"https://{public_host}"]
    assert configured["session_cookie_secure"] is True
    assert configured["csrf_cookie_secure"] is True
    assert configured["hsts_seconds"] == 31536000


@pytest.mark.django_db
def test_request_with_host_outside_public_and_tailnet_allowlist_is_rejected(client):
    with override_settings(ALLOWED_HOSTS=["public.example", "tailnet.example"]):
        response = client.get(
            reverse("health"),
            HTTP_HOST="outside.example",
            HTTP_X_FORWARDED_PROTO="https",
        )

    assert response.status_code == 400


def test_container_scripts_and_dockerfiles_use_lf_line_endings():
    # A CR before the newline in a "#!/bin/sh" line makes the kernel look for
    # an interpreter named "/bin/sh\r", so the container cannot start. Git on
    # Windows (core.autocrlf=true) adds the CR unless .gitattributes forbids it.
    root = Path(__file__).resolve().parent.parent
    files = [*root.glob("scripts/*.sh"), *root.glob("ops/**/*.sh"), root / "Dockerfile", root / "ops/backup/Dockerfile"]

    assert files
    assert [str(path.relative_to(root)) for path in files if b"\r" in path.read_bytes()] == []


def test_gitattributes_forces_lf_for_container_files():
    attributes = (Path(__file__).resolve().parent.parent / ".gitattributes").read_text()

    assert "*.sh text eol=lf" in attributes
    assert "Dockerfile text eol=lf" in attributes
    assert "scripts/css_pins.env text eol=lf" in attributes
    assert "static/src/vendor/** text eol=lf" in attributes
    assert "static/vendor/** text eol=lf" in attributes


def test_gunicorn_access_log_never_records_query_strings_or_referrers():
    # Transaction search text travels in the query string (/transactions/?q=...)
    # and the Referer header repeats it on the next page, so neither may reach
    # the Docker logs. %(U)s is the path alone; %(r)s, %(q)s, and %(f)s are not.
    script = (Path(__file__).resolve().parent.parent / "scripts/start-production.sh").read_text()
    log_format = next(line for line in script.splitlines() if "--access-logformat" in line)

    assert "%(U)s" in log_format
    assert [token for token in ("%(r)s", "%(q)s", "%(f)s", "%({referer}i)s") if token in log_format] == []


def test_gunicorn_timeout_outlasts_the_agent_harness_chat_wait():
    # Chat waits for the harness session inside the request. With gunicorn's
    # default 30 s timeout the worker was killed mid-answer and chat returned 500.
    script = (Path(__file__).resolve().parent.parent / "scripts/start-production.sh").read_text()
    timeout_line = next(line for line in script.splitlines() if "--timeout" in line)
    default = int(timeout_line.split(":-", 1)[1].split("}", 1)[0])

    assert default > settings.AGENT_HARNESS_SESSION_TIMEOUT_SECONDS


def test_wsgi_preload_opens_no_database_connection_before_fork():
    import subprocess
    import sys

    # Run in a fresh interpreter: this pytest process has already set up Django.
    result = subprocess.run(
        [sys.executable, "-c", """
from unittest.mock import patch
from django.db.backends.base.base import BaseDatabaseWrapper
with patch.object(BaseDatabaseWrapper, 'ensure_connection', side_effect=AssertionError('DB opened before fork')):
    import financial_planner.wsgi
from django.db import connections
assert all(conn.connection is None for conn in connections.all())
"""],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_compose_stages_csv_uploads_on_a_memory_backed_mount():
    # An abandoned upload of a real bank export must never sit on disk, so the
    # staging directory has to live on a tmpfs and the app has to be pointed at it.
    app = compose_service("app")

    assert "CSV_IMPORT_STAGING_DIR: /run/csv-staging/uploads" in app
    assert "FIELD_ENCRYPTION_KEY: ${FIELD_ENCRYPTION_KEY:?FIELD_ENCRYPTION_KEY must be set}" in app
    assert "tmpfs:" in app
    assert "- /run/csv-staging:size=128m,mode=1777" in app


@pytest.mark.parametrize(
    ("services", "sources", "variable_pattern"),
    [
        # The Django settings and app code read these; the job tuning ones go to the background worker only.
        (("app", "background"), ("finance/**/*.py", "financial_planner/**/*.py"), r"""(?:environ\.get|getenv|environ\[|attempt_limit_from_env)\(?\s*["']([A-Z][A-Z0-9_]+)["']"""),
        (("backup",), ("ops/backup/*.sh",), r"\$\{?([A-Z][A-Z0-9_]*)"),
    ],
    ids=["app code", "backup scripts"],
)
def test_documented_settings_reach_the_container_that_reads_them(services, sources, variable_pattern):
    root = Path(__file__).resolve().parent.parent
    documented = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", (root / ".env.example").read_text(encoding="utf-8"), re.M))
    read = {
        name
        for pattern in sources
        for path in root.glob(pattern)
        for name in re.findall(variable_pattern, path.read_text(encoding="utf-8"))
    }
    passed = {
        name for service in services for name in re.findall(r"^      ([A-Z][A-Z0-9_]*):", compose_service(service), re.M)
    }

    assert read & documented
    assert sorted((read & documented) - passed) == []


# The sign-in, session and re-authentication limits that docs/authentication.md says
# an operator can change. Each one reaches the app service through compose.yml.
AUTH_TUNING_VARIABLES = (
    "DJANGO_SESSION_COOKIE_AGE",
    "INVITATION_TTL_HOURS",
    "LOGIN_FAILURE_LIMIT",
    "LOGIN_FAILURE_WINDOW_SECONDS",
    "LOGIN_BLOCK_SECONDS",
    "LOGIN_USERNAME_FAILURE_LIMIT",
    "LOGIN_USERNAME_FAILURE_WINDOW_SECONDS",
    "REAUTH_WINDOW_SECONDS",
    "GOOGLE_REAUTH_MAX_AGE_SECONDS",
    "PASSKEY_PENDING_MAX_AGE_SECONDS",
    "REAUTH_FAILURE_LIMIT",
    "REAUTH_FAILURE_WINDOW_SECONDS",
    "REAUTH_BLOCK_SECONDS",
    "REAUTH_USERNAME_FAILURE_LIMIT",
    "REAUTH_USERNAME_FAILURE_WINDOW_SECONDS",
    "RECOVERY_FAILURE_LIMIT",
    "RECOVERY_FAILURE_WINDOW_SECONDS",
    "RECOVERY_BLOCK_SECONDS",
    "RECOVERY_USERNAME_FAILURE_LIMIT",
    "RECOVERY_USERNAME_FAILURE_WINDOW_SECONDS",
)
LIMIT_NAME = re.compile(r"`([A-Z][A-Z0-9_]*_(?:LIMIT|SECONDS|MINUTES|HOURS|DAYS|AGE))`")
# docs/authentication.md names this one for local development and tests only.
LIMITS_NOT_FOR_OPERATORS = {"DJANGO_SECURE_HSTS_SECONDS"}
# Settings read this attribute for the variable; the others share the variable's name.
SETTINGS_ATTRIBUTE = {"DJANGO_SESSION_COOKIE_AGE": "SESSION_COOKIE_AGE"}


def compose_default(service, name):
    """The default in the service's `NAME: ${NAME:-default}` line, or None if there is none."""
    line = r"^      " + re.escape(name) + r": \$\{" + re.escape(name) + r":-([^}\n]*)\}$"
    match = re.search(line, compose_service(service), re.M)
    return match.group(1) if match else None


def compose_app_default(name):
    return compose_default("app", name)


def load_auth_settings(overrides):
    """The tuning settings a fresh interpreter loads with only these tuning variables set."""
    # The environment drops the other tuning variables, so a value exported in
    # the shell cannot change what these tests compare.
    root = Path(__file__).resolve().parent.parent
    env = {key: value for key, value in os.environ.items() if key not in AUTH_TUNING_VARIABLES} | overrides
    attributes = {name: SETTINGS_ATTRIBUTE.get(name, name) for name in AUTH_TUNING_VARIABLES}
    script = (
        "import json\n"
        "from financial_planner import test_settings as settings\n"
        f"print(json.dumps({{name: getattr(settings, attr) for name, attr in {attributes!r}.items()}}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        cwd=root,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def settings_auth_defaults():
    return load_auth_settings({})


def documented_limits():
    documented = (Path(__file__).resolve().parent.parent / "docs" / "authentication.md").read_text(encoding="utf-8")
    return set(LIMIT_NAME.findall(documented)) - LIMITS_NOT_FOR_OPERATORS


def test_every_limit_the_authentication_guide_names_is_passed_to_the_app_service():
    limits = documented_limits()

    assert limits
    assert sorted(name for name in limits if compose_app_default(name) is None) == []


def test_every_limit_the_authentication_guide_names_has_its_default_checked():
    assert sorted(documented_limits() - set(AUTH_TUNING_VARIABLES)) == []


@pytest.mark.parametrize("name", AUTH_TUNING_VARIABLES)
def test_documented_auth_tuning_variable_is_passed_to_the_app_service(name):
    documented = (Path(__file__).resolve().parent.parent / "docs" / "authentication.md").read_text(encoding="utf-8")

    assert f"`{name}`" in documented
    assert compose_app_default(name) is not None


@pytest.mark.parametrize("name", AUTH_TUNING_VARIABLES)
def test_compose_default_for_auth_tuning_variable_matches_settings(name, settings_auth_defaults):
    compose_default = compose_app_default(name)

    assert compose_default is not None
    # Empty stands for a setting that is None unless set.
    assert (int(compose_default) if compose_default else None) == settings_auth_defaults[name]


def test_settings_loaded_from_the_compose_defaults_equal_the_built_in_ones(settings_auth_defaults):
    defaults = {name: compose_app_default(name) for name in AUTH_TUNING_VARIABLES}

    assert [name for name, default in defaults.items() if default is None] == []
    assert load_auth_settings(defaults) == settings_auth_defaults


def setting_names_read_by(function):
    """The names of the settings the sign-in code reads while `function` runs."""
    names = set()

    class RecordingSettings:
        def __getattr__(self, name):
            names.add(name)
            return 1

    with patch.object(auth_services, "settings", RecordingSettings()):
        function()
    return names


def throttle_window_names():
    """The names of the settings the daily clean-up of attempt counters takes its windows from."""
    return setting_names_read_by(auth_services._throttle_windows)


def attempt_limit_names():
    """The names of the settings that counting a failed attempt reads, in every scope."""
    return setting_names_read_by(
        lambda: [
            list(auth_services.ThrottleKey("pair", "username", scope).buckets()) for scope in auth_services.THROTTLE_SCOPES
        ]
    )


ATTEMPT_LIMITS = sorted(attempt_limit_names() | throttle_window_names())
THROTTLE_WINDOWS = sorted(throttle_window_names())


def run_settings_module(name, value):
    """Run settings.py as start-up does, with one of the tuning variables set."""
    root = Path(__file__).resolve().parent.parent
    env = {key: current for key, current in os.environ.items() if key not in AUTH_TUNING_VARIABLES} | {name: value}
    with patch.dict(os.environ, env, clear=True):
        return runpy.run_path(str(root / "financial_planner" / "settings.py"))


def test_the_attempt_limits_are_found_in_the_code():
    assert ATTEMPT_LIMITS
    assert THROTTLE_WINDOWS
    assert set(ATTEMPT_LIMITS) <= set(AUTH_TUNING_VARIABLES)


@pytest.mark.parametrize("value", ["0", "-1"])
@pytest.mark.parametrize("name", ATTEMPT_LIMITS)
def test_an_attempt_limit_below_one_stops_start_up(name, value):
    with pytest.raises(ImproperlyConfigured, match=rf"^{name} must be at least 1\b"):
        run_settings_module(name, value)


@pytest.mark.parametrize("name", ATTEMPT_LIMITS)
def test_the_smallest_attempt_limit_is_accepted(name):
    assert run_settings_module(name, "1")[name] == 1


@pytest.mark.parametrize("value", ["0", "-7391", "ten-minutes"])
@pytest.mark.parametrize("name", AUTH_TUNING_VARIABLES)
def test_a_limit_or_duration_that_is_not_a_whole_number_of_at_least_one_stops_start_up(name, value):
    with pytest.raises(ImproperlyConfigured, match=rf"^{name} must be at least 1\b") as raised:
        run_settings_module(name, value)

    assert value not in str(raised.value)
    if value != "0":  # A traceback's line numbers can contain a 0.
        assert value not in "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize("name", AUTH_TUNING_VARIABLES)
def test_the_smallest_limit_or_duration_is_accepted(name):
    assert run_settings_module(name, "1")[SETTINGS_ATTRIBUTE.get(name, name)] == 1


@pytest.mark.parametrize("name", THROTTLE_WINDOWS)
def test_config_check_refuses_a_window_below_one(name):
    root = Path(__file__).resolve().parent.parent
    env = {key: value for key, value in os.environ.items() if key not in AUTH_TUNING_VARIABLES}
    result = subprocess.run(
        [sys.executable, str(root / "scripts" / "check_background_config.py")],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        cwd=root,
        env=env | {"DJANGO_SETTINGS_MODULE": "financial_planner.settings", name: "0"},
    )

    assert result.returncode != 0, result.stdout
    assert f"{name} must be at least 1" in result.stderr


def test_background_gets_every_window_the_daily_clean_up_reads():
    names = throttle_window_names()

    assert names
    assert sorted(name for name in names if compose_default("background", name) is None) == []


def test_app_and_background_have_the_same_window_defaults():
    names = throttle_window_names()
    background = {name: compose_default("background", name) for name in names}

    assert None not in background.values()
    assert background == {name: compose_default("app", name) for name in names}


def test_windows_loaded_from_the_background_defaults_equal_the_built_in_ones(settings_auth_defaults):
    defaults = {name: compose_default("background", name) for name in throttle_window_names()}

    assert [name for name, default in defaults.items() if default is None] == []
    assert load_auth_settings(defaults) == settings_auth_defaults


def test_backup_container_mounts_only_the_rclone_config_file():
    root = Path(__file__).resolve().parent.parent
    compose = (root / "compose.yml").read_text()
    env_example = (root / ".env.example").read_text()
    placeholder = root / "ops" / "backup" / "rclone.conf.example"

    assert "CONFIG_DIR" not in compose
    assert "D:/financial-planner-config" not in compose
    assert "CONFIG_DIR" not in env_example
    assert "OFFSITE_RCLONE_CONFIG:-./ops/backup/rclone.conf.example" in compose
    assert "target: /config/rclone.conf" in compose
    assert "OFFSITE_RCLONE_CONFIG=" in env_example
    assert placeholder.is_file()
    assert placeholder.read_text(encoding="utf-8").lstrip().startswith("#")


def test_app_and_simplefin_mount_backup_health_not_the_dump_directory():
    app = compose_service("app")
    scheduler = compose_service("background")
    backup = compose_service("backup")

    for block in (app, scheduler):
        assert "BACKUP_STATUS_PATH: /backup-health/status" in block
        assert "source: ${BACKUP_DIR:?BACKUP_DIR must be set}/health" in block
        assert "target: /backup-health" in block
        assert "create_host_path: true" in block.split("target: /backup-health", 1)[1].split("entrypoint", 1)[0]
        assert "source: ${BACKUP_DIR:?BACKUP_DIR must be set}\n" not in block
    assert "source: ${BACKUP_DIR:?BACKUP_DIR must be set}\n" in backup
    assert "/health" not in backup.split("volumes:", 1)[1].split("OFFSITE_RCLONE_CONFIG", 1)[0]


def test_dockerfile_builds_css_with_a_pinned_checksum_and_collectstatic():
    root = Path(__file__).resolve().parent.parent
    dockerfile = (root / "Dockerfile").read_text()
    pins = (root / "scripts" / "css_pins.env").read_text()

    assert "FROM debian:bookworm-slim AS css" in dockerfile
    assert "sha256sum -c" in dockerfile
    assert "collectstatic --noinput" in dockerfile
    assert "run-background.sh" in dockerfile
    assert "--ignore src" in dockerfile
    assert "--ignore vendor" not in dockerfile
    assert "tailwindcss" in dockerfile
    # Every pin the build uses is defined in the pins file, whichever version it holds.
    used = set(re.findall(r"\$\{?((?:TAILWIND|DAISYUI)_[A-Z0-9_]+)", dockerfile))
    defined = set(re.findall(r"^((?:TAILWIND|DAISYUI)_[A-Z0-9_]+)=\S+$", pins, re.M))
    assert "TAILWIND_VERSION" in used
    assert used <= defined
    assert "whitenoise.middleware.WhiteNoiseMiddleware" in settings.MIDDLEWARE


def test_the_simplefin_scheduler_does_not_inherit_the_web_health_check():
    scheduler = compose_service("background")

    # It runs no web server, so the image's HTTP probe would always fail.
    assert "healthcheck:\n      disable: true" in scheduler


def test_ai_jobs_container_receives_every_ai_job_setting():
    root = Path(__file__).resolve().parent.parent
    settings_text = (root / "financial_planner" / "settings.py").read_text()
    names = sorted(
        set(re.findall(r'os\.environ\.get\("((?:AI_|AGENT_HARNESS_)[A-Z_]+)"', settings_text))
    )
    assert names
    block = compose_service("background")
    missing = [name for name in names if f"{name}:" not in block]
    assert missing == []


def test_background_workers_wait_for_the_migrated_app():
    block = compose_service("background")
    assert re.search(r"depends_on:\n(?:.*\n)*?\s+app:\n\s+condition: service_healthy", block)


def test_background_waits_for_a_one_shot_config_check_that_app_and_backup_do_not():
    background = compose_service("background")
    check = compose_service("config-check")

    assert re.search(r"depends_on:\n(?:.*\n)*?\s+config-check:\n\s+condition: service_completed_successfully", background)
    for service in ("db", "app", "backup"):
        assert "config-check" not in compose_service(service)
    assert 'restart: "no"' in check
    assert 'entrypoint: ["python", "/app/scripts/check_background_config.py"]' in check
    # The same image and environment as background, so it judges what background would read.
    assert "environment: &background-environment\n" in background
    assert "environment: *background-environment\n" in check


SERVICE_KEY = re.compile(r"^  ([a-z][a-z0-9-]*):\n", re.M)


def test_every_documented_build_updates_the_image_config_check_runs():
    # A separately built config-check keeps its first image when an upgrade
    # builds only `app backup background`, so it would validate a new release's
    # settings with old code (#560). It must run background's image instead.
    compose = COMPOSE_PATH.read_text(encoding="utf-8")
    services = SERVICE_KEY.findall(compose[: compose.index("\nvolumes:\n")])
    built = {name for name in services if "\n    build:\n" in compose_service(name)}
    check = compose_service("config-check")
    image = re.search(r"\n    image: (.+)\n", compose_service("background")).group(1)

    assert built == {"app", "backup", "background"}
    assert f"\n    image: {image}\n" in check
    # Never pulled: an image of that name on a registry is not this release.
    assert "\n    pull_policy: never\n" in check
    docs = (COMPOSE_PATH.parent / "docs" / "deployment.md").read_text(encoding="utf-8")
    builds = re.findall(r"docker compose [^\n`]*? build (?:--pull )?([a-z][a-z -]*[a-z])\n", docs)
    assert len(builds) >= 2, builds
    for names in builds:
        assert set(names.split()) == built, names
    # The smoke builds the same services, so it starts config-check the way an upgrade does.
    smoke = (COMPOSE_PATH.parent / "scripts" / "docker-smoke.sh").read_text(encoding="utf-8")
    assert set(re.search(r'^built_services="(.+)"$', smoke, re.M).group(1).split()) == built
    assert "compose build $built_services\n" in smoke


def test_database_backup_and_test_images_share_one_postgres_major():
    root = Path(__file__).resolve().parent.parent
    compose = (root / "compose.yml").read_text()
    db = compose.split("  db:\n", 1)[1].split("\n  app:", 1)[0]
    majors = {
        "compose db": re.findall(r"image: postgres:(\d+)-alpine", db),
        "backup image": re.findall(r"^FROM postgres:(\d+)-alpine", (root / "ops/backup/Dockerfile").read_text(), re.M),
        "test_postgres.sh": re.findall(r"postgres:(\d+)-alpine", (root / "scripts/test_postgres.sh").read_text()),
    }
    assert all(len(found) == 1 for found in majors.values()), majors
    assert len({found[0] for found in majors.values()}) == 1, majors
    # 18+ images keep data in a versioned subdirectory and refuse a mount at .../data.
    if int(majors["compose db"][0]) >= 18:
        assert "- postgres_data:/var/lib/postgresql\n" in db


@pytest.mark.parametrize("script", ["row-counts.sh", "verify-restore.sh"])
def test_backup_image_ships_the_script_the_deployment_runbook_uses(script):
    root = Path(__file__).resolve().parent.parent
    copy_line = next(line for line in (root / "ops/backup/Dockerfile").read_text().splitlines() if line.startswith("COPY"))
    assert script in copy_line
    assert f"/opt/financial-planner/{script}" in (root / "docs/deployment.md").read_text(encoding="utf-8")


def test_backup_schedule_defaults_agree_and_avoid_daylight_saving_hours():
    # BusyBox crond skips 02:00-02:59 on spring-forward Sunday and repeats
    # 01:00-01:59 on fall-back Sunday (#512).
    root = Path(__file__).resolve().parent.parent
    defaults = {
        re.search(r"BACKUP_CRON:-([^}]+)\}", (root / "compose.yml").read_text()).group(1),
        re.search(r"BACKUP_CRON:-([^}]+)\}", (root / "ops/backup/run-backups.sh").read_text()).group(1),
        re.search(r"^BACKUP_CRON=(.+)$", (root / ".env.example").read_text(), re.MULTILINE).group(1).strip(),
    }

    assert defaults == {"30 3 * * *"}


BACKUP_ROOT = Path(__file__).resolve().parent.parent / "ops/backup"
BACKUP_CRON_VALIDATOR = BACKUP_ROOT / "validate_cron.py"
CRON_FIELDS = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of month", 1, 31),
    ("month", 1, 12),
    ("day of week", 0, 6),
)


def _validate_backup_cron(expression):
    # Isolated Python without site-packages proves the container needs no Django.
    return subprocess.run(
        [sys.executable, "-I", "-S", str(BACKUP_CRON_VALIDATOR), expression],
        capture_output=True, text=True, check=False, timeout=10,
    )


@pytest.mark.parametrize("expression", ["30 3 * * *", "0 4 1 1 *"])
def test_backup_cron_accepts_default_smoke_and_rehearsal_schedules(expression):
    result = _validate_backup_cron(expression)

    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(("expression", "field"), [
    ("30 3 * * MÖN", "day of week"),
    ("3Ö 3 * * *", "minute"),
    ("30 \x073 * * *", "hour"),
    ("30 3 1\u200b * *", "day of month"),
    ("30 3 * JÄN *", "month"),
    ("30 3 * * M\nN", "day of week"),
])
def test_backup_cron_names_fields_with_unsupported_characters(run_backup_scheduler, expression, field):
    result = _validate_backup_cron(expression)

    assert result.returncode != 0
    assert result.stdout == ""
    assert "BACKUP_CRON" in result.stderr
    assert field in result.stderr
    assert len(result.stderr.splitlines()) == 1

    result, crontab = run_backup_scheduler(expression)
    assert result.returncode != 0
    assert result.stdout == ""
    assert "BACKUP_CRON" in result.stderr
    assert field in result.stderr
    assert len(result.stderr.splitlines()) == 1
    assert crontab == "existing crontab\n"


@pytest.mark.parametrize("case", BACKUP_CRON_CASES, ids=lambda case: case.name)
def test_backup_cron_busybox_allowlist(case):
    result = _validate_backup_cron(case.expression)

    assert (result.returncode == 0) == case.accepted, result.stderr
    assert result.stdout == ""
    if not case.accepted:
        assert "BACKUP_CRON" in result.stderr
        assert len(result.stderr.splitlines()) == 1
        if case.field:
            assert case.field in result.stderr


def test_every_accepted_backup_grid_case_has_a_literal_day_wildcard():
    from ops.backup.validate_cron import validate_cron

    for case in BACKUP_CRON_CASES:
        try:
            validate_cron(case.expression)
        except ValueError:
            assert not case.accepted, case.name
        else:
            fields = re.split(r"[ \t]+", case.expression.strip(" \t"))
            assert fields[2] == "*" or fields[4] == "*", case.expression
    # The declared allowlist has the same invariant independently of validation.
    for case in BACKUP_CRON_CASES:
        if case.accepted:
            fields = re.split(r"[ \t]+", case.expression.strip(" \t"))
            assert fields[2] == "*" or fields[4] == "*", case.name


@pytest.mark.parametrize("expression", [
    "30 3 * * 7", "30 3 * * 0,7", "30 3 * * 0-7", "30 3 * * 0-7/2", "5/10 * * * *",
    "* 3/2 * * *", "* * 1/2 * *", "* * * 1/2 *", "* * * * 1/2",
    "30 3 */31 * *", "* * */1 * *", "* * 1-31/2 * *", "* * * * */2", "* * * * 0-6/1",
])
def test_backup_cron_intentionally_rejects_simplefin_extensions(expression):
    parse_five_field_cron(expression)
    result = _validate_backup_cron(expression)

    assert result.returncode != 0
    assert "BACKUP_CRON" in result.stderr


@pytest.mark.parametrize(("index", "field", "minimum", "maximum"), [
    (index, *spec) for index, spec in enumerate(CRON_FIELDS)
])
@pytest.mark.parametrize("case", [
    "wildcard", "minimum", "maximum", "range", "wildcard step", "range step",
    "list with step", "list", "below minimum", "above maximum", "range end outside",
    "backwards range", "zero step", "negative step", "name", "empty list item",
    "trailing comma", "missing step", "two slashes", "decimal", "extra dash",
])
def test_backup_cron_and_simplefin_share_numeric_field_rules(index, field, minimum, maximum, case):
    # A contract grid across every field catches parser drift, beyond the reported examples.
    # Weekday 7, bare-number steps and calendar-day steps are intentional differences.
    outside = 8 if field == "day of week" else maximum + 1
    cases = {
        "wildcard": ("*", True),
        "minimum": (str(minimum), True),
        "maximum": (str(maximum), True),
        "range": (f"{minimum}-{maximum}", True),
        "wildcard step": ("*/2", True),
        "range step": (f"{minimum}-{maximum}/2", True),
        "list with step": (f"{minimum}-{maximum}/2,{maximum}", True),
        "list": (f"{minimum},{maximum}", True),
        "below minimum": (str(minimum - 1), False),
        "above maximum": (str(outside), False),
        "range end outside": (f"{minimum}-{outside}", False),
        "backwards range": (f"{maximum}-{minimum}", False),
        "zero step": ("*/0", False),
        "negative step": ("*/-1", False),
        "name": ("MON", False),
        "empty list item": (f"{minimum},,{maximum}", False),
        "trailing comma": (f"{minimum},", False),
        "missing step": ("*/", False),
        "two slashes": ("*/2/3", False),
        "decimal": ("1.5", False),
        "extra dash": (f"{minimum}-{maximum}-2", False),
    }
    value, accepted = cases[case]
    fields = ["*"] * 5
    fields[index] = value
    expression = " ".join(fields)

    if accepted:
        parse_five_field_cron(expression)
    else:
        with pytest.raises(ValueError):
            parse_five_field_cron(expression)
    result = _validate_backup_cron(expression)

    backup_accepted = accepted and not (field in ("day of month", "day of week") and "/" in value)
    assert (result.returncode == 0) == backup_accepted, result.stderr
    assert result.stdout == ""
    if not backup_accepted:
        assert "BACKUP_CRON" in result.stderr
        assert field in result.stderr
        assert repr(value) in result.stderr
        assert "SIMPLEFIN_SYNC_CRON" not in result.stderr
        assert len(result.stderr.splitlines()) == 1


@pytest.mark.parametrize(("expression", "field"), [
    ("", None), ("* * * *", None), ("* * * * * *", None), ("30 3\n* * *", None),
    ("30 3 * * *\n", "day of week"), ("30 3 * * *\r", "day of week"),
])
def test_backup_cron_requires_one_line_with_five_fields(expression, field):
    result = _validate_backup_cron(expression)

    assert result.returncode != 0
    assert "BACKUP_CRON" in result.stderr
    assert len(result.stderr.splitlines()) == 1
    if field is None:
        assert result.stderr == "BACKUP_CRON must be one five-field cron schedule\n"
    else:
        assert field in result.stderr


@pytest.mark.parametrize("separator", ["\u00a0", "\u2003"], ids=["nbsp", "em-space"])
def test_backup_cron_rejects_unicode_separators(separator):
    expression = separator.join(["30", "3", "*", "*", "*"])
    # SimpleFIN evaluates fields in Python; BusyBox only splits on ASCII space/tab.
    # These cases intentionally stay outside the shared numeric-field grid.
    parse_five_field_cron(expression)

    result = _validate_backup_cron(expression)

    assert result.returncode != 0
    assert result.stdout == ""
    assert "BACKUP_CRON" in result.stderr
    assert len(result.stderr.splitlines()) == 1


@pytest.mark.parametrize("character", [
    *(chr(value) for value in range(32) if value != 9),
    "\x7f", "\u00a0", "\u2003", "\u200b", "\u0663", "\uff13", "\U0001f4b0",
])
def test_backup_cron_rejects_every_ascii_control_except_tab_and_non_ascii_characters(character):
    from ops.backup.validate_cron import validate_cron

    # Direct invocation also covers NUL, which cannot travel in subprocess argv.
    with pytest.raises(ValueError, match="BACKUP_CRON"):
        validate_cron("30 3 * * *" + character)


@pytest.fixture
def run_backup_scheduler(tmp_path, monkeypatch):
    # Redirect only container paths; run the real shell entrypoint and Python validator.
    crontab = tmp_path / "root-crontab"
    crontab.write_text("existing crontab\n")
    source = (BACKUP_ROOT / "run-backups.sh").read_text()
    source = source.replace("/etc/crontabs/root", shlex.quote(str(crontab)))
    source = source.replace("/opt/financial-planner/validate_cron.py", shlex.quote(str(BACKUP_CRON_VALIDATOR)))
    script = tmp_path / "run-backups.sh"
    script.write_text(source)
    crond = tmp_path / "crond"
    crond.write_text("#!/bin/sh\nprintf 'crond started\\n'\n")
    crond.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])

    def run(expression):
        monkeypatch.setenv("BACKUP_CRON", expression)
        result = subprocess.run(["sh", str(script)], capture_output=True, text=True, check=False, timeout=10)
        return result, crontab.read_text()

    return run


@pytest.mark.parametrize("case", BACKUP_CRON_CASES, ids=lambda case: case.name)
def test_backup_scheduler_busybox_allowlist_before_writing_crontab(run_backup_scheduler, case):
    result, crontab = run_backup_scheduler(case.expression)

    assert (result.returncode == 0) == case.accepted, result.stderr
    if case.accepted:
        assert crontab.startswith(case.expression + " OPERATOR_AUDIT_ACTOR=scheduler ")
        assert "crond started" in result.stdout
    else:
        assert crontab == "existing crontab\n"
        assert result.stdout == ""
        assert "BACKUP_CRON" in result.stderr
        assert len(result.stderr.splitlines()) == 1
        if case.field:
            assert case.field in result.stderr


@pytest.mark.parametrize("separator", ["\u00a0", "\u2003"], ids=["nbsp", "em-space"])
def test_backup_scheduler_refuses_unicode_separators_before_writing_crontab(run_backup_scheduler, separator):
    expression = separator.join(["30", "3", "*", "*", "*"])

    result, crontab = run_backup_scheduler(expression)

    assert result.returncode != 0
    assert crontab == "existing crontab\n"
    assert result.stdout == ""
    assert "BACKUP_CRON" in result.stderr
    assert len(result.stderr.splitlines()) == 1


@pytest.mark.parametrize("separator", [" ", "\t", " \t "], ids=["space", "tab", "mixed"])
def test_backup_cron_accepts_ascii_space_and_tab_separators(run_backup_scheduler, separator):
    expression = separator + separator.join(["30", "3", "*", "*", "*"]) + separator

    result = _validate_backup_cron(expression)
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ""
    result, crontab = run_backup_scheduler(expression)
    assert result.returncode == 0, result.stderr
    assert crontab.startswith(expression + " OPERATOR_AUDIT_ACTOR=scheduler ")
    assert "crond started" in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize(("expression", "field", "value"), [
    ("30 3 * * MON", "day of week", "MON"),
    ("x 3 * * *", "minute", "x"),
    ("60 3 * * *", "minute", "60"),
    ("30 24 * * *", "hour", "24"),
])
def test_backup_scheduler_refuses_bad_field_before_writing_crontab(run_backup_scheduler, expression, field, value):
    result, crontab = run_backup_scheduler(expression)

    assert result.returncode != 0
    assert crontab == "existing crontab\n"
    assert result.stdout == ""
    assert "BACKUP_CRON" in result.stderr
    assert field in result.stderr
    assert repr(value) in result.stderr
    assert len(result.stderr.splitlines()) == 1


@pytest.mark.parametrize("expression", ["30 3 * * *", "0 4 1 1 *"])
def test_backup_scheduler_installs_valid_schedule_and_starts_crond(run_backup_scheduler, expression):
    result, crontab = run_backup_scheduler(expression)

    assert result.returncode == 0, result.stderr
    assert crontab.startswith(expression + " OPERATOR_AUDIT_ACTOR=scheduler ")
    assert len(crontab.splitlines()) == 1
    assert "Backup scheduler started" in result.stdout
    assert "crond started" in result.stdout
    assert result.stderr == ""


def test_backup_scheduler_validates_before_installing_and_image_ships_validator():
    script = (BACKUP_ROOT / "run-backups.sh").read_text()
    call = 'python3 /opt/financial-planner/validate_cron.py "$schedule"'

    assert call in script
    assert script.index(call) < script.index("> /etc/crontabs/root")
    copy_line = next(line for line in (BACKUP_ROOT / "Dockerfile").read_text().splitlines() if line.startswith("COPY"))
    assert "validate_cron.py" in copy_line.split()
