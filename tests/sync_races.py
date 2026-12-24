"""Run a member's action against a SimpleFIN sync that is replacing a provisional row.

The sync stops just before it moves the rows tied to the retired row, holding
its locks. The action starts and runs until it finishes or PostgreSQL reports
it waiting for the sync; then the sync goes on. An action that waits while it
holds a row the sync still has to move ends in a deadlock, every time.

SQLite has no row locks, so there the action runs right after the sync: the
order the locks give on PostgreSQL, with the same result to check.
"""

import threading
from time import monotonic, sleep
from unittest.mock import patch

from django.db import connection, connections

from finance import provisional_rows

WAIT_SECONDS = 20


def _blocked(pid):
    with connection.cursor() as cursor:
        cursor.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", [pid])
        return cursor.fetchone()[0]


def run_during_sync(action, sync):
    """Returns {"action": ..., "sync": ...}, each "ok" or the error it ended with."""
    assert not connection.in_atomic_block, "run_during_sync needs django_db(transaction=True)"
    outcomes = {}

    def record(name, work):
        try:
            work()
            outcomes[name] = "ok"
        except Exception as exc:  # The test compares it.
            outcomes[name] = f"{type(exc).__name__}: {exc}"

    if connection.vendor != "postgresql":
        record("sync", sync)
        record("action", action)
        return outcomes

    sync_holds_its_locks, let_sync_go_on, action_started = (threading.Event() for _ in range(3))
    action_pid = []
    move_rows = provisional_rows._carry_member_work

    def paused(pairs):
        sync_holds_its_locks.set()
        assert let_sync_go_on.wait(WAIT_SECONDS), "the sync was never let go on"
        return move_rows(pairs)

    def run(name, work):
        try:
            record(name, work)
        finally:
            connections.close_all()

    def act():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            action_pid.append(cursor.fetchone()[0])
        action_started.set()
        action()

    syncing = threading.Thread(target=run, args=("sync", sync))
    acting = threading.Thread(target=run, args=("action", act))
    with patch.object(provisional_rows, "_carry_member_work", paused):
        syncing.start()
        try:
            assert sync_holds_its_locks.wait(WAIT_SECONDS), f"the sync replaced no row: {outcomes}"
            acting.start()
            assert action_started.wait(WAIT_SECONDS), f"the action never started: {outcomes}"
            deadline = monotonic() + WAIT_SECONDS
            while acting.is_alive() and not _blocked(action_pid[0]):
                assert monotonic() < deadline, "the action neither finished nor waited for the sync"
                sleep(0.02)
        finally:
            let_sync_go_on.set()
            for thread in (syncing, acting):
                if thread.ident is not None:
                    thread.join(WAIT_SECONDS)
    assert not syncing.is_alive() and not acting.is_alive()
    return outcomes
