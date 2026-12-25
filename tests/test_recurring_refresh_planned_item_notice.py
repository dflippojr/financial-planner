"""A refresh, or a deleted account, that removes a bill a planned item stands in for tells the member at their next visit.

Synthetic data only.
"""

from datetime import date

import pytest
from django.urls import reverse

from finance.alert_services import run_daily_alert_pass
from finance.lifecycle_services import (
    archive_account,
    delete_account,
    delete_member_data,
    leave_household,
    unshare_account,
)
from finance.models import Account, LostReplacementNotice, PlannedItem, RecurringSeries
from finance.recurring_services import (
    confirm_recurring_series,
    create_manual_series,
    refresh_recurring_series,
)
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.test_alerts import signed_in
from tests.test_recurring import make_account, make_transaction
from tests.test_recurring_planned_item_notice import NOTICE, PLAN_NAME, _bill_on, _plan

pytestmark = pytest.mark.django_db


def _visit(person):
    page = signed_in(person).get(reverse("recurring-review"))
    assert page.status_code == 200
    return page.content


def _stop_counting(owner, rows):
    for row in rows:
        mark_untracked_transfer(owner, row.pk)


def _assert_unlinked(series, item):
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id is None


@pytest.mark.parametrize("plan_scope", ["private", "household"])
def test_a_refresh_that_removes_a_replaced_bill_says_so_once(plan_scope):
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(builder, series, scope=plan_scope)
    _stop_counting(owner, rows)

    page = _visit(builder)

    _assert_unlinked(series, item)
    assert page.count(NOTICE) == 1
    assert PLAN_NAME.encode() in page
    # Only the planned item is named, not the bill that came from the other member's charges.
    assert b"zqx" not in page.lower()
    assert NOTICE not in _visit(builder)

    # The charges count again: the bill is only suggested, and nothing is said twice.
    for row in rows:
        unmark_untracked_transfer(owner, row.pk)
    assert NOTICE not in _visit(builder)
    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id is None


def _daily_pass(_builder):
    run_daily_alert_pass(today=date(2026, 9, 3))


@pytest.mark.parametrize("refresh", [_daily_pass, refresh_recurring_series], ids=["daily_pass", "after_a_sync"])
def test_a_refresh_outside_a_page_visit_is_told_at_the_next_visit_once(refresh):
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(builder, series)
    _stop_counting(owner, rows)

    refresh(builder)
    _assert_unlinked(series, item)
    # A later refresh, before the member looks, neither repeats nor drops it.
    refresh(builder)

    assert _visit(builder).count(NOTICE) == 1
    assert NOTICE not in _visit(builder)


@pytest.mark.parametrize("losing", ["archived", "unshared", "owner_left"])
def test_the_notice_comes_however_the_other_members_charges_were_lost(losing):
    owner, builder, series, rows = _bill_on("joint", share_mode=Account.ShareMode.LENT)
    item = _plan(builder, series)
    if losing == "archived":
        archive_account(owner, rows[0].account_id)
    elif losing == "unshared":
        unshare_account(owner, rows[0].account_id)
    else:
        leave_household(owner)

    page = _visit(builder)

    _assert_unlinked(series, item)
    assert page.count(NOTICE) == 1


def test_every_planned_item_that_lost_its_bill_is_named():
    owner, builder, series, rows = _bill_on("joint")
    for name in ("Synthetic first plan", "Synthetic second plan"):
        PlannedItem.objects.filter(pk=_plan(builder, series).pk).update(name=name)
    _stop_counting(owner, rows)

    page = _visit(builder)

    assert page.count(NOTICE) == 2
    assert b"Synthetic first plan" in page
    assert b"Synthetic second plan" in page


def test_a_refresh_after_a_change_on_the_page_tells_about_the_other_bill_it_removed():
    owner, builder, series, rows = _bill_on("joint")
    _plan(builder, series)
    others = [
        make_transaction(
            owner, rows[0].account, transaction_date=date(2026, month, 3), amount_minor=-777,
            description="Synthetic Shop",
        )
        for month in (1, 3, 8)
    ]
    kept = create_manual_series(builder, "Synthetic Kept", "monthly", [row.pk for row in others])
    client = signed_in(builder)
    _stop_counting(owner, rows)

    page = client.post(reverse("recurring-review"), {"series_id": kept.pk, "action": "cancel"}, follow=True)

    assert page.content.count(NOTICE) == 1
    assert NOTICE not in _visit(builder)


def test_a_refresh_that_removes_a_bill_no_planned_item_replaces_gives_no_notice():
    owner, builder, series, rows = _bill_on("joint")
    unlinked = _plan(builder, None)
    _stop_counting(owner, rows)

    page = _visit(builder)

    _assert_unlinked(series, unlinked)
    assert NOTICE not in page


def test_a_refresh_that_keeps_the_members_own_emptied_bill_gives_no_notice():
    _owner, builder, series, rows = _bill_on("own_card")
    item = _plan(builder, series)
    _stop_counting(builder, rows)

    page = _visit(builder)

    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id == series.pk
    assert NOTICE not in page


