"""A recurring bill with one skipped period stays one series (#924).

All charges are synthetic.
"""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from django.utils import timezone

from finance import recurring_services
from finance.models import Person, RecurringSeries, RecurringSeriesMember
from finance.recurring_review import is_resumed, missed_charge
from finance.recurring_services import (
    _fingerprint,
    confirm_recurring_series,
    irregular_history_notes,
    confirmed_totals,
    refresh_recurring_series,
)
from tests.test_recurring import make_account, make_household, make_person, make_transaction

BILL = "Synthetic Streaming Plan"
AMOUNT = -1549


def _charges(owner, account, dates, *, amount_minor=AMOUNT, description=BILL):
    return [
        make_transaction(owner, account, transaction_date=value, amount_minor=amount_minor, description=description)
        for value in dates
    ]


def add_months(start, months):
    year, month0 = divmod(start.year * 12 + start.month - 1 + months, 12)
    return start.replace(year=year, month=month0 + 1)


def _months(start, count, *, missing=()):
    return [add_months(start, index) for index in range(count) if index not in missing]


def _setup():
    owner = make_person("owner")
    make_household(owner)
    return owner, make_account(owner)


def _active():
    return list(
        RecurringSeries.objects.filter(is_active=True)
        .exclude(status=RecurringSeries.Status.DISMISSED)
        .order_by("pk")
    )


@pytest.mark.django_db
def test_one_skipped_month_in_two_years_of_charges_is_one_series():
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))
    assert len(rows) == 23

    refresh_recurring_series(owner)

    series = _active()
    assert len(series) == 1
    assert series[0].cadence == RecurringSeries.Cadence.MONTHLY
    assert set(series[0].members.values_list("transaction_id", flat=True)) == {row.pk for row in rows}


@pytest.mark.django_db
def test_skipped_month_keeps_exact_confidence_and_says_a_period_was_skipped():
    owner, account = _setup()
    _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))

    refresh_recurring_series(owner)

    series = _active()[0]
    assert series.confidence == RecurringSeries.Confidence.HIGH
    assert "dates within 0 day(s) of expected" in series.reasons
    assert "1 skipped monthly period" in series.reasons


@pytest.mark.django_db
def test_confirmed_bill_with_a_skipped_month_counts_once_in_totals():
    owner, account = _setup()
    _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))
    refresh_recurring_series(owner)
    for series in _active():
        confirm_recurring_series(owner, series.pk)

    monthly, _annual = confirmed_totals(RecurringSeries.objects.filter(person=owner))

    assert monthly == 1549


@pytest.mark.django_db
def test_a_single_charge_after_the_skipped_month_joins_the_series():
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 12, missing={10}))

    refresh_recurring_series(owner)

    series = _active()
    assert len(series) == 1
    assert series[0].members.count() == len(rows) == 11


@pytest.mark.django_db
def test_two_skipped_months_in_a_row_still_end_the_chain():
    owner, account = _setup()
    _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11, 12}))

    refresh_recurring_series(owner)

    assert sorted(series.members.count() for series in _active()) == [11, 11]


@pytest.mark.django_db
def test_a_bill_that_stopped_and_restarted_much_later_is_not_joined():
    owner, account = _setup()
    _charges(owner, account, _months(date(2024, 1, 15), 6))
    _charges(owner, account, _months(date(2025, 3, 15), 6))

    refresh_recurring_series(owner)

    assert sorted(series.members.count() for series in _active()) == [6, 6]


@pytest.mark.django_db
def test_every_other_month_charges_are_not_a_monthly_series():
    owner, account = _setup()
    _charges(owner, account, [add_months(date(2025, 1, 15), 2 * index) for index in range(8)])

    refresh_recurring_series(owner)

    assert not RecurringSeries.objects.filter(cadence=RecurringSeries.Cadence.MONTHLY).exists()


@pytest.mark.django_db
def test_twice_yearly_charges_are_not_a_quarterly_series():
    owner, account = _setup()
    _charges(owner, account, [add_months(date(2023, 1, 10), 6 * index) for index in range(6)])

    refresh_recurring_series(owner)

    assert not RecurringSeries.objects.filter(cadence=RecurringSeries.Cadence.QUARTERLY).exists()


