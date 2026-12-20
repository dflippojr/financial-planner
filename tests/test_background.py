"""The shared process keeps long-running work on independent, supervised lanes."""

import io
import logging
import re
import threading
import runpy
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.utils import timezone

from finance import background
from finance.log_redaction import RedactingFormatter
from ops.backup.audit_journal import append, finished_runs, query


def test_all_lanes_start_even_when_batch_job_blocks(monkeypatch):
    started = {name: threading.Event() for name in ("jobs", "daily", "chat")}
    stops = []

    def run(name):
        def wait(stop):
            stops.append(stop)
            started[name].set()
            stop.wait(5)
        return wait

    monkeypatch.setattr(background, "run_ai_jobs", run("jobs"))
    monkeypatch.setattr(background, "run_daily_pass", run("daily"))
    monkeypatch.setattr(background, "ChatLane", lambda: Mock(run_forever=run("chat")))
    # main() replaces the process-wide hook; put pytest's back afterwards.
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)

    def inspect(threads):
        try:
            assert threading.excepthook is background.log_uncaught_lane_error
            assert all(event.wait(2) for event in started.values())
            assert all(thread.is_alive() for thread in threads)
        finally:
            for stop in stops:
                stop.set()
            for thread in threads:
                thread.join(2)

    monkeypatch.setattr(background, "supervise", inspect)
    background.main()


def test_invalid_schedule_fails_before_starting_lanes(settings, monkeypatch):
    settings.SIMPLEFIN_SYNC_CRON = "invalid"
    lane = Mock()
    monkeypatch.setattr(background, "ChatLane", lane)
    with pytest.raises(ValueError):
        background.main()
    lane.assert_not_called()


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("30 6 * * MON-FRI", "numbers only"),
        ("0 2 * * sun", "numbers only"),
        ("30 6 * JAN *", "numbers only"),
        ("@daily x x x x", "numbers only"),
        ("60 6 * * *", "minute outside 0-59"),
        ("30 24 * * *", "hour outside 0-23"),
        ("30 6 0 * *", "day of month outside 1-31"),
        ("30 6 * 13 *", "month outside 1-12"),
        ("30 6 * * 8", "day of week outside 0-7"),
        ("*/0 6 * * *", "minute step below 1"),
        ("30 6-4 * * *", "hour range that runs backwards"),
        ("30 6,,7 * * *", "invalid hour field"),
        ("30 6 31 2 *", "does not match a time"),
        ("30 6 * *", "five-field"),
    ],
)
def test_unusable_schedule_fails_with_a_clear_message_before_starting_lanes(expression, message, settings, monkeypatch):
    settings.SIMPLEFIN_SYNC_CRON = expression
    lane = Mock()
    monkeypatch.setattr(background, "ChatLane", lane)
    with pytest.raises(ValueError, match=message):
        background.main()
    lane.assert_not_called()


@pytest.mark.parametrize("expression", ["30 6 * * *", "30 6 * * 1-5", "*/15 * * * *", "0 6-18/6 1,15 * 0,7", "5/20 3 * * *"])
def test_valid_schedule_starts_the_lanes(expression, settings, monkeypatch):
    settings.SIMPLEFIN_SYNC_CRON = expression
    started = Mock()
    monkeypatch.setattr(background, "ChatLane", Mock())
    monkeypatch.setattr(background.threading.Thread, "start", started)
    monkeypatch.setattr(background, "supervise", Mock())
    # main() replaces the process-wide hook; put pytest's back afterwards.
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    background.main()
    assert started.call_count == 3


def test_dead_lane_exits_process_even_with_chat_pool_alive(monkeypatch):
    sleep = Mock()
    exit_process = Mock()
    monkeypatch.setattr(background.time, "sleep", sleep)
    monkeypatch.setattr(background.os, "_exit", exit_process)
    background.supervise([Mock(is_alive=Mock(side_effect=[True, False])), Mock(is_alive=lambda: True)])
    sleep.assert_called_once_with(1)
    exit_process.assert_called_once_with(1)


