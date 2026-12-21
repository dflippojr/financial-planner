"""Projections leave out a recurring series that may have ended (#975).

A confirmed series whose next expected charge is two or more cadence periods
past today adds nothing to the forecast, bills calendar or funding plan until
it charges again. It is not cancelled and its review card and alerts stay.
"""

from datetime import date, timedelta
from hashlib import sha256
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse

from finance.bills_calendar import build_month
from finance.models import Account, Alert, ImportBatch, RecurringSeries, RecurringSeriesMember
from finance.planning_services import projected_months_for, projection_inputs_and_ended, visible_projection_inputs
from finance.recurring_review import (
    ENDED_AFTER_PERIODS,
    missed_charge,
    next_expected_date,
    raise_recurring_review_alerts,
)
from finance.recurring_services import cadence_interval_days
from finance.savings_goal_plan import build_funding_plan
from tests.test_projection import PASSWORD, make_account, make_household, make_person, make_transaction


TODAY = date(2026, 12, 15)
MONTHLY = RecurringSeries.Cadence.MONTHLY
NOTE = "Not counted:"


def _charge(series, account, charge_date):
    txn = make_transaction(
        series.person,
        account,
        transaction_date=charge_date,
        amount_minor=series.typical_amount_minor,
        fingerprint=sha256(f"{series.pk}-{charge_date}".encode()).hexdigest(),
    )
    RecurringSeriesMember.objects.create(series=series, transaction=txn)
    return txn


def _series(person, account, charge_dates, *, name="Synthetic gym", amount_minor=-4000, cadence=MONTHLY):
    series = RecurringSeries.objects.create(
        person=person,
        merchant_key=name.lower(),
        display_name=name,
        cadence=cadence,
        typical_amount_minor=amount_minor,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint=sha256(f"series-{person.pk}-{name}".encode()).hexdigest(),
    )
    for charge_date in charge_dates:
        _charge(series, account, charge_date)
    return series


def _series_ids(principal, today, **filters):
    return [item.source_id for item in visible_projection_inputs(principal, today=today, **filters) if item.source == "series"]


@pytest.mark.django_db
def test_a_series_last_charged_13_months_ago_adds_nothing_to_a_12_month_projection():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    _series(owner, account, [date(2025, 10, 15), date(2025, 11, 15)])

    months = projected_months_for(owner, today=TODAY, horizon=12)

    assert sum(month.spending_minor for month in months) == 0
    assert projection_inputs_and_ended(owner, today=TODAY)[1] == 1


@pytest.mark.django_db
@pytest.mark.parametrize("cadence", [MONTHLY, RecurringSeries.Cadence.WEEKLY, RecurringSeries.Cadence.ANNUAL])
def test_the_boundary_is_exactly_two_periods_past_the_expected_date_as_the_review_says(cadence):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = _series(owner, account, [date(2026, 3, 15)], cadence=cadence)
    expected = next_expected_date(series)
    assert expected is not None
    two_periods = ENDED_AFTER_PERIODS * cadence_interval_days(cadence)

    one_day_short = expected + timedelta(days=two_periods - 1)
    assert _series_ids(owner, one_day_short) == [series.pk]
    assert projection_inputs_and_ended(owner, today=one_day_short)[1] == 0
    assert missed_charge(series, owner, today=one_day_short).may_have_ended is False

    at_two_periods = expected + timedelta(days=two_periods)
    assert _series_ids(owner, at_two_periods) == []
    assert projection_inputs_and_ended(owner, today=at_two_periods)[1] == 1
    assert missed_charge(series, owner, today=at_two_periods).may_have_ended is True


@pytest.mark.django_db
def test_a_series_one_period_overdue_still_projects():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    # Expected Nov 10, missed, and today is a month later: overdue, not ended.
    _series(owner, account, [date(2026, 9, 10), date(2026, 10, 10)])

    months = projected_months_for(owner, today=TODAY, horizon=3)

    assert [month.spending_minor for month in months] == [4000, 4000, 4000]


