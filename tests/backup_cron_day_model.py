"""Source-model fallback for BusyBox's combined calendar-day matching.

Source: BusyBox 1.37.0.
FixDayDow: miscutils/crond.c:336-360; parser call: miscutils/crond.c:570.
flag_starting_jobs: miscutils/crond.c:889; predicate: miscutils/crond.c:910-914.
The orchestrator checked postgres:18-alpine on 2026-11-30: Alpine 3.24.2,
busybox 1.37.0-r31, with no aports crond patch. The image tag is not digest-pinned;
later pulls may contain newer BusyBox. These citations apply to 1.37.0.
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
