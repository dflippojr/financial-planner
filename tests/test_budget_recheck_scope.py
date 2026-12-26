"""Budget rechecks after a change to spending read only the budgets it can affect (#967)."""

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance import alert_services
from finance.bulk_edit_services import (
    ACTION_CATEGORY, ACTION_MARK_UNTRACKED, ACTION_UNMARK_UNTRACKED, apply_bulk_edit, undo_bulk_edit,
)
from finance.category_services import assign_category
from finance.models import Account, Alert, Budget, CategoryRule, Membership, Transaction, TransferPair
from finance.refund_links import link_refund
from finance.refund_unlink import unlink_refund
from finance.rule_services import apply_rule, reverse_application, save_category_rule
from finance.splits import assign_split_part_category, split_transaction, unsplit_transaction
from finance.transfer_pairing import refresh_transfer_pairs
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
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


# Every caller of the scoped check. Each case sets a ledger up and returns the change to
# make; the change takes one category past its 100.00 budget, and names that category.
def _assign(w):
    txn = spend(w.owner, w.shared, -10_000)
    return "Groceries", lambda: assign_category(w.owner, txn.pk, w.category("Groceries").pk)


def _clear(w):
    txn = spend(w.owner, w.shared, -10_000)
    Transaction.objects.filter(pk=txn.pk).update(category=w.category("Groceries"))
    return "Uncategorized", lambda: assign_category(w.owner, txn.pk, None)


def _refund_leaves(w, category):
    """The purchase's refund held `category` down; following its purchase, it leaves."""
    spend_in(w, category, -12_000)
    purchase = spend(w.owner, w.shared, -7000)
    refund = spend(w.owner, w.shared, 6000)
    link_refund(w.owner, refund.pk, purchase.pk)
    Transaction.objects.filter(pk=refund.pk).update(category=category)
    return purchase


def spend_in(w, category, amount_minor):
    txn = spend(w.owner, w.shared, amount_minor)
    Transaction.objects.filter(pk=txn.pk).update(category=category)
    return txn


def _assign_moves_refund(w):
    purchase = _refund_leaves(w, w.category("Shopping"))
    return "Shopping", lambda: assign_category(w.owner, purchase.pk, w.category("Dining").pk)


def _assign_moves_refund_from_hidden_category(w):
    # Counted as Uncategorized: no member can see another household's category.
    away = make_household(make_person("stranger"), name="Synthetic Other Household")
    purchase = _refund_leaves(w, away.categories.get(name="Shopping"))
    Transaction.objects.filter(pk=purchase.pk).update(category=w.category("Dining"))
    return "Uncategorized", lambda: assign_category(w.owner, purchase.pk, w.category("Travel").pk)


def _split(w, first="Groceries"):
    txn = spend(w.owner, w.shared, -11_000)
    parts = [
        {"amount_minor": -10_000, "category_id": w.category(first).pk},
        {"amount_minor": -1000, "category_id": w.category("Dining").pk},
    ]
    return txn, lambda: split_transaction(w.owner, txn.pk, parts)


def _split_apply(w):
    return "Groceries", _split(w)[1]


def _split_part(w):
    txn, split = _split(w)
    split()
    part = txn.splits.get(amount_minor=-10_000)
    return "Shopping", lambda: assign_split_part_category(w.owner, part.pk, w.category("Shopping").pk)


def _unsplit(w):
    txn, split = _split(w)
    split()
    return "Shopping", lambda: unsplit_transaction(w.owner, txn.pk, w.category("Shopping").pk)


def _bulk(w, txn, action, **fields):
    return apply_bulk_edit(w.owner, matching=Transaction.objects.all(), transaction_ids=[txn.pk], action=action, **fields)


def _bulk_category(w):
    purchase = _refund_leaves(w, w.category("Shopping"))
    return "Shopping", lambda: _bulk(w, purchase, ACTION_CATEGORY, category_id=w.category("Dining").pk)


def _bulk_category_undo(w):
    txn = spend_in(w, w.category("Groceries"), -10_000)
    _preview, undo = _bulk(w, txn, ACTION_CATEGORY, category_id=w.category("Dining").pk)
    return "Groceries", lambda: undo_bulk_edit(w.owner, undo.pk)


def _bulk_unmark(w):
    txn = spend_in(w, w.category("Groceries"), -10_000)
    mark_untracked_transfer(w.owner, txn.pk)
    return "Groceries", lambda: _bulk(w, txn, ACTION_UNMARK_UNTRACKED)


def _bulk_mark_undo(w):
    txn = spend_in(w, w.category("Groceries"), -10_000)
    _preview, undo = _bulk(w, txn, ACTION_MARK_UNTRACKED)
    return "Groceries", lambda: undo_bulk_edit(w.owner, undo.pk)


