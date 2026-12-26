"""A bill whose charges change pace takes the new cadence (#1070). All charges are synthetic."""

from datetime import date, timedelta

import pytest

from finance.models import Account, Alert, Person, RecurringSeries
from finance.planning_services import visible_projection_inputs
from finance.recurring_review import next_expected_date
from finance.recurring_services import (
    _fingerprint,
    confirm_recurring_series,
    confirmed_totals,
    create_manual_series,
    dismiss_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
)
from tests.test_recurring import make_account, make_household, make_person, make_transaction
from tests.test_recurring_skipped_period import add_months

GYM = "Synthetic Gym"
PRICE = -12_000


def months(start, count, step=1):
    return [add_months(start, step * index) for index in range(count)]


def days(start, count, step):
    return [start + timedelta(days=step * index) for index in range(count)]


# Old pace, then the dates at the new one; the last old charge is the hand-over.
CHANGES = {
    "monthly to biweekly": (months(date(2025, 1, 5), 3), lambda last: days(last, 11, 14)[1:], "monthly", "biweekly"),
    "long monthly to biweekly": (
        months(date(2023, 3, 5), 25), lambda last: days(last, 11, 14)[1:], "monthly", "biweekly",
    ),
    "monthly to weekly": (months(date(2024, 1, 5), 13), lambda last: days(last, 9, 7)[1:], "monthly", "weekly"),
    "weekly to biweekly": (days(date(2025, 1, 6), 12, 7), lambda last: days(last, 8, 14)[1:], "weekly", "biweekly"),
    "biweekly to monthly": (days(date(2025, 1, 6), 14, 14), lambda last: months(last, 7)[1:], "biweekly", "monthly"),
    "monthly to quarterly": (months(date(2023, 1, 5), 12), lambda last: months(last, 6, 3)[1:], "monthly", "quarterly"),
}


def member():
    owner = make_person("owner")
    make_household(owner)
    return owner, make_account(owner)


def charge(owner, account, dates, *, amount_minor=PRICE, description=GYM):
    return [
        make_transaction(owner, account, transaction_date=on, amount_minor=amount_minor, description=description)
        for on in dates
    ]


def active(owner):
    return list(
        RecurringSeries.objects.filter(person=owner, is_active=True)
        .exclude(status=RecurringSeries.Status.DISMISSED)
        .order_by("pk")
    )


def held(series):
    return list(
        series.members.order_by("transaction__transaction_date").values_list("transaction__transaction_date", flat=True)
    )


@pytest.mark.django_db
@pytest.mark.parametrize("each", [True, False], ids=["refresh per charge", "one refresh"])
@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "suggested"])
@pytest.mark.parametrize("change", CHANGES)
def test_a_bill_takes_its_new_pace(change, confirmed, each):
    old, then, old_cadence, new_cadence = CHANGES[change]
    new = then(old[-1])
    owner, account = member()
    charge(owner, account, old)
    if confirmed or each:
        refresh_recurring_series(owner)
        (series,) = active(owner)
        assert series.cadence == old_cadence
        if confirmed:
            confirm_recurring_series(owner, series.pk)
    if each:
        for on in new:
            charge(owner, account, [on])
            refresh_recurring_series(owner)
    else:
        charge(owner, account, new)
        refresh_recurring_series(owner)

    (series,) = active(owner)
    assert series.cadence == new_cadence
    assert series.status == ("confirmed" if confirmed else "suggested")
    assert held(series) == [*old, *new]
    assert series.confidence == "high"
    assert series.reasons[0] == f"{len(new) + 1} occurrences at a {new_cadence} interval"
    before = (series.cadence, series.reasons, series.fingerprint, held(series))
    refresh_recurring_series(owner)
    (series,) = active(owner)
    assert (series.cadence, series.reasons, series.fingerprint, held(series)) == before


@pytest.mark.django_db
def test_four_charges_at_the_new_pace_are_enough_however_long_the_history():
    for index, history in enumerate((3, 25)):
        owner = make_person(f"owner-{index}")
        make_household(owner)
        account = make_account(owner, name=f"Synthetic Card {index}")
        old = months(date(2023, 3, 5), history)
        charge(owner, account, old)
        refresh_recurring_series(owner)
        (series,) = active(owner)
        confirm_recurring_series(owner, series.pk)
        seen = []
        for on in days(old[-1], 6, 14)[1:]:
            charge(owner, account, [on])
            refresh_recurring_series(owner)
            series.refresh_from_db()
            seen.append(series.cadence)
        assert seen == ["monthly", "monthly", "monthly", "biweekly", "biweekly"]
        assert confirmed_totals([series]) == (26_000, 312_000)


@pytest.mark.django_db
def test_a_merged_bill_keeps_the_cadence_the_member_chose():
    owner, account = member()
    old = months(date(2025, 1, 5), 4)
    charge(owner, account, old)
    charge(owner, account, months(date(2024, 1, 20), 3), description="Synthetic Fitness Club")
    refresh_recurring_series(owner)
    target = RecurringSeries.objects.get(display_name=GYM)
    source = RecurringSeries.objects.get(display_name="Synthetic Fitness Club")
    confirm_recurring_series(owner, target.pk)
    merge_recurring_series(owner, source.pk, target.pk)

    charge(owner, account, days(old[-1], 9, 14)[1:])
    refresh_recurring_series(owner)

    target.refresh_from_db()
    assert target.cadence == "monthly"
    assert set(days(old[-1], 9, 14)) <= set(held(target))


