"""Validate BACKUP_CRON before installing it, using only Python's standard library.

Keep the numeric field rules in agreement with finance.simplefin_schedule;
tests/test_deployment.py checks both parsers against the same contract grid.
"""

import re
import sys


_FIELDS = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of month", 1, 31),
    ("month", 1, 12),
    ("day of week", 0, 7),
)
_PART = re.compile(r"(?:\*|(\d+)(?:-(\d+))?)(?:/(\d+))?")


def _validate_part(part, minimum, maximum):
    match = _PART.fullmatch(part)
    if match is None:
        raise ValueError("use numbers only, *, ranges, steps and comma lists")
    start_text, end_text, step_text = match.groups()
    if step_text is not None and int(step_text) < 1:
        raise ValueError("step must be at least 1")
    if start_text is None:
        start, end = minimum, maximum
    else:
        start = int(start_text)
        end = int(end_text) if end_text is not None else (maximum if step_text is not None else start)
    if not (minimum <= start <= maximum and minimum <= end <= maximum):
        raise ValueError(f"value outside {minimum}-{maximum}")
    if start > end:
        raise ValueError("range runs backwards")


def validate_cron(expression):
    if expression.splitlines() != [expression]:
        raise ValueError("BACKUP_CRON must be one five-field cron schedule")
    # BusyBox splits only on space/tab. Reject other characters before Python's
    # whitespace and digit handling can accept text crond would interpret differently.
    if any(character != "\t" and not " " <= character <= "~" for character in expression):
        raise ValueError("BACKUP_CRON must use printable ASCII characters and ASCII space/tab separators only")
    fields = re.split(r"[ \t]+", expression.strip(" \t"))
    if len(fields) != 5:
        raise ValueError("BACKUP_CRON must be one five-field cron schedule")
    for text, (name, minimum, maximum) in zip(fields, _FIELDS, strict=True):
        try:
            for part in text.split(","):
                _validate_part(part, minimum, maximum)
        except ValueError as error:
            raise ValueError(f"BACKUP_CRON has an invalid {name} field {text!r}: {error}") from None


def main(argv):
    if len(argv) != 2:
        print("Usage: validate_cron.py BACKUP_CRON", file=sys.stderr)
        return 2
    try:
        validate_cron(argv[1])
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
