"""Charges marked as transfers leave everything a bill shows once a refresh runs. Synthetic data only.

A confirmed bill keeps none of the charges that stop counting: its alerts,
the bills calendar, the price flag, the weekly digest and the totals read
only the charges it still counts, and a mixed bill takes its name from them.
"""

from datetime import date, timedelta

import pytest
from django.utils import timezone

from finance.alert_services import alerts_for
from finance.bills_calendar import build_month, first_below_in_next_days, save_calendar_settings
from finance.export import collect_export_tables
from finance.lifecycle_services import leave_household, unshare_account
from finance.models import Account, RecurringSeries, RecurringSeriesMember
from finance.recurring_review import acknowledged_amounts, price_change_percent_for, price_changes
from finance.recurring_services import (
    add_recurring_members,
    confirm_recurring_series,
    confirmed_totals,
    create_manual_series,
    dismiss_price_change,
    refresh_recurring_series,
)
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from finance.weekly_digest import _new_series
from tests.test_bills_calendar import add_snapshot
from tests.test_recurring import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

NAME = "Synthetic Zqx Gym"
AMOUNT_MINOR = -4321
OWN_NAME = "Synthetic Own Shop"
JOINT_NAME = "Synthetic Joint Shop"


def _household(share_mode, *, owned_by="owner"):
    owner = make_person("owner")
    builder = make_person("builder")
    household = make_household(owner, builder)
    account = make_account(
        builder if owned_by == "builder" else owner,
        name="Synthetic Joint",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=share_mode,
    )
    card = make_account(builder, name="Synthetic Builder Card")
    return owner, builder, account, card


def _charge(person, account, on, amount_minor, description=NAME):
    return make_transaction(person, account, transaction_date=on, amount_minor=amount_minor, description=description)


def _confirmed(builder, *, today):
    refresh_recurring_series(builder, today=today)
    series = RecurringSeries.objects.get(person=builder, display_name=NAME)
    confirm_recurring_series(builder, series.pk)
    return series


def _titles(person, text):
    return [title for title in alerts_for(person).values_list("title", flat=True) if text in title.lower()]


def _lose_sight(sight_loss, owner, builder, account):
    if sight_loss == "unshare":
        unshare_account(account.owner, account.pk)
    elif sight_loss == "owner_leaves":
        leave_household(owner)
    else:
        leave_household(builder)


# Own charges the builder adds by hand, and the day the review alert is due:
# one charge whose next one is missed, a price step, and a chain of their own.
OWN_CHARGES = {
    "missed": ((date(2026, 5, 20), -777),),
    "price": ((date(2026, 5, 20), -777), (date(2026, 6, 20), -777), (date(2026, 7, 20), -999)),
    "own_chain_missed": ((date(2026, 5, 20), -777), (date(2026, 6, 20), -777), (date(2026, 7, 20), -777)),
}
ALERT_DAY = {"missed": date(2026, 7, 10), "price": date(2026, 7, 21), "own_chain_missed": date(2026, 9, 1)}


@pytest.mark.parametrize("sight_loss", ["unshare", "owner_leaves", "builder_leaves"])
@pytest.mark.parametrize("kind", list(OWN_CHARGES))
def test_a_review_alert_names_nothing_of_marked_charges_once_they_leave_sight(kind, sight_loss):
    owner, builder, lent, card = _household(Account.ShareMode.LENT)
    rows = [_charge(owner, lent, date(2026, month, 15), AMOUNT_MINOR) for month in (1, 2, 3, 4)]
    series = _confirmed(builder, today=date(2026, 4, 16))
    own = [_charge(builder, card, on, minor, OWN_NAME) for on, minor in OWN_CHARGES[kind]]
    add_recurring_members(builder, series.pk, [row.pk for row in own])
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    today = ALERT_DAY[kind]
    refresh_recurring_series(builder, today=today)
    # A review alert is raised for the bill.
    assert _titles(builder, "was expected") or _titles(builder, "changed from")

    _lose_sight(sight_loss, owner, builder, lent)
    # Before the builder's next refresh, and after it.
    assert _titles(builder, "zqx") == []
    assert _titles(owner, "own shop") == []
    refresh_recurring_series(builder, only_if_changed=True, today=today)
    refresh_recurring_series(builder, today=today)
    assert _titles(builder, "zqx") == []
    assert _titles(owner, "own shop") == []


