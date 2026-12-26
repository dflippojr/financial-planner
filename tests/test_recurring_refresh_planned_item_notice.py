"""A refresh, or a deleted account, that removes a bill a planned item stands in for tells whoever sees the item at their next visit.

Synthetic data only.
"""

from datetime import date
from html import unescape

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
from finance.models import Account, LostReplacementNotice, Membership, PlannedItem, RecurringSeries
from finance.planning_services import save_planned_item, set_planned_item_enabled
from finance.recurring_services import (
    confirm_recurring_series,
    create_manual_series,
    refresh_recurring_series,
)
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.helpers import without_form_tokens
from tests.test_alerts import signed_in
from tests.test_recurring import make_account, make_household, make_person, make_transaction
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
    assert b"zqx" not in without_form_tokens(page).lower()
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

    # The household item stays, with its new owner, whose own notice is still there (#1057).
    assert PlannedItem.objects.get(pk=item.pk).owner_id == owner.pk
    assert _visit(owner).count(NOTICE) == 1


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
    # The member who deleted the account is told only about a household item (#1057),
    # and does not use up the builder's notice.
    assert _visit(owner).count(NOTICE) == (1 if plan_scope == "household" else 0)
    # A later refresh, before the member looks, neither repeats nor drops it.
    refresh_recurring_series(builder)
    page = _visit(builder)
    assert page.count(NOTICE) == 1
    assert PLAN_NAME.encode() in page
    assert b"zqx" not in without_form_tokens(page).lower()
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


# Every member who can see a household planned item is told (#1057) ------------

HOUSEHOLD_NOTICE = (
    f"The planned item \u201c{PLAN_NAME}\u201d no longer replaces a bill. Edit the planned item to choose another."
)


def _told(person):
    """The notices the member's next visit to the Recurring page shows, as they read them."""
    page = signed_in(person).get(reverse("recurring-review"))
    assert page.status_code == 200
    texts = [str(message) for message in page.context["messages"]]
    assert all(text in unescape(page.content.decode()) for text in texts)
    return [text for text in texts if NOTICE.decode() in text]


def _household_item(**bill):
    """A household plan that replaces the builder's bill, on the owner's account, and a third member."""
    owner, builder, series, rows = _bill_on("joint", **bill)
    third = make_person("third")
    Membership.objects.create(person=third, household=rows[0].account.household)
    item = _plan(builder, series, scope="household")
    return owner, builder, third, series, rows, item


def _lose_to_a_refresh(owner, builder, rows):
    _stop_counting(owner, rows)
    refresh_recurring_series(builder)


def _lose_to_the_daily_pass(owner, builder, rows):
    _stop_counting(owner, rows)
    _daily_pass(builder)


def _lose_to_a_deleted_account(owner, _builder, rows):
    delete_account(owner, rows[0].account_id)


def _lose_to_an_unshared_then_deleted_account(owner, _builder, rows):
    _delete_after_unsharing(owner, rows[0].account_id)


LOSING = {
    "refresh": _lose_to_a_refresh,
    "daily_pass": _lose_to_the_daily_pass,
    "deleted_account": _lose_to_a_deleted_account,
    "unshared_then_deleted": _lose_to_an_unshared_then_deleted_account,
}
every_way = pytest.mark.parametrize("lose", list(LOSING.values()), ids=list(LOSING))


@every_way
def test_every_member_who_sees_a_household_item_is_told_once_that_it_lost_its_bill(lose):
    owner, builder, third, series, rows, item = _household_item(share_mode=Account.ShareMode.LENT)
    outsider = make_person("outsider")
    make_household(outsider, name="Synthetic Other Household")

    lose(owner, builder, rows)

    _assert_unlinked(series, item)
    assert _told(outsider) == []
    # Nobody's visit uses up another member's notice, and the text names the planned item and nothing else.
    for person in (owner, third, builder):
        assert _told(person) == [HOUSEHOLD_NOTICE]
    for person in (owner, third, builder):
        assert _told(person) == []