def test_job_failure_does_not_stop_polling_and_closes_connections(monkeypatch):
    stop = Mock(is_set=Mock(side_effect=[False, False, True]))
    jobs = Mock(side_effect=[RuntimeError("synthetic failure"), None])
    lane = Mock(tick=jobs)
    monkeypatch.setattr(background, "close_old_connections", Mock())
    close = Mock()
    monkeypatch.setattr(background, "AiJobLane", lambda: lane)
    monkeypatch.setattr(background.connections, "close_all", close)
    background.run_ai_jobs(stop)
    assert jobs.call_count == close.call_count == stop.wait.call_count == 2
    lane.close.assert_called_once()


def test_daily_pass_waits_runs_and_advances_schedule(monkeypatch):
    now = timezone.localtime()
    next_due = now + timedelta(days=1)
    stop = Mock(is_set=Mock(side_effect=[False, False, False, True]))
    command = Mock()
    monkeypatch.setattr(background, "close_old_connections", Mock())
    close = Mock()
    schedule = Mock(side_effect=[now, next_due])
    # The last slot's pass already ran; catching up a missed one is tested below (#963).
    monkeypatch.setattr(background, "daily_pass_missed", lambda *_: False)
    monkeypatch.setattr(background, "next_scheduled_sync", schedule)
    monkeypatch.setattr(background, "seconds_until", Mock(side_effect=[10, 0, 86400]))
    monkeypatch.setattr(background, "call_command", command)
    monkeypatch.setattr(background.connections, "close_all", close)
    background.run_daily_pass(stop)
    command.assert_called_once_with("sync_simplefin")
    close.assert_called_once()
    assert schedule.call_args.args[1] == now
    assert [call.args[0] for call in stop.wait.call_args_list] == [10, 86400]


def test_an_uncaught_lane_exception_is_logged_with_secrets_redacted(monkeypatch):
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(RedactingFormatter("{levelname} {name}: {message}", style="{"))
    monkeypatch.setattr(background.logger, "handlers", [handler])
    monkeypatch.setattr(background.logger, "propagate", False)
    monkeypatch.setattr(threading, "excepthook", background.log_uncaught_lane_error)

    def crash():
        raise RuntimeError("x-api-key: sk-ant-api03-SYNTHETIC0123456789")

    thread = threading.Thread(target=crash, name="synthetic-lane")
    thread.start()
    thread.join(2)

    logged = output.getvalue()
    assert "Background lane synthetic-lane raised an uncaught exception" in logged
    assert "RuntimeError" in logged
    assert "SYNTHETIC0123456789" not in logged


def test_entrypoint_bootstraps_django_once_then_starts_lanes(monkeypatch):
    setup = Mock()
    main = Mock()
    monkeypatch.setattr("django.setup", setup)
    monkeypatch.setattr(background, "main", main)
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/background_loop.py"), run_name="__main__")
    setup.assert_called_once()
    main.assert_called_once()


CONFIG_CHECK = Path(__file__).resolve().parents[1] / "scripts/check_background_config.py"


def _run_config_check(monkeypatch):
    monkeypatch.setattr("django.setup", Mock())
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(CONFIG_CHECK), run_name="__main__")
    return exited.value.code


@pytest.mark.parametrize(
    ("expression", "message"),
    [("30 6 * * MON-FRI", "numbers only"), ("60 6 * * *", "minute outside 0-59"), ("30 6 31 2 *", "does not match a time")],
)
def test_config_check_refuses_a_schedule_background_would_refuse(expression, message, settings, monkeypatch, capsys):
    # compose's config-check service runs this before background, so the
    # refusal stops `up` instead of starting background into a restart loop.
    settings.SIMPLEFIN_SYNC_CRON = expression

    code = _run_config_check(monkeypatch)

    assert code == 1
    error = capsys.readouterr().err
    assert re.search(rf"ValueError: SIMPLEFIN_SYNC_CRON [^\n]*{message}", error), error
    assert "Traceback" not in error


def test_config_check_passes_a_schedule_background_accepts(settings, monkeypatch, capsys):
    settings.SIMPLEFIN_SYNC_CRON = "30 6 * * 1-5"

    assert _run_config_check(monkeypatch) == 0
    assert capsys.readouterr().err == ""


