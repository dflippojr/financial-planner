"""Emit actual parse_five_field_cron masks from the built background image.

The backup image has no Django. Docker smoke runs this reference generator in
the app's image and mounts its JSON into the backup parser contract instead.
"""

import json
import sys
from datetime import date, timedelta

sys.path.insert(0, "/app")
from finance.simplefin_schedule import _date_matches, parse_five_field_cron  # noqa: E402 - installed app-image module


REFERENCE_YEAR = 2028  # Full leap year exercises February 29 as well as every weekday.


def standard_masks(expression):
    schedule = parse_five_field_cron(expression)
    return tuple(
        "".join("1" if value in selected else "0" for value in domain)
        for selected, domain in zip(
            schedule[:5], (range(60), range(24), range(1, 32), range(1, 13), range(7)), strict=True,
        )
    )


def standard_dates(expression, year=REFERENCE_YEAR):
    schedule = parse_five_field_cron(expression)
    matched = []
    day = date(year, 1, 1)
    while day.year == year:
        if _date_matches(schedule, day):
            matched.append(day.isoformat())
        day += timedelta(days=1)
    return matched


if __name__ == "__main__":
    from backup_cron_cases import CASES

    json.dump({
        "year": REFERENCE_YEAR,
        "cases": {
            case.name: {"masks": standard_masks(case.expression), "dates": standard_dates(case.expression)}
            for case in CASES if case.accepted
        },
    }, sys.stdout)
    print()