@every_way
@pytest.mark.parametrize("change", ["made_private", "left"])
def test_a_member_who_no_longer_sees_the_household_item_at_the_visit_is_told_nothing(change, lose):
    owner, builder, third, _series, rows, item = _household_item(share_mode=Account.ShareMode.LENT)
    lose(owner, builder, rows)
    if change == "made_private":
        PlannedItem.objects.filter(pk=item.pk).update(scope="private", household=None)
    else:
        leave_household(third)

    page = _visit(third)

    assert NOTICE not in page
    assert PLAN_NAME.encode() not in page
    # Not kept for later either: the visit used the notice up.
    assert not LostReplacementNotice.objects.filter(person=third).exists()
    # Those who still see it are told.
    assert len(_told(builder)) == 1
    assert len(_told(owner)) == (0 if change == "made_private" else 1)


@every_way
def test_a_household_item_that_replaces_a_bill_again_before_the_visit_is_told_to_nobody(lose):
    owner, builder, third, _series, rows, item = _household_item(share_mode=Account.ShareMode.LENT)
    lose(owner, builder, rows)
    card = make_account(builder, name="Synthetic Builder Card")
    again = [
        make_transaction(
            builder, card, transaction_date=date(2026, month, 3), amount_minor=-777, description="Synthetic Shop"
        )
        for month in (1, 2, 3)
    ]
    other_bill = create_manual_series(builder, "Synthetic Other Bill", "monthly", [row.pk for row in again])
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=other_bill)

    for person in (owner, builder, third):
        assert _told(person) == []


def test_a_household_item_whose_bill_belongs_to_somebody_who_left_is_told_to_those_who_stayed():
    owner, builder, third, series, _rows, item = _household_item(share_mode=Account.ShareMode.LENT)
    leave_household(builder)

    # Their own refresh removes the bill: they no longer see the account it was built on, or the item.
    assert _told(builder) == []

    _assert_unlinked(series, item)
    assert not LostReplacementNotice.objects.filter(person=builder).exists()
    assert _told(owner) == [HOUSEHOLD_NOTICE]
    assert _told(third) == [HOUSEHOLD_NOTICE]


def test_somebody_who_joins_after_the_item_lost_its_bill_is_told_nothing():
    owner, builder, third, _series, rows, _item = _household_item()
    _lose_to_a_refresh(owner, builder, rows)
    late = make_person("late")
    Membership.objects.create(person=late, household=rows[0].account.household)

    assert _told(late) == []
    assert _told(third) == [HOUSEHOLD_NOTICE]


def _edit(person, item, **changes):
    """Save the item the way its edit page does, with some of its values changed."""
    item.refresh_from_db()
    values = {
        name: getattr(item, name)
        for name in ("scope", "name", "kind", "amount_minor", "start_date", "end_date", "cadence", "category")
    }
    save_planned_item(person, values | changes, item=item)


def test_a_private_item_beside_a_household_one_is_named_to_its_own_member_only():
    owner, builder, third, series, rows, _item = _household_item()
    private = _plan(builder, series)
    PlannedItem.objects.filter(pk=private.pk).update(name="Synthetic private plan")
    _lose_to_a_refresh(owner, builder, rows)

    assert _told(owner) == [HOUSEHOLD_NOTICE]
    assert _told(third) == [HOUSEHOLD_NOTICE]
    household, own = sorted(_told(builder))
    assert household == HOUSEHOLD_NOTICE
    # The member's own private item keeps the text it had, with the reason.
    assert own == (
        "The planned item \u201cSynthetic private plan\u201d no longer replaces a bill: the bill was removed because "
        "none of its charges count any more. Edit the planned item to choose another."
    )


