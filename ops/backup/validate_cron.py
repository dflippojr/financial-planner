"""Validate BACKUP_CRON before installing it, using only Python's standard library.

Accept forms where BusyBox and standard cron agree. Shared rules and intentional
differences are tested separately; Docker smoke compares the allowed grid's
BusyBox bitmaps directly with the production SimpleFIN parser's masks.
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
    # BusyBox splits only on space/tab. Keep other characters in their field
    # so the refusal names its position, including embedded line breaks.
    fields = re.split(r"[ \t]+", expression.strip(" \t"))
    if len(fields) != 5:
        raise ValueError("BACKUP_CRON must be one five-field cron schedule")
    for text, (name, minimum, maximum) in zip(fields, _FIELDS, strict=True):
        try:
            if any(not " " <= character <= "~" for character in text):
                raise ValueError("use printable ASCII characters and ASCII space/tab separators only")
            if name in ("day of month", "day of week") and "/" in text:
                raise ValueError("steps are not supported in day-of-month or day-of-week fields")
            for part in text.split(","):
                _validate_part(part, minimum, maximum)
        except ValueError as error:
            raise ValueError(f"BACKUP_CRON has an invalid {name} field {text!r}: {error}") from None
    if fields[2] != "*" and fields[4] != "*":
        raise ValueError("BACKUP_CRON day of month and day of week fields require at least one literal '*'")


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
