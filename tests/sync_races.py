"""Run an action against a SimpleFIN sync that is replacing a provisional row, stopping one of the two halfway.

`run_during_sync`: the sync stops just before it moves the rows tied to the retired row, holding
its locks. The action starts and runs until it finishes or PostgreSQL reports
it waiting for the sync; then the sync goes on. An action that waits while it
holds a row the sync still has to move ends in a deadlock, every time.

`run_sync_during` is the other way round (#1047): the action stops between
reading the row and writing about it, and the sync runs until it finishes or
waits for the action.

SQLite has no row locks, so there the one that waits runs right after the
other: the order the locks give on PostgreSQL, with the same result to check.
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


def _recorder(outcomes):
    def record(name, work):
        try:
            work()
            outcomes[name] = "ok"
        except Exception as exc:  # The test compares it.
            outcomes[name] = f"{type(exc).__name__}: {exc}"

    return record


def _race(stopped, late, *, module, function):
    """Start `stopped`, hold it as it enters `module.function`, run `late` until it ends or waits, then let both go on.

    `stopped` and `late` are (name, work) pairs. Only the first call in the
    thread of `stopped` is held: the other one may use the same function.
    """
    assert not connection.in_atomic_block, "a race needs django_db(transaction=True)"
    outcomes = {}
    record = _recorder(outcomes)
    is_held, go_on, late_started = (threading.Event() for _ in range(3))
    late_pid = []
    real = getattr(module, function)

    def paused(*args, **kwargs):
        if threading.current_thread() is first and not is_held.is_set():
            is_held.set()
            assert go_on.wait(WAIT_SECONDS), f"{stopped[0]} was never let go on"
        return real(*args, **kwargs)

    def run(name, work):
        try:
            record(name, work)
        finally:
            connections.close_all()

    def run_late():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            late_pid.append(cursor.fetchone()[0])
        late_started.set()
        late[1]()

    first = threading.Thread(target=run, args=stopped)
    second = threading.Thread(target=run, args=(late[0], run_late))
    with patch.object(module, function, paused):
        first.start()
        try:
            assert is_held.wait(WAIT_SECONDS), f"{stopped[0]} never reached {function}: {outcomes}"
            second.start()
            assert late_started.wait(WAIT_SECONDS), f"{late[0]} never started: {outcomes}"
            deadline = monotonic() + WAIT_SECONDS
            while second.is_alive() and not _blocked(late_pid[0]):
                assert monotonic() < deadline, f"{late[0]} neither finished nor waited for {stopped[0]}"
                sleep(0.02)
        finally:
            go_on.set()
            for thread in (first, second):
                if thread.ident is not None:
                    thread.join(WAIT_SECONDS)
    assert not first.is_alive() and not second.is_alive()
    return outcomes


def _one_after_the_other(*steps):
    outcomes = {}
    for name, work in steps:
        _recorder(outcomes)(name, work)
    return outcomes


def run_during_sync(action, sync, *, module=provisional_rows, pause_at="_carry_member_work"):
    """Run `action` while `sync` is held at `module.pause_at`, by default just before it moves the rows.

    Returns {"action": ..., "sync": ...}, each "ok" or the error it ended with.
    """
    stopped, late = ("sync", sync), ("action", action)
    if connection.vendor != "postgresql":
        return _one_after_the_other(stopped, late)
    return _race(stopped, late, module=module, function=pause_at)


def run_sync_during(action, sync, *, module, pause_at):
    """Run `sync` while `action` is held at `module.pause_at`; returns what run_during_sync returns."""
    stopped, late = ("action", action), ("sync", sync)
    if connection.vendor != "postgresql":
        return _one_after_the_other(stopped, late)
    return _race(stopped, late, module=module, function=pause_at)