def _unmark(w):
    txn = spend_in(w, w.category("Groceries"), -10_000)
    mark_untracked_transfer(w.owner, txn.pk)
    return "Groceries", lambda: unmark_untracked_transfer(w.owner, txn.pk)


def _mark_drops_refund(w):
    # The refund stops counting with its purchase, so its own category's spending rises.
    purchase = _refund_leaves(w, w.category("Shopping"))
    return "Shopping", lambda: mark_untracked_transfer(w.owner, purchase.pk)


def _unlink(w):
    # The refund no longer reduces its purchase's category, so that category's spending rises (#1071).
    purchase = _refund_leaves(w, w.category("Shopping"))
    refund = purchase.refunds.get().refund
    return "Shopping", lambda: unlink_refund(w.owner, refund.pk)


def _rule(w, **fields):
    return save_category_rule(
        w.owner, owner_kind="household", description_contains="synthetic purchase", account_id=None,
        min_amount_minor=None, max_amount_minor=None, priority=0, **fields,
    )


def _rule_apply(w):
    purchase = _refund_leaves(w, w.category("Shopping"))
    Transaction.objects.filter(pk=purchase.pk).update(description="Synthetic purchase")
    rule = _rule(w, category_id=w.category("Dining").pk)
    return "Shopping", lambda: apply_rule(w.owner, rule.pk)


def _rule_reverse(w):
    spend(w.owner, w.shared, -10_000, description="Synthetic purchase")
    application, _skipped = apply_rule(w.owner, _rule(w, category_id=w.category("Dining").pk).pk)
    return "Uncategorized", lambda: reverse_application(w.owner, application.pk)


def _rule_mark(w):
    purchase = _refund_leaves(w, w.category("Shopping"))
    Transaction.objects.filter(pk=purchase.pk).update(description="Synthetic purchase")
    rule = _rule(w, category_id=None, action=CategoryRule.Action.UNTRACKED_TRANSFER)
    return "Shopping", lambda: apply_rule(w.owner, rule.pk)


def _rule_mark_reverse(w):
    txn = spend_in(w, w.category("Groceries"), -10_000)
    Transaction.objects.filter(pk=txn.pk).update(description="Synthetic purchase")
    rule = _rule(w, category_id=None, action=CategoryRule.Action.UNTRACKED_TRANSFER)
    application, _skipped = apply_rule(w.owner, rule.pk)
    return "Groceries", lambda: reverse_application(w.owner, application.pk)


def _edit_frees_transfer_partner(w):
    # Correcting one leg breaks the pair, and the other leg starts to count in its own category.
    outgoing = spend_in(w, w.category("Groceries"), -10_000)
    Transaction.objects.filter(pk=outgoing.pk).update(description="Transfer to Savings")
    savings = make_account(
        w.owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS,
        scope=Account.Scope.HOUSEHOLD, household=w.household,
    )
    incoming = spend(w.owner, savings, 10_000, description="Transfer from Checking")
    refresh_transfer_pairs(w.owner)
    assert TransferPair.objects.get().status == TransferPair.Status.AUTO_MARKED
    return "Groceries", lambda: signed_in(w.owner).post(reverse("transaction-edit", args=[incoming.pk]), {
        "transaction_date": timezone.localdate().isoformat(), "description": incoming.description, "amount": "5.00",
    })


CASES = [
    _assign, _clear, _assign_moves_refund, _assign_moves_refund_from_hidden_category, _split_apply, _split_part,
    _unsplit, _bulk_category, _bulk_category_undo, _bulk_unmark, _bulk_mark_undo, _unmark, _mark_drops_refund,
    _unlink,
    _rule_apply, _rule_reverse, _rule_mark, _rule_mark_reverse, _edit_frees_transfer_partner,
]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__.strip("_"))
def test_scoped_check_misses_no_alert_a_full_pass_would_raise(case):
    owner, member = make_person("owner"), make_person("member")
    household = make_household(owner, member)
    world = SimpleNamespace(
        owner=owner, household=household,
        shared=make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household),
        category=lambda name: household.categories.get(name=name),
    )
    name, change = case(world)
    budgets = {}
    for category in ("Groceries", "Dining", "Shopping", "Travel", "Uncategorized"):
        budgets[category] = [
            budget_for(owner, world.category(category)),
            budget_for(member, world.category(category)),
            budget_for(owner, world.category(category), scope=Budget.Scope.HOUSEHOLD),
        ]
    budget_for(member, None)
    alert_services.evaluate_active_budget_alerts()
    settled = set(Alert.objects.values_list("recipient_id", "dedupe_key"))

    change()

    raised = set(Alert.objects.values_list("recipient_id", "dedupe_key")) - settled
    private, members_private, shared = budgets[name]
    stamp = f"{timezone.localdate():%Y-%m}"
    assert raised >= {
        (person.pk, f"budget:{budget.pk}:{stamp}:{threshold}")
        for person, budget in ((owner, private), (member, members_private), (owner, shared), (member, shared))
        for threshold in (90, 100)
    }
    assert alert_services.evaluate_active_budget_alerts() == []