def test_daily_failure_propagates_to_supervisor_and_closes_connections(monkeypatch):
    stop = threading.Event()
    monkeypatch.setattr(background, "close_old_connections", Mock())
    close = Mock()
    monkeypatch.setattr(background, "daily_pass_missed", lambda *_: False)
    monkeypatch.setattr(background, "seconds_until", lambda *_: 0)
    monkeypatch.setattr(background, "call_command", Mock(side_effect=RuntimeError("synthetic failure")))
    monkeypatch.setattr(background.connections, "close_all", close)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        background.run_daily_pass(stop)
    close.assert_called_once()


# Catch-up of a missed daily pass and purge isolation (#963). Synthetic data only.

SECRET = "Synthetic Merchant 12.34"


def _slot_two_minutes_ago(settings):
    """Schedule a daily pass two minutes ago, so the most recent slot is known."""
    slot = (timezone.localtime() - timedelta(minutes=2)).replace(second=0, microsecond=0)
    settings.SIMPLEFIN_SYNC_CRON = f"{slot.minute} {slot.hour} * * *"
    return slot


class _StopAfterFirstWait:
    """Stands in for the stop event: the lane stops once it waits for the next slot.

    Shorter waits (for the database) are recorded as "database-wait" and do not stop it.
    """

    def __init__(self, events):
        self.events = events
        self.waits = []

    def is_set(self):
        return any(seconds >= 3600 for seconds in self.waits)

    def wait(self, seconds):
        self.events.append("wait" if seconds >= 3600 else "database-wait")
        self.waits.append(seconds)


def _start_lane(monkeypatch, *, command=None, database_ready=None):
    events = []
    # The database is up unless a test says otherwise (#963 review r3).
    monkeypatch.setattr(background, "_database_ready", database_ready or (lambda: True), raising=False)
    monkeypatch.setattr(background, "close_old_connections", Mock())
    monkeypatch.setattr(background.connections, "close_all", Mock())
    monkeypatch.setattr(background, "call_command", command or (lambda name: events.append(name)))
    stop = _StopAfterFirstWait(events)
    background.run_daily_pass(stop)
    return events, stop


def _record(directory, outcome, when):
    assert append("sync_simplefin", outcome, uuid.uuid4(), actor="scheduler", directory=directory, now=when)


