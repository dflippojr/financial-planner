"""Budget rechecks after a change to spending read only the budgets it can affect (#967)."""

import logging
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance import alert_services
from finance.models import Alert, Budget, Transaction
from tests.test_budgets import add_budget, make_account, make_household, make_person, make_transaction, signed_in

CANARY = "synthetic-canary-9500"


def spend(owner, account, amount_minor=-1000, **fields):
    return make_transaction(owner, account, transaction_date=timezone.localdate(), amount_minor=amount_minor, **fields)


def budget_for(owner, category, *, scope=Budget.Scope.PRIVATE, rollover=False):
    month = timezone.localdate().replace(day=1)
    return add_budget(owner, category=category, scope=scope, month=month, rollover=rollover)


def categorize(client, txn, category):
    """Post one category change; the ids of the budgets it evaluated, and its query count."""
    evaluated = []
    evaluate = alert_services.evaluate_budget_alert

    def spy(budget, **kwargs):
        evaluated.append(budget.pk)
        return evaluate(budget, **kwargs)

    with patch.object(alert_services, "evaluate_budget_alert", spy), CaptureQueriesContext(connection) as queries:
        response = client.post(reverse("transaction-categorize", args=[txn.pk]), {"category": category.pk})
    assert response.status_code == 302
    txn.refresh_from_db()
    assert txn.category_id == category.pk
    return evaluated, len(queries)


@pytest.mark.django_db(transaction=True)
def test_category_change_checks_only_the_budgets_it_can_affect():
    owner, stranger = make_person("owner"), make_person("stranger")
    home = make_household(owner)
    away = make_household(stranger, name="Synthetic Other Household")
    account = make_account(owner)
    groceries = home.categories.get(name="Groceries")
    first, second, third = (spend(owner, account, -amount) for amount in (100, 200, 300))
    affected = budget_for(owner, groceries, rollover=True)
    client = signed_in(owner)
    categorize(client, first, groceries)  # First-use rows are created outside the counted requests.

    evaluated, queries_before = categorize(client, second, groceries)
    assert evaluated == [affected.pk]

    for name in ("Dining", "Shopping", "Travel"):
        budget_for(owner, home.categories.get(name=name), rollover=True)
    for name in ("Groceries", "Dining", "Shopping"):
        budget_for(stranger, away.categories.get(name=name), rollover=True)
        budget_for(stranger, away.categories.get(name=name), scope=Budget.Scope.HOUSEHOLD, rollover=True)

    evaluated, queries_after = categorize(client, third, groceries)
    assert evaluated == [affected.pk]
    assert queries_after == queries_before


@pytest.mark.django_db(transaction=True)
def test_failed_budget_check_does_not_turn_a_saved_change_into_an_error(caplog):
    owner = make_person("owner")
    household = make_household(owner)
    txn = spend(owner, make_account(owner), -9500)
    groceries = household.categories.get(name="Groceries")
    budget_for(owner, groceries)
    client = signed_in(owner)
    client.raise_request_exception = False

    with patch.object(alert_services, "progress_snapshots", side_effect=RuntimeError(CANARY)):
        with caplog.at_level(logging.ERROR, logger="finance.alert_services"):
            response = client.post(reverse("transaction-categorize", args=[txn.pk]), {"category": groceries.pk})

    assert response.status_code == 302
    assert response.url == reverse("transaction-edit", args=[txn.pk])
    assert Transaction.objects.get(pk=txn.pk).category_id == groceries.pk
    records = [record for record in caplog.records if record.name == "finance.alert_services"]
    assert len(records) == 1
    assert "RuntimeError" in records[0].getMessage()
    assert records[0].exc_info is None
    assert CANARY not in caplog.text
    assert not Alert.objects.exists()
