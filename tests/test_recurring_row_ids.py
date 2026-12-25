"""Detection gives the same bills whatever ids the charges have (#1050).

A sync that replaces file rows gives the same purchases new ids, so a tie
decided by id moved charges between suggested bills. Synthetic data only.
"""

from datetime import date, timedelta
from itertools import islice, permutations
from random import Random
from types import SimpleNamespace

import pytest
from django.utils import timezone

from finance.models import Account, RecurringSeries, Transaction
from finance.recurring_services import (
    _inputs_signature,
    detect_recurring_series_with_skips,
    refresh_recurring_series,
    typical_amount_minor_from,
)
from tests.test_recurring import make_account, make_household, make_person, make_transaction

SHOP = "SYN SHOP"


def _charge(month, day, amount_minor, description=SHOP, currency="USD", account=1):
    return (date(2026, month, day), -amount_minor, description, currency, account)


# As the issue states them, and with the two prices closer together in some months.
AS_REPORTED = [_charge(month, 5, 4000) for month in range(4, 9)] + [_charge(month, 20, 15000) for month in (5, 6, 8)]
CLOSER_DAYS = [
    *(_charge(month, day, 4000) for month, day in ((4, 13), (5, 13), (6, 17), (7, 16), (8, 17))),
    *(_charge(month, day, 15000) for month, day in ((5, 13), (6, 11), (8, 11))),
]
# Two members of one gym pay the same fee on the same day, each from another account.
TWO_ACCOUNTS = [_charge(month, 5, 1500, "SYN GYM", account=account) for account in (1, 2) for month in range(4, 8)]
# Two memberships on one card, told apart only by the reference code merchant_key drops.
TWO_CODES = [_charge(month, 5, 1500, f"SYN GYM {code}") for code in ("ANN1234", "BEN5678") for month in range(4, 8)]


def _detected(charges, ids):
    """The bills found among charges with these ids: cadence, usual amount, name, and all of each charge but its id."""
    rows = [
        SimpleNamespace(
            pk=pk, transaction_date=day, amount_minor=amount, description=description, currency=currency, account_id=account
        )
        for pk, (day, amount, description, currency, account) in zip(ids, charges, strict=True)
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
            series.display_name,
            [
                (row.transaction_date, row.amount_minor, row.account_id, row.description)
                for row in (by_pk[pk] for pk in series.transaction_ids)
            ],
        )
        for series in detected
    ]


def test_the_order_of_ids_does_not_move_a_month_out_of_a_suggested_bill():
    in_file_order = _detected(CLOSER_DAYS, [1, 2, 5, 6, 8, 3, 4, 7])
    after_a_sync = _detected(CLOSER_DAYS, [7, 2, 6, 5, 8, 1, 3, 4])

    assert after_a_sync == in_file_order


def test_a_charge_with_a_new_id_stays_in_the_bill_of_its_own_account():
    # The first account's July row is the one a sync replaced.
    bills = _detected(TWO_ACCOUNTS, [1, 3, 5, 9, 2, 4, 6, 8])

    assert [[account for _day, _amount, account, _text in bill[-1]] for bill in bills] == [[1] * 4, [2] * 4]


def test_a_charge_with_a_new_id_stays_with_the_charges_of_its_own_reference_code():
    # April and May of the first membership are the rows a sync replaced.
    bills = _detected(TWO_CODES, [9, 10, 5, 7, 2, 4, 6, 8])

    assert [{text for _day, _amount, _account, text in bill[-1]} for bill in bills] == [
        {"SYN GYM ANN1234"}, {"SYN GYM BEN5678"},
    ]


@pytest.mark.parametrize(
    "charges",
    [AS_REPORTED, CLOSER_DAYS, TWO_ACCOUNTS, TWO_CODES],
    ids=["as_reported", "closer_days", "two_accounts", "two_codes"],
)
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
            account = rng.randint(1, 2)
            text = description + rng.choice(["", " ANN1234", " BEN5678"])
            for index in range(6):
                if rng.random() < 0.75:
                    when = start + timedelta(days=index * step + rng.randint(-2, 2))
                    charges.append((when, -amount, text, currency, account))
                    if rng.random() < 0.1:
                        charges.append((when, -amount, f"{description} CAT9012", currency, rng.randint(1, 2)))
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
            SimpleNamespace(
                pk=pk, transaction_date=date(2026, month, 5), amount_minor=-amount, currency="USD", account_id=1,
                description=SHOP,
            )
            for pk, (month, amount) in zip(ids, charges, strict=True)
        )

    assert usual([1, 2, 3, 4]) == usual([2, 1, 3, 4])


@pytest.mark.django_db
def test_a_refresh_stores_the_same_bills_after_rows_got_new_ids():
    def stored(order):
        owner = make_person(f"owner{order[0]}")
        account = make_account(owner, name="Synthetic Card")
        for index in order:
            day, amount, description, _currency, _account = CLOSER_DAYS[index]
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


@pytest.mark.django_db
def test_a_replaced_row_does_not_mix_two_members_bills():
    owner, partner = make_person("owner"), make_person("partner")
    shared = make_account(partner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD,
                          household=make_household(owner, partner), share_mode=Account.ShareMode.CO_OWNED)
    accounts = [make_account(owner, name="Synthetic Own"), shared]
    rows = [
        make_transaction(owner, account, transaction_date=date(2026, month, 5), amount_minor=-1500, description="SYN GYM")
        for month in range(4, 8) for account in accounts
    ]

    def accounts_per_bill():
        refresh_recurring_series(owner)
        return sorted(
            sorted(series.members.values_list("transaction__account_id", flat=True))
            for series in RecurringSeries.objects.filter(person=owner)
        )

    unmixed = sorted([account.pk] * 4 for account in accounts)
    assert accounts_per_bill() == unmixed
    # July on the first account, as a sync does: the same charge under a new id.
    replaced = rows[6]
    make_transaction(owner, accounts[0], transaction_date=replaced.transaction_date, amount_minor=-1500, description="SYN GYM")
    Transaction.objects.filter(pk=replaced.pk).update(status=Transaction.Status.ARCHIVED, archived_at=timezone.now())
    RecurringSeries.objects.filter(person=owner).delete()

    assert accounts_per_bill() == unmixed


@pytest.mark.django_db
def test_a_charge_that_changes_account_is_detected_again():
    owner = make_person("owner")
    row = make_transaction(owner, make_account(owner, name="Synthetic First"), description="SYN GYM")
    before = _inputs_signature(owner)

    Transaction.objects.filter(pk=row.pk).update(account=make_account(owner, name="Synthetic Second"))

    assert _inputs_signature(owner) != before