@pytest.mark.parametrize("kind", ["missed", "price"])
def test_a_review_alert_never_sends_the_other_member_a_name_from_private_charges(kind):
    owner, builder, joint, card = _household(Account.ShareMode.CO_OWNED)
    private = [_charge(builder, card, date(2026, month, 15), AMOUNT_MINOR) for month in (1, 2, 3, 4)]
    series = _confirmed(builder, today=date(2026, 4, 16))
    shared = [_charge(owner, joint, on, minor, JOINT_NAME) for on, minor in OWN_CHARGES[kind]]
    extra = _charge(owner, joint, date(2026, 4, 28), -777, JOINT_NAME)
    add_recurring_members(builder, series.pk, [row.pk for row in [*shared, extra]])
    for row in [*private, extra]:
        mark_untracked_transfer(builder, row.pk)

    today = ALERT_DAY[kind]
    refresh_recurring_series(builder, today=today)
    # A review alert reaches both members, named after the shared charges.
    assert _titles(owner, "zqx") == []
    assert _titles(owner, "joint shop")
    refresh_recurring_series(builder, today=today)
    refresh_recurring_series(owner, today=today)
    assert _titles(owner, "zqx") == []


def test_a_review_alert_keeps_no_name_from_a_lent_account_once_it_is_unshared():
    owner, builder, lent, _card = _household(Account.ShareMode.LENT, owned_by="builder")
    joint = make_account(
        owner, name="Synthetic Shared", scope=Account.Scope.HOUSEHOLD, household=lent.household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    rows = [_charge(builder, lent, date(2026, month, 15), AMOUNT_MINOR) for month in (1, 2, 3, 4)]
    series = _confirmed(builder, today=date(2026, 4, 16))
    remaining = _charge(owner, joint, date(2026, 5, 20), -777, JOINT_NAME)
    extra = _charge(owner, joint, date(2026, 4, 28), -777, JOINT_NAME)
    add_recurring_members(builder, series.pk, [remaining.pk, extra.pk])
    for row in [*rows, extra]:
        mark_untracked_transfer(builder, row.pk)
    today = date(2026, 7, 10)
    refresh_recurring_series(builder, today=today)
    assert _titles(owner, "was expected")

    unshare_account(builder, lent.pk)
    # Before a refresh, and after both members' refreshes.
    assert _titles(owner, "zqx") == []
    refresh_recurring_series(builder, today=today)
    refresh_recurring_series(owner, today=today)
    assert _titles(owner, "zqx") == []


CALENDAR_DAY = date(2026, 5, 15)


def _bill_with_a_marked_charge_on_another_account(marked_on):
    """Four own charges on checking, and one more on the other member's lent account, which they mark."""
    owner, builder, lent, _card = _household(Account.ShareMode.LENT)
    checking = make_account(builder, name="Synthetic Builder Checking", account_type=Account.Type.CHECKING)
    for month in (1, 2, 3, 4):
        _charge(builder, checking, date(2026, month, 15), AMOUNT_MINOR)
    marked = _charge(owner, lent, marked_on, AMOUNT_MINOR)
    series = _confirmed(builder, today=CALENDAR_DAY)
    if not series.members.filter(transaction=marked).exists():
        add_recurring_members(builder, series.pk, [marked.pk])
    mark_untracked_transfer(owner, marked.pk)
    refresh_recurring_series(builder, today=CALENDAR_DAY)
    return builder, checking, lent


def _day_balance(builder, account_ids):
    calendar = build_month(builder, year=2026, month=5, today=CALENDAR_DAY, account_ids=account_ids)
    return {row.date: row.balance_minor for row in calendar.days}[CALENDAR_DAY]


def test_a_marked_charge_on_another_account_leaves_the_bill_due_on_its_own():
    builder, checking, _lent = _bill_with_a_marked_charge_on_another_account(date(2026, 4, 17))
    add_snapshot(checking, CALENDAR_DAY - timedelta(days=1), 4000)
    save_calendar_settings(builder, account_ids=[checking.pk], threshold_minor=0)

    # The bill's 43.21 due today comes out of checking, so the shortfall shows.
    assert _day_balance(builder, [checking.pk]) == 4000 + AMOUNT_MINOR
    assert first_below_in_next_days(builder, today=CALENDAR_DAY) == CALENDAR_DAY


def test_a_marked_charge_dated_today_does_not_stand_in_for_the_bill():
    builder, checking, lent = _bill_with_a_marked_charge_on_another_account(CALENDAR_DAY)
    add_snapshot(checking, CALENDAR_DAY - timedelta(days=1), 4000)
    add_snapshot(lent, CALENDAR_DAY - timedelta(days=1), 4000)
    save_calendar_settings(builder, account_ids=[checking.pk, lent.pk], threshold_minor=0)

    # The marked charge posted today and the bill still due both count.
    assert _day_balance(builder, [checking.pk, lent.pk]) == 8000 + 2 * AMOUNT_MINOR
    assert first_below_in_next_days(builder, today=CALENDAR_DAY) == CALENDAR_DAY


def _flagged(builder, series):
    live = RecurringSeries.objects.get(pk=series.pk)
    return [change.new_minor for change in price_changes(
        [live], price_change_percent_for(builder), acknowledged_amounts(builder, [live])
    )]


def test_dismissing_a_price_change_clears_it_when_a_marked_charge_is_the_latest():
    owner, builder, joint, card = _household(Account.ShareMode.CO_OWNED)
    own = [
        _charge(builder, card, date(2026, month, 15), minor)
        for month, minor in ((1, AMOUNT_MINOR), (2, AMOUNT_MINOR), (3, AMOUNT_MINOR), (4, -6000))
    ]
    latest = _charge(owner, joint, date(2026, 5, 15), -5000)
    series = _confirmed(builder, today=date(2026, 5, 16))
    held = set(series.members.values_list("transaction_id", flat=True))
    add_recurring_members(builder, series.pk, [row.pk for row in [*own, latest] if row.pk not in held])
    mark_untracked_transfer(owner, latest.pk)
    refresh_recurring_series(builder, today=date(2026, 5, 16))
    assert _flagged(builder, series) == [-6000]

    dismiss_price_change(builder, series.pk)

    assert _flagged(builder, series) == []


def test_charges_marked_and_unmarked_count_in_one_bill_only():
    owner, builder, joint, _card = _household(Account.ShareMode.CO_OWNED)
    rows = [
        _charge(owner, joint, on, minor, description)
        for on, minor, description in (
            (date(2026, 1, 3), -5000, "Synthetic Plumber"),
            (date(2026, 2, 22), -9000, "Synthetic Gardener"),
            (date(2026, 5, 9), -7000, "Synthetic Cleaner"),
        )
    ]
    create_manual_series(builder, "Builder House Help", RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows])
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    for row in rows:
        unmark_untracked_transfer(owner, row.pk)

    again = create_manual_series(builder, "Builder Again", RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows[:2]])
    refresh_recurring_series(builder)
    refresh_recurring_series(builder)

    active = RecurringSeries.objects.filter(person=builder, is_active=True, status=RecurringSeries.Status.CONFIRMED)
    assert [series.display_name for series in active] == ["Builder Again"]
    for row in rows:
        assert RecurringSeriesMember.objects.filter(transaction=row, series__is_active=True).count() <= 1
    assert confirmed_totals(RecurringSeries.objects.visible_to(builder)) == confirmed_totals(
        RecurringSeries.objects.filter(pk=again.pk)
    )


