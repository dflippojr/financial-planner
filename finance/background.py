"""Independent background lanes sharing one Django process.

Keep the batch poll separate from chat and the daily pass: a harness session can
hold a batch job for ten minutes. The entrypoint supervises all three lanes.
"""

import logging
import os
import threading
import time
from datetime import UTC

from django.conf import settings
from django.core.management import call_command
from django.db import close_old_connections, connection, connections
from django.utils import timezone

from ops.backup.audit_journal import finished_runs

from .audit_operations import operation
from .ai.jobs import AiJobLane
from .chat.runner import ChatLane
from .simplefin_schedule import next_scheduled_sync, seconds_until, validate_sync_schedule

logger = logging.getLogger(__name__)


def run_ai_jobs(stop_event):
    poll = max(1, int(settings.AI_JOB_POLL_SECONDS))
    lane = AiJobLane()
    try:
        while not stop_event.is_set():
            close_old_connections()
            try:
                lane.tick()
            except Exception as exc:
                logger.error("AI job poll failed (%s).", type(exc).__name__)
            finally:
                connections.close_all()
            stop_event.wait(poll)
    finally:
        lane.close()


def daily_pass_missed(expression, now):
    """True when the most recent scheduled time still needs a pass, from the operator journal.

    Owner decision on #963: a succeeded pass after that time means no. A failed
    pass gets one retry on start, so a second failure after the same time also
    means no; a pass that keeps failing cannot loop through restarts. A pass with
    only a started row was interrupted and runs again, and an unreadable journal
    means run.
    """
    # In UTC: a same-zone comparison ignores fold in the repeated fall-back hour.
    now = now.astimezone(UTC)
    failures = 0
    try:
        for ended, outcome in finished_runs("sync_simplefin"):
            if next_scheduled_sync(expression, ended).astimezone(UTC) <= now:
                return True  # This run, and every older one, ended before the latest slot.
            if outcome == "succeeded":
                return False
            failures += 1
            if failures >= 2:
                return False
    except Exception as exc:  # Any unreadable journal means run the pass, never a crashed lane.
        logger.warning("Operator journal unreadable (%s); treating the last daily pass as missed.",
                       type(exc).__name__)
    return True


# How long a catch-up waits for the database before it runs anyway (#963).
DATABASE_WAIT_SECONDS = 300
_DATABASE_WAIT_MAX_STEP = 30


def _database_ready():
    """True when this thread can open a usable database connection."""
    try:
        connection.ensure_connection()
        if connection.is_usable():
            return True
        reason = "unusable connection"
    except Exception as exc:  # Down or still starting; the caller waits and asks again.
        reason = type(exc).__name__
    logger.info("Database not ready for the daily pass catch-up yet (%s).", reason)
    try:
        connection.close()  # Drop a broken connection so the next probe reconnects.
    except Exception as exc:  # Nothing usable to close.
        logger.debug("Closing the broken database connection failed (%s).", type(exc).__name__)
    return False


def wait_for_database(stop_event):
    """Wait, with backoff, until the database is usable, for at most DATABASE_WAIT_SECONDS.

    Docker restarts background within a second of a pass failing on a lost
    connection, and at boot it may start before Postgres. Waiting here keeps
    the catch-up, and the one retry a failed slot gets, from being spent on
    that outage. It never adds an attempt: the catch-up still runs once.
    """
    waited, step = 0, 1
    while not _database_ready():
        if stop_event.is_set():
            return
        if waited >= DATABASE_WAIT_SECONDS:
            logger.warning("Database still unavailable after %s s; running the daily pass catch-up anyway.", waited)
            return
        step = min(step, DATABASE_WAIT_SECONDS - waited)
        stop_event.wait(step)
        waited += step
        step = min(step * 2, _DATABASE_WAIT_MAX_STEP)


def _run_daily_pass_once():
    close_old_connections()
    try:
        with operation():
            call_command("sync_simplefin")
    finally:
        connections.close_all()


def run_daily_pass(stop_event):
    expression = settings.SIMPLEFIN_SYNC_CRON
    # Catch up only the latest missed slot, once; the schedule then starts from now.
    if daily_pass_missed(expression, timezone.localtime()) and not stop_event.is_set():
        logger.info("The last scheduled daily pass did not run; running it now.")
        wait_for_database(stop_event)
        if not stop_event.is_set():
            _run_daily_pass_once()
    due = next_scheduled_sync(expression)
    while not stop_event.is_set():
        wait = seconds_until(due, timezone.localtime())
        if wait > 0:
            stop_event.wait(wait)
            continue
        _run_daily_pass_once()
        due = next_scheduled_sync(expression, due)


def log_uncaught_lane_error(args):
    """Log a lane's uncaught exception through the redacting log formatter.

    Python's default thread hook prints the traceback straight to stderr, which
    skips the redaction every logged record gets.
    """
    if issubclass(args.exc_type, SystemExit):
        return
    name = args.thread.name if args.thread is not None else "unknown"
    logger.error(
        "Background lane %s raised an uncaught exception",
        name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def supervise(threads):
    while all(thread.is_alive() for thread in threads):
        time.sleep(1)
    logger.error("Background lane stopped; exiting so Docker restarts every lane")
    # Chat's executor may still be waiting for a remote session. A normal Python
    # exit joins that pool, leaving an Up container with a dead daily/job lane.
    os._exit(1)


def main():
    # Invalid cron, or one that never matches, fails before any threads or
    # chat executor are started.
    validate_sync_schedule()
    threading.excepthook = log_uncaught_lane_error
    stop_event = threading.Event()
    lane = ChatLane()
    threads = [
        threading.Thread(target=target, args=(stop_event,), name=name, daemon=True)
        for name, target in (
            ("ai-jobs", run_ai_jobs),
            ("daily-pass", run_daily_pass),
            ("chat-lane", lane.run_forever),
        )
    ]
    for thread in threads:
        thread.start()
    logger.info("Background runner started: AI jobs, chat lane, daily pass")
    supervise(threads)
