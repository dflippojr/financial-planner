"""Keep one failing step, member or household from stopping the rest of a scheduled pass.

Logs name the step, or the id of the member or household, and the error type only: a message could quote
financial values. Database-unavailable errors still propagate, so the
background process exits and Docker restarts it.
"""

from django.db import InterfaceError, OperationalError, connection, transaction


def database_unavailable(exc):
    """True for a lost connection; False for a deadlock or lock timeout on a live one.

    PostgreSQL reports both kinds as OperationalError, so probe the connection.
    """
    if isinstance(exc, InterfaceError):
        return True
    if not isinstance(exc, OperationalError):
        return False
    try:
        return not connection.is_usable()
    except Exception:  # No connection to probe.
        return True


class MemberFailures(Exception):
    """Some members or households failed; every other one's work was done and kept."""

    def __init__(self, label, count, unit="member"):
        super().__init__(f"{label} failed for {count} {unit}(s)")


def for_each_member(people, work, *, label, logger):
    """Run work(person) for each person in its own transaction and return the results.

    A failure rolls back only that member's work and the loop moves on. After
    every member has run, raises MemberFailures if any failed, so the caller
    can record the run as failed.
    """
    return _for_each(((f"member {person.pk}", person) for person in people), work, label=label, logger=logger)


def for_each_household(groups, work, *, label, logger):
    """for_each_member for work done per household: groups maps (kind, id), the kind "household" or "member", to its work item."""
    items = ((f"{kind} {pk}", item) for (kind, pk), item in groups.items())
    return _for_each(items, work, label=label, logger=logger, unit="household")


def _for_each(items, work, *, label, logger, unit="member"):
    results = []
    failures = 0
    for name, item in items:
        try:
            with transaction.atomic():
                results.append(work(item))
        except Exception as exc:  # The pass must reach every one.
            if database_unavailable(exc):
                raise
            failures += 1
            logger.error("%s for %s failed (%s).", label, name, type(exc).__name__)
    if failures:
        raise MemberFailures(label, failures, unit)
    return results


def run_step(name, function, *, failed, logger):
    """Run one step of a pass; on failure log it, add its name to failed and return None."""
    try:
        return function()
    except Exception as exc:  # Later steps must still run.
        if database_unavailable(exc):
            raise
        logger.error("Daily alert pass step %s failed (%s).", name, type(exc).__name__)
        failed.append(name)
        return None
