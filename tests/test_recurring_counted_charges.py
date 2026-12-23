"""Only charges that count make up a bill: one corrected to 0.00 or to a credit, or marked as a transfer, does not.

However a series is recomputed, its usual amount comes from the charges that
count at that moment, also when a page was opened before a charge was
corrected. Synthetic data only.
"""

from datetime import date, datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from finance import recurring_services
from finance.alert_services import run_daily_alert_pass
from finance.models import Account, PlannedItem, RecurringSeries, Transaction, TransactionCorrectionHistory
from finance.recurring_services import (
    add_recurring_members,
    confirm_recurring_series,
    create_manual_series,
    refresh_recurring_series,
    set_recurring_series_note,
)
from finance.untracked_transfers import mark_untracked_transfer
from tests.test_alerts import signed_in
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction
from tests.test_recurring_planned_item_notice import NOTICE, PLAN_NAME, _plan, _post
from tests.test_recurring_series_eligibility import _correct_amount

pytestmark = pytest.mark.django_db

GYM = "Synthetic Gym"
SHOP = "Synthetic Shop"
GYM_MINOR = -4321
SHOP_MINOR = -777


def _to_zero(person, row):
    _correct_amount(person, row, Decimal("0.00"))


def _to_credit(person, row):
    _correct_amount(person, row, Decimal("5.00"))


def _to_transfer(person, row):
    mark_untracked_transfer(person, row.pk)


UNCOUNTED = {"zero": _to_zero, "credit": _to_credit, "transfer": _to_transfer}
every_uncounted = pytest.mark.parametrize("uncount", list(UNCOUNTED.values()), ids=list(UNCOUNTED))


def _suggestion():
    person = make_person("builder")
    make_household(person)
    card = make_account(person, name="Synthetic Builder Card")
    rows = add_monthly_charges(person, card, description=GYM, amount_minor=GYM_MINOR, count=4)
    refresh_recurring_series(person)
    return person, card, rows, RecurringSeries.objects.get(person=person)


def _bill():
    person, card, rows, series = _suggestion()
    confirm_recurring_series(person, series.pk)
    return person, card, rows, series


def _shop_charge(person, account, on=date(2026, 5, 20)):
    return make_transaction(person, account, transaction_date=on, amount_minor=SHOP_MINOR, description=SHOP)


def _assert_on(series, rows, amount_minor):
    """The series is active, holds exactly rows, and takes its usual amount and reasons from them."""
    series.refresh_from_db()
    assert set(series.members.values_list("transaction_id", flat=True)) == {row.pk for row in rows}
    assert (series.is_active, series.typical_amount_minor) == (True, amount_minor)
    assert f"{len(rows)} occurrences" in " ".join(series.reasons)


@every_uncounted
def test_the_page_loads_when_a_suggestion_keeps_only_a_charge_added_by_hand(uncount):
    person, card, rows, series = _suggestion()
    extra = _shop_charge(person, card)
    add_recurring_members(person, series.pk, [extra.pk])
    for row in rows:
        uncount(person, row)

    assert signed_in(person).get(reverse("recurring-review")).status_code == 200

    _assert_on(series, [extra], SHOP_MINOR)
    assert (series.display_name, series.merchant_key) == (SHOP, "synthetic shop")


@every_uncounted
def test_the_daily_pass_finishes_when_a_suggestion_keeps_only_a_charge_added_by_hand(uncount):
    person, card, rows, series = _suggestion()
    extra = _shop_charge(person, card)
    add_recurring_members(person, series.pk, [extra.pk])
    for row in rows:
        uncount(person, row)

    # Raises when any member's refresh fails.
    run_daily_alert_pass(today=date(2026, 6, 1))

    _assert_on(series, [extra], SHOP_MINOR)


@every_uncounted
def test_a_suggestion_goes_when_the_charge_added_by_hand_does_not_count_either(uncount):
    person, card, rows, series = _suggestion()
    extra = _shop_charge(person, card)
    add_recurring_members(person, series.pk, [extra.pk])
    for row in [*rows, extra]:
        uncount(person, row)

    assert signed_in(person).get(reverse("recurring-review")).status_code == 200

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


@every_uncounted
def test_removing_a_charge_leaves_a_bill_the_charges_that_count(uncount):
    person, _card, rows, series = _bill()
    for row in rows[1:3]:
        uncount(person, row)

    page = _post(signed_in(person), series, "remove", transaction_id=rows[0].pk)

    assert page.status_code == 200
    _assert_on(series, rows[3:], GYM_MINOR)


@every_uncounted
def test_keeping_a_cancelled_bill_leaves_it_the_charges_that_count(uncount):
    person, _card, rows, series = _bill()
    RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=timezone.make_aware(datetime(2026, 4, 1)))
    for row in rows[:2]:
        uncount(person, row)

    page = _post(signed_in(person), series, "keep_cancelled")

    assert page.status_code == 200
    _assert_on(series, rows[2:3], GYM_MINOR)


