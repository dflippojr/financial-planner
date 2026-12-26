"""A bill that a planned item replaces counts until the item starts, and never beside it (#1068).

Synthetic data only.
"""

from datetime import date

import pytest

from finance.bills_calendar import build_month, first_below_in_next_days, save_calendar_settings
from finance.models import Account, PlannedItem, RecurringSeries, RecurringSeriesMember
from finance.planning_services import projected_months_for, projection_inputs_and_ended
from finance.projection import project_cash_flow
from finance.scenario import QUERY_KEY, parse_scenario_tokens, scenario_projected_months
from tests.test_bills_calendar import (
    add_snapshot,
    make_account,
    make_household,
    make_person,
    make_series,
    make_transaction,
)

TODAY = date(2026, 10, 4)
MONTHLY = RecurringSeries.Cadence.MONTHLY


def _bill(person, account, *charged_on, cadence=MONTHLY, amount_minor=90_000):
    series = make_series(person, name="Synthetic Rent", cadence=cadence, typical_minor=-amount_minor)
    for day in charged_on:
        charge = make_transaction(
            person, account, transaction_date=day, amount_minor=-amount_minor, description="Synthetic Rent"
        )
        RecurringSeriesMember.objects.create(series=series, transaction=charge)
    return series


def _plan(person, series, start, *, cadence=PlannedItem.Cadence.MONTHLY, household=None, end=None, amount_minor=95_000):
    return PlannedItem.objects.create(
        owner=person, household=household,
        scope=PlannedItem.Scope.HOUSEHOLD if household else PlannedItem.Scope.PRIVATE,
        name="Synthetic Rent 2027", kind=PlannedItem.Kind.EXPENSE, amount_minor=amount_minor,
        start_date=start, end_date=end, cadence=cadence, replaces_series=series,
    )


def _spending(person, *, today=TODAY, horizon=6, scope=""):
    return [month.spending_minor for month in projected_months_for(person, today=today, horizon=horizon, scope=scope)]


@pytest.fixture
def rent(db):
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    return owner, checking, _bill(owner, checking, date(2026, 9, 12))


def _calendar_days(person, account, year, month, *, today=TODAY):
    calendar = build_month(person, year=year, month=month, today=today, account_ids=[account.pk])
    return [(row.date.day, item.name) for row in calendar.days for item in row.items if item.expected]


def test_a_replaced_bill_counts_until_its_replacement_starts(rent):
    owner, _checking, series = rent
    _plan(owner, series, date(2027, 1, 12))

    assert _spending(owner) == [90_000, 90_000, 95_000, 95_000, 95_000, 95_000]


@pytest.mark.parametrize("day", [1, 5, 12, 20, 28])
def test_no_month_counts_the_bill_and_its_replacement(rent, day):
    """The bill falls on the 12th. An item that starts later in that month takes the month's charge over."""
    owner, checking, series = rent
    _plan(owner, series, date(2027, 1, day))

    assert _spending(owner) == [90_000, 90_000, 95_000, 95_000, 95_000, 95_000]
    assert _calendar_days(owner, checking, 2026, 12) == [(12, "Synthetic Rent")]
    assert _calendar_days(owner, checking, 2027, 1) == [(day, "Synthetic Rent 2027")]


@pytest.mark.parametrize("start", [date(2026, 11, 1), date(2027, 1, 12)])
def test_the_calendar_and_the_warning_keep_this_months_charge(rent, start):
    owner, checking, series = rent
    add_snapshot(checking, TODAY, 100_000)
    _plan(owner, series, start)
    save_calendar_settings(owner, account_ids=[checking.pk], threshold_minor=50_000)

    assert _calendar_days(owner, checking, 2026, 10) == [(12, "Synthetic Rent")]
    assert first_below_in_next_days(owner, today=date(2026, 10, 8)) == date(2026, 10, 12)


def test_an_item_that_starts_later_this_month_takes_this_months_charge_over(rent):
    owner, checking, series = rent
    _plan(owner, series, date(2026, 10, 20))

    assert _calendar_days(owner, checking, 2026, 10) == [(20, "Synthetic Rent 2027")]


