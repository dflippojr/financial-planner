"""Detection gives the same bills whatever ids the charges have (#1050).

A sync that replaces file rows gives the same purchases new ids, so a tie
decided by id moved charges between suggested bills. Synthetic data only.
"""

from datetime import date, timedelta
from itertools import islice, permutations
from random import Random
from types import SimpleNamespace

import pytest

from finance.models import RecurringSeries, Transaction
from finance.recurring_services import (
    detect_recurring_series_with_skips,
    refresh_recurring_series,
    typical_amount_minor_from,
)
from tests.test_recurring import make_account, make_person, make_transaction

SHOP = "SYN SHOP"


def _charge(month, day, amount_minor, description=SHOP, currency="USD"):
    return (date(2026, month, day), -amount_minor, description, currency)


# As the issue states them, and with the two prices closer together in some months.
AS_REPORTED = [_charge(month, 5, 4000) for month in range(4, 9)] + [_charge(month, 20, 15000) for month in (5, 6, 8)]
CLOSER_DAYS = [
    *(_charge(month, day, 4000) for month, day in ((4, 13), (5, 13), (6, 17), (7, 16), (8, 17))),
    *(_charge(month, day, 15000) for month, day in ((5, 13), (6, 11), (8, 11))),
]


def _detected(charges, ids):
    """The bills found among charges with these ids: cadence, usual amount, and each charge's date and amount."""
    rows = [
        SimpleNamespace(pk=pk, transaction_date=day, amount_minor=amount, description=description, currency=currency)
        for pk, (day, amount, description, currency) in zip(ids, charges, strict=True)
    ]
    # As candidate_transactions reads them.
    rows.sort(key=lambda row: (row.transaction_date, row.pk))
    by_pk = {row.pk: row for row in rows}
    detected, _skipped = detect_recurring_series_with_skips(rows)
    return [
        (
            series.merchant_key,
            series.cadence,
            series.status,
            series.typical_amount_minor,
            series.currency,
            series.reasons,
            [(by_pk[pk].transaction_date, by_pk[pk].amount_minor) for pk in series.transaction_ids],
        )
        for series in detected
    ]


def test_the_order_of_ids_does_not_move_a_month_out_of_a_suggested_bill():
    in_file_order = _detected(CLOSER_DAYS, [1, 2, 5, 6, 8, 3, 4, 7])
    after_a_sync = _detected(CLOSER_DAYS, [7, 2, 6, 5, 8, 1, 3, 4])

    assert after_a_sync == in_file_order


@pytest.mark.parametrize("charges", [AS_REPORTED, CLOSER_DAYS], ids=["as_reported", "closer_days"])
def test_every_order_of_ids_gives_the_same_bills(charges):
    # Every 41st of the 40320 orders: about a thousand, spread over all of them.
    orders = islice(permutations(range(1, len(charges) + 1)), 0, None, 41)
    expected = _detected(charges, next(orders))
    assert expected

    assert all(_detected(charges, ids) == expected for ids in orders)


def _history(rng):
    """One to three streams of a merchant's charges with missed months, a few days' drift and some twins."""
    charges = []
    for description in rng.sample([SHOP, "SYN GYM"], rng.randint(1, 2)):
        for _stream in range(rng.randint(1, 3)):
            amount, day, currency = rng.choice([4000, 4100, 5000, 6000, 15000]), rng.randint(1, 28), "USD"
            if rng.random() < 0.1:
                currency = "EUR"
            step = rng.choice([14, 30, 30, 30])
            start = date(2026, 4, 1) + timedelta(days=day)
            for index in range(6):
                if rng.random() < 0.75:
                    when = start + timedelta(days=index * step + rng.randint(-2, 2))
                    charges += [(when, -amount, description, currency)] * (2 if rng.random() < 0.1 else 1)
    return charges


@pytest.mark.parametrize("seed", range(4))
def test_shuffled_ids_give_the_same_bills_over_many_histories(seed):
    rng = Random(seed)
    differing = []
    found = 0
    for number in range(250):
        charges = _history(rng)
        ids = list(range(1, len(charges) + 1))
        expected = _detected(charges, ids)
        found += bool(expected)
        for _shuffle in range(4):
            rng.shuffle(ids)
            if _detected(charges, ids) != expected:
                differing.append(number)
                break

    assert found > 200, "the made-up histories hold too few bills to prove anything"
    assert differing == []


def test_the_usual_amount_does_not_depend_on_which_of_two_charges_on_a_day_has_the_lower_id():
    # Only the last three charges count, so one of the two on May 5 is left out.
    charges = [(5, 3000), (5, 5000), (6, 9000), (7, 2000)]

    def usual(ids):
        return typical_amount_minor_from(
            SimpleNamespace(pk=pk, transaction_date=date(2026, month, 5), amount_minor=-amount, currency="USD")
            for pk, (month, amount) in zip(ids, charges, strict=True)
        )

    assert usual([1, 2, 3, 4]) == usual([2, 1, 3, 4])


@pytest.mark.django_db
def test_a_refresh_stores_the_same_bills_after_rows_got_new_ids():
    def stored(order):
        owner = make_person(f"owner{order[0]}")
        account = make_account(owner, name="Synthetic Card")
        for index in order:
            day, amount, description, _currency = CLOSER_DAYS[index]
            make_transaction(owner, account, transaction_date=day, amount_minor=amount, description=description)
        refresh_recurring_series(owner)
        return sorted(
            (
                series.cadence,
                series.typical_amount_minor,
                sorted(
                    Transaction.objects.filter(recurring_memberships__series=series)
                    .values_list("transaction_date", "amount_minor")
                ),
            )
            for series in RecurringSeries.objects.filter(person=owner)
        )

    # Positions in CLOSER_DAYS in the order their rows are made: by date, and as after a sync.
    assert stored([5, 1, 6, 7, 3, 2, 0, 4]) == stored([0, 1, 5, 6, 2, 3, 7, 4])
