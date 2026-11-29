"""Validate BACKUP_CRON before installing it, using only Python's standard library.

Accept only the numeric forms BusyBox crond interprets without the SimpleFIN
parser's extensions. Shared rules and intentional differences are tested
separately; Docker smoke checks the allowed grid against crond's own parser.
"""

import re
import sys


_FIELDS = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of month", 1, 31),
    ("month", 1, 12),
    ("day of week", 0, 6),
)
# A step may follow only '*' or an explicit range, never a bare number.
# One numeric rule for values, both range ends and steps, before int conversion.
_NUMBER = r"[0-9]{1,2}"
_PART = re.compile(rf"(?:(\*)(?:/({_NUMBER}))?|({_NUMBER})-({_NUMBER})(?:/({_NUMBER}))?|({_NUMBER}))")


def _validate_part(part, minimum, maximum):
    match = _PART.fullmatch(part)
    if match is None:
        raise ValueError("use one- or two-digit ASCII numbers, *, ranges, comma lists, and steps only on * or an explicit range")
    wildcard, wildcard_step, start_text, end_text, range_step, number = match.groups()
    step_text = wildcard_step if wildcard else range_step
    width = maximum - minimum + 1
    if step_text is not None and not 1 <= int(step_text) <= width:
        raise ValueError(f"step must be between 1 and {width}")
    if wildcard:
        start, end = minimum, maximum
    else:
        start = int(number if number is not None else start_text)
        end = int(end_text) if end_text is not None else start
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