@pytest.mark.django_db
def test_a_bill_made_by_hand_keeps_the_cadence_the_member_chose():
    owner, account = member()
    old = months(date(2025, 1, 5), 4)
    rows = charge(owner, account, old)
    series = create_manual_series(owner, "My gym", "monthly", [row.pk for row in rows])

    charge(owner, account, days(old[-1], 9, 14)[1:])
    refresh_recurring_series(owner)

    series.refresh_from_db()
    assert series.cadence == "monthly"


@pytest.mark.django_db
def test_two_monthly_bills_two_weeks_apart_stay_two_monthly_bills():
    """A second membership on the 15th beside one on the 1st: 24 charges a year, not one bill every two weeks."""
    owner, account = member()
    charge(owner, account, months(date(2024, 1, 1), 20))
    charge(owner, account, months(date(2025, 2, 15), 7))

    refresh_recurring_series(owner)

    assert [(series.cadence, len(held(series))) for series in active(owner)] == [("monthly", 20), ("monthly", 7)]
    for series in active(owner):
        confirm_recurring_series(owner, series.pk)
    for on in (date(2025, 9, 1), date(2025, 9, 15), date(2025, 10, 1), date(2025, 10, 15)):
        charge(owner, account, [on])
        refresh_recurring_series(owner)
    assert [series.cadence for series in active(owner)] == ["monthly", "monthly"]
    assert confirmed_totals(active(owner)) == (24_000, 288_000)


@pytest.mark.django_db
def test_an_extra_charge_does_not_undo_the_new_pace():
    owner, account = member()
    old = months(date(2023, 3, 5), 25)
    new = days(old[-1], 9, 14)[1:]
    charge(owner, account, [*old, *new])
    refresh_recurring_series(owner)
    (series,) = active(owner)
    confirm_recurring_series(owner, series.pk)

    charge(owner, account, [new[-1] + timedelta(days=5)])
    refresh_recurring_series(owner)
    series.refresh_from_db()
    assert series.cadence == "biweekly"
    charge(owner, account, [new[-1] + timedelta(days=14)])
    refresh_recurring_series(owner)
    series.refresh_from_db()
    assert series.cadence == "biweekly"


@pytest.mark.django_db
def test_an_extra_charge_or_two_do_not_change_a_monthly_bills_pace():
    owner, account = member()
    old = months(date(2024, 1, 5), 12)
    charge(owner, account, [*old, date(2024, 10, 19), date(2024, 11, 19)])
    refresh_recurring_series(owner)
    series = active(owner)[0]
    assert (series.cadence, held(series)) == ("monthly", old)


def stored_before_the_rule(owner, account):
    """A confirmed bill as it was stored before #1070: monthly, with charges two weeks apart."""
    old = months(date(2025, 1, 5), 3)
    charge(owner, account, days(old[-1], 11, 14)[1:] + old)
    refresh_recurring_series(owner)
    (series,) = active(owner)
    confirm_recurring_series(owner, series.pk)
    RecurringSeries.objects.filter(pk=series.pk).update(cadence="monthly")
    Person.objects.filter(pk=owner.pk).update(recurring_inputs_signature="0" * 64)
    Alert.objects.all().delete()
    series.refresh_from_db()
    assert series.monthly_minor == 12_000
    return series, days(old[-1], 11, 14)[-1]


@pytest.mark.django_db
def test_the_totals_the_next_date_and_the_forecast_use_the_new_pace():
    owner, account = member()
    series, last = stored_before_the_rule(owner, account)
    today = last + timedelta(days=1)

    refresh_recurring_series(owner, only_if_changed=True, today=today)

    series.refresh_from_db()
    assert (series.cadence, series.monthly_minor, series.annual_minor) == ("biweekly", 26_000, 312_000)
    assert next_expected_date(series) == last + timedelta(days=14)
    (item,) = visible_projection_inputs(owner, today=today)
    assert (item.cadence, item.start, item.amount_minor) == ("biweekly", last + timedelta(days=14), 12_000)
    assert "charged monthly until 2025-03-05" in series.reasons
    assert not Alert.objects.exists()


@pytest.mark.django_db
def test_a_stored_bill_that_is_late_at_its_new_pace_gets_one_missed_alert():
    owner, account = member()
    _series, last = stored_before_the_rule(owner, account)
    today = last + timedelta(days=20)  # Late for two weeks, not for a month.

    for _ in range(2):
        refresh_recurring_series(owner, today=today)

    (alert,) = Alert.objects.filter(kind=Alert.Kind.RECURRING_MISSED)
    assert (last + timedelta(days=14)).isoformat() in alert.title