def test_a_household_item_its_owner_made_private_before_the_visit_does_not_say_why_the_bill_went():
    owner, builder, _third, series, rows, _item = _household_item()
    item = _plan(owner, None, scope="household")
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=series, name="Synthetic owner plan")
    _lose_to_a_refresh(owner, builder, rows)
    _edit(owner, item, scope="private")

    told = _told(owner)

    # The bill was the builder's, so its owner learns no more than while the item was shared.
    assert HOUSEHOLD_NOTICE.replace(PLAN_NAME, "Synthetic owner plan") in told
    assert not any("charges" in text for text in told)
    assert _told(builder) == [HOUSEHOLD_NOTICE]


# What the notice says goes by what the item was when the bill went -----------

OWN_NOTICE = HOUSEHOLD_NOTICE.replace(
    "a bill.", "a bill: the bill was removed because none of its charges count any more."
)
EDITS = {
    "paused": lambda person, item: set_planned_item_enabled(person, item, False),
    "renamed": lambda person, item: _edit(person, item, name="Synthetic Renamed Plan"),
    "new_price": lambda person, item: _edit(person, item, amount_minor=5555),
}
every_edit = pytest.mark.parametrize("edit", list(EDITS.values()), ids=list(EDITS))


def _with_name_of(notice, item):
    item.refresh_from_db()
    return notice.replace(PLAN_NAME, item.name)


@every_way
@every_edit
def test_a_private_item_edited_after_the_loss_keeps_its_reason(edit, lose):
    owner, builder, series, rows = _bill_on("joint", share_mode=Account.ShareMode.LENT)
    item = _plan(builder, series)
    lose(owner, builder, rows)
    item.refresh_from_db()

    edit(builder, item)

    assert _told(builder) == [_with_name_of(OWN_NOTICE, item)]


def test_a_private_item_shared_and_taken_back_after_the_loss_keeps_its_reason():
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(builder, series)
    _lose_to_a_refresh(owner, builder, rows)
    _edit(builder, item, scope="household")
    _edit(builder, item, scope="private")

    assert _told(builder) == [OWN_NOTICE]
    assert _told(owner) == []


def _owners_household_item(owner, series):
    """The owner's household item that replaces the builder's bill, so its reason is not the owner's to know."""
    item = _plan(owner, None, scope="household")
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=series)
    return item


@every_edit
@pytest.mark.parametrize("scopes", [["private"], ["private", "household", "private"]], ids=["once", "and_back"])
def test_a_household_item_made_private_and_edited_after_the_loss_gives_no_reason(scopes, edit):
    owner, builder, series, rows = _bill_on("joint")
    item = _owners_household_item(owner, series)
    _lose_to_a_refresh(owner, builder, rows)
    for scope in scopes:
        _edit(owner, item, scope=scope)

    edit(owner, item)

    assert _told(owner) == [_with_name_of(HOUSEHOLD_NOTICE, item)]


def test_an_item_shared_only_while_the_bill_went_gives_no_reason():
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(owner, None)
    _edit(owner, item, scope="household")
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=series)
    _lose_to_a_refresh(owner, builder, rows)
    _edit(owner, item, scope="private")

    assert _told(owner) == [HOUSEHOLD_NOTICE]


@pytest.mark.parametrize("private_first", [True, False])
def test_a_second_loss_before_the_visit_decides_what_the_waiting_notice_says(private_first):
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(builder, series)
    if not private_first:
        _edit(builder, item, scope="household", replaces_series=series)
    _lose_to_a_refresh(owner, builder, rows)
    for row in rows:
        unmark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    again = RecurringSeries.objects.get(person=builder)
    _edit(builder, item, scope="household" if private_first else "private", replaces_series=again)

    _lose_to_a_refresh(owner, builder, rows)

    assert _told(builder) == [HOUSEHOLD_NOTICE if private_first else OWN_NOTICE]


def test_a_notice_from_before_the_column_gives_no_reason():
    _owner, builder, _series, _rows = _bill_on("joint")
    item = _plan(builder, None)
    # As the migration leaves a row that was already waiting: with the column's default.
    LostReplacementNotice.objects.create(person=builder, planned_item=item)

    assert _told(builder) == [HOUSEHOLD_NOTICE]
