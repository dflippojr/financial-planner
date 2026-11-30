"""Emit actual parse_five_field_cron masks from the built background image.

The backup image has no Django. Docker smoke runs this reference generator in
the app's image and mounts its JSON into the backup parser contract instead.
"""

import json
import sys

sys.path.insert(0, "/app")
from finance.simplefin_schedule import parse_five_field_cron  # noqa: E402 - installed app-image module


def standard_masks(expression):
    schedule = parse_five_field_cron(expression)
    return tuple(
        "".join("1" if value in selected else "0" for value in domain)
        for selected, domain in zip(
            schedule[:5], (range(60), range(24), range(1, 32), range(1, 13), range(7)), strict=True,
        )
    )


if __name__ == "__main__":
    from backup_cron_cases import CASES

    json.dump({case.name: standard_masks(case.expression) for case in CASES if case.accepted}, sys.stdout)
    print()