@pytest.mark.django_db
def test_a_new_matched_charge_brings_the_series_back_at_once():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = _series(owner, account, [date(2025, 10, 15), date(2025, 11, 15)])
    assert sum(month.spending_minor for month in projected_months_for(owner, today=TODAY, horizon=12)) == 0

    _charge(series, account, date(2026, 12, 12))

    months = projected_months_for(owner, today=TODAY, horizon=12)
    assert [month.spending_minor for month in months] == [4000] * 12
    assert projection_inputs_and_ended(owner, today=TODAY)[1] == 0


@pytest.mark.django_db
def test_leaving_a_series_out_changes_nothing_about_the_series_or_its_alerts():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = _series(owner, account, [date(2026, 8, 15), date(2026, 9, 15)])
    # Statements cover the account up to yesterday, so the missed charge is not awaiting an import (#964).
    ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        date_range_start=date(2026, 10, 1),
        date_range_end=TODAY - timedelta(days=1),
        source_file_sha256="c" * 64,
    )
    before = RecurringSeries.objects.filter(pk=series.pk).values().get()

    assert projection_inputs_and_ended(owner, today=TODAY) == ([], 1)
    client = Client()
    client.login(username=owner.user.username, password=PASSWORD)
    for module, name in (
        ("finance.dashboard_views", "home"),
        ("finance.bills_calendar_views", "bills-calendar"),
        ("finance.savings_goal_plan_views", "savings-goal-plan"),
    ):
        with patch(f"{module}.timezone.localdate", return_value=TODAY):
            assert client.get(reverse(name)).status_code == 200

    assert RecurringSeries.objects.filter(pk=series.pk).values().get() == before
    missed = missed_charge(series, owner, today=TODAY)
    assert missed is not None and missed.may_have_ended
    raise_recurring_review_alerts(owner, [series], today=TODAY)
    assert list(Alert.objects.filter(kind=Alert.Kind.RECURRING_MISSED).values_list("title", flat=True)) == [
        "Synthetic gym was expected on 2026-10-15 and was not seen"
    ]
    review = client.get(reverse("recurring-review"))
    assert "May have ended" in review.content.decode()


def _page(person, name, query=None):
    module = {
        "home": "finance.dashboard_views",
        "bills-calendar": "finance.bills_calendar_views",
        "savings-goal-plan": "finance.savings_goal_plan_views",
    }[name]
    client = Client()
    client.login(username=person.user.username, password=PASSWORD)
    with patch(f"{module}.timezone.localdate", return_value=TODAY):
        response = client.get(reverse(name), query or {})
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["home", "bills-calendar", "savings-goal-plan"])
def test_each_projection_page_says_how_many_series_it_left_out(name):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    _series(owner, account, [date(2026, 11, 20)], name="Synthetic current")
    assert NOTE not in _page(owner, name)

    _series(owner, account, [date(2025, 11, 15)], name="Synthetic gym")
    one = _page(owner, name)
    assert "Not counted: 1 recurring charge that may have ended" in one
    assert f'href="{reverse("recurring-review")}"' in one

    _series(owner, account, [date(2026, 1, 5)], name="Synthetic magazine")
    assert "Not counted: 2 recurring charges that may have ended" in _page(owner, name)


