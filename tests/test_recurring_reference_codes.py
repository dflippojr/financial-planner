"""Merchants whose descriptions carry a changing reference code (#925). Synthetic data only."""

import pytest

from finance.models import RecurringSeries
from finance.recurring_services import merchant_key, refresh_recurring_series
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person

AMOUNT = -1099
CODES = (
    "P3A1F2C9", "K7Q2M4X8", "9B4D1E6A", "ZT58R3W1", "A1234567", "QWERTY42", "4F7H2J9L", "X9Y8Z7W6",
    "B2C3D4E5", "7M1N5P3R", "LMNOP9Q1", "2G8S6T4V",
)


def setup_member():
    owner = make_person("owner")
    make_household(owner)
    return owner, make_account(owner)


def charge_monthly(owner, account, descriptions, **kwargs):
    """One charge of the same amount on the same day of each month, one per description."""
    rows = add_monthly_charges(owner, account, amount_minor=AMOUNT, count=len(descriptions), **kwargs)
    for row, description in zip(rows, descriptions, strict=True):
        type(row).objects.filter(pk=row.pk).update(description=description)
        row.description = description
    return rows


@pytest.mark.django_db
def test_charges_that_differ_only_in_a_mixed_code_give_one_key_and_one_series():
    owner, account = setup_member()
    rows = charge_monthly(owner, account, [f"SYNTHSTREAM {code}" for code in CODES])

    assert {merchant_key(row.description) for row in rows} == {"synthstream"}
    refresh_recurring_series(owner)

    series = RecurringSeries.objects.get(person=owner)
    assert (series.merchant_key, series.cadence, series.status) == ("synthstream", "monthly", "suggested")
    assert series.typical_amount_minor == AMOUNT
    assert set(series.members.values_list("transaction_id", flat=True)) == {row.pk for row in rows}
