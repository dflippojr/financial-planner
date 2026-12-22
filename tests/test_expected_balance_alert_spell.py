"""One expected-balance alert per low spell (#927), on synthetic data only."""

from datetime import date, timedelta

import pytest

from finance.alert_services import save_alert_settings
from finance.bills_calendar import (
    ALERT_TITLE,
    evaluate_expected_balance_alert,
    evaluate_expected_balance_alerts,
    first_below_in_next_days,
    save_calendar_settings,
)
from finance.models import Alert, PlannedItem
from tests.test_bills_calendar import _alert_kwargs, add_snapshot, make_account, make_household, make_person


START = date(2026, 10, 5)  # a Monday
THRESHOLD = 50_000
LOW = 20_000
HIGH = 100_000


def _member(username="owner", *, enabled=True):
    person = make_person(username)
    make_household(person)
    checking = make_account(person)
    save_calendar_settings(person, account_ids=[checking.pk], threshold_minor=THRESHOLD)
    save_alert_settings(person, **_alert_kwargs(expected_balance_enabled=enabled))
    return person, checking


def _daily_pass(checking, day, balance_minor):
    add_snapshot(checking, day, balance_minor)
    return evaluate_expected_balance_alerts(today=day)


def _alerts(person):
    return Alert.objects.filter(recipient=person, kind=Alert.Kind.EXPECTED_BALANCE)


@pytest.mark.django_db
def test_ten_low_daily_passes_raise_one_alert():
    person, checking = _member()

    for offset in range(10):
        _daily_pass(checking, START + timedelta(days=offset), LOW)

    alerts = list(_alerts(person))
    assert len(alerts) == 1
    assert alerts[0].title == ALERT_TITLE == "Expected balance below threshold in the next 7 days"


@pytest.mark.django_db
def test_a_pass_with_no_low_day_ends_the_spell_and_the_next_low_pass_alerts_again():
    person, checking = _member()
    balances = [LOW, LOW, LOW, HIGH, LOW]

    raised = [len(_daily_pass(checking, START + timedelta(days=i), b)) for i, b in enumerate(balances)]

    assert raised == [1, 0, 0, 0, 1]
    assert _alerts(person).count() == 2


@pytest.mark.django_db
def test_a_low_day_that_moves_later_in_the_window_does_not_raise_again():
    person, checking = _member()
    bill = PlannedItem.objects.create(
        owner=person,
        name="Synthetic utility bill",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=70_000,
        start_date=date(2026, 10, 9),  # Friday
        cadence=PlannedItem.Cadence.ONE_TIME,
    )
    add_snapshot(checking, START, HIGH)
    assert first_below_in_next_days(person, today=START) == date(2026, 10, 9)
    assert len(evaluate_expected_balance_alerts(today=START)) == 1

    bill.start_date = date(2026, 10, 10)  # the bill shifts to Saturday
    bill.save()
    assert first_below_in_next_days(person, today=START) == date(2026, 10, 10)
    assert evaluate_expected_balance_alerts(today=START) == []

    tuesday = START + timedelta(days=1)
    assert first_below_in_next_days(person, today=tuesday) == date(2026, 10, 10)
    assert evaluate_expected_balance_alerts(today=tuesday) == []
    assert _alerts(person).count() == 1


@pytest.mark.django_db
def test_a_member_who_enables_the_alert_mid_spell_hears_once():
    person, checking = _member(enabled=False)
    add_snapshot(checking, START, LOW)
    # The bills calendar page evaluates on every view, even with the alert off.
    assert evaluate_expected_balance_alert(person, today=START) == []

    save_alert_settings(person, **_alert_kwargs(expected_balance_enabled=True))
    second = START + timedelta(days=1)
    assert len(_daily_pass(checking, second, LOW)) == 1
    assert _daily_pass(checking, second + timedelta(days=1), LOW) == []
    assert _alerts(person).count() == 1


@pytest.mark.django_db
def test_a_pass_that_cannot_compute_the_balance_does_not_end_the_spell():
    person, checking = _member()
    assert len(_daily_pass(checking, START, LOW)) == 1
    savings = make_account(person, name="Synthetic Savings", account_type=checking.Type.SAVINGS)
    # A selected account with no snapshot yet makes the balance unknown, not high.
    save_calendar_settings(person, account_ids=[checking.pk, savings.pk], threshold_minor=THRESHOLD)
    assert evaluate_expected_balance_alerts(today=START + timedelta(days=1)) == []

    add_snapshot(savings, START + timedelta(days=2), 0)
    assert _daily_pass(checking, START + timedelta(days=2), LOW) == []
    assert _alerts(person).count() == 1


@pytest.mark.django_db
def test_an_older_date_keyed_alert_does_not_swallow_a_new_spell():
    person, checking = _member()
    Alert.objects.create(
        recipient=person,
        kind=Alert.Kind.EXPECTED_BALANCE,
        title=ALERT_TITLE,
        link="/bills/",
        dedupe_key=f"expected_balance:{START.isoformat()}",
    )

    assert len(_daily_pass(checking, START, LOW)) == 1
    assert _alerts(person).count() == 2


@pytest.mark.django_db
def test_each_member_keeps_their_own_spell():
    owner, owner_checking = _member("owner")
    other, other_checking = _member("other")

    add_snapshot(owner_checking, START, LOW)
    add_snapshot(other_checking, START, HIGH)
    assert [a.recipient for a in evaluate_expected_balance_alerts(today=START)] == [owner]

    second = START + timedelta(days=1)
    add_snapshot(owner_checking, second, HIGH)
    add_snapshot(other_checking, second, LOW)
    assert [a.recipient for a in evaluate_expected_balance_alerts(today=second)] == [other]

    third = second + timedelta(days=1)
    add_snapshot(owner_checking, third, LOW)
    add_snapshot(other_checking, third, LOW)
    assert [a.recipient for a in evaluate_expected_balance_alerts(today=third)] == [owner]
    assert _alerts(owner).count() == 2
    assert _alerts(other).count() == 1


@pytest.mark.django_db
def test_a_spell_that_ends_while_the_alert_is_off_still_ends():
    person, checking = _member()
    assert len(_daily_pass(checking, START, LOW)) == 1

    save_alert_settings(person, **_alert_kwargs(expected_balance_enabled=False))
    assert _daily_pass(checking, START + timedelta(days=1), HIGH) == []

    save_alert_settings(person, **_alert_kwargs(expected_balance_enabled=True))
    assert len(_daily_pass(checking, START + timedelta(days=2), LOW)) == 1
    assert _alerts(person).count() == 2