@every_uncounted
def test_adding_a_charge_leaves_a_bill_the_charges_that_count(uncount):
    person, card, rows, series = _bill()
    extra = _shop_charge(person, card)
    for row in rows[:3]:
        uncount(person, row)

    page = _post(signed_in(person), series, "add", transaction_id=[extra.pk])

    assert page.status_code == 200
    # The latest two charges set the usual amount.
    _assert_on(series, [rows[3], extra], recurring_services.typical_amount_minor_from([rows[3], extra]))


@every_uncounted
@pytest.mark.parametrize("side", ["source", "target"])
def test_a_merge_leaves_a_bill_the_charges_that_count(side, uncount):
    person, card, rows, target = _bill()
    shop = [_shop_charge(person, card, date(2026, month, 3)) for month in (1, 3, 8)]
    source = create_manual_series(person, "Synthetic Source", "monthly", [row.pk for row in shop])
    gone, kept, amount = (shop, rows, GYM_MINOR) if side == "source" else (rows, shop, SHOP_MINOR)
    for row in gone:
        uncount(person, row)

    page = _post(signed_in(person), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    _assert_on(target, kept, amount)


def _joint_bill(note=""):
    owner, builder = make_person("owner"), make_person("builder")
    household = make_household(owner, builder)
    joint = make_account(
        owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    rows = add_monthly_charges(owner, joint, description=GYM, amount_minor=GYM_MINOR, count=4)
    refresh_recurring_series(builder)
    series = RecurringSeries.objects.get(person=builder)
    confirm_recurring_series(builder, series.pk)
    if note:
        set_recurring_series_note(builder, series.pk, note)
    return owner, builder, rows, series


def _remove_the_last_one_that_counts(client, series, rows):
    return _post(client, series, "remove", transaction_id=rows[-1].pk)


def _keep_cancelled_without_the_last_one_that_counts(client, series, _rows):
    RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=timezone.make_aware(datetime(2026, 4, 1)))
    return _post(client, series, "keep_cancelled")


by_hand = pytest.mark.parametrize(
    "lose", [_remove_the_last_one_that_counts, _keep_cancelled_without_the_last_one_that_counts],
    ids=["remove", "keep_cancelled"],
)


@by_hand
@every_uncounted
def test_a_joint_bill_left_with_no_charge_that_counts_goes_and_says_so_on_its_planned_item(uncount, lose):
    owner, builder, rows, series = _joint_bill()
    item = _plan(builder, series)
    for row in rows[:3]:
        uncount(owner, row)

    page = lose(signed_in(builder), series, rows)

    assert page.status_code == 200
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id is None
    assert NOTICE in page.content
    assert PLAN_NAME.encode() in page.content


@by_hand
@every_uncounted
def test_a_bill_of_own_charges_left_with_none_that_counts_is_kept_inactive(uncount, lose):
    person, _card, rows, series = _bill()
    item = _plan(person, series)
    for row in rows[:3]:
        uncount(person, row)

    page = lose(signed_in(person), series, rows)

    assert page.status_code == 200
    series.refresh_from_db()
    assert (series.is_active, series.status) == (False, RecurringSeries.Status.CONFIRMED)
    assert not series.members.exists()
    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id == series.pk
    assert NOTICE not in page.content


@every_uncounted
def test_merging_two_bills_with_no_charge_that_counts_says_so_on_the_planned_item(uncount):
    owner, builder, rows, target = _joint_bill()
    joint = rows[0].account
    shop = [_shop_charge(owner, joint, date(2026, month, 3)) for month in (1, 3, 8)]
    source = create_manual_series(builder, "Synthetic Source", "monthly", [row.pk for row in shop])
    item = _plan(builder, target)
    for row in [*rows, *shop]:
        uncount(owner, row)

    page = _post(signed_in(builder), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    assert not RecurringSeries.objects.filter(person=builder).exists()
    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id is None
    assert NOTICE in page.content


@every_uncounted
def test_a_charge_added_to_a_bill_gets_the_note_under_the_name_of_the_charges_that_count(uncount):
    owner, builder, rows, series = _joint_bill(note="Synthetic note")
    card = make_account(builder, name="Synthetic Builder Card")
    extra = _shop_charge(builder, card)
    for row in rows:
        uncount(owner, row)

    page = _post(signed_in(builder), series, "add", transaction_id=[extra.pk])

    assert page.status_code == 200
    _assert_on(series, [extra], SHOP_MINOR)
    assert series.display_name == SHOP
    assert Transaction.objects.get(pk=extra.pk).note == "Synthetic note"
    recorded = TransactionCorrectionHistory.objects.get(transaction=extra, field_name="note").new_description
    assert recorded.endswith(f"(recurring: {SHOP})")


def test_a_charge_corrected_while_a_refresh_waits_for_the_household_is_dropped(monkeypatch):
    person, card, rows, series = _bill()
    extra = _shop_charge(person, card)
    add_recurring_members(person, series.pk, [extra.pk])
    real_lock = recurring_services.lock_actor_household

    def correct_then_lock(actor):
        # Another request holds the lock first and corrects every gym charge.
        Transaction.objects.filter(pk__in=[row.pk for row in rows]).update(amount_minor=0)
        return real_lock(actor)

    monkeypatch.setattr(recurring_services, "lock_actor_household", correct_then_lock)
    refresh_recurring_series(person)

    _assert_on(series, [extra], SHOP_MINOR)
