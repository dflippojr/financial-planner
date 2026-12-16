"""The Docker smoke's checks, driven against stubs.

Most tests source scripts/docker-smoke.sh, which then only defines its
functions, and replace compose and container_state, so no Docker daemon is
reached. Each stub state is "<status> <restart count>", as docker inspect
prints it. The isolation tests run the whole script with a fake docker on PATH,
and the #560 tests run tests/docker_smoke_invalid_cron.py, the pytest verdict
the smoke runs in a one-off python:3.15-slim container, on recorded outcomes.
"""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from cryptography.fernet import Fernet
import pytest

from tests.test_backup_scripts import POSIX_BASH, _unix_path

SMOKE_SCRIPT = Path(__file__).parents[1] / "scripts" / "docker-smoke.sh"
INVALID_CRON_VERDICT = Path(__file__).parent / "docker_smoke_invalid_cron.py"
TEST_LOCK = Path(__file__).parents[1] / "requirements-test.lock"


def _run(tmp_path, body, **env):
    script = f'source "{_unix_path(SMOKE_SCRIPT)}"\nwork_dir="{_unix_path(tmp_path)}"\n{body}\n'
    return subprocess.run(
        [POSIX_BASH or "bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **env},
        check=False,
    )


def test_soak_passes_when_every_service_stays_up(tmp_path):
    result = _run(
        tmp_path,
        'container_state() { echo "running 0"; }\nsoak app backup background && echo soaked',
        SOAK_SECONDS="1",
        SOAK_POLL_SECONDS="1",
    )

    assert result.returncode == 0, result.stderr
    assert "soaked" in result.stdout


def test_soak_fails_when_a_service_restarts_in_the_last_interval(tmp_path):
    # Up at the first check, restarted before the deadline, and the next
    # check would come only after the deadline.
    result = _run(
        tmp_path,
        'container_state() { if [ "$SECONDS" -ge 2 ] && [ "$1" = background ]; then echo "running 1"; '
        'else echo "running 0"; fi; }\n'
        "soak app backup background && echo soaked",
        SOAK_SECONDS="2",
        SOAK_POLL_SECONDS="3",
    )

    assert result.returncode == 1
    assert "soaked" not in result.stdout
    assert "background is 'running 1'" in result.stderr


CRON_MESSAGE = "ValueError: SIMPLEFIN_SYNC_CRON supports numbers only (for example 1-5 for Monday to Friday)"
UP_FAILURE = "service \"config-check\" didn't complete successfully: exit 1"
HEALTH = "ok\nbackground not started: SIMPLEFIN_SYNC_CRON supports numbers only (docker compose logs config-check)\n"
VERDICT_OUTPUT = "11 passed"


# Runs the real verdict on what the stubbed smoke recorded, as the verdict container would.
# Only the directory is resolved: a virtualenv's python is a symlink to one without its packages.
PYTHON = f"{_unix_path(Path(sys.executable).parent)}/{Path(sys.executable).name}"
REAL_VERDICT = (
    f'SMOKE_INVALID_CRON_DIR="$work_dir/invalid-cron" "{PYTHON}" -B -m pytest '
    '-p no:django -p no:cacheprovider -p no:xdist --noconftest -c /dev/null --rootdir "$work_dir" '
    f'-rxX "{_unix_path(INVALID_CRON_VERDICT)}"'
)


def _invalid_cron(tmp_path, state, *, logs=CRON_MESSAGE, verdict_code=0, verdict_output=VERDICT_OUTPUT,
                  app="running 0", backup="running 0", real_verdict=False):
    """Stub the invalid-schedule step: background is `state`, app `app`, backup `backup`.

    The operator's `up -d` fails naming config-check. Any other up, start,
    restart or create repairs app to "running 0", as Compose would, so a smoke
    that issues one judges a stack it fixed itself.
    """
    calls = tmp_path / "compose-calls"
    repaired = tmp_path / "repaired"
    env_file = tmp_path / "smoke.env"
    env_file.write_text("POSTGRES_VOLUME_NAME=fp-smoke-postgres-data\nSIMPLEFIN_SYNC_CRON='30 6 * * 1-5'\n", encoding="utf-8")
    verdict = REAL_VERDICT if real_verdict else f'echo "{verdict_output}"; return {verdict_code}'
    body = (
        f'env_file="{_unix_path(env_file)}"\n'
        f"up_failure={shlex.quote(UP_FAILURE)}\n"
        f"health={shlex.quote(HEALTH)}\n"
        "app_port=8000\n"
        f'compose() {{ echo "$(tr "\\n" " " < "$env_file")$*" >> "{_unix_path(calls)}"; '
        'case $1 in up) if [ "$*" = "up -d" ]; then echo "$up_failure"; return 1; fi; '
        f'touch "{_unix_path(repaired)}" ;; start|restart|create) touch "{_unix_path(repaired)}" ;; '
        f'logs) printf "%s\\n" "{logs}" ;; esac; }}\n'
        f'docker() {{ echo "docker $*" >> "{_unix_path(calls)}"; case $1 in run) {verdict} ;; esac; }}\n'
        f'container_state() {{ case $1 in background) echo "{state}" ;; backup) echo "{backup}" ;; '
        f'app) if [ -f "{_unix_path(repaired)}" ]; then echo "running 0"; else echo "{app}"; fi ;; esac; }}\n'
        'container_health() { case $(container_state "$1") in running*) echo healthy ;; *) echo unhealthy ;; esac; }\n'
        f'curl() {{ echo "$*" >> "{_unix_path(calls)}"; case $(container_state app) in running*) ;; *) return 7 ;; esac; '
        'printf "%s" "$health"; }\n'
        "expect_invalid_cron_refused '30 6 * * MON-FRI' '60 6 * * *' && echo checked"
    )
    result = _run(tmp_path, body, REFUSE_SECONDS="1", SOAK_POLL_SECONDS="1")
    return result, calls.read_text(encoding="utf-8")


def test_invalid_cron_starts_the_whole_stack_with_only_the_schedule_changed(tmp_path):
    _, calls = _invalid_cron(tmp_path, "created 0")

    env = "POSTGRES_VOLUME_NAME=fp-smoke-postgres-data SIMPLEFIN_SYNC_CRON="
    # Only the operator's `up -d`: nothing after it may start or create a
    # container, or the smoke would judge a stack it repaired.
    starts = [line for line in calls.splitlines() if {"up", "start", "restart", "create"} & set(line.split())]
    assert starts == [
        f"{env}'30 6 * * MON-FRI' up -d",
        f"{env}'60 6 * * *' up -d",
    ]


def test_invalid_cron_hands_each_case_to_the_pytest_verdict(tmp_path):
    result, calls = _invalid_cron(tmp_path, "created 0")

    assert result.returncode == 0, result.stderr
    cases = tmp_path / "invalid-cron"
    case = cases / "2"
    assert (cases / "1" / "schedule").read_text(encoding="utf-8") == "30 6 * * MON-FRI\n"
    assert (case / "outcome").read_text(encoding="utf-8") == "refused\n"
    assert (case / "up-exit").read_text(encoding="utf-8") == "1\n"
    assert UP_FAILURE in (case / "log").read_text(encoding="utf-8")
    assert CRON_MESSAGE in (case / "config-check-log").read_text(encoding="utf-8")
    assert (case / "app-health").read_text(encoding="utf-8") == "healthy\n"
    assert (case / "health").read_text(encoding="utf-8") == HEALTH
    assert (case / "backup-state").read_text(encoding="utf-8") == "running 0\n"
    assert "-H Host: smoke.example.test -H X-Forwarded-Proto: https http://127.0.0.1:8000/health/" in calls
    assert " logs --no-color config-check" in calls
    verdict = [line for line in calls.splitlines() if line.startswith("docker run ")]
    assert len(verdict) == 1
    # One-off python:3.15-slim, not the app image, installs the hashed test lock first.
    assert verdict[0].startswith("docker run --rm ")
    assert "python:3.15-slim sh -c python -m pip install --quiet --no-cache-dir --root-user-action=ignore --require-hashes --only-binary :all: -r /smoke/requirements-test.lock" in verdict[0]
    assert f"{_unix_path(TEST_LOCK)}:/smoke/requirements-test.lock:ro" in verdict[0]
    assert f"{_unix_path(INVALID_CRON_VERDICT)}:/smoke/invalid_cron.py:ro" in verdict[0]
    assert f"{_unix_path(cases)}:/smoke/invalid-cron:ro" in verdict[0]
    assert verdict[0].endswith("exec python -B -m pytest -p no:django -p no:cacheprovider --noconftest -c /dev/null --rootdir /smoke -rxX /smoke/invalid_cron.py")
    assert not any(" run " in line and not line.startswith("docker ") for line in calls.splitlines())


def test_a_restart_loop_is_recorded_as_one(tmp_path):
    _invalid_cron(tmp_path, "restarting 3")

    assert (tmp_path / "invalid-cron" / "1" / "outcome").read_text(encoding="utf-8") == "crash-loop\n"


def test_a_refusal_passes_with_no_expected_failure_warning(tmp_path):
    result, _ = _invalid_cron(tmp_path, "created 0")

    assert "checked" in result.stdout
    assert "::warning::" not in result.stdout
    assert "#560" not in result.stdout


def test_a_failing_verdict_fails_the_smoke(tmp_path):
    result, _ = _invalid_cron(tmp_path, "restarting 3", verdict_code=1, verdict_output="FAILED test_background_is_refused_without_a_restart_loop")

    assert result.returncode == 1
    assert "checked" not in result.stdout
    assert "invalid SIMPLEFIN_SYNC_CRON check failed" in result.stderr


def test_a_refusal_with_app_and_backup_left_up_passes_the_real_verdict(tmp_path):
    result, _ = _invalid_cron(tmp_path, "created 0", real_verdict=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "13 passed" in result.stdout
    assert "checked" in result.stdout


@pytest.mark.parametrize("app", ["exited 1", "created 0", "absent 0"])
def test_an_app_that_only_a_second_up_would_start_fails_the_smoke(tmp_path, app):
    # The operator's one `up` left app stopped. Another up would start it and
    # pass every health check, so the smoke must judge app as that up left it.
    result, calls = _invalid_cron(tmp_path, "created 0", app=app, real_verdict=True)

    assert result.returncode == 1, result.stdout
    assert "checked" not in result.stdout
    assert "test_app_stays_healthy_and_its_health_page_names_the_variable" in result.stdout
    assert "invalid SIMPLEFIN_SYNC_CRON check failed" in result.stderr
    assert (tmp_path / "invalid-cron" / "1" / "app-health").read_text(encoding="utf-8") == f"{app.split()[0]}\n"
    assert not (tmp_path / "repaired").exists(), calls


@pytest.mark.parametrize("backup", ["running 1", "restarting 2", "exited 0"])
def test_a_backup_that_restarts_or_stops_after_an_invalid_up_fails_the_smoke(tmp_path, backup):
    result, _ = _invalid_cron(tmp_path, "created 0", backup=backup, real_verdict=True)

    assert result.returncode == 1, result.stdout
    assert "test_backup_keeps_running_without_restarts" in result.stdout
    assert (tmp_path / "invalid-cron" / "2" / "backup-state").read_text(encoding="utf-8") == f"{backup}\n"


def _await(tmp_path, health_script, **env):
    """Run await_existing_healthy app with container_health answering from health_script."""
    body = (
        'container_state() { echo "running 0"; }\n'
        f"container_health() {{ {health_script} }}\n"
        'compose() { echo "compose $*"; }\n'
        "await_existing_healthy app 2"
    )
    return _run(tmp_path, body, SOAK_POLL_SECONDS="1", **env)


def test_await_waits_for_a_starting_app_to_report_healthy(tmp_path):
    # starting on the first check, healthy from the second.
    count = _unix_path(tmp_path / "checks")
    result = _await(tmp_path, f'echo x >> "{count}"; if [ "$(wc -l < "{count}")" -ge 2 ]; then echo healthy; else echo starting; fi;')

    assert result.stdout == "healthy\n", result.stderr


def test_await_gives_up_with_the_last_health_and_starts_nothing(tmp_path):
    result = _await(tmp_path, "echo starting;")

    assert result.stdout == "starting\n", result.stderr
    assert "compose" not in result.stdout


def test_shared_check_image_passes_when_config_check_ran_backgrounds_image(tmp_path):
    result = _run(
        tmp_path,
        'compose() { echo "$4"; }\n'
        'docker() { echo "fp-smoke-background abc123"; }\n'
        "expect_shared_check_image && echo shared",
    )

    assert result.returncode == 0, result.stderr
    assert "shared" in result.stdout


def test_a_separately_built_check_image_fails(tmp_path):
    # What 67b14ef's compose.yml gives: config-check's own image, which the
    # documented `build app backup background` does not update.
    result = _run(
        tmp_path,
        'compose() { echo "$4"; }\n'
        'docker() { case $4 in config-check) echo "fp-smoke-config-check abc123" ;; *) echo "fp-smoke-background def456" ;; esac; }\n'
        "expect_shared_check_image && echo shared",
    )

    assert result.returncode == 1
    assert "shared" not in result.stdout
    assert "config-check ran 'fp-smoke-config-check abc123', not background's image 'fp-smoke-background def456'" in result.stderr


# What the smoke records when config-check refuses the schedule (#560).
REFUSED = {
    "outcome": "refused\n",
    "up-exit": "1\n",
    "log": f"Container fp-smoke-config-check-1 Error\n{UP_FAILURE}\n",
    "config-check-log": f"config-check-1  | {CRON_MESSAGE}\n",
    "app-health": "healthy\n",
    "health": HEALTH,
    "backup-state": "running 0\n",
}


def _verdict(tmp_path, *cases):
    """Run the #560 pytest verdict on recorded cases, each REFUSED with some files changed."""
    for number, changes in enumerate(cases, start=1):
        case = tmp_path / "invalid-cron" / str(number)
        case.mkdir(parents=True)
        for name, text in {"schedule": "30 6 * * MON-FRI\n", **REFUSED, **changes}.items():
            (case / name).write_text(text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-p", "no:django", "-p", "no:cacheprovider", "-p", "no:xdist",
         "--noconftest", "-c", os.devnull, "--rootdir", str(tmp_path), "-rxX", str(INVALID_CRON_VERDICT)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "SMOKE_INVALID_CRON_DIR": str(tmp_path / "invalid-cron")},
        check=False,
    )


def test_a_refusal_by_config_check_with_a_healthy_app_passes(tmp_path):
    result = _verdict(tmp_path, {}, {})

    assert result.returncode == 0, result.stdout
    assert "13 passed" in result.stdout
    assert "xfail" not in result.stdout.lower()


def test_a_restart_loop_fails(tmp_path):
    result = _verdict(tmp_path, {"outcome": "crash-loop\n"}, {})

    assert result.returncode == 1
    assert "test_background_is_refused_without_a_restart_loop" in result.stdout


def test_a_config_check_log_without_a_message_naming_the_variable_fails(tmp_path):
    result = _verdict(tmp_path, {"config-check-log": "config-check-1  | Traceback (most recent call last)\n"})

    assert result.returncode == 1
    assert "test_a_message_names_the_variable" in result.stdout


# An unrelated crash whose traceback quotes the variable in source, not in the error.
UNRELATED_TRACEBACK = (
    "config-check-1  | Traceback (most recent call last):\n"
    'config-check-1  |   File "/app/scripts/check_background_config.py", line 40, in main\n'
    "config-check-1  |     next_scheduled_sync(settings.SIMPLEFIN_SYNC_CRON)\n"
    "config-check-1  | TypeError: 'NoneType' object is not subscriptable\n"
)


def test_a_traceback_that_only_quotes_the_variable_in_source_fails(tmp_path):
    result = _verdict(tmp_path, {"config-check-log": UNRELATED_TRACEBACK})

    assert result.returncode == 1
    assert "test_a_message_names_the_variable" in result.stdout


def test_the_validation_error_in_a_compose_log_line_names_the_variable(tmp_path):
    log = UNRELATED_TRACEBACK.replace(
        "TypeError: 'NoneType' object is not subscriptable",
        "ValueError: SIMPLEFIN_SYNC_CRON has a minute outside 0-59",
    )
    result = _verdict(tmp_path, {"config-check-log": log})

    assert result.returncode == 0, result.stdout
    assert "7 passed" in result.stdout


def test_background_that_keeps_running_on_an_invalid_schedule_fails(tmp_path):
    result = _verdict(tmp_path, {"outcome": "started\n"})

    assert result.returncode == 1
    assert "test_background_does_not_keep_running" in result.stdout


def test_an_up_that_reports_success_fails(tmp_path):
    result = _verdict(tmp_path, {"up-exit": "0\n"})

    assert result.returncode == 1
    assert "test_up_fails_naming_config_check" in result.stdout


def test_an_up_failure_that_does_not_name_config_check_fails(tmp_path):
    result = _verdict(tmp_path, {"log": "dependency failed to start: container fp-smoke-db-1 is unhealthy\n"})

    assert result.returncode == 1
    assert "test_up_fails_naming_config_check" in result.stdout


def test_an_unhealthy_app_fails(tmp_path):
    result = _verdict(tmp_path, {"app-health": "unhealthy\n"})

    assert result.returncode == 1
    assert "test_app_stays_healthy_and_its_health_page_names_the_variable" in result.stdout


@pytest.mark.parametrize("state", ["running 1", "exited 0", "absent 0"])
def test_a_backup_that_restarted_or_stopped_fails(tmp_path, state):
    result = _verdict(tmp_path, {"backup-state": f"{state}\n"})

    assert result.returncode == 1
    assert "test_backup_keeps_running_without_restarts" in result.stdout


def test_a_health_page_that_hides_the_refusal_fails(tmp_path):
    result = _verdict(tmp_path, {"health": "ok\n"})

    assert result.returncode == 1
    assert "test_app_stays_healthy_and_its_health_page_names_the_variable" in result.stdout


def test_the_verdict_fails_when_the_smoke_recorded_no_case(tmp_path):
    (tmp_path / "invalid-cron").mkdir()
    result = _verdict(tmp_path)

    assert result.returncode == 1


# Exported in the shell of an operator who also runs the production stack.
PRODUCTION_ENV = {
    "POSTGRES_VOLUME_NAME": "financial-planner-postgres-data",
    "RECEIPTS_VOLUME_NAME": "financial-planner-receipts",
    "BACKUP_DIR": "/srv/financial-planner/backups",
    "OFFSITE_RCLONE_REMOTE": "offsite:financial-planner",
    "OFFSITE_RCLONE_CONFIG": "/srv/financial-planner/rclone.conf",
    "COMPOSE_FILE": "compose.yml:compose.override.yml",
}


def _fake_docker(tmp_path, config=None):
    """A docker that logs each call with the compose settings in its environment.

    `compose config` answers like Compose resolves volumes: an exported
    variable wins over the env file, unless config fixes the answer.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker-calls"
    fixed = tmp_path / "config.json"
    if config is not None:
        fixed.write_text(json.dumps(config), encoding="utf-8")
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f'log="{_unix_path(log)}"\n'
        'echo "CALL $*" >> "$log"\n'
        "env | grep -E '^(POSTGRES_VOLUME_NAME|RECEIPTS_VOLUME_NAME|BACKUP_DIR|OFFSITE_[A-Z_]*|COMPOSE_[A-Z_]*)=' "
        '| sed "s/^/  ENV /" >> "$log"\n'
        'case "$*" in\n'
        '  *" config --format json")\n'
        f'    if [ -f "{_unix_path(fixed)}" ]; then cat "{_unix_path(fixed)}"; exit 0; fi\n'
        '    env_file=$(echo "$*" | sed "s/.*--env-file \\([^ ]*\\) .*/\\1/")\n'
        '    from_file() { grep "^$1=" "$env_file" | cut -d= -f2; }\n'
        '    pg=${POSTGRES_VOLUME_NAME:-$(from_file POSTGRES_VOLUME_NAME)}\n'
        '    rc=${RECEIPTS_VOLUME_NAME:-$(from_file RECEIPTS_VOLUME_NAME)}\n'
        '    bd=${BACKUP_DIR:-$(from_file BACKUP_DIR)}\n'
        '    printf \'{"volumes": {"postgres_data": {"name": "%s"}, "receipts": {"name": "%s"}}, '
        '"services": {"backup": {"volumes": [{"type": "bind", "source": "%s"}]}}}\\n\' "$pg" "$rc" "$bd" ;;\n'
        '  *" build "*) exit 1 ;;\n'
        "esac\n",
        encoding="utf-8",
        newline="\n",
    )
    docker.chmod(0o755)
    return bin_dir, log


def _run_smoke(tmp_path, bin_dir):
    return subprocess.run(
        [POSIX_BASH or "bash", _unix_path(SMOKE_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            **PRODUCTION_ENV,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(tmp_path),
            "COMPOSE_PROJECT_NAME": "fp-smoke-isolation",
        },
        check=False,
    )


def test_exported_production_settings_never_reach_the_smoke_project(tmp_path):
    bin_dir, log = _fake_docker(tmp_path)

    result = _run_smoke(tmp_path, bin_dir)

    calls = log.read_text(encoding="utf-8")
    # The fake build fails, so the run stops there and cleans up.
    assert result.returncode == 1
    assert " build " in calls
    assert "down --volumes" in calls
    for name, value in PRODUCTION_ENV.items():
        assert f"ENV {name}=" not in calls, calls
        assert value not in calls, calls
    for line in calls.splitlines():
        if line.startswith("CALL compose"):
            assert line.startswith(
                f"CALL compose -p fp-smoke-isolation -f {_unix_path(SMOKE_SCRIPT.parents[1] / 'compose.yml')} --env-file "
            )


def test_storage_outside_the_smoke_project_stops_the_run_before_anything_starts(tmp_path):
    bin_dir, log = _fake_docker(
        tmp_path,
        config={
            "volumes": {
                "postgres_data": {"name": "fp-smoke-isolation-postgres-data"},
                "receipts": {"name": "financial-planner-receipts"},
            },
            "services": {"backup": {"volumes": [{"type": "bind", "source": "/srv/financial-planner/backups"}]}},
        },
    )

    result = _run_smoke(tmp_path, bin_dir)

    calls = log.read_text(encoding="utf-8")
    assert result.returncode == 1
    assert "financial-planner-receipts" in result.stderr
    assert "/srv/financial-planner/backups" in result.stderr
    for command in (" build ", " up ", " down ", " run "):
        assert command not in calls, calls


def test_the_storage_check_accepts_project_volumes_and_read_only_repo_files(tmp_path):
    config = {
        "volumes": {"postgres_data": {"name": "fp-smoke-postgres-data"}, "receipts": {"name": "fp-smoke-receipts"}},
        "services": {
            "backup": {
                "volumes": [
                    {"type": "bind", "source": f"{_unix_path(tmp_path)}/backups"},
                    {"type": "bind", "source": "/repo/ops/backup/rclone.conf.example", "read_only": True},
                    {"type": "volume", "source": "receipts"},
                ]
            }
        },
    }
    result = _run(
        tmp_path,
        f"COMPOSE_PROJECT_NAME=fp-smoke\ncompose() {{ echo '{json.dumps(config)}'; }}\n"
        "assert_disposable_storage && echo disposable",
    )

    assert result.returncode == 0, result.stderr
    assert "disposable" in result.stdout


SMOKE_CREDENTIALS = ("POSTGRES_PASSWORD", "DJANGO_SECRET_KEY", "FIELD_ENCRYPTION_KEY")


def _smoke_env_values(tmp_path):
    tmp_path.mkdir()
    bin_dir, _ = _fake_docker(tmp_path)
    _run_smoke(tmp_path, bin_dir)
    # mktemp -d puts the run's work_dir under TMPDIR, and the fake build stops the run after the env file is written.
    (env_file,) = tmp_path.glob("tmp.*/smoke.env")
    values = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines() if "=" in line)
    return {name: values[name] for name in SMOKE_CREDENTIALS}


def test_each_run_generates_its_own_dummy_credentials(tmp_path):
    first = _smoke_env_values(tmp_path / "first")
    second = _smoke_env_values(tmp_path / "second")
    script = SMOKE_SCRIPT.read_text(encoding="utf-8")

    for name in SMOKE_CREDENTIALS:
        assert first[name] != second[name], name
        assert first[name] not in script and second[name] not in script, name
    # The app's field encryption accepts only a 32-byte urlsafe-base64 Fernet key.
    for run in (first, second):
        Fernet(run["FIELD_ENCRYPTION_KEY"])
    assert len(first["DJANGO_SECRET_KEY"]) >= 50


def test_the_smoke_script_holds_no_credential_literal():
    script = SMOKE_SCRIPT.read_text(encoding="utf-8")

    for name in SMOKE_CREDENTIALS:
        for value in re.findall(rf"^{name}=(.*)$", script, re.M):
            assert value.startswith("$"), f"{name}={value}"


def test_backup_cron_contract_runs_the_built_backup_image_before_services_start():
    script = SMOKE_SCRIPT.read_text(encoding="utf-8")
    command = 'compose run --rm --no-deps -T --user 0:0 '
    start = script.index(command)
    end = script.index("\nendgroup", start)
    contract = script[start:end]

    assert script.index("compose build $built_services") < start < script.index("compose up -d --wait")
    assert '"$repo_dir/tests/backup_cron_cases.py:/contract/backup_cron_cases.py:ro"' in contract
    assert '"$repo_dir/tests/backup_cron_contract.py:/contract/backup_cron_contract.py:ro"' in contract
    assert '"$repo_dir/tests/backup_cron_day_model.py:/contract/backup_cron_day_model.py:ro"' in contract
    assert '"$work_dir/backup-cron-standard.json:/contract/standard.json:ro"' in contract
    assert "-e STANDARD_CRON_MASKS_PATH=/contract/standard.json" in contract
    assert "--entrypoint python3 backup -B /contract/backup_cron_contract.py" in contract
    reference = script.index("--entrypoint python background -B /contract/backup_cron_standard.py")
    assert script.index("compose build $built_services") < reference < start
    assert '"$repo_dir/tests/backup_cron_standard.py:/contract/backup_cron_standard.py:ro"' in script
    # A bare command under set -e propagates failure to the existing smoke job.
    assert "||" not in contract
    assert "set -euo pipefail" in script


def test_backup_standard_masks_come_from_the_production_parser():
    from tests.backup_cron_cases import CASES
    from tests.backup_cron_standard import standard_masks

    for case in CASES:
        if case.accepted:
            # Compare only calendar days 1-31; BusyBox's bit 0 is unused.
            expected = (*case.masks[:2], case.masks[2][1:], *case.masks[3:])
            assert standard_masks(case.expression) == expected, case.name

    # Keep the verifier's exact counterexample visible in the reference path.
    assert standard_masks("30 3 */31 * *")[2] == "1" + "0" * 30


@pytest.mark.parametrize("corruption", ["none", "masks", "dates"])
def test_backup_contract_fails_when_a_standard_reference_mask_differs(tmp_path, monkeypatch, corruption):
    import unittest

    from tests.backup_cron_cases import CASES
    from tests.backup_cron_standard import REFERENCE_YEAR, standard_dates, standard_masks

    # Run the real assertion path without starting a daemon. Deliberately
    # corrupt reference data to prove the contract cannot fall back to the
    # grid's hand-written BusyBox masks and silently ignore the standard parser.
    monkeypatch.syspath_prepend(str(SMOKE_SCRIPT.parents[1] / "ops/backup"))
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    from tests import backup_cron_contract as contract

    reference = {
        "year": REFERENCE_YEAR,
        "cases": {
            case.name: {"masks": list(standard_masks(case.expression)), "dates": standard_dates(case.expression)}
            for case in CASES if case.accepted
        },
    }
    if corruption == "masks":
        reference["cases"]["default-and-smoke"]["masks"][0] = "0" * 60
    elif corruption == "dates":
        reference["cases"]["default-and-smoke"]["dates"] = []
    reference_path = tmp_path / "standard.json"
    reference_path.write_text(json.dumps(reference), encoding="utf-8")
    monkeypatch.setenv("STANDARD_CRON_MASKS_PATH", str(reference_path))
    monkeypatch.setattr(contract.os, "geteuid", lambda: 0)
    monkeypatch.setattr(contract, "busybox_parses_cases", lambda: [case.masks or () for case in CASES])
    result = unittest.TestResult()

    contract.BackupCronContract("test_validator_and_busybox_share_the_allowed_grid").run(result)

    assert result.errors == []
    assert len(result.failures) == (0 if corruption == "none" else 1)
    if corruption != "none":
        assert "parse_five_field_cron" in result.failures[0][1]


def test_accepted_backup_cases_match_standard_dates_for_a_full_leap_year():
    from tests.backup_cron_cases import CASES
    from tests.backup_cron_day_model import busybox_dates
    from tests.backup_cron_standard import REFERENCE_YEAR, standard_dates

    for case in CASES:
        if case.accepted:
            assert busybox_dates(case.masks, REFERENCE_YEAR) == standard_dates(case.expression), case.name


def test_combined_day_model_reproduces_the_verifiers_full_week_counterexamples():
    from finance.simplefin_schedule import parse_five_field_cron
    from tests.backup_cron_cases import masks_for
    from tests.backup_cron_day_model import busybox_dates
    from tests.backup_cron_standard import REFERENCE_YEAR, standard_dates

    for expression, expected_count in (
        ("30 3 1 * 0-6", 12),
        ("30 3 1,15 * 0,1,2,3,4,5,6", 24),
    ):
        schedule = parse_five_field_cron(expression)
        raw = masks_for(schedule[:5])
        modeled = busybox_dates(raw, REFERENCE_YEAR)
        assert len(modeled) == expected_count
        assert len(standard_dates(expression)) == 366
        assert modeled != standard_dates(expression)


# The served stylesheet (#953). A page as the app serves it: the manifest-hashed
# stylesheet link that base.html's {% static %} tag writes.
SIGN_IN_PAGE = '<link rel="stylesheet" href="/static/dist/app.4f2a9c1e.css">\n'
# Minified rules like the image's, with every class ui.py writes.
FULL_CSS = (
    ".amount-in{color:var(--amount-in)}.amount-out{color:var(--amount-out)}"
    ".input-error,.input:focus.input-error{--input-color:var(--color-error)}"
    ".select-error{--input-color:var(--color-error)}.textarea-error{--input-color:var(--color-error)}"
    ".file-input-primary{--input-color:var(--color-primary)}.file-input-error{--input-color:var(--color-error)}"
)
# What today's image serves: the css stage has no finance/templatetags, so
# Tailwind emits none of the classes ui.py writes (checked on the stage built
# from main's Dockerfile).
IMAGE_CSS = ".input{border:1px}.select{border:1px}.amount-cell{text-align:right}"


def _served_stylesheet(tmp_path, css, page=SIGN_IN_PAGE):
    """Run expect_served_stylesheet with curl answering the page and the CSS from files."""
    (tmp_path / "page.html").write_text(page, encoding="utf-8")
    (tmp_path / "app.css").write_text(css, encoding="utf-8")
    calls = tmp_path / "curl-calls"
    body = (
        "app_port=8000\n"
        f'curl() {{ echo "$*" >> "{_unix_path(calls)}"; local out="" url=""\n'
        '  while [ $# -gt 0 ]; do case $1 in -o) out=$2; shift 2 ;; -H) shift 2 ;; -*) shift ;; *) url=$1; shift ;; esac; done\n'
        f'  case $url in */sign-in/) cat "{_unix_path(tmp_path / "page.html")}" ;;\n'
        f'    */static/dist/app.4f2a9c1e.css) cp "{_unix_path(tmp_path / "app.css")}" "$out" ;;\n'
        "    *) return 22 ;; esac; }\n"
        # Bare, as the smoke calls it: under set -e, `&& echo` would hide an errexit exit.
        "set -euo pipefail\nexpect_served_stylesheet\necho styled"
    )
    result = _run(tmp_path, body)
    return result, calls.read_text(encoding="utf-8") if calls.exists() else ""


def test_a_stylesheet_with_every_template_tag_class_passes(tmp_path):
    result, calls = _served_stylesheet(tmp_path, FULL_CSS)

    assert result.returncode == 0, result.stderr
    assert "styled" in result.stdout
    # The hashed file the page links, fetched through the same Host as the page.
    assert "http://127.0.0.1:8000/static/dist/app.4f2a9c1e.css" in calls
    assert all("-H Host: smoke.example.test" in line for line in calls.splitlines())


def test_todays_image_stylesheet_without_money_colours_fails_the_smoke(tmp_path):
    result, _ = _served_stylesheet(tmp_path, IMAGE_CSS)

    assert result.returncode == 1
    assert "styled" not in result.stdout
    assert (
        "the served stylesheet has no rule for .amount-in .amount-out .input-error .select-error "
        ".textarea-error .file-input-primary .file-input-error\n"
    ) in result.stderr


@pytest.mark.parametrize("name", ["amount-in", "amount-out", "input-error", "select-error", "textarea-error",
                                  "file-input-primary", "file-input-error"])
def test_each_missing_template_tag_class_fails_the_smoke(tmp_path, name):
    css = re.sub(rf"\.{name}(?=[{{,])", ".gone", FULL_CSS)

    result, _ = _served_stylesheet(tmp_path, css)

    assert result.returncode == 1
    assert f"no rule for .{name}\n" in result.stderr


def test_a_longer_class_name_does_not_stand_in_for_the_class(tmp_path):
    css = FULL_CSS.replace(".amount-in{", ".amount-in-chart{")

    result, _ = _served_stylesheet(tmp_path, css)

    assert result.returncode == 1
    assert "no rule for .amount-in\n" in result.stderr


def test_a_page_with_no_stylesheet_link_fails_the_smoke(tmp_path):
    result, _ = _served_stylesheet(tmp_path, FULL_CSS, page="<html><head></head></html>\n")

    assert result.returncode == 1
    assert "/sign-in/ links no dist/app.css stylesheet" in result.stderr


def test_a_stylesheet_the_app_does_not_serve_fails_the_smoke(tmp_path):
    page = SIGN_IN_PAGE.replace("app.4f2a9c1e.css", "app.missing.css")

    result, _ = _served_stylesheet(tmp_path, FULL_CSS, page=page)

    assert result.returncode == 1
    assert "could not fetch the stylesheet /static/dist/app.missing.css" in result.stderr


def test_the_smoke_checks_every_colour_and_error_class_the_template_tags_write():
    script = SMOKE_SCRIPT.read_text(encoding="utf-8")
    checked = set(re.search(r'^stylesheet_classes="([^"]*)"$', script, re.M).group(1).split())
    ui = (Path(__file__).parents[1] / "finance" / "templatetags" / "ui.py").read_text(encoding="utf-8")
    written = {name for text in re.findall(r'"([^"]*)"', ui) for name in text.split()}

    assert checked <= written
    assert {name for name in written if re.fullmatch(r"amount-\w+|[\w-]+-error|file-input-primary", name)} <= checked


def test_the_smoke_checks_the_stylesheet_once_app_answers():
    script = SMOKE_SCRIPT.read_text(encoding="utf-8")
    check = script.index("\nexpect_served_stylesheet\n")

    assert script.index('[ "$status" = 200 ] || fail') < check < script.index("\nsoak app backup background")