def test_the_other_member_never_sees_a_notice_about_the_builders_private_item():
    owner, builder, series, rows = _bill_on("joint")
    _plan(builder, series)
    _stop_counting(owner, rows)
    refresh_recurring_series(builder)

    page = _visit(owner)

    assert NOTICE not in page
    assert PLAN_NAME.encode() not in page
    # Their visit does not use up the builder's notice.
    assert _visit(builder).count(NOTICE) == 1


def test_the_notice_never_names_the_other_members_private_item():
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(owner, None)
    # However the link came about, the builder cannot see this item.
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=series)
    _stop_counting(owner, rows)

    for person in (builder, owner):
        page = _visit(person)
        assert NOTICE not in page
        assert PLAN_NAME.encode() not in page
    _assert_unlinked(series, item)


@pytest.mark.parametrize("change", ["made_private", "left"])
def test_an_item_the_member_can_no_longer_see_is_not_named_at_the_visit(change):
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(owner, None, scope="household")
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=series)
    _stop_counting(owner, rows)
    refresh_recurring_series(builder)
    _assert_unlinked(series, item)
    if change == "made_private":
        PlannedItem.objects.filter(pk=item.pk).update(scope="private", household=None)
    else:
        leave_household(builder)

    page = _visit(builder)

    assert NOTICE not in page
    assert PLAN_NAME.encode() not in page


def test_an_item_linked_again_before_the_visit_is_not_named():
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(builder, series)
    _stop_counting(owner, rows)
    refresh_recurring_series(builder)
    for row in rows:
        unmark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    again = RecurringSeries.objects.get(person=builder)
    confirm_recurring_series(builder, again.pk)
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=again)

    assert NOTICE not in _visit(builder)

    # Losing its bill once more is news again.
    _stop_counting(owner, rows)
    assert _visit(builder).count(NOTICE) == 1


def test_a_member_with_a_waiting_notice_can_delete_their_data():
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(builder, series, scope="household")
    _stop_counting(owner, rows)
    refresh_recurring_series(builder)

    delete_member_data(builder)

    # The household item stays, with its new owner, who was not the one to tell.
    assert PlannedItem.objects.get(pk=item.pk).owner_id == owner.pk
    assert NOTICE not in _visit(owner)


# Deleting the account the bill was built on (#1049) --------------------------


def _delete_after_unsharing(owner, account_id):
    unshare_account(owner, account_id)
    delete_account(owner, account_id)


@pytest.mark.parametrize("delete", [delete_account, _delete_after_unsharing], ids=["shared", "unshared_first"])
@pytest.mark.parametrize("plan_scope", ["private", "household"])
def test_deleting_the_account_a_replaced_bill_was_built_on_tells_its_member_once(plan_scope, delete):
    owner, builder, series, rows = _bill_on("joint", share_mode=Account.ShareMode.LENT)
    item = _plan(builder, series, scope=plan_scope)

    delete(owner, rows[0].account_id)

    _assert_unlinked(series, item)
    # The member who deleted the account is told nothing, and does not use up the builder's notice.
    assert NOTICE not in _visit(owner)
    # A later refresh, before the member looks, neither repeats nor drops it.
    refresh_recurring_series(builder)
    page = _visit(builder)
    assert page.count(NOTICE) == 1
    assert PLAN_NAME.encode() in page
    assert b"zqx" not in page.lower()
    assert NOTICE not in _visit(builder)


def test_a_member_who_deletes_their_data_leaves_the_notice_for_the_member_whose_bill_went():
    owner, builder, series, rows = _bill_on("joint", share_mode=Account.ShareMode.LENT)
    item = _plan(builder, series)

    delete_member_data(owner, {rows[0].account_id: "delete"})

    _assert_unlinked(series, item)
    assert _visit(builder).count(NOTICE) == 1


def test_deleting_an_account_never_names_an_item_the_bills_member_cannot_see():
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(owner, None)
    # However the link came about, the builder cannot see this item.
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=series)

    delete_account(owner, rows[0].account_id)

    _assert_unlinked(series, item)
    assert not LostReplacementNotice.objects.exists()


def test_deleting_an_account_whose_bill_no_planned_item_replaces_writes_no_notice():
    owner, builder, series, rows = _bill_on("joint")
    unlinked = _plan(builder, None)

    delete_account(owner, rows[0].account_id)

    _assert_unlinked(series, unlinked)
    assert not LostReplacementNotice.objects.exists()


def test_deleting_an_account_no_bill_depends_on_writes_no_notice():
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(builder, series)
    unrelated = make_account(owner, name="Synthetic Unrelated", scope=Account.Scope.HOUSEHOLD,
                             household=rows[0].account.household, share_mode=Account.ShareMode.LENT)
    make_transaction(owner, unrelated, transaction_date=date(2026, 3, 3), amount_minor=-777, description="Synthetic Shop")

    delete_account(owner, unrelated.pk)

    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id == series.pk
    assert not LostReplacementNotice.objects.exists()


def test_deleting_the_members_own_account_keeps_their_emptied_bill_and_writes_no_notice():
    _owner, builder, series, rows = _bill_on("own_card")
    item = _plan(builder, series)

    delete_account(builder, rows[0].account_id)

    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id == series.pk
    assert not LostReplacementNotice.objects.exists()