@pytest.mark.django_db
def test_a_dismissed_bill_is_suggested_again_only_as_when_any_new_charge_arrives():
    owner, account = member()
    old = months(date(2025, 1, 5), 4)
    charge(owner, account, old)
    refresh_recurring_series(owner)
    dismiss_recurring_series(owner, active(owner)[0].pk)
    refresh_recurring_series(owner)
    assert active(owner) == []

    charge(owner, account, days(old[-1], 6, 14)[1:])
    refresh_recurring_series(owner)

    (series,) = active(owner)
    assert (series.status, series.cadence) == ("suggested", "biweekly")
    dismissed = RecurringSeries.objects.get(status=RecurringSeries.Status.DISMISSED)
    assert held(dismissed) == old


@pytest.mark.django_db
def test_two_halves_of_one_bill_confirmed_apart_do_not_count_it_more_than_twice_a_month():
    """Every other charge confirmed as its own monthly bill: neither half holds the two-week pace, so neither takes it."""
    owner, account = member()
    dates = days(date(2025, 1, 7), 12, 14)
    first, second = charge(owner, account, dates[::2]), charge(owner, account, dates[1::2])
    for rows in (first, second):
        series = RecurringSeries.objects.create(
            person=owner, merchant_key="synthetic gym", display_name=GYM, cadence="monthly",
            typical_amount_minor=PRICE, status="confirmed", confidence="high", reasons=[],
            fingerprint=_fingerprint([row.pk for row in rows]),
        )
        for row in rows:
            series.members.create(transaction=row, source="detected")

    refresh_recurring_series(owner)

    assert [series.cadence for series in active(owner)] == ["monthly", "monthly"]


def confirmed_then(owner, account, old, new, *, each):
    """Confirm a bill of the charges on `old`, let those on `new` arrive, and return it."""
    charge(owner, account, old)
    refresh_recurring_series(owner)
    (series,) = active(owner)
    confirm_recurring_series(owner, series.pk)
    if each:
        for on in new:
            charge(owner, account, [on])
            refresh_recurring_series(owner)
    else:
        charge(owner, account, new)
        refresh_recurring_series(owner)
    series.refresh_from_db()
    return series


def on_the_1st_and_15th(history, more=8):
    """`history` charges on the 1st, then `more` months charged on the 15th as well."""
    first = months(date(2025, 1, 1), history + more)
    return first[:history], sorted([*first[history:], *(on + timedelta(days=14) for on in first[history - 1 :])])


@pytest.mark.django_db
@pytest.mark.parametrize("each", [True, False], ids=["refresh per charge", "one refresh"])
@pytest.mark.parametrize("history", [3, 6, 10])
def test_a_bill_charged_twice_a_month_keeps_its_cadence(history, each):
    # How such a bill should count is an open question (#1079, find 16); this rule does not answer it.
    owner, account = member()
    series = confirmed_then(owner, account, *on_the_1st_and_15th(history), each=each)
    assert (series.cadence, series.annual_minor) == ("monthly", 144_000)


@pytest.mark.django_db
@pytest.mark.parametrize("each", [True, False], ids=["refresh per charge", "one refresh"])
def test_three_charges_at_another_interval_are_too_few(each):
    owner, account = member()
    old = months(date(2025, 1, 5), 3)
    assert confirmed_then(owner, account, old, days(old[-1], 4, 7)[1:], each=each).cadence == "monthly"


@pytest.mark.django_db
def test_extra_charges_do_not_take_the_new_pace_away():
    owner, account = member()
    old = months(date(2023, 3, 5), 25)
    new = days(old[-1], 10, 14)[1:]
    extra = [new[-3] + timedelta(days=3), new[-2] + timedelta(days=3)]
    assert confirmed_then(owner, account, old, sorted([*new, *extra]), each=True).cadence == "biweekly"


@pytest.mark.django_db
@pytest.mark.parametrize("hand_added", [False, True], ids=["plain copies", "a copy with a charge added by hand"])
def test_a_shared_bill_counts_once_at_one_pace(hand_added):
    owner, partner = make_person("owner"), make_person("partner")
    household = make_household(owner, partner)
    account = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    old = months(date(2025, 1, 5), 4)
    new = days(old[-1], 6, 14)[1:]
    charge(owner, account, old)
    for person in (owner, partner):
        refresh_recurring_series(person)
        confirm_recurring_series(person, RecurringSeries.objects.get(person=person).pk)
    if hand_added:
        # What Add stores: the partner's copy keeps the cadence.
        RecurringSeries.objects.get(person=partner).members.filter(
            transaction__transaction_date=old[0]
        ).update(source="manual")
    charge(owner, account, new)
    for person in (owner, partner):
        refresh_recurring_series(person)

    def shown(person, scope):
        items = visible_projection_inputs(person, today=new[-1] + timedelta(days=1), scope=scope)
        return [(item.cadence, item.amount_minor) for item in items]

    # The household counts the bill once, the same for both members.
    assert shown(owner, "household") == shown(partner, "household") == [("biweekly", 12_000)]
    # Each member's own view uses their own copy.
    assert shown(owner, "") == [("biweekly", 12_000)]
    assert shown(partner, "") == [("monthly" if hand_added else "biweekly", 12_000)]