@pytest.mark.django_db
def test_every_other_week_charges_stay_biweekly():
    owner, account = _setup()
    _charges(owner, account, [date(2026, 1, 2) + timedelta(days=14 * index) for index in range(10)])

    refresh_recurring_series(owner)

    series = _active()
    assert [item.cadence for item in series] == [RecurringSeries.Cadence.BIWEEKLY]
    assert series[0].members.count() == 10


@pytest.mark.django_db
def test_two_charges_two_months_apart_are_not_a_possible_series():
    owner, account = _setup()
    _charges(owner, account, [date(2026, 1, 15), date(2026, 3, 15)])

    refresh_recurring_series(owner)

    assert not RecurringSeries.objects.exists()


@pytest.mark.django_db
def test_month_end_bill_with_a_skipped_month_keeps_its_anchor():
    owner, account = _setup()
    dates = [
        date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31),
        # April skipped.
        date(2026, 5, 31), date(2026, 6, 30), date(2026, 7, 31), date(2026, 9, 1),
    ]
    rows = _charges(owner, account, dates)

    refresh_recurring_series(owner)

    series = _active()
    assert len(series) == 1
    assert series[0].members.count() == len(rows)


@pytest.mark.django_db
def test_missed_charge_alert_still_fires_for_the_skipped_month():
    owner, account = _setup()
    _charges(owner, account, _months(date(2026, 1, 15), 10))
    refresh_recurring_series(owner)
    series = _active()[0]
    confirm_recurring_series(owner, series.pk)
    series.refresh_from_db()

    missed = missed_charge(series, owner, today=date(2026, 11, 25))
    assert missed is not None
    assert missed.expected_on == date(2026, 11, 15)

    late = make_transaction(owner, account, transaction_date=date(2026, 12, 15), amount_minor=AMOUNT, description=BILL)
    refresh_recurring_series(owner)
    series.refresh_from_db()

    assert late.pk in set(series.members.values_list("transaction_id", flat=True))
    assert missed_charge(series, owner, today=date(2026, 12, 20)) is None


def _stored_half(owner, rows, status, *, real_fingerprint=False):
    """A series as detection before #924 stored one half of a split bill."""
    fingerprint = _fingerprint([row.pk for row in rows]) if real_fingerprint else f"half-{rows[0].pk}".ljust(64, "0")
    series = RecurringSeries.objects.create(
        person=owner,
        merchant_key="synthetic streaming plan",
        display_name=BILL,
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=AMOUNT,
        currency="USD",
        status=status,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint=fingerprint,
    )
    RecurringSeriesMember.objects.bulk_create(
        RecurringSeriesMember(series=series, transaction=row, source=RecurringSeriesMember.Source.DETECTED)
        for row in rows
    )
    return series


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("first_status", "second_status"),
    [
        (RecurringSeries.Status.SUGGESTED, RecurringSeries.Status.SUGGESTED),
        (RecurringSeries.Status.CONFIRMED, RecurringSeries.Status.SUGGESTED),
        (RecurringSeries.Status.SUGGESTED, RecurringSeries.Status.CONFIRMED),
    ],
)
def test_stored_split_halves_become_one_series_on_the_next_refresh(first_status, second_status):
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))
    _stored_half(owner, rows[:11], first_status)
    _stored_half(owner, rows[11:], second_status)

    refresh_recurring_series(owner)

    series = _active()
    assert len(series) == 1
    assert set(series[0].members.values_list("transaction_id", flat=True)) == {row.pk for row in rows}
    if RecurringSeries.Status.CONFIRMED in (first_status, second_status):
        assert series[0].status == RecurringSeries.Status.CONFIRMED


@pytest.mark.django_db
def test_two_confirmed_halves_are_left_for_the_member_to_merge():
    # A refresh never joins two series a member confirmed; Merge does that.
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))
    first = _stored_half(owner, rows[:11], RecurringSeries.Status.CONFIRMED)
    second = _stored_half(owner, rows[11:], RecurringSeries.Status.CONFIRMED)

    refresh_recurring_series(owner)

    assert [series.pk for series in _active()] == [first.pk, second.pk]
    held = list(RecurringSeriesMember.objects.values_list("transaction_id", flat=True))
    assert sorted(held) == sorted(row.pk for row in rows)


