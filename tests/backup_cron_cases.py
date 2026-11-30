"""Independent backup/BusyBox contract cases, shared by pytest and Docker smoke.

No application or test-framework imports: the production backup image can run
the same grid with its stdlib Python and actual BusyBox binary.
"""

from typing import NamedTuple


FIELDS = (
    ("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31),
    ("month", 1, 12), ("day of week", 0, 6),
)


class CronCase(NamedTuple):
    name: str
    expression: str
    accepted: bool
    field: str | None
    masks: tuple[str, ...] | None


def masks_for(values):
    # BusyBox stores day-of-month in a 32-bit array (index 0 is unused when
    # matching dates) and months at indices 0-11. Wildcard DOM includes bit 0.
    return tuple(
        "".join("1" if value in selected else "0" for value in domain)
        for selected, domain in zip(values, (range(60), range(24), range(32), range(1, 13), range(7)), strict=True)
    )


WILDCARDS = (set(range(60)), set(range(24)), set(range(32)), set(range(1, 13)), set(range(7)))
SENTINEL = "17 13 29 11 4"
SENTINEL_MASKS = masks_for(({17}, {13}, {29}, {11}, {4}))


def _cases():
    for index, (field, minimum, maximum) in enumerate(FIELDS):
        full = set(range(minimum, maximum + 1))
        width = maximum - minimum + 1
        patterns = (
            ("wildcard", "*", WILDCARDS[index]),
            ("minimum", str(minimum), {minimum}),
            ("maximum", str(maximum), {maximum}),
            ("range", f"{minimum}-{maximum}", full),
            ("single-value-range", f"{minimum}-{minimum}", {minimum}),
            ("wildcard-step", "*/2", set(sorted(WILDCARDS[index])[::2])),
            ("range-step", f"{minimum}-{maximum}/2", set(range(minimum, maximum + 1, 2))),
            ("two-digit-value", f"{minimum:02d}", {minimum}),
            ("unit-step", "*/1", WILDCARDS[index]),
            ("maximum-wildcard-step", f"*/{width}", set(sorted(WILDCARDS[index])[::width])),
            ("maximum-range-step", f"{minimum}-{maximum}/{width}", {minimum}),
            ("step-above-field-width", f"*/{width + 1}", None),
            ("range-step-above-field-width", f"{minimum}-{maximum}/{width + 1}", None),
            ("list-step-above-field-width", f"{minimum},*/{width + 1}", None),
            ("signed-int-overflow-step", "*/2147483648", None),
            ("unsigned-int-wrap-step", "*/4294967297", None),
            ("range-int-overflow-step", f"{minimum}-{maximum}/2147483648", None),
            ("range-int-wrap-step", f"{minimum}-{maximum}/4294967297", None),
            ("long-digit-step", "*/" + "9" * 128, None),
            ("long-digit-value", "9" * 128, None),
            ("long-zero-padded-value", "0" * 128 + str(minimum), None),
            ("three-digit-value", f"{minimum:03d}", None),
            ("three-digit-range-start", f"{minimum:03d}-{maximum}", None),
            ("three-digit-range-end", f"{minimum}-{maximum:03d}", None),
            ("three-digit-step", "*/002", None),
            ("list", f"{minimum},{maximum}", {minimum, maximum}),
            ("list-with-step", f"{minimum}-{maximum}/2,{maximum}", set(range(minimum, maximum + 1, 2)) | {maximum}),
            ("bare-number-step", f"{minimum}/2", None),
            ("list-with-bare-step", f"{maximum},{minimum}/2", None),
            ("below-minimum", str(minimum - 1), None),
            ("above-maximum", str(maximum + 1), None),
            ("range-end-outside", f"{minimum}-{maximum + 1}", None),
            ("range-start-outside", f"{maximum + 1}-{maximum + 1}", None),
            ("stepped-range-outside", f"{minimum}-{maximum + 1}/2", None),
            ("list-outside", f"{minimum},{maximum + 1}", None),
            ("backwards", f"{maximum}-{minimum}", None),
            ("zero-step", "*/0", None),
            ("negative-step", "*/-1", None),
            ("name", "MON", None),
            ("empty-list-item", f"{minimum},,{maximum}", None),
            ("trailing-comma", f"{minimum},", None),
            ("missing-step", "*/", None),
            ("two-slashes", "*/2/3", None),
            ("decimal", "1.5", None),
        )
        for label, text, selected in patterns:
            if index in (2, 4) and "/" in text:
                selected = None
            fields = ["*"] * 5
            fields[index] = text
            values = list(WILDCARDS)
            if selected is not None:
                values[index] = selected
            yield CronCase(f"{field}-{label}", " ".join(fields), selected is not None, field,
                           masks_for(values) if selected is not None else None)
    yield CronCase("default-and-smoke", "30 3 * * *", True, None,
                   masks_for(({30}, {3}, *WILDCARDS[2:])))
    yield CronCase("rehearsal", "0 4 1 1 *", True, None, masks_for(({0}, {4}, {1}, {1}, WILDCARDS[4])))
    yield CronCase("minute-range-tens", "0-59/10 * * * *", True, None,
                   masks_for((set(range(0, 60, 10)), *WILDCARDS[1:])))
    yield CronCase("minute-wildcard-tens", "*/10 * * * *", True, None,
                   masks_for((set(range(0, 60, 10)), *WILDCARDS[1:])))
    yield CronCase("reported-weekday-seven", "30 3 * * 7", False, "day of week", None)
    yield CronCase("reported-minute-step", "5/10 * * * *", False, "minute", None)
    yield CronCase("reported-dom-step-31", "30 3 */31 * *", False, "day of month", None)
    for label, expression in (
        ("restricted-dom-full-week-range", "30 3 1 * 0-6"),
        ("restricted-dom-full-week-list", "30 3 1 * 0,1,2,3,4,5,6"),
        ("dom-list-full-week-list", "30 3 1,15 * 0,1,2,3,4,5,6"),
        ("restricted-dom-restricted-dow", "30 3 1 * 1"),
        ("full-dom-restricted-dow", "30 3 1-31 * 1"),
        ("full-dom-full-dow", "30 3 1-31 * 0-6"),
        ("combined-stepped-example", "*/15 0-23/2 1,15 */3 1-5"),
        ("dom-wildcard-list-restricted-dow", "30 3 *,1 * 1"),
        ("restricted-dom-dow-wildcard-list", "30 3 1 * *,1"),
    ):
        yield CronCase(label, expression, False, "day of month", None)
    yield CronCase("verifier-literal-weekday-wildcard", "30 3 1 * *", True, None,
                   masks_for(({30}, {3}, {1}, WILDCARDS[3], WILDCARDS[4])))
    for index in (2, 4):
        field, minimum, maximum = FIELDS[index]
        for label, text in (
            ("range-unit-step", f"{minimum}-{maximum}/1"),
            ("list-wildcard-step", f"{minimum},*/2"),
            ("list-unit-step", f"{minimum},{minimum}-{maximum}/1"),
        ):
            fields = ["*"] * 5
            fields[index] = text
            yield CronCase(f"{field}-{label}", " ".join(fields), False, field, None)
    for label, separator in (("space", " "), ("tab", "\t"), ("mixed", " \t "), ("nbsp", "\u00a0"), ("em-space", "\u2003")):
        accepted = label in ("space", "tab", "mixed")
        yield CronCase(f"separator-{label}", separator.join(("30", "3", "*", "*", "*")), accepted, None,
                       masks_for(({30}, {3}, *WILDCARDS[2:])) if accepted else None)


CASES = tuple(_cases())
