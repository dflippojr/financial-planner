"""Exact decimal-money oracle for export assertions."""

from decimal import Decimal


def minor_from_decimal_string(value: str) -> int:
    return int((Decimal(value) * Decimal(100)).quantize(Decimal("1")))