@pytest.mark.django_db
def test_a_price_step_across_the_skipped_month_is_not_joined():
    owner, account = _setup()
    _charges(owner, account, _months(date(2025, 1, 15), 6), amount_minor=-1000)
    _charges(owner, account, _months(date(2025, 8, 15), 6), amount_minor=-2000)

    refresh_recurring_series(owner)

    assert sorted(series.members.count() for series in _active()) == [6, 6]


@pytest.mark.django_db
def test_a_one_off_charge_on_the_skipped_date_does_not_split_the_series():
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))
    _charges(owner, account, [date(2025, 12, 16)], amount_minor=-9900)

    refresh_recurring_series(owner)

    series = _active()
    assert len(series) == 1
    assert set(series[0].members.values_list("transaction_id", flat=True)) == {row.pk for row in rows}


@pytest.mark.django_db
def test_a_cancelled_confirmed_half_takes_the_whole_bill_and_reads_as_resumed():
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))
    first = _stored_half(owner, rows[:11], RecurringSeries.Status.CONFIRMED)
    first.cancelled_at = timezone.make_aware(timezone.datetime(2025, 12, 20))
    first.save(update_fields=("cancelled_at",))
    _stored_half(owner, rows[11:], RecurringSeries.Status.SUGGESTED)

    refresh_recurring_series(owner)

    assert [series.pk for series in _active()] == [first.pk]
    first.refresh_from_db()
    assert first.members.count() == 23
    assert first.cancelled_at is not None
    assert is_resumed(first)


@pytest.mark.django_db
def test_a_dismissed_half_keeps_its_charges_next_to_a_suggested_half():
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))
    dismissed = _stored_half(owner, rows[:11], RecurringSeries.Status.DISMISSED, real_fingerprint=True)
    suggested = _stored_half(owner, rows[11:], RecurringSeries.Status.SUGGESTED, real_fingerprint=True)

    refresh_recurring_series(owner)

    dismissed.refresh_from_db()
    assert dismissed.status == RecurringSeries.Status.DISMISSED
    assert _held(dismissed) == {row.pk for row in rows[:11]}
    assert [series.pk for series in _active()] == [suggested.pk]
    assert _held(suggested) == {row.pk for row in rows[11:]}


def _history(dates):
    return [
        SimpleNamespace(transaction_date=value, amount_minor=AMOUNT, currency="USD", account_id=1, description="", pk=index)
        for index, value in enumerate(dates)
    ]


def test_every_other_month_history_is_still_flagged_irregular_for_a_monthly_series():
    history = _history([date(2026, 1, 15), date(2026, 3, 15), date(2026, 5, 15), date(2026, 7, 15)])

    notes = irregular_history_notes(history, RecurringSeries.Cadence.MONTHLY)

    assert any("more than 3 days from a monthly interval" in note for note in notes)


def test_a_skip_right_after_a_skip_is_flagged_irregular():
    history = _history([date(2026, 1, 15), date(2026, 2, 15), date(2026, 4, 15), date(2026, 6, 15)])

    assert irregular_history_notes(history, RecurringSeries.Cadence.MONTHLY)


def test_one_skip_between_regular_steps_is_not_flagged_irregular():
    history = _history([date(2026, 1, 15), date(2026, 2, 15), date(2026, 4, 15), date(2026, 5, 15)])

    assert irregular_history_notes(history, RecurringSeries.Cadence.MONTHLY) == []


def _older_larger_confirmed_halves(owner, account):
    """18 monthly charges, July 2026 skipped, then 3: both halves confirmed before #924."""
    rows = _charges(owner, account, _months(date(2025, 1, 15), 22, missing={18}))
    older = _stored_half(owner, rows[:18], RecurringSeries.Status.CONFIRMED)
    later = _stored_half(owner, rows[18:], RecurringSeries.Status.CONFIRMED)
    return older, later