def test_a_weekly_bill_counts_up_to_the_day_its_replacement_starts(db):
    """Weeks before the item starts are really due, so a weekly bill stops on the day, not with the month."""
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    series = _bill(owner, checking, date(2026, 9, 28), cadence=RecurringSeries.Cadence.WEEKLY, amount_minor=1_000)
    _plan(owner, series, date(2026, 11, 16), cadence=PlannedItem.Cadence.WEEKLY, amount_minor=1_100)

    # Mondays in November 2026: the bill on the 2nd and 9th, the item on the 16th, 23rd and 30th.
    assert _spending(owner, horizon=3)[0] == 2 * 1_000 + 3 * 1_100
    assert _calendar_days(owner, checking, 2026, 11) == [
        (2, "Synthetic Rent"), (9, "Synthetic Rent"),
        (16, "Synthetic Rent 2027"), (23, "Synthetic Rent 2027"), (30, "Synthetic Rent 2027"),
    ]


def test_the_bill_does_not_come_back_after_the_item_ends(rent):
    owner, _checking, series = rent
    _plan(owner, series, date(2026, 12, 12), end=date(2027, 1, 31))

    assert _spending(owner) == [90_000, 95_000, 95_000, 0, 0, 0]


def test_the_earliest_of_two_items_ends_the_bill(rent):
    owner, _checking, series = rent
    _plan(owner, series, date(2027, 2, 12), amount_minor=97_000)
    _plan(owner, series, date(2026, 12, 12), end=date(2027, 1, 31))

    assert _spending(owner) == [90_000, 95_000, 95_000, 97_000, 97_000, 97_000]


def test_a_whole_household_bill_counts_until_the_item_starts_for_every_member(db):
    owner, member = make_person("owner"), make_person("member")
    household = make_household(owner, member)
    joint = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    mine = _bill(owner, joint, date(2026, 8, 12), date(2026, 9, 12))
    theirs = make_series(member, name="Synthetic Rent", cadence=MONTHLY, typical_minor=-90_000)
    for row in mine.members.all():
        RecurringSeriesMember.objects.create(series=theirs, transaction=row.transaction)
    _plan(owner, mine, date(2026, 12, 20), household=household)

    for person in (owner, member):
        for scope in ("", "household"):
            assert _spending(person, horizon=3, scope=scope) == [90_000, 95_000, 95_000], (person, scope)
            calendar = build_month(person, year=2026, month=10, today=TODAY, scope=scope, account_ids=[joint.pk])
            assert [(row.date.day, item.name) for row in calendar.days for item in row.items] == [
                (12, "Synthetic Rent")
            ]


def test_a_what_if_pause_after_the_item_starts_does_not_bring_the_bill_back(rent):
    owner, _checking, series = rent
    _plan(owner, series, date(2026, 12, 12))
    inputs, _ended = projection_inputs_and_ended(owner, today=TODAY)

    def with_pause(day):
        changes = parse_scenario_tokens({QUERY_KEY: [f"p|{series.pk}|{day}"]})
        assert changes
        return [m.spending_minor for m in scenario_projected_months(inputs, changes, today=TODAY, horizon=3)]

    assert [m.spending_minor for m in project_cash_flow(inputs, today=TODAY, horizon=3)] == [90_000, 95_000, 95_000]
    assert with_pause("2027-01-01") == [90_000, 95_000, 95_000]
    assert with_pause("2026-11-01") == [0, 95_000, 95_000]


def test_a_bill_that_may_have_ended_is_named_only_where_it_would_still_count(rent):
    """The forecast starts next month, when the item has taken over; the calendar still has October."""
    from finance.bills_calendar import calendar_inputs_and_ended

    owner, checking, series = rent
    series.members.all().delete()
    charge = make_transaction(owner, checking, transaction_date=date(2026, 2, 12), amount_minor=-90_000)
    RecurringSeriesMember.objects.create(series=series, transaction=charge)
    _plan(owner, series, date(2026, 11, 12))

    assert projection_inputs_and_ended(owner, today=TODAY)[1] == 0
    assert calendar_inputs_and_ended(owner, today=TODAY)[1] == 1
