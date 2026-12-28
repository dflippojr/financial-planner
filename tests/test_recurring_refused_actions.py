"""The Recurring pages offer only what works, and say why something does not (#1079). All data is synthetic."""

from datetime import date

import pytest

from django.test import Client
from django.urls import reverse

from finance.households import current_household
from finance.lifecycle_services import archive_account
from finance.models import Account, RecurringSeries
from finance.recurring_services import (
    cancel_recurring_series,
    confirm_recurring_series,
    dismiss_recurring_series,
    refresh_recurring_series,
)
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person

pytestmark = pytest.mark.django_db

WHY_NOT = "You dismissed a series with exactly these charges"


@pytest.fixture
def owner():
    person = make_person("owner")
    make_household(person)
    return person


@pytest.fixture
def page(owner):
    client = Client()
    client.force_login(owner.user)
    return client


def create(page, step, rows, **fields):
    data = {"step": step, "name": "My gym", "cadence": "monthly", "transaction_id": [row.pk for row in rows]}
    return page.post(reverse("recurring-create"), {**data, **fields})


@pytest.fixture
def dismissed_rows(owner):
    rows = add_monthly_charges(owner, make_account(owner), count=4)
    refresh_recurring_series(owner)
    dismiss_recurring_series(owner, RecurringSeries.objects.get(person=owner).pk)
    return rows


@pytest.mark.parametrize("step", ["preview", "confirm"])
def test_creating_a_dismissed_series_by_hand_says_why_not(page, dismissed_rows, step):
    response = create(page, step, dismissed_rows)

    assert response.status_code == 200
    assert response.context["preview"] is None
    assert WHY_NOT in response.context["error"]
    assert WHY_NOT in response.content.decode()
    assert RecurringSeries.objects.count() == 1


def test_the_way_out_that_the_message_names_works(owner, page, dismissed_rows):
    assert create(page, "preview", dismissed_rows[1:]).context["error"] is None
    assert create(page, "confirm", dismissed_rows[1:]).status_code == 302

    refresh_recurring_series(owner)

    created = RecurringSeries.objects.get(person=owner, status=RecurringSeries.Status.CONFIRMED)
    assert created.display_name == "My gym"
    assert created.is_active


def cancelled_bill(owner):
    account = make_account(owner)
    add_monthly_charges(owner, account, count=4, start=date(2026, 1, 15))
    refresh_recurring_series(owner)
    series = RecurringSeries.objects.get(person=owner)
    confirm_recurring_series(owner, series.pk)
    cancel_recurring_series(owner, series.pk)
    return account, series


def actions(response):
    html = response.content.decode()
    offered = ("undo_cancel", "confirm_resume", "keep_cancelled", "set_kind")
    return {action for action in offered if f'name="action" value="{action}"' in html}


def test_a_cancelled_bill_whose_card_was_archived_offers_no_action(owner, page):
    account, series = cancelled_bill(owner)
    assert actions(page.get(reverse("recurring-review"))) == {"undo_cancel", "set_kind"}

    archive_account(owner, account.pk)
    response = page.get(reverse("recurring-review"))

    series.refresh_from_db()
    assert series.cancelled_at is not None
    assert series.display_name in response.content.decode()
    assert actions(response) == set()
    assert "None of its charges count now" in response.content.decode()


def test_a_cancelled_bill_on_a_co_owned_card_is_gone_once_the_card_is_archived(owner, page):
    """Its charges were not the owner's alone, so nothing of it stays listed."""
    account, series = cancelled_bill(owner)
    Account.objects.filter(pk=account.pk).update(
        scope=Account.Scope.HOUSEHOLD, household=current_household(owner), share_mode=Account.ShareMode.CO_OWNED
    )

    archive_account(owner, account.pk)

    assert series.display_name not in page.get(reverse("recurring-review")).content.decode()
    assert not RecurringSeries.objects.exists()


def test_the_offered_undo_works(owner, page):
    _account, series = cancelled_bill(owner)

    response = page.post(reverse("recurring-review"), {"action": "undo_cancel", "series_id": series.pk}, follow=True)

    assert response.status_code == 200
    series.refresh_from_db()
    assert series.cancelled_at is None