@pytest.mark.django_db
def test_a_new_charge_joins_the_later_confirmed_half_not_the_larger_older_one():
    owner, account = _setup()
    older, later = _older_larger_confirmed_halves(owner, account)
    refresh_recurring_series(owner)
    new = make_transaction(owner, account, transaction_date=date(2026, 11, 15), amount_minor=AMOUNT, description=BILL)

    refresh_recurring_series(owner)

    later.refresh_from_db()
    older.refresh_from_db()
    assert new.pk in set(later.members.values_list("transaction_id", flat=True))
    assert later.members.count() == 4
    assert older.members.count() == 18
    assert missed_charge(later, owner, today=date(2026, 11, 20)) is None


@pytest.mark.django_db
def test_a_cancelled_older_confirmed_half_does_not_read_as_resumed_after_a_new_charge():
    owner, account = _setup()
    older, later = _older_larger_confirmed_halves(owner, account)
    older.cancelled_at = timezone.make_aware(timezone.datetime(2026, 7, 20))
    older.save(update_fields=("cancelled_at",))
    refresh_recurring_series(owner)
    make_transaction(owner, account, transaction_date=date(2026, 11, 15), amount_minor=AMOUNT, description=BILL)

    refresh_recurring_series(owner)

    older.refresh_from_db()
    later.refresh_from_db()
    assert not is_resumed(older)
    assert missed_charge(later, owner, today=date(2026, 11, 20)) is None


def _held(series):
    return set(series.members.values_list("transaction_id", flat=True))


@pytest.mark.django_db
@pytest.mark.parametrize("new_charge", [False, True])
def test_a_confirmed_half_does_not_take_the_charges_of_a_dismissed_half(new_charge):
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 22, missing={18}))
    dismissed = _stored_half(owner, rows[:18], RecurringSeries.Status.DISMISSED, real_fingerprint=True)
    confirmed = _stored_half(owner, rows[18:], RecurringSeries.Status.CONFIRMED, real_fingerprint=True)
    refresh_recurring_series(owner)
    if new_charge:
        make_transaction(owner, account, transaction_date=date(2026, 11, 15), amount_minor=AMOUNT, description=BILL)
        refresh_recurring_series(owner)

    dismissed.refresh_from_db()
    assert dismissed.status == RecurringSeries.Status.DISMISSED
    assert _held(dismissed) == {row.pk for row in rows[:18]}
    assert len(_held(confirmed)) == (4 if new_charge else 3)
    assert not _held(confirmed) & _held(dismissed)
    assert [series.pk for series in _active()] == [confirmed.pk]


def _both_halves_dismissed(owner, account):
    """24 monthly charges, month 12 skipped, stored as two dismissed halves before #924."""
    rows = _charges(owner, account, _months(date(2025, 1, 15), 24, missing={11}))
    first = _stored_half(owner, rows[:11], RecurringSeries.Status.DISMISSED, real_fingerprint=True)
    second = _stored_half(owner, rows[11:], RecurringSeries.Status.DISMISSED, real_fingerprint=True)
    return rows, first, second


@pytest.mark.django_db
def test_a_bill_with_both_halves_dismissed_is_not_suggested_again_without_a_new_charge(monkeypatch):
    owner, account = _setup()
    rows, first, second = _both_halves_dismissed(owner, account)
    # The person was last refreshed under the version before #924.
    monkeypatch.setattr(recurring_services, "DETECTION_VERSION", "2")
    before_bump = recurring_services._inputs_signature(owner)
    Person.objects.filter(pk=owner.pk).update(recurring_inputs_signature=before_bump)
    monkeypatch.undo()
    held_before = (_held(first), _held(second))

    refresh_recurring_series(owner, only_if_changed=True)

    assert Person.objects.get(pk=owner.pk).recurring_inputs_signature != before_bump
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == second.status == RecurringSeries.Status.DISMISSED
    assert (_held(first), _held(second)) == held_before == ({row.pk for row in rows[:11]}, {row.pk for row in rows[11:]})
    assert not RecurringSeries.objects.filter(
        person=owner, status__in=(RecurringSeries.Status.SUGGESTED, RecurringSeries.Status.POSSIBLE)
    ).exists()
    assert _active() == []


