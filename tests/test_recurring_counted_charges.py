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
from finance.lifecycle_services import unshare_account
from finance.models import (
    Account,
    PlannedItem,
    RecurringPriceAcknowledgement,
    RecurringSeries,
    Transaction,
    TransactionCorrectionHistory,
)
from finance.recurring_services import (
    add_recurring_members,
    confirm_recurring_series,
    create_manual_series,
    dismiss_price_change,
    refresh_recurring_series,
    remove_recurring_member,
    set_recurring_series_kind,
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
    # Another request holds the lock first and corrects every gym charge.
    gym_ids = [row.pk for row in rows]
    _while_a_refresh_waits(monkeypatch, lambda: Transaction.objects.filter(pk__in=gym_ids).update(amount_minor=0))
    refresh_recurring_series(person)

    _assert_on(series, [extra], SHOP_MINOR)


def _lent_shop_bill():
    """Another member's lent account, and the builder's bill of its charges with a note, a kind and a dismissed price."""
    owner, builder = make_person("owner"), make_person("builder")
    household = make_household(owner, builder)
    lent = make_account(
        owner, name="Synthetic Lent", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.LENT,
    )
    shop = [_shop_charge(owner, lent, date(2026, month, 3)) for month in (1, 3, 8)]
    source = create_manual_series(builder, "Synthetic Source", "monthly", [row.pk for row in shop])
    set_recurring_series_note(builder, source.pk, "Synthetic source note")
    set_recurring_series_kind(builder, source.pk, RecurringSeries.Kind.SUBSCRIPTION)
    dismiss_price_change(builder, source.pk)
    return owner, builder, shop, source


def _own_gym_suggestion(builder):
    card = make_account(builder, name="Synthetic Builder Card")
    rows = add_monthly_charges(builder, card, description=GYM, amount_minor=GYM_MINOR, count=4)
    refresh_recurring_series(builder)
    return rows, RecurringSeries.objects.get(person=builder, display_name=GYM)


def _assert_took_nothing(target):
    target.refresh_from_db()
    assert (target.note, target.note_updated_at, target.kind_set_at) == ("", None, None)
    assert not RecurringPriceAcknowledgement.objects.filter(series=target).exists()


@every_uncounted
@pytest.mark.parametrize("target_counts", [True, False], ids=["target_counts", "neither_counts"])
def test_a_merge_takes_nothing_from_a_bill_with_no_charge_that_counts(target_counts, uncount):
    owner, builder, shop, source = _lent_shop_bill()
    rows, target = _own_gym_suggestion(builder)
    confirm_recurring_series(builder, target.pk)
    for row in shop:
        uncount(owner, row)
    if not target_counts:
        for row in rows:
            uncount(builder, row)

    page = _post(signed_in(builder), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    assert not RecurringSeries.objects.filter(pk=source.pk).exists()
    _assert_took_nothing(target)
    assert target.display_name == GYM
    if target_counts:
        _assert_on(target, rows, GYM_MINOR)
    else:
        assert target.is_active is False


def test_a_suggestion_stays_one_when_the_bill_merged_into_it_has_no_charge_that_counts():
    owner, builder, shop, source = _lent_shop_bill()
    rows, target = _own_gym_suggestion(builder)
    for row in shop:
        _to_transfer(owner, row)

    page = _post(signed_in(builder), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    _assert_took_nothing(target)
    _assert_on(target, rows, GYM_MINOR)
    assert (target.status, target.confirmed_at) == (RecurringSeries.Status.SUGGESTED, None)


def test_a_charge_corrected_while_a_bill_is_recomputed_never_gives_it_an_amount_of_zero(monkeypatch):
    # No household, so nothing makes the correction wait for the change to the bill.
    person = make_person("solo")
    card = make_account(person, name="Synthetic Solo Card")
    rows = add_monthly_charges(person, card, description=GYM, amount_minor=GYM_MINOR, count=4)
    series = create_manual_series(person, GYM, "monthly", [row.pk for row in rows])
    _to_zero(person, rows[0])
    judge = recurring_services._others_charges

    def judge_then_correct(*args):
        # Called once the charges that count are known.
        Transaction.objects.filter(pk__in=[row.pk for row in rows[2:]]).update(amount_minor=0)
        return judge(*args)

    monkeypatch.setattr(recurring_services, "_others_charges", judge_then_correct)
    remove_recurring_member(person, series.pk, rows[1].pk)

    _assert_on(series, rows[2:], GYM_MINOR)
    refresh_recurring_series(person, only_if_changed=True)
    series.refresh_from_db()
    assert series.is_active is False


def _while_a_refresh_waits(monkeypatch, change):
    """Run change once, after detection and just before the refresh opens the transaction it writes in.

    Another request's change is committed, so it must not sit inside that
    transaction: a refused write rolls back to its start (#958).
    """
    real_write = recurring_services._write_detected
    pending = [change]

    def change_then_write(*args, **kwargs):
        if pending:
            pending.pop()()
        return real_write(*args, **kwargs)

    monkeypatch.setattr(recurring_services, "_write_detected", change_then_write)


def _after_the_check(monkeypatch, change):
    """Run change once, after a refresh has checked that its charges are current and before it writes.

    Not every change waits for the locks a refresh holds, so what it writes is judged again then.
    """
    real_read = recurring_services._replaced_by_planned_items
    pending = [change]

    def change_then_read(*args):
        if pending:
            pending.pop()()
        return real_read(*args)

    monkeypatch.setattr(recurring_services, "_replaced_by_planned_items", change_then_read)
    return pending


def test_a_charge_corrected_after_the_check_is_not_in_a_new_suggestion(monkeypatch):
    person = make_person("builder")
    make_household(person)
    card = make_account(person, name="Synthetic Builder Card")
    rows = add_monthly_charges(person, card, description=GYM, amount_minor=GYM_MINOR, count=4)
    pending = _after_the_check(
        monkeypatch, lambda: Transaction.objects.filter(pk=rows[0].pk).update(amount_minor=0)
    )

    refresh_recurring_series(person)

    assert not pending
    assert not RecurringSeries.objects.exists()
    # The next one sees the change and suggests the charges that count.
    refresh_recurring_series(person, only_if_changed=True)
    _assert_on(RecurringSeries.objects.get(person=person), rows[1:], GYM_MINOR)


def test_an_account_unshared_after_the_check_gives_no_new_suggestion(monkeypatch):
    owner, builder = make_person("owner"), make_person("builder")
    household = make_household(owner, builder)
    lent = make_account(
        owner, name="Synthetic Lent", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.LENT,
    )
    add_monthly_charges(owner, lent, description=GYM, amount_minor=GYM_MINOR, count=4)
    pending = _after_the_check(monkeypatch, lambda: unshare_account(owner, lent.pk))

    refresh_recurring_series(builder)

    assert not pending
    assert not RecurringSeries.objects.filter(person=builder).exists()


def test_a_charge_corrected_after_the_check_does_not_join_a_bill_or_get_its_note(monkeypatch):
    person, card, rows, series = _bill()
    set_recurring_series_note(person, series.pk, "Synthetic note")
    joining = make_transaction(
        person, card, transaction_date=date(2026, 5, 15), amount_minor=GYM_MINOR, description=GYM
    )
    pending = _after_the_check(
        monkeypatch, lambda: Transaction.objects.filter(pk=joining.pk).update(amount_minor=0)
    )

    refresh_recurring_series(person)

    assert not pending
    _assert_on(series, rows, GYM_MINOR)
    assert Transaction.objects.get(pk=joining.pk).note == ""


def test_a_charge_corrected_while_a_refresh_waits_is_not_in_a_new_suggestion(monkeypatch):
    person = make_person("builder")
    make_household(person)
    card = make_account(person, name="Synthetic Builder Card")
    rows = add_monthly_charges(person, card, description=GYM, amount_minor=GYM_MINOR, count=4)
    _while_a_refresh_waits(monkeypatch, lambda: Transaction.objects.filter(pk=rows[0].pk).update(amount_minor=0))

    refresh_recurring_series(person)

    # The refresh sees the change, detects again and suggests only the charges that count.
    _assert_on(RecurringSeries.objects.get(person=person), rows[1:], GYM_MINOR)


def test_an_account_unshared_while_a_refresh_waits_gives_no_new_suggestion(monkeypatch):
    owner, builder = make_person("owner"), make_person("builder")
    household = make_household(owner, builder)
    lent = make_account(
        owner, name="Synthetic Lent", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.LENT,
    )
    add_monthly_charges(owner, lent, description=GYM, amount_minor=GYM_MINOR, count=4)
    _while_a_refresh_waits(monkeypatch, lambda: unshare_account(owner, lent.pk))

    refresh_recurring_series(builder)

    assert not RecurringSeries.objects.filter(person=builder).exists()


def test_a_charge_corrected_while_a_refresh_waits_does_not_join_a_bill_or_get_its_note(monkeypatch):
    person, card, rows, series = _bill()
    set_recurring_series_note(person, series.pk, "Synthetic note")
    joining = make_transaction(
        person, card, transaction_date=date(2026, 5, 15), amount_minor=GYM_MINOR, description=GYM
    )
    _while_a_refresh_waits(monkeypatch, lambda: Transaction.objects.filter(pk=joining.pk).update(amount_minor=0))

    refresh_recurring_series(person)

    _assert_on(series, rows, GYM_MINOR)
    assert Transaction.objects.get(pk=joining.pk).note == ""


def _notes(rows):
    return set(Transaction.objects.filter(pk__in=[row.pk for row in rows]).values_list("note", flat=True))


def _home():
    """The other member, the builder, their joint account and the builder's private card."""
    other, builder = make_person("other"), make_person("builder")
    household = make_household(other, builder)
    joint = make_account(
        other, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    return other, builder, joint, make_account(builder, name="Synthetic Builder Card")


def _noted_bill(builder, account):
    """A bill of four gym charges, then its note."""
    rows = add_monthly_charges(builder, account, description=GYM, amount_minor=GYM_MINOR, count=4)
    series = create_manual_series(builder, GYM, "monthly", [row.pk for row in rows])
    set_recurring_series_note(builder, series.pk, "Synthetic note")
    return rows, series


held_on = pytest.mark.parametrize("held_on,note", [("card", ""), ("joint", "Synthetic note")])


@held_on
@every_uncounted
def test_adding_joint_charges_judges_the_note_by_every_charge_the_bill_had(uncount, held_on, note):
    other, builder, joint, card = _home()
    rows, series = _noted_bill(builder, card if held_on == "card" else joint)
    added = [_shop_charge(other, joint, date(2026, month, 3)) for month in (1, 3, 8)]
    for row in rows:
        uncount(builder, row)

    page = _post(signed_in(builder), series, "add", transaction_id=[row.pk for row in added])

    assert page.status_code == 200
    _assert_on(series, added, SHOP_MINOR)
    assert _notes(added) == {note}


@held_on
@every_uncounted
def test_merging_joint_charges_into_a_bill_judges_the_note_by_every_charge_it_had(uncount, held_on, note):
    other, builder, joint, card = _home()
    rows, target = _noted_bill(builder, card if held_on == "card" else joint)
    shop = [_shop_charge(other, joint, date(2026, month, 3)) for month in (1, 3, 8)]
    source = create_manual_series(builder, SHOP, "monthly", [row.pk for row in shop])
    for row in rows:
        uncount(builder, row)

    page = _post(signed_in(builder), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    _assert_on(target, shop, SHOP_MINOR)
    assert _notes(shop) == {note}


@every_uncounted
def test_a_merged_bills_note_is_judged_by_every_charge_that_bill_had(uncount):
    other, builder, joint, card = _home()
    rows, source = _noted_bill(builder, card)
    shop = [_shop_charge(other, joint, date(2026, month, 3)) for month in (1, 3, 8)]
    # The source has a private charge, so the joint ones join it without its note.
    add_recurring_members(builder, source.pk, [row.pk for row in shop])
    later = [_shop_charge(other, joint, date(2026, month, 20)) for month in (2, 5)]
    target = create_manual_series(builder, SHOP, "monthly", [row.pk for row in later])
    assert _notes(shop) == {""}
    for row in rows:
        uncount(builder, row)

    page = _post(signed_in(builder), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    _assert_on(target, [*shop, *later], SHOP_MINOR)
    assert target.note == "Synthetic note"
    assert _notes([*shop, *later]) == {""}


def test_joint_charges_merged_into_a_suggestion_get_the_note_of_a_joint_bill():
    other, builder, joint, _card = _home()
    rows = add_monthly_charges(builder, joint, description=GYM, amount_minor=GYM_MINOR, count=4)
    refresh_recurring_series(builder)
    target = RecurringSeries.objects.get(person=builder)
    first = [_shop_charge(other, joint, date(2026, month, 3)) for month in (1, 3)]
    source = create_manual_series(builder, SHOP, "monthly", [row.pk for row in first])
    set_recurring_series_note(builder, source.pk, "Synthetic note")
    # Imported after the note, and on the bill since before the note could be copied.
    late = _shop_charge(other, joint, date(2026, 8, 3))
    source.members.create(transaction=late)

    page = _post(signed_in(builder), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    assert _notes([late]) == {"Synthetic note"}
    assert _notes([*rows, *first]) == {""}
