"""Emptying a bill by hand that a planned item stands in for says the item no longer replaces a bill.

Synthetic data only.
"""

from datetime import date, datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.models import Account, PlannedItem, RecurringSeries
from finance.planning_services import save_planned_item
from tests.test_alerts import signed_in
from tests.test_recurring import make_account, make_household, make_person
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