@pytest.mark.django_db
def test_a_private_ended_series_never_reaches_another_members_projection_or_note():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    private = make_account(owner, name="Owner Private")
    shared = make_account(member, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    _series(owner, private, [date(2025, 11, 15)], name="Synthetic secret")
    live = _series(member, shared, [date(2026, 11, 20)], name="Synthetic power")

    assert projection_inputs_and_ended(owner, today=TODAY)[1] == 1
    assert projection_inputs_and_ended(member, today=TODAY)[1] == 0
    for scope in ("", Account.Scope.HOUSEHOLD):
        assert _series_ids(member, TODAY, scope=scope) == [live.pk]
    assert projection_inputs_and_ended(owner, today=TODAY, scope=Account.Scope.HOUSEHOLD)[1] == 0
    for name in ("home", "bills-calendar", "savings-goal-plan"):
        assert NOTE not in _page(member, name)
    assert "Synthetic secret" not in _page(member, "bills-calendar")


@pytest.mark.django_db
def test_a_household_bill_that_may_have_ended_is_counted_once_for_every_member():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    ended = _series(owner, shared, [date(2025, 11, 15)], name="Synthetic gym")
    copy = RecurringSeries.objects.create(
        person=member,
        merchant_key="synthetic gym",
        display_name="Synthetic gym",
        cadence=MONTHLY,
        typical_amount_minor=-4000,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint="9" * 64,
    )
    for row in ended.members.all():
        RecurringSeriesMember.objects.create(series=copy, transaction=row.transaction)

    for person in (owner, member):
        assert projection_inputs_and_ended(person, today=TODAY, scope=Account.Scope.HOUSEHOLD) == ([], 1)
        assert build_month(person, year=2026, month=12, today=TODAY, scope=Account.Scope.HOUSEHOLD).ended_series == 1
        assert build_funding_plan(person, today=TODAY, scope="household").ended_series == 1


@pytest.mark.django_db
def test_the_funding_plan_no_longer_counts_an_ended_series_as_already_projected():
    # A series left out of the projection holds none of its charges, so a
    # recent one counts as everyday spending in the baseline like any other
    # spending the projection does not hold (#962).
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    ended = _series(owner, account, [date(2026, 9, 1)], name="Synthetic gym")
    live = _series(owner, account, [date(2026, 11, 20)], name="Synthetic power")

    plan = build_funding_plan(owner, today=TODAY)

    assert plan.ended_series == 1
    assert live.pk in plan.everyday_series_ids
    assert ended.pk not in plan.everyday_series_ids


@pytest.mark.django_db
def test_a_series_that_moved_cards_is_not_called_ended_on_the_old_cards_view():
    # Independent verification of PR 997, finding 1: the view filtered to the
    # old card must judge "ended" on the series' whole history, as Recurring does.
    owner = make_person("owner")
    make_household(owner)
    old = make_account(owner, name="Synthetic old card")
    new = make_account(owner, name="Synthetic new card")
    series = _series(owner, old, [date(2025, 9, 15), date(2025, 10, 15)])
    _charge(series, new, date(2026, 11, 15))
    _charge(series, new, date(2026, 12, 15))

    assert missed_charge(series, owner, today=TODAY) is None  # Recurring: on time, not "May have ended"
    assert projection_inputs_and_ended(owner, today=TODAY, account=old)[1] == 0
    assert NOTE not in _page(owner, "home", {"account": old.pk})


def _recurring_says_ended(person, series):
    """The Recurring page's own answer: its missed card for the series says "May have ended"."""
    client = Client()
    client.login(username=person.user.username, password=PASSWORD)
    with patch("finance.recurring_views.timezone.localdate", return_value=TODAY):
        page = client.get(reverse("recurring-review"))
    assert page.status_code == 200
    missed = [item for item in page.context["missed_charges"] if item.series.pk == series.pk]
    return bool(missed) and missed[0].may_have_ended


OLD_CARD_DATES = [date(2026, 7, 15), date(2026, 8, 15), date(2026, 9, 15)]
NEW_CARD_DATES = [date(2026, 10, 15), date(2026, 11, 15), date(2026, 12, 15)]


def _moved_series(owner):
    """A series that charged an old card until September and a new card since October.

    On the old card alone its next charge was due Oct 15, 61 days before
    TODAY, which is two monthly periods.
    """
    old = make_account(owner, name="Synthetic old card")
    new = make_account(owner, name="Synthetic new card")
    series = _series(owner, old, OLD_CARD_DATES)
    latest = [_charge(series, new, charge_date) for charge_date in NEW_CARD_DATES]
    return series, old, new, latest


def _ended_counts(owner, old):
    return [projection_inputs_and_ended(owner, today=TODAY, **filters)[1] for filters in ({}, {"account": old})]


@pytest.mark.django_db
def test_a_series_charging_on_time_on_a_new_card_is_not_ended_on_the_old_cards_view():
    owner = make_person("owner")
    make_household(owner)
    series, old, _new, _latest = _moved_series(owner)

    assert _recurring_says_ended(owner, series) is False
    assert _ended_counts(owner, old) == [0, 0]
    assert NOTE not in _page(owner, "home", {"account": old.pk})


@pytest.mark.django_db
def test_a_latest_charge_on_an_archived_account_gets_the_same_ended_answer_as_recurring():
    # Archiving the new card leaves only the old card's charges in the
    # series' history, here and on Recurring (whose refresh drops the rest).
    from finance.lifecycle_services import archive_account

    owner = make_person("owner")
    make_household(owner)
    series, old, new, _latest = _moved_series(owner)
    archive_account(owner, new.pk)

    before_refresh = _ended_counts(owner, old)
    assert _recurring_says_ended(owner, series) is True
    assert before_refresh == _ended_counts(owner, old) == [1, 1]
    series.refresh_from_db()
    assert (series.status, series.is_active, series.cancelled_at) == (RecurringSeries.Status.CONFIRMED, True, None)


@pytest.mark.django_db
def test_a_latest_charge_that_is_excluded_gets_the_same_ended_answer_as_recurring():
    from finance.untracked_transfers import mark_untracked_transfer

    owner = make_person("owner")
    make_household(owner)
    series, old, _new, latest = _moved_series(owner)
    for txn in latest:
        mark_untracked_transfer(owner, txn.pk)

    before_refresh = _ended_counts(owner, old)
    assert _recurring_says_ended(owner, series) is True
    assert before_refresh == _ended_counts(owner, old) == [1, 1]


@pytest.mark.django_db
def test_a_series_not_ended_projects_on_the_old_cards_view_exactly_as_before():
    # Not ended by its whole history, the series keeps the projection it had
    # before #975: from the selected account's own charges.
    owner = make_person("owner")
    make_household(owner)
    series, old, new, _latest = _moved_series(owner)

    for account, start in ((old, date(2026, 10, 15)), (new, date(2027, 1, 15))):
        inputs, ended = projection_inputs_and_ended(owner, today=TODAY, account=account)
        assert ended == 0
        assert [(item.source_id, item.start) for item in inputs] == [(series.pk, start)]


@pytest.mark.django_db
def test_a_charge_on_an_account_the_member_cannot_see_never_reaches_their_projection():
    # The owner's bill charged the joint account until September and the
    # owner's private card since. The series holds a private charge, so it is
    # the owner's alone (#446): the member neither projects it nor hears it ended.
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    joint = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    private = make_account(owner, name="Owner Private")
    series = _series(owner, joint, OLD_CARD_DATES, name="Synthetic secret")
    for charge_date in NEW_CARD_DATES:
        _charge(series, private, charge_date)

    for scope in ("", Account.Scope.HOUSEHOLD):
        assert projection_inputs_and_ended(member, today=TODAY, scope=scope) == ([], 0)
    assert projection_inputs_and_ended(member, today=TODAY, account=joint, scope=Account.Scope.HOUSEHOLD) == ([], 0)
    for name in ("home", "bills-calendar", "savings-goal-plan"):
        page = _page(member, name)
        assert NOTE not in page
        assert "Synthetic secret" not in page
    # The owner sees the whole history: charging now, so projected, not ended, in every view.
    assert _recurring_says_ended(owner, series) is False
    assert _series_ids(owner, TODAY) == [series.pk]
    assert projection_inputs_and_ended(owner, today=TODAY, account=joint)[1] == 0


@pytest.mark.django_db
def test_a_household_bill_that_moved_accounts_is_judged_whole_in_a_single_account_view():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    old = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    new = make_account(owner, name="Synthetic Joint Two", scope=Account.Scope.HOUSEHOLD, household=household)
    series = _series(owner, old, OLD_CARD_DATES, name="Synthetic power")
    for charge_date in NEW_CARD_DATES:
        _charge(series, new, charge_date)

    for person in (owner, member):
        for account in (old, new):
            inputs, ended = projection_inputs_and_ended(
                person, today=TODAY, account=account, scope=Account.Scope.HOUSEHOLD
            )
            assert ended == 0
            assert [(item.source_id, item.start) for item in inputs] == [(series.pk, date(2027, 1, 15))]
