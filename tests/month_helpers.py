"""Calendar shifts used to check production month boundaries."""

from datetime import date

from finance.months import add_months, month_end


def add_months_clamped(value: date, months: int) -> date:
    """Shift by calendar months, keeping the day up to the target month end."""
    target = add_months(value, months)
    return target.replace(day=min(value.day, month_end(target).day))