def test_a_missed_slot_runs_the_pass_at_once(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _slot_two_minutes_ago(settings)

    events, stop = _start_lane(monkeypatch)

    assert events == ["sync_simplefin", "wait"]
    # Then it waits for tomorrow's slot rather than running again.
    # More than 22 h: a spring-forward night is only 23 h long.
    assert stop.waits[0] > 22 * 3600


def test_only_the_latest_missed_slot_is_caught_up(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    slot = _slot_two_minutes_ago(settings)
    _record(tmp_path, "succeeded", slot - timedelta(days=5))

    events, stop = _start_lane(monkeypatch)

    assert events == ["sync_simplefin", "wait"]
    # More than 22 h: a spring-forward night is only 23 h long.
    assert stop.waits[0] > 22 * 3600


def test_a_pass_that_succeeded_after_the_slot_is_not_rerun(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    slot = _slot_two_minutes_ago(settings)
    _record(tmp_path, "started", slot + timedelta(seconds=1))
    _record(tmp_path, "succeeded", slot + timedelta(seconds=30))

    events, _stop = _start_lane(monkeypatch)

    assert events == ["wait"]


@pytest.mark.parametrize(("failures", "expected"), [
    (0, ["sync_simplefin", "wait"]),
    (1, ["sync_simplefin", "wait"]),
    (2, ["wait"]),
])
def test_a_failed_pass_is_retried_once_per_slot(failures, expected, settings, monkeypatch, tmp_path):
    # Owner decision on #963: a failed pass runs once more on start; after that
    # retry the slot counts as done, so a pass that keeps failing cannot loop.
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    slot = _slot_two_minutes_ago(settings)
    _record(tmp_path, "succeeded", slot - timedelta(days=1))
    for attempt in range(failures):
        _record(tmp_path, "started", slot + timedelta(seconds=10 + 20 * attempt))
        _record(tmp_path, "failed", slot + timedelta(seconds=20 + 20 * attempt))

    events, _stop = _start_lane(monkeypatch)

    assert events == expected


def test_failures_before_the_slot_do_not_use_up_its_retry(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    slot = _slot_two_minutes_ago(settings)
    for minutes in (10, 20):
        _record(tmp_path, "failed", slot - timedelta(days=1) + timedelta(minutes=minutes))
    _record(tmp_path, "failed", slot + timedelta(seconds=20))

    events, _stop = _start_lane(monkeypatch)

    assert events == ["sync_simplefin", "wait"]


def test_a_pass_interrupted_before_it_finished_runs_again(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    slot = _slot_two_minutes_ago(settings)
    _record(tmp_path, "succeeded", slot - timedelta(days=1))
    _record(tmp_path, "started", slot + timedelta(seconds=1))

    events, _stop = _start_lane(monkeypatch)

    assert events == ["sync_simplefin", "wait"]


@pytest.mark.django_db
def test_a_restart_after_a_completed_pass_does_not_run_it_again(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _slot_two_minutes_ago(settings)
    alert_passes = []
    monkeypatch.setattr("finance.management.commands.sync_simplefin.run_daily_alert_pass",
                        lambda **_kwargs: alert_passes.append(1))

    # The first start catches up with the real command, which records the pass.
    events, _stop = _start_lane(monkeypatch, command=call_command)
    assert alert_passes == [1]

    restarted, _stop = _start_lane(monkeypatch)

    assert restarted == ["wait"]
    assert alert_passes == [1]


@pytest.mark.django_db
def test_a_purge_failure_still_runs_the_sync_and_alert_stages(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    stages = []

    def broken_purge():
        raise RuntimeError(SECRET)

    module = "finance.management.commands.sync_simplefin"
    monkeypatch.setattr(f"{module}.purge_old_events", broken_purge)
    monkeypatch.setattr(f"{module}.Command._sync", lambda _self: stages.append("sync"))
    monkeypatch.setattr(f"{module}.run_daily_alert_pass", lambda **_kwargs: stages.append("alerts"))

    with caplog.at_level(logging.ERROR, logger=module):
        call_command("sync_simplefin", stdout=io.StringIO(), stderr=io.StringIO())

    assert stages == ["sync", "alerts"]
    assert "RuntimeError" in caplog.text
    assert SECRET not in caplog.text
    outcomes = [(row["operation"], row["outcome"]) for row in query(tmp_path)]
    assert ("retention_cleanup", "failed") in outcomes
    assert ("sync_simplefin", "succeeded") in outcomes


def test_a_failing_catch_up_pass_propagates_to_supervisor(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _slot_two_minutes_ago(settings)
    close = Mock()
    monkeypatch.setattr(background, "_database_ready", lambda: True, raising=False)
    monkeypatch.setattr(background, "close_old_connections", Mock())
    monkeypatch.setattr(background.connections, "close_all", close)
    monkeypatch.setattr(background, "call_command", Mock(side_effect=RuntimeError("synthetic failure")))
    with pytest.raises(RuntimeError, match="synthetic failure"):
        background.run_daily_pass(threading.Event())
    close.assert_called_once()


def test_an_unreadable_journal_counts_as_a_missed_pass(settings, monkeypatch, caplog):
    def unreadable(_operation):
        raise PermissionError(SECRET)

    monkeypatch.setattr(background, "finished_runs", unreadable)
    with caplog.at_level(logging.WARNING, logger=background.logger.name):
        assert background.daily_pass_missed("30 6 * * *", timezone.localtime())
    assert "PermissionError" in caplog.text
    assert SECRET not in caplog.text


def test_journal_finished_runs_are_newest_first_without_other_operations_or_bad_rows(tmp_path):
    assert list(finished_runs("sync_simplefin", tmp_path)) == []
    oldest = datetime(2026, 12, 18, 11, 30, tzinfo=UTC)
    older = datetime(2026, 12, 18, 11, 45, tzinfo=UTC)
    newer = datetime(2026, 12, 19, 11, 31, tzinfo=UTC)
    append("sync_simplefin", "succeeded", uuid.uuid4(), actor="scheduler", directory=tmp_path, now=oldest)
    append("sync_simplefin", "failed", uuid.uuid4(), actor="scheduler", directory=tmp_path, now=older)
    append("sync_simplefin", "started", uuid.uuid4(), actor="scheduler", directory=tmp_path, now=newer)
    append("backup", "succeeded", uuid.uuid4(), directory=tmp_path, now=newer)
    with (tmp_path / "2026-12-19.jsonl").open("a") as journal:
        journal.write('{"operation": "sync_simplefin", "outcome": "succeeded"}\nnot json\n')

    assert list(finished_runs("sync_simplefin", tmp_path)) == [(older, "failed"), (oldest, "succeeded")]


# The fall-back hour, unreadable journal lines and a lost connection in the purge.

NEW_YORK = "America/New_York"


def _new_york(*args, fold=0):
    from zoneinfo import ZoneInfo

    return datetime(*args, tzinfo=ZoneInfo(NEW_YORK), fold=fold)


def _freeze_local_time(monkeypatch, frozen):
    real = timezone.localtime

    def localtime(value=None, timezone=None):
        return real(frozen if value is None else value, timezone)

    monkeypatch.setattr(background.timezone, "localtime", localtime)


def test_next_slot_after_a_time_in_the_repeated_fall_back_hour_is_tomorrow(settings):
    settings.TIME_ZONE = NEW_YORK
    # 01:10 EST on 2026-11-01 comes after that day's 01:30 EDT in real time.
    restart = _new_york(2026, 11, 1, 1, 10, fold=1)

    due = background.next_scheduled_sync("30 1 * * *", restart)

    assert due == _new_york(2026, 11, 2, 1, 30)
    assert background.seconds_until(due, restart) > 0


def test_a_restart_in_the_repeated_fall_back_hour_does_not_rerun_the_pass(settings, monkeypatch, tmp_path):
    settings.TIME_ZONE = NEW_YORK
    settings.SIMPLEFIN_SYNC_CRON = "30 1 * * *"
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _record(tmp_path, "started", _new_york(2026, 11, 1, 1, 30))
    _record(tmp_path, "succeeded", _new_york(2026, 11, 1, 1, 31))
    _freeze_local_time(monkeypatch, _new_york(2026, 11, 1, 1, 10, fold=1))

    events, stop = _start_lane(monkeypatch)

    assert events == ["wait"]
    assert stop.waits[0] == (24 * 60 + 20) * 60


def test_a_slot_missed_before_the_repeated_fall_back_hour_is_caught_up(settings, monkeypatch, tmp_path):
    settings.TIME_ZONE = NEW_YORK
    settings.SIMPLEFIN_SYNC_CRON = "30 1 * * *"
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _record(tmp_path, "succeeded", _new_york(2026, 10, 31, 1, 31))
    # 01:10 EST is 40 minutes after the 01:30 EDT slot, which had no pass.
    _freeze_local_time(monkeypatch, _new_york(2026, 11, 1, 1, 10, fold=1))

    events, _stop = _start_lane(monkeypatch)

    assert events == ["sync_simplefin", "wait"]


def test_a_deeply_nested_journal_line_is_skipped(tmp_path):
    good = datetime(2026, 12, 19, 11, 31, tzinfo=UTC)
    _record(tmp_path, "succeeded", good)
    with (tmp_path / "2026-12-19.jsonl").open("a") as journal:
        journal.write("[" * 200000 + "\n")

    assert list(finished_runs("sync_simplefin", tmp_path)) == [(good, "succeeded")]
    assert {"warning": "Invalid journal record"} in list(query(tmp_path))


@pytest.mark.parametrize("error", [RecursionError, RuntimeError, MemoryError])
def test_any_journal_read_error_counts_as_a_missed_pass(error, monkeypatch, caplog):
    def broken(_operation):
        raise error(SECRET)

    monkeypatch.setattr(background, "finished_runs", broken)
    with caplog.at_level(logging.WARNING, logger=background.logger.name):
        assert background.daily_pass_missed("30 6 * * *", timezone.localtime())
    assert error.__name__ in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.django_db
def test_a_lost_database_connection_in_the_purge_stops_the_pass(monkeypatch, tmp_path):
    from django.db import InterfaceError

    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    stages = []

    def lost_connection():
        raise InterfaceError("connection already closed")

    module = "finance.management.commands.sync_simplefin"
    monkeypatch.setattr(f"{module}.purge_old_events", lost_connection)
    monkeypatch.setattr(f"{module}.Command._sync", lambda _self: stages.append("sync"))
    monkeypatch.setattr(f"{module}.run_daily_alert_pass", lambda **_kwargs: stages.append("alerts"))

    with pytest.raises(InterfaceError):
        call_command("sync_simplefin", stdout=io.StringIO(), stderr=io.StringIO())

    assert stages == []


@pytest.mark.django_db
def test_a_lost_database_connection_in_the_purge_is_retried_on_restart(settings, monkeypatch, tmp_path):
    from django.db import InterfaceError

    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _slot_two_minutes_ago(settings)

    def lost_connection():
        raise InterfaceError("connection already closed")

    module = "finance.management.commands.sync_simplefin"
    monkeypatch.setattr(f"{module}.purge_old_events", lost_connection)

    # The catch-up's purge loses the connection: the pass is journaled failed
    # and the lane dies, so supervise restarts the process.
    with pytest.raises(InterfaceError):
        _start_lane(monkeypatch, command=call_command)
    assert ("sync_simplefin", "failed") in [(row.get("operation"), row.get("outcome")) for row in query(tmp_path)]

    restarted, _stop = _start_lane(monkeypatch)

    assert restarted == ["sync_simplefin", "wait"]


@pytest.mark.django_db
def test_the_retry_waits_for_the_database_instead_of_failing_at_once(settings, monkeypatch, tmp_path):
    # Review r3 on PR #988: Docker restarts background about 0.1 s after a pass
    # fails on a lost connection, before Postgres is back. The one retry must
    # wait for the database rather than be spent on the outage.
    from django.db import InterfaceError

    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _slot_two_minutes_ago(settings)
    database = {"up": True, "probes": 0}
    alert_passes = []

    def purge():
        if not database["up"]:
            raise InterfaceError("connection already closed")
        return 0

    def probe():
        database["probes"] += 1
        database["up"] = database["probes"] > 3  # Back on the fourth probe.
        return database["up"]

    module = "finance.management.commands.sync_simplefin"
    monkeypatch.setattr(f"{module}.purge_old_events", purge)
    monkeypatch.setattr(f"{module}.run_daily_alert_pass", lambda **_kwargs: alert_passes.append(1))

    # The slot's pass loses the database in the purge, and the lane dies.
    database["up"] = False
    with pytest.raises(InterfaceError):
        _start_lane(monkeypatch, command=call_command, database_ready=lambda: True)

    # The restart comes while the database is still down.
    try:
        _start_lane(monkeypatch, command=call_command, database_ready=probe)
    except InterfaceError:
        pass  # The retry was spent on the outage.
    database["up"] = True
    _start_lane(monkeypatch, command=call_command)

    outcomes = [row["outcome"] for row in query(tmp_path) if row.get("operation") == "sync_simplefin"]
    assert outcomes == ["started", "failed", "started", "succeeded"]
    assert alert_passes == [1]


def test_the_database_wait_is_bounded_and_then_runs_the_one_attempt(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _slot_two_minutes_ago(settings)

    events, stop = _start_lane(monkeypatch, database_ready=lambda: False)

    assert events.count("sync_simplefin") == 1
    assert events[-2:] == ["sync_simplefin", "wait"]
    database_waits = stop.waits[:-1]
    assert sum(database_waits) >= background.DATABASE_WAIT_SECONDS
    assert max(database_waits) <= 30


@pytest.mark.django_db
def test_database_ready_probe(monkeypatch):
    from django.db import OperationalError

    assert background._database_ready()

    close = Mock()
    monkeypatch.setattr(background.connection, "ensure_connection", Mock(side_effect=OperationalError("down")))
    monkeypatch.setattr(background.connection, "close", close)
    assert not background._database_ready()
    close.assert_called_once()

    close.side_effect = OperationalError("already gone")
    assert not background._database_ready()


def test_a_stop_during_the_database_wait_skips_the_catch_up(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path))
    _slot_two_minutes_ago(settings)
    stop = threading.Event()
    command = Mock()
    monkeypatch.setattr(background, "_database_ready", lambda: False)
    monkeypatch.setattr(background, "call_command", command)
    monkeypatch.setattr(stop, "wait", lambda _seconds: stop.set())

    background.run_daily_pass(stop)

    command.assert_not_called()