@pytest.mark.django_db
def test_a_new_charge_after_both_halves_were_dismissed_suggests_the_later_half_again_as_on_main(monkeypatch):
    """Base ca8c413: a suggestion of 13, the later half's 12 plus the new charge, none of the older half's 11."""
    owner, account = _setup()
    rows, first, second = _both_halves_dismissed(owner, account)
    _refresh_after_the_version_bump(monkeypatch, owner)
    new = make_transaction(owner, account, transaction_date=date(2027, 1, 15), amount_minor=AMOUNT, description=BILL)

    refresh_recurring_series(owner)

    series = _active()
    assert [item.status for item in series] == [RecurringSeries.Status.SUGGESTED]
    assert _held(series[0]) == {row.pk for row in rows[11:]} | {new.pk}
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == second.status == RecurringSeries.Status.DISMISSED
    assert _held(first) == {row.pk for row in rows[:11]}
    assert _held(second) == {row.pk for row in rows[11:]}


@pytest.mark.django_db
def test_a_next_month_charge_after_a_dismissed_series_suggests_it_again():
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 10))
    dismissed = _stored_half(owner, rows, RecurringSeries.Status.DISMISSED, real_fingerprint=True)
    refresh_recurring_series(owner)
    assert _active() == []
    make_transaction(owner, account, transaction_date=date(2025, 11, 15), amount_minor=AMOUNT, description=BILL)

    refresh_recurring_series(owner)

    series = _active()
    assert [item.status for item in series] == [RecurringSeries.Status.SUGGESTED]
    assert series[0].members.count() == 11
    dismissed.refresh_from_db()
    assert dismissed.status == RecurringSeries.Status.DISMISSED


def _dismissed_run_then(owner, account, *, after, gap):
    """18 monthly charges from 2025-01-15 stored as one dismissed series, then `after` more charges.

    With `gap` the month after the dismissed run is skipped. The later
    charges are held by no series.
    """
    dates = _months(date(2025, 1, 15), 18 + after + (1 if gap else 0), missing={18} if gap else ())
    rows = _charges(owner, account, dates)
    dismissed = _stored_half(owner, rows[:18], RecurringSeries.Status.DISMISSED, real_fingerprint=True)
    return rows, dismissed


def _refresh_after_the_version_bump(monkeypatch, owner):
    monkeypatch.setattr(recurring_services, "DETECTION_VERSION", "2")
    before_bump = recurring_services._inputs_signature(owner)
    Person.objects.filter(pk=owner.pk).update(recurring_inputs_signature=before_bump)
    monkeypatch.undo()
    refresh_recurring_series(owner, only_if_changed=True)
    assert Person.objects.get(pk=owner.pk).recurring_inputs_signature != before_bump


def _assert_dismissal_held(dismissed, held_before):
    dismissed.refresh_from_db()
    assert dismissed.status == RecurringSeries.Status.DISMISSED
    assert _held(dismissed) == held_before
    assert not RecurringSeriesMember.objects.filter(transaction_id__in=held_before).exclude(series=dismissed).exists()


@pytest.mark.django_db
def test_a_dismissed_bill_with_one_charge_after_a_skipped_month_is_not_suggested_again(monkeypatch):
    """Base ca8c413 shows nothing new: the dismissed 18 and no other series."""
    owner, account = _setup()
    rows, dismissed = _dismissed_run_then(owner, account, after=1, gap=True)
    held_before = _held(dismissed)

    _refresh_after_the_version_bump(monkeypatch, owner)

    _assert_dismissal_held(dismissed, held_before)
    assert _active() == []


@pytest.mark.django_db
def test_two_charges_after_a_skipped_month_of_a_dismissed_bill_are_only_a_possible_series(monkeypatch):
    """Base ca8c413 gives a `possible` of the 2 later charges, holding no dismissed charge."""
    owner, account = _setup()
    rows, dismissed = _dismissed_run_then(owner, account, after=2, gap=True)
    held_before = _held(dismissed)

    _refresh_after_the_version_bump(monkeypatch, owner)

    _assert_dismissal_held(dismissed, held_before)
    series = _active()
    assert [item.status for item in series] == [RecurringSeries.Status.POSSIBLE]
    assert _held(series[0]) == {row.pk for row in rows[18:]}


