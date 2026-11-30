"""Source-model fallback for BusyBox's combined calendar-day matching.

Port of miscutils/crond.c FixDayDow and flag_starting_jobs' month/day predicate.
Input is the REAL parser's raw bitmaps, including DOM bit 0. This tests the
post-parse join but is weaker than executing crond under an accelerated clock.
"""

from datetime import date, timedelta


def busybox_dates(masks, year):
    days, weekdays = masks[2], masks[4]
    days_used = "0" in days
    weekdays_used = "0" in weekdays
    if days_used != weekdays_used:
        if weekdays_used:
            days = "0" * 32
        else:
            weekdays = "0" * 7

    matched = []
    day = date(year, 1, 1)
    while day.year == year:
        weekday = (day.weekday() + 1) % 7
        if masks[3][day.month - 1] == "1" and (days[day.day] == "1" or weekdays[weekday] == "1"):
            matched.append(day.isoformat())
        day += timedelta(days=1)
    return matched
