"""A planned expense that has not posted stays in the expected balance for its late days (#1069).

Synthetic data only.
"""

from datetime import date, timedelta

import pytest
from django.utils import timezone

from finance.bills_calendar import build_month, first_below_in_next_days, save_calendar_settings
from finance.models import PlannedItem, Transaction
from tests.test_bills_calendar import add_snapshot, make_account, make_household, make_person, make_transaction

DUE = date(2026, 10, 12)
Cadence = PlannedItem.Cadence


def _item(owner, *, name="Synthetic Rent", amount_minor=90_000, start=DUE, cadence=Cadence.MONTHLY,
          kind=PlannedItem.Kind.EXPENSE, end=None):
    return PlannedItem.objects.create(
        owner=owner, name=name, kind=kind, amount_minor=amount_minor, start_date=start, end_date=end, cadence=cadence,
    )


@pytest.fixture
def money(db):
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    add_snapshot(checking, date(2026, 10, 1), 100_000)
    save_calendar_settings(owner, account_ids=[checking.pk], threshold_minor=50_000)
    return owner, checking


def _day(owner, checking, today):
    """Today's balance and expected names, with the names of the next 7 days' list for today."""
    calendar = build_month(
        owner, year=today.year, month=today.month, today=today, account_ids=[checking.pk], threshold_minor=50_000
    )
    row = next(row for row in calendar.days if row.date == today)
    names = [item.name for item in row.items]
    assert [entry.item.name for entry in calendar.upcoming if entry.date == today] == names
    return row.balance_minor, names


def test_a_planned_expense_a_day_late_stays_in_the_forecast(money):
    owner, checking = money
    _item(owner)

    for today in (DUE, DUE + timedelta(days=1)):
        assert first_below_in_next_days(owner, today=today) == today
        assert _day(owner, checking, today) == (10_000, ["Synthetic Rent"])


@pytest.mark.parametrize("cadence, days", [
    (Cadence.WEEKLY, 3), (Cadence.BIWEEKLY, 3), (Cadence.MONTHLY, 3), (Cadence.QUARTERLY, 4), (Cadence.ANNUAL, 5),
    (Cadence.ONE_TIME, 5),
])
def test_it_counts_for_as_many_days_as_a_series_of_its_cadence(money, cadence, days):
    owner, checking = money
    _item(owner, cadence=cadence)

    last, missed = DUE + timedelta(days=days), DUE + timedelta(days=days + 1)
    assert _day(owner, checking, last) == (10_000, ["Synthetic Rent"])
    assert first_below_in_next_days(owner, today=last) == last
    assert _day(owner, checking, missed) == (100_000, [])


@pytest.mark.parametrize("posted", [DUE, DUE + timedelta(days=1), DUE + timedelta(days=2)])
def test_it_stops_counting_once_the_same_amount_has_posted(money, posted):
    owner, checking = money
    _item(owner)
    make_transaction(owner, checking, transaction_date=posted, amount_minor=-90_000, description="Synthetic landlord")

    # Counted once, as the posted payment, and no longer listed as expected.
    assert _day(owner, checking, DUE + timedelta(days=2)) == (10_000, [])


@pytest.mark.parametrize("change", ["before the due date", "another amount", "income", "another account", "archived"])
def test_an_outflow_that_is_not_the_payment_leaves_it_counted(money, change):
    owner, checking = money
    _item(owner)
    account = make_account(owner, name="Synthetic Other") if change == "another account" else checking
    amount = {"another amount": -90_001, "income": 90_000}.get(change, -90_000)
    row = make_transaction(
        owner, account, amount_minor=amount, description="Synthetic row",
        transaction_date=DUE - timedelta(days=1) if change == "before the due date" else DUE,
    )
    if change == "archived":
        Transaction.objects.filter(pk=row.pk).update(status=Transaction.Status.ARCHIVED, archived_at=timezone.now())

    assert _day(owner, checking, DUE + timedelta(days=1))[1] == ["Synthetic Rent"]


def test_one_payment_settles_only_one_of_two_equal_late_expenses(money):
    owner, checking = money
    _item(owner, name="Synthetic A", amount_minor=20_000)
    _item(owner, name="Synthetic B", amount_minor=20_000)
    make_transaction(owner, checking, transaction_date=DUE, amount_minor=-20_000, description="Synthetic payment")

    assert _day(owner, checking, DUE + timedelta(days=1)) == (100_000 - 2 * 20_000, ["Synthetic B"])


def test_late_planned_income_still_does_not_count(money):
    owner, checking = money
    _item(owner, name="Synthetic paycheck", kind=PlannedItem.Kind.INCOME)

    assert _day(owner, checking, DUE + timedelta(days=1)) == (100_000, [])


def test_an_expense_that_ended_or_has_not_started_is_not_late(money):
    owner, checking = money
    _item(owner, name="Synthetic ended", start=date(2026, 9, 12), end=date(2026, 10, 11))
    _item(owner, name="Synthetic later", start=date(2026, 11, 12))

    assert _day(owner, checking, DUE + timedelta(days=1)) == (100_000, [])


def test_the_next_occurrence_is_counted_as_well_as_the_late_one(money):
    owner, checking = money
    _item(owner, amount_minor=10_000, cadence=Cadence.WEEKLY)
    today = DUE + timedelta(days=2)
    calendar = build_month(owner, year=2026, month=10, today=today, account_ids=[checking.pk])

    assert [row.date.day for row in calendar.days if row.items] == [14, 19, 26]
    assert calendar.days[-1].balance_minor == 100_000 - 3 * 10_000


def test_without_a_chosen_account_a_late_expense_is_not_listed(money):
    """Whether it was paid cannot be judged then, and there is no expected balance to keep low."""
    owner, _checking = money
    _item(owner)
    calendar = build_month(owner, year=2026, month=10, today=DUE + timedelta(days=1))

    assert calendar.upcoming == []