def test_the_digest_lists_a_new_series_by_the_charges_it_counts():
    owner, builder, joint, card = _household(Account.ShareMode.CO_OWNED)
    today = timezone.localdate()
    old = _charge(owner, joint, today - timedelta(days=400), AMOUNT_MINOR)
    recent = [_charge(builder, card, today - timedelta(days=days), AMOUNT_MINOR) for days in (62, 32, 2)]
    create_manual_series(builder, "Builder Gym", RecurringSeries.Cadence.MONTHLY, [row.pk for row in [old, *recent]])
    mark_untracked_transfer(owner, old.pk)
    refresh_recurring_series(builder)

    listed = [(item.title, item.on) for item in _new_series(builder, today - timedelta(days=3), today)]
    assert listed == [("Builder Gym", today - timedelta(days=62))]


def _exported_values(person, text):
    return [
        (table, key, value)
        for table, rows in collect_export_tables(person).items()
        for row in rows
        for key, value in row.items()
        if (table, key) != ("recurring_series", "note") and text in str(value).lower()
    ]


@pytest.mark.parametrize("own_charges", [1, 3], ids=["one_own_charge", "own_charges_forming_a_chain"])
def test_a_mixed_bill_takes_its_name_from_the_charges_it_keeps_after_others_are_marked(own_charges):
    owner, builder, lent, card = _household(Account.ShareMode.LENT)
    rows = [_charge(owner, lent, date(2026, month, 15), AMOUNT_MINOR) for month in (1, 2, 3, 4)]
    series = _confirmed(builder, today=date(2026, 4, 16))
    own = [_charge(builder, card, date(2026, 5 + index, 20), -777, OWN_NAME) for index in range(own_charges)]
    add_recurring_members(builder, series.pk, [row.pk for row in own])
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder, today=date(2026, 8, 1))

    kept = RecurringSeries.objects.get(pk=series.pk)
    assert (kept.display_name, kept.merchant_key, kept.typical_amount_minor, kept.members.count()) == (
        OWN_NAME, "synthetic own shop", -777, own_charges,
    )
    unshare_account(owner, lent.pk)
    assert _exported_values(builder, "zqx") == []
    refresh_recurring_series(builder, today=date(2026, 8, 1))
    assert _exported_values(builder, "zqx") == []