@pytest.mark.django_db(transaction=True)
def test_marking_a_purchase_checks_a_former_members_refund():
    """The mark deletes the refund's link for everyone, so the refund stops counting for its owner too."""
    owner, former = make_person("owner"), make_person("former")
    household = make_household(owner, former)
    purchase = spend(owner, make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household), -7000)
    private = make_account(former)
    spend(former, private, -12_000)
    link_refund(former, spend(former, private, 6000).pk, purchase.pk)
    Membership.objects.filter(person=former).update(ended_at=timezone.now())
    budget = budget_for(former, None)
    alert_services.evaluate_active_budget_alerts()
    assert not Alert.objects.exists()

    mark_untracked_transfer(owner, purchase.pk)

    stamp = f"{timezone.localdate():%Y-%m}"
    assert set(Alert.objects.values_list("recipient_id", "dedupe_key")) == {
        (former.pk, f"budget:{budget.pk}:{stamp}:{threshold}") for threshold in (90, 100)
    }
    assert alert_services.evaluate_active_budget_alerts() == []


def _two_households():
    owner, member, stranger = make_person("owner"), make_person("member"), make_person("stranger")
    home, away = make_household(owner, member), make_household(stranger, name="Synthetic Other Household")
    category = {household: household.categories.get(name="Groceries") for household in (home, away)}
    budgets = [
        budget_for(owner, category[home]), budget_for(member, category[home]),
        budget_for(owner, category[home], scope=Budget.Scope.HOUSEHOLD),
        budget_for(stranger, category[away]), budget_for(stranger, category[away], scope=Budget.Scope.HOUSEHOLD),
    ]
    return owner, member, stranger, home, away, budgets


@pytest.mark.django_db
def test_change_to_what_counts_checks_the_whole_household_and_no_other():
    """It can re-pair rows on accounts the changed row does not name, so a private row reaches them all."""
    owner, _member, _stranger, home, _away, budgets = _two_households()
    txn = spend(owner, make_account(owner))
    Transaction.objects.filter(pk=txn.pk).update(category=home.categories.get(name="Groceries"))

    assert set(alert_services._budgets_affected_by([txn.pk], None)) == set(budgets[:3])
    # A category move on the same private row reaches only the budget that counts it.
    assert set(alert_services._budgets_affected_by([txn.pk], {None})) == {budgets[0]}


@pytest.mark.django_db
def test_daily_pass_still_checks_every_budget_of_every_household():
    owner, member, stranger, home, away, budgets = _two_households()
    for person, household in ((owner, home), (stranger, away)):
        txn = spend(person, make_account(person, scope=Account.Scope.HOUSEHOLD, household=household), -9500)
        Transaction.objects.filter(pk=txn.pk).update(category=household.categories.get(name="Groceries"))

    alert_services.run_daily_alert_pass()

    recipients = ([owner], [member], [owner, member], [stranger], [stranger])
    assert set(Alert.objects.filter(kind=Alert.Kind.BUDGET).values_list("recipient_id", "dedupe_key")) == {
        (person.pk, f"budget:{budget.pk}:{timezone.localdate():%Y-%m}:90")
        for budget, people in zip(budgets, recipients, strict=True) for person in people
    }


@pytest.mark.django_db
@pytest.mark.parametrize("refund_link", ["none", "live", "deleted"])
def test_change_to_what_counts_reads_its_rows_by_primary_key(refund_link):
    """Refund ids are read first: a subquery joined with OR made PostgreSQL scan every transaction."""
    owner, member, _stranger, home, _away, budgets = _two_households()
    purchase = spend(owner, make_account(owner, scope=Account.Scope.HOUSEHOLD, household=home), -7000)
    rows = {purchase.pk}
    if refund_link != "none":
        refund = spend(member, make_account(member), 6000)
        link_refund(member, refund.pk, purchase.pk)
        rows.add(refund.pk)
    if refund_link == "deleted":
        mark_untracked_transfer(owner, purchase.pk)

    with CaptureQueriesContext(connection) as queries:
        affected = set(alert_services._budgets_affected_by([purchase.pk], None))

    assert affected == set(budgets[:3])
    reads = [query["sql"] for query in queries if 'FROM "finance_transaction"' in query["sql"]]
    assert len(reads) == 1
    where = reads[0].partition(" WHERE ")[2]
    assert where.startswith('"finance_transaction"."id" IN (')
    assert "SELECT" not in where and " OR " not in where
    assert {int(pk) for pk in where.partition("IN (")[2].partition(")")[0].split(",")} == rows
    # Live links, deleted links, the rows, the owners' households, the members, the budgets.
    assert len(queries) <= 6
