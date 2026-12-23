"""Emptying a bill by hand that a planned item stands in for says the item no longer replaces a bill.

Synthetic data only.
"""

from datetime import date, datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.models import Account, PlannedItem, RecurringSeries
from finance.planning_services import save_planned_item
from finance.recurring_services import create_manual_series
from finance.untracked_transfers import mark_untracked_transfer
from tests.test_alerts import signed_in
from tests.test_recurring import make_account, make_household, make_person, make_transaction
from tests.test_recurring_emptied_series import confirmed_with_note

pytestmark = pytest.mark.django_db

PLAN_NAME = "Synthetic Gym Plan"
NOTICE = b"no longer replaces a bill"


def _bill_on(account_holder, *, share_mode=Account.ShareMode.CO_OWNED):
    owner = make_person("owner")
    builder = make_person("builder")
    household = make_household(owner, builder)
    if account_holder == "own_card":
        account = make_account(builder, name="Synthetic Builder Card")
    else:
        account = make_account(
            owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household, share_mode=share_mode
        )
    series, rows = confirmed_with_note(builder, account)
    return owner, builder, series, rows


def _plan(person, series, *, scope="private"):
    return save_planned_item(
        person,
        {
            "scope": scope,
            "name": PLAN_NAME,
            "kind": "expense",
            "amount_minor": 4321,
            "start_date": date(2026, 6, 1),
            "end_date": None,
            "cadence": "monthly",
            "replaces_series": series,
        },
    )


def _post(client, series, action, **fields):
    return client.post(
        reverse("recurring-review"), {"series_id": series.pk, "action": action, **fields}, follow=True
    )


def _remove_every_charge(builder, series, rows):
    client = signed_in(builder)
    for row in rows:
        page = _post(client, series, "remove", transaction_id=row.pk)
        assert page.status_code == 200
    return page


def _keep_cancelled_before_every_charge(builder, series, _rows):
    RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=timezone.make_aware(datetime(2025, 12, 1)))
    page = _post(signed_in(builder), series, "keep_cancelled")
    assert page.status_code == 200
    return page


EMPTYING = {"remove_every_charge": _remove_every_charge, "keep_cancelled": _keep_cancelled_before_every_charge}


@pytest.mark.parametrize("plan_scope", ["private", "household"])
@pytest.mark.parametrize("emptying", list(EMPTYING))
def test_emptying_a_bill_a_planned_item_replaces_says_it_no_longer_replaces_one(emptying, plan_scope):
    _owner, builder, series, rows = _bill_on("joint")
    item = _plan(builder, series, scope=plan_scope)

    page = EMPTYING[emptying](builder, series, rows)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id is None
    assert NOTICE in page.content
    assert PLAN_NAME.encode() in page.content
    # Shown once, not again on the next visit.
    assert NOTICE not in signed_in(builder).get(reverse("recurring-review")).content


@pytest.mark.parametrize("emptying", list(EMPTYING))
def test_emptying_a_bill_no_planned_item_replaces_shows_no_notice(emptying):
    _owner, builder, series, rows = _bill_on("joint")

    page = EMPTYING[emptying](builder, series, rows)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    assert NOTICE not in page.content


@pytest.mark.parametrize("emptying", list(EMPTYING))
def test_emptying_a_bill_built_from_own_charges_keeps_the_planned_item_link_and_shows_no_notice(emptying):
    _owner, builder, series, rows = _bill_on("own_card")
    item = _plan(builder, series)

    page = EMPTYING[emptying](builder, series, rows)

    assert RecurringSeries.objects.filter(pk=series.pk).exists()
    assert PlannedItem.objects.get(pk=item.pk).replaces_series_id == series.pk
    assert NOTICE not in page.content


def test_the_notice_never_names_another_members_private_planned_item():
    owner, builder, series, rows = _bill_on("joint")
    item = _plan(owner, None)
    # However the link came about, the builder cannot see this item.
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=series)

    page = _remove_every_charge(builder, series, rows)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    assert NOTICE not in page.content
    assert PLAN_NAME.encode() not in page.content


@pytest.mark.parametrize("counted", [True, False], ids=["both_count", "neither_counts"])
@pytest.mark.parametrize("planned", ["source", "target", "both"])
def test_a_merge_says_which_planned_items_no_longer_replace_a_bill(planned, counted):
    owner, builder, target, rows = _bill_on("joint")
    shop = [
        make_transaction(
            owner, rows[0].account, transaction_date=date(2026, month, 3), amount_minor=-777,
            description="Synthetic Shop",
        )
        for month in (1, 3, 8)
    ]
    source = create_manual_series(builder, "Synthetic Source", "monthly", [row.pk for row in shop])
    items = {}
    for side, series in (("source", source), ("target", target)):
        if planned in (side, "both"):
            items[side] = _plan(builder, series)
            PlannedItem.objects.filter(pk=items[side].pk).update(name=f"Synthetic {side} plan")
    if not counted:
        for row in [*rows, *shop]:
            mark_untracked_transfer(owner, row.pk)

    page = _post(signed_in(builder), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    assert RecurringSeries.objects.filter(pk=target.pk).exists() is counted
    # The merged bill is gone; the one it went into goes only when no charge counts.
    lost = {side for side in items if side == "source" or not counted}
    for side, item in items.items():
        item.refresh_from_db()
        assert item.replaces_series_id == (None if side in lost else target.pk)
    assert page.content.count(NOTICE) == len(lost)
    for side in ("source", "target"):
        assert (f"Synthetic {side} plan".encode() in page.content) is (side in lost)
    assert (b"merged into another" in page.content) is ("source" in lost)


def test_a_merge_never_names_another_members_private_planned_item():
    owner, builder, target, rows = _bill_on("joint")
    row = make_transaction(
        owner, rows[0].account, transaction_date=date(2026, 3, 3), amount_minor=-777, description="Synthetic Shop"
    )
    second = make_transaction(
        owner, rows[0].account, transaction_date=date(2026, 8, 3), amount_minor=-777, description="Synthetic Shop"
    )
    source = create_manual_series(builder, "Synthetic Source", "monthly", [row.pk, second.pk])
    item = _plan(owner, None)
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=source)

    page = _post(signed_in(builder), source, "merge", target_id=target.pk)

    assert page.status_code == 200
    assert not RecurringSeries.objects.filter(pk=source.pk).exists()
    assert NOTICE not in page.content
    assert PLAN_NAME.encode() not in page.content