@pytest.mark.django_db
def test_three_charges_after_a_skipped_month_of_a_dismissed_bill_are_suggested_on_their_own(monkeypatch):
    """Base ca8c413 suggests the 3 later charges, holding no dismissed charge."""
    owner, account = _setup()
    rows, dismissed = _dismissed_run_then(owner, account, after=3, gap=True)
    held_before = _held(dismissed)

    _refresh_after_the_version_bump(monkeypatch, owner)

    _assert_dismissal_held(dismissed, held_before)
    series = _active()
    assert [item.status for item in series] == [RecurringSeries.Status.SUGGESTED]
    assert _held(series[0]) == {row.pk for row in rows[18:]}


@pytest.mark.django_db
def test_a_charge_right_after_a_dismissed_run_still_suggests_the_bill_as_on_main(monkeypatch):
    """Regular growth, no skipped month: base ca8c413 suggests all 19, the 18 dismissed charges included."""
    owner, account = _setup()
    rows, dismissed = _dismissed_run_then(owner, account, after=1, gap=False)
    held_before = _held(dismissed)

    _refresh_after_the_version_bump(monkeypatch, owner)

    dismissed.refresh_from_db()
    assert dismissed.status == RecurringSeries.Status.DISMISSED
    assert _held(dismissed) == held_before
    series = _active()
    assert [item.status for item in series] == [RecurringSeries.Status.SUGGESTED]
    assert _held(series[0]) == {row.pk for row in rows}


@pytest.mark.django_db
def test_a_new_charge_after_a_skipped_month_of_a_dismissed_bill_behaves_as_on_main(monkeypatch):
    """Base ca8c413: the possible of 2 becomes a suggestion of 3, still holding no dismissed charge."""
    owner, account = _setup()
    rows, dismissed = _dismissed_run_then(owner, account, after=2, gap=True)
    held_before = _held(dismissed)
    _refresh_after_the_version_bump(monkeypatch, owner)
    new = make_transaction(owner, account, transaction_date=date(2026, 10, 15), amount_minor=AMOUNT, description=BILL)

    refresh_recurring_series(owner)

    _assert_dismissal_held(dismissed, held_before)
    series = _active()
    assert [item.status for item in series] == [RecurringSeries.Status.SUGGESTED]
    assert _held(series[0]) == {row.pk for row in rows[18:]} | {new.pk}


@pytest.mark.django_db
@pytest.mark.parametrize(("before", "status"), [(2, RecurringSeries.Status.POSSIBLE), (3, RecurringSeries.Status.SUGGESTED)])
def test_charges_before_a_skipped_month_and_a_dismissed_run_are_judged_alone(monkeypatch, before, status):
    """The mirror layout: `before` unheld charges, a skipped month, then 18 charges stored as one dismissed series.

    Base ca8c413 gives a `possible` of 2 or a suggestion of 3 holding no dismissed charge.
    """
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), before + 1 + 18, missing={before}))
    dismissed = _stored_half(owner, rows[before:], RecurringSeries.Status.DISMISSED, real_fingerprint=True)
    held_before = _held(dismissed)

    _refresh_after_the_version_bump(monkeypatch, owner)

    _assert_dismissal_held(dismissed, held_before)
    series = _active()
    assert [item.status for item in series] == [status]
    assert _held(series[0]) == {row.pk for row in rows[:before]}


@pytest.mark.django_db
def test_a_dismissed_run_between_two_skipped_months_keeps_the_suggestions_on_either_side_apart(monkeypatch):
    """Base ca8c413: suggestion A of 3, dismissed D of 10 and suggestion C of 3, each as stored."""
    owner, account = _setup()
    rows = _charges(owner, account, _months(date(2025, 1, 15), 18, missing={3, 14}))
    first = _stored_half(owner, rows[:3], RecurringSeries.Status.SUGGESTED, real_fingerprint=True)
    dismissed = _stored_half(owner, rows[3:13], RecurringSeries.Status.DISMISSED, real_fingerprint=True)
    last = _stored_half(owner, rows[13:], RecurringSeries.Status.SUGGESTED, real_fingerprint=True)
    held_before = _held(dismissed)

    _refresh_after_the_version_bump(monkeypatch, owner)

    _assert_dismissal_held(dismissed, held_before)
    assert [series.pk for series in _active()] == [first.pk, last.pk]
    assert _held(first) == {row.pk for row in rows[:3]}
    assert _held(last) == {row.pk for row in rows[13:]}
