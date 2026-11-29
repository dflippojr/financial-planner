"""Test adapters for the production cron parser and scheduler."""

from datetime import datetime

from finance.simplefin_schedule import _date_matches, next_scheduled_sync, parse_five_field_cron, seconds_until


def cron_matches(expression: str, when: datetime) -> bool:
    schedule = parse_five_field_cron(expression)
    return when.minute in schedule.minutes and when.hour in schedule.hours and _date_matches(schedule, when)


def schedule_after_sync(expression: str, last_due, now):
    """Next run after a sync that was due at last_due, given the current time.

    Uses the scheduled due time, not 'now plus a minute of sleep', so a sync
    that ends after a minute boundary still runs that next minute. If that
    time is already due, wait is 0.
    """
    due = next_scheduled_sync(expression, last_due)
    return due, seconds_until(due, now)
