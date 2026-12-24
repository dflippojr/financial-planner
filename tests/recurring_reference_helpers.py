"""Synthetic charges whose descriptions carry a changing reference code (#925)."""

from importlib import import_module

from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person

AMOUNT = -1099
CODES = (
    "P3A1F2C9", "K7Q2M4X8", "9B4D1E6A", "ZT58R3W1", "A1234567", "QWERTY42", "4F7H2J9L", "X9Y8Z7W6",
    "B2C3D4E5", "7M1N5P3R", "LMNOP9Q1", "2G8S6T4V",
)

# The key as it was before #925: 0101 froze it, long before the change.
key_with_codes = import_module("finance.migrations.0101_remove_confirmed_series_without_charges")._merchant_key


def setup_member():
    owner = make_person("owner")
    make_household(owner)
    return owner, make_account(owner)


def charge_monthly(owner, account, descriptions, *, amount_minor=AMOUNT, **kwargs):
    """One charge of the same amount on the same day of each month, one per description."""
    rows = add_monthly_charges(owner, account, amount_minor=amount_minor, count=len(descriptions), **kwargs)
    for row, description in zip(rows, descriptions, strict=True):
        row.description = description
        row.save(update_fields=("description",))
    return rows


def held(series):
    return set(series.members.values_list("transaction_id", flat=True))
