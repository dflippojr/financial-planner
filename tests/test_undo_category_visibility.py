"""Undo, rule reversal and transfer unmark never restore a category the actor can no longer see.

A former household member keeps their private rows, but the household's
categories (and any later renames) stay hidden from them. Every path that puts
back a stored category checks it against the actor's visible categories first.
"""

import threading

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection, connections
from django.test import Client
from django.urls import reverse

import finance.bulk_edit_services as bulk_edit_services
from finance.access import DENIED
from finance.bulk_edit_services import ACTION_CATEGORY, apply_bulk_edit, undo_bulk_edit
from finance.category_services import assign_category, rename_category
from finance.lifecycle_services import leave_household
from finance.ledger_counting import exclusion_exists_for
from finance.models import Account, BulkEditUndo, RefundLink, RefundLinkDrop, Transaction, TransactionCorrectionHistory, TransferPair
from finance.refund_links import link_refund
from finance.rule_services import apply_rule, reverse_application, save_category_rule
from finance.transfer_pairing import confirm_transfer_pair, undo_transfer_pair
from tests.test_bulk_edit import (
    dining,
    groceries,
    make_account,
    make_household,
    make_person,
    make_transaction,
    matching_qs,
)

pytestmark = pytest.mark.django_db

NEW_NAME = "Synthetic Renamed After Exit"


def _history(txn):
    return list(
        TransactionCorrectionHistory.objects.filter(transaction=txn)
        .order_by("pk")
        .values_list("field_name", "previous_description", "new_description")
    )


def _edit_page(person, txn):
    client = Client()
    client.force_login(person.user)
    return client.get(reverse("transaction-edit", args=[txn.pk])).content.decode()


def _category_history(txn):
    return [row for row in _history(txn) if row[0] == TransactionCorrectionHistory.Field.CATEGORY]


# Bulk undo


def test_undo_refuses_a_category_the_actor_can_no_longer_see():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    txn = make_transaction(owner, account)
    assign_category(owner, txn.pk, groceries(household).pk)
    _preview, undo = apply_bulk_edit(
        owner,
        matching=matching_qs(owner),
        transaction_ids=[txn.pk],
        action=ACTION_CATEGORY,
        category_id=dining(household).pk,
    )
    leave_household(owner)
    rename_category(other, groceries(household).pk, NEW_NAME)
    before_history = _history(txn)
    before_page = _edit_page(owner, txn)
    assert NEW_NAME not in before_page

    with pytest.raises(PermissionDenied):
        undo_bulk_edit(owner, undo.pk)

    txn.refresh_from_db()
    assert txn.category_id == dining(household).pk
    assert _history(txn) == before_history
    assert not any(NEW_NAME in str(row) for row in _history(txn))
    after_page = _edit_page(owner, txn)
    assert NEW_NAME not in after_page
    undo.refresh_from_db()
    assert undo.undone_at is None


def test_undo_to_uncategorized_never_names_a_category_the_actor_cannot_see():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    txn = make_transaction(owner, account)
    _preview, undo = apply_bulk_edit(
        owner,
        matching=matching_qs(owner),
        transaction_ids=[txn.pk],
        action=ACTION_CATEGORY,
        category_id=dining(household).pk,
    )
    leave_household(owner)
    rename_category(other, dining(household).pk, NEW_NAME)

    undo_bulk_edit(owner, undo.pk)

    txn.refresh_from_db()
    assert txn.category_id is None
    assert not any(NEW_NAME in str(row) for row in _history(txn))


def test_same_household_undo_still_restores_the_category():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    txn = make_transaction(owner, account)
    assign_category(owner, txn.pk, groceries(household).pk)
    _preview, undo = apply_bulk_edit(
        owner,
        matching=matching_qs(owner),
        transaction_ids=[txn.pk],
        action=ACTION_CATEGORY,
        category_id=dining(household).pk,
    )

    undo_bulk_edit(owner, undo.pk)

    txn.refresh_from_db()
    assert txn.category_id == groceries(household).pk
    assert _category_history(txn)[-1][1:] == ("Dining", "Groceries")


def _mixed_undo_setup():
    """Two rows undone together: the first back to uncategorized, the later one to a household category."""
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    first = make_transaction(owner, account, description="SYNTHETIC FIRST")
    later = make_transaction(owner, account, description="SYNTHETIC LATER")
    assert first.pk < later.pk
    assign_category(owner, later.pk, groceries(household).pk)
    _preview, undo = apply_bulk_edit(
        owner,
        matching=matching_qs(owner),
        transaction_ids=[first.pk, later.pk],
        action=ACTION_CATEGORY,
        category_id=dining(household).pk,
    )
    return owner, other, household, first, later, undo


def _assert_undo_refused_untouched(household, rows, histories, undo):
    for txn, history in zip(rows, histories, strict=True):
        txn.refresh_from_db()
        assert txn.category_id == dining(household).pk
        assert _history(txn) == history
        assert not any(NEW_NAME in str(row) for row in _history(txn))
    assert BulkEditUndo.objects.get(pk=undo.pk).undone_at is None


def test_undo_rechecks_categories_after_taking_the_household_lock(monkeypatch):
    owner, other, household, first, later, undo = _mixed_undo_setup()
    histories = [_history(first), _history(later)]
    original_lock = bulk_edit_services.lock_actor_household

    def membership_ends_before_the_lock(person):
        # Another request completes a household exit after undo read the snapshot.
        monkeypatch.setattr(bulk_edit_services, "lock_actor_household", original_lock)
        leave_household(owner)
        rename_category(other, groceries(household).pk, NEW_NAME)
        return original_lock(person)

    monkeypatch.setattr(bulk_edit_services, "lock_actor_household", membership_ends_before_the_lock)

    with pytest.raises(PermissionDenied) as refused:
        undo_bulk_edit(owner, undo.pk)

    assert str(refused.value) == DENIED
    _assert_undo_refused_untouched(household, [first, later], histories, undo)


@pytest.mark.django_db(transaction=True)
def test_undo_refuses_when_a_household_exit_commits_before_its_lock():
    if connection.vendor != "postgresql":
        pytest.skip("two concurrent connections need PostgreSQL row locks")
    owner, other, household, first, later, undo = _mixed_undo_setup()
    histories = [_history(first), _history(later)]
    original_lock = bulk_edit_services.lock_actor_household
    snapshot_read = threading.Barrier(2)
    exit_committed = threading.Barrier(2)
    errors = []
    outcome = []

    def lock_after_the_exit(person):
        if threading.current_thread() is undoer:
            snapshot_read.wait(timeout=10)
            exit_committed.wait(timeout=10)
        return original_lock(person)

    def undo_from_owner():
        try:
            undo_bulk_edit(owner, undo.pk)
            outcome.append("undone")
        except PermissionDenied as exc:
            outcome.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            connections.close_all()

    def exit_and_rename():
        try:
            snapshot_read.wait(timeout=10)
            leave_household(owner)
            rename_category(other, groceries(household).pk, NEW_NAME)
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            exit_committed.wait(timeout=10)
            connections.close_all()

    bulk_edit_services.lock_actor_household = lock_after_the_exit
    try:
        undoer = threading.Thread(target=undo_from_owner)
        leaver = threading.Thread(target=exit_and_rename)
        undoer.start()
        leaver.start()
        undoer.join(timeout=30)
        leaver.join(timeout=30)
    finally:
        bulk_edit_services.lock_actor_household = original_lock

    assert errors == []
    assert not undoer.is_alive()
    assert not leaver.is_alive()
    assert outcome == [DENIED]
    _assert_undo_refused_untouched(household, [first, later], histories, undo)


# Rule reversal


def _rule_setup():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    txn = make_transaction(owner, account, description="SYNTHETIC KROGER")
    Transaction.objects.filter(pk=txn.pk).update(
        category=groceries(household), category_source=Transaction.CategorySource.RULE
    )
    rule = save_category_rule(
        owner,
        owner_kind="personal",
        description_contains="kroger",
        account_id=account.pk,
        min_amount_minor=None,
        max_amount_minor=None,
        category_id=dining(household).pk,
        priority=0,
    )
    application, _skipped = apply_rule(owner, rule.pk)
    txn.refresh_from_db()
    assert txn.category_id == dining(household).pk
    return owner, other, household, txn, application


def test_rule_reversal_keeps_a_category_the_actor_can_no_longer_see():
    owner, other, household, txn, application = _rule_setup()
    leave_household(owner)
    rename_category(other, groceries(household).pk, NEW_NAME)
    before_history = _history(txn)

    result = reverse_application(owner, application.pk)

    txn.refresh_from_db()
    assert txn.category_id == dining(household).pk
    assert result.restored == 0
    assert result.skipped_manual == 1
    assert _history(txn) == before_history
    assert not any(NEW_NAME in str(row) for row in _history(txn))
    entry = application.entries.get()
    assert entry.reversed_at is not None


def test_same_household_rule_reversal_still_restores_the_category():
    owner, _other, household, txn, application = _rule_setup()

    result = reverse_application(owner, application.pk)

    txn.refresh_from_db()
    assert txn.category_id == groceries(household).pk
    assert result.restored == 1
    assert _category_history(txn)[-1][1:] == ("Dining", "Groceries")


# Transfer unmark


def _transfer_setup():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    checking = make_account(owner)
    savings = make_account(owner, name="Synthetic Savings", account_type="savings")
    out_leg = make_transaction(owner, checking, description="SYNTHETIC MOVE OUT")
    in_leg = make_transaction(owner, savings, amount_minor=1000, description="SYNTHETIC MOVE IN")
    assign_category(owner, out_leg.pk, groceries(household).pk)
    pair = TransferPair.objects.create(
        leg_a=out_leg if out_leg.pk < in_leg.pk else in_leg,
        leg_b=in_leg if out_leg.pk < in_leg.pk else out_leg,
        status=TransferPair.Status.SUGGESTED,
        kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.HIGH,
        reasons=["synthetic"],
    )
    confirm_transfer_pair(owner, pair.pk)
    # Recategorized while marked, so undoing the pair puts the snapshot back.
    assign_category(owner, out_leg.pk, dining(household).pk)
    return owner, other, household, out_leg, pair


def test_transfer_unmark_keeps_a_category_the_actor_can_no_longer_see():
    owner, other, household, out_leg, pair = _transfer_setup()
    leave_household(owner)
    pair.refresh_from_db()
    assert pair.status == TransferPair.Status.CONFIRMED
    rename_category(other, groceries(household).pk, NEW_NAME)
    before_categories = _category_history(out_leg)

    undo_transfer_pair(owner, pair.pk)

    out_leg.refresh_from_db()
    assert out_leg.category_id == dining(household).pk
    assert _category_history(out_leg) == before_categories
    assert not any(NEW_NAME in str(row) for row in _history(out_leg))
    pair.refresh_from_db()
    assert pair.status == TransferPair.Status.UNDONE


def test_same_household_transfer_unmark_keeps_the_newer_category():
    owner, _other, household, out_leg, pair = _transfer_setup()
    before_categories = _category_history(out_leg)

    undo_transfer_pair(owner, pair.pk)

    out_leg.refresh_from_db()
    assert out_leg.category_id == dining(household).pk
    assert _category_history(out_leg) == before_categories


def test_rule_reversal_to_uncategorized_never_names_a_category_the_actor_cannot_see():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    txn = make_transaction(owner, account, description="SYNTHETIC KROGER")
    rule = save_category_rule(
        owner,
        owner_kind="personal",
        description_contains="kroger",
        account_id=account.pk,
        min_amount_minor=None,
        max_amount_minor=None,
        category_id=dining(household).pk,
        priority=0,
    )
    application, _skipped = apply_rule(owner, rule.pk)
    leave_household(owner)
    rename_category(other, dining(household).pk, NEW_NAME)

    result = reverse_application(owner, application.pk)

    txn.refresh_from_db()
    assert txn.category_id is None
    assert result.restored == 1
    assert not any(NEW_NAME in str(row) for row in _history(txn))


def test_transfer_unmark_of_a_newer_category_never_names_one_the_actor_cannot_see():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    checking = make_account(owner)
    savings = make_account(owner, name="Synthetic Savings", account_type="savings")
    out_leg = make_transaction(owner, checking, description="SYNTHETIC MOVE OUT")
    in_leg = make_transaction(owner, savings, amount_minor=1000, description="SYNTHETIC MOVE IN")
    first, second = (out_leg, in_leg) if out_leg.pk < in_leg.pk else (in_leg, out_leg)
    pair = TransferPair.objects.create(
        leg_a=first,
        leg_b=second,
        status=TransferPair.Status.SUGGESTED,
        kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.HIGH,
        reasons=["synthetic"],
    )
    confirm_transfer_pair(owner, pair.pk)
    newer = dining(household)
    assign_category(owner, out_leg.pk, newer.pk)
    leave_household(owner)
    rename_category(other, dining(household).pk, NEW_NAME)

    undo_transfer_pair(owner, pair.pk)

    out_leg.refresh_from_db()
    assert out_leg.category_id == newer.pk
    assert not any(NEW_NAME in str(row) for row in _history(out_leg))


# Linked refunds follow their original only into categories the actor can see


def _refund_left_out_for(person, refund):
    return Transaction.objects.filter(pk=refund.pk).filter(exclusion_exists_for(person)).exists()


def _refund_for(owner, account, original):
    refund = make_transaction(owner, account, amount_minor=300, description="SYNTHETIC RETURN")
    link_refund(owner, refund.pk, original.pk)
    refund.refresh_from_db()
    original.refresh_from_db()
    assert refund.category_id == original.category_id
    return refund


def test_bulk_undo_refund_history_never_names_a_category_the_actor_cannot_see():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    purchase = make_transaction(owner, account)
    refund = _refund_for(owner, account, purchase)
    _preview, undo = apply_bulk_edit(
        owner,
        matching=matching_qs(owner),
        transaction_ids=[purchase.pk],
        action=ACTION_CATEGORY,
        category_id=dining(household).pk,
    )
    refund.refresh_from_db()
    assert refund.category_id == dining(household).pk
    leave_household(owner)
    rename_category(other, dining(household).pk, NEW_NAME)

    undo_bulk_edit(owner, undo.pk)

    refund.refresh_from_db()
    assert refund.category_id is None
    assert not any(NEW_NAME in str(row) for row in _history(refund))


def test_rule_reversal_refund_history_never_names_a_category_the_actor_cannot_see():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    purchase = make_transaction(owner, account, description="SYNTHETIC KROGER")
    refund = _refund_for(owner, account, purchase)
    rule = save_category_rule(
        owner,
        owner_kind="personal",
        description_contains="kroger",
        account_id=account.pk,
        min_amount_minor=None,
        max_amount_minor=None,
        category_id=dining(household).pk,
        priority=0,
    )
    application, _skipped = apply_rule(owner, rule.pk)
    refund.refresh_from_db()
    assert refund.category_id == dining(household).pk
    leave_household(owner)
    rename_category(other, dining(household).pk, NEW_NAME)

    reverse_application(owner, application.pk)

    refund.refresh_from_db()
    assert refund.category_id is None
    assert not any(NEW_NAME in str(row) for row in _history(refund))


def test_transfer_unmark_never_moves_a_refund_into_a_category_the_actor_cannot_see():
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    checking = make_account(owner)
    savings = make_account(owner, name="Synthetic Savings", account_type="savings")
    out_leg = make_transaction(owner, checking, description="SYNTHETIC MOVE OUT")
    in_leg = make_transaction(owner, savings, amount_minor=1000, description="SYNTHETIC MOVE IN")
    groceries_id = groceries(household).pk
    assign_category(owner, out_leg.pk, groceries_id)
    # A refund on an account lent to the household keeps its link while the pair is
    # marked, and the account turns private, still the owner's, when they leave.
    lent = make_account(owner, name="Synthetic Lent", scope=Account.Scope.HOUSEHOLD, household=household)
    Account.objects.filter(pk=lent.pk).update(share_mode=Account.ShareMode.LENT)
    refund = _refund_for(owner, lent, out_leg)
    first, second = (out_leg, in_leg) if out_leg.pk < in_leg.pk else (in_leg, out_leg)
    pair = TransferPair.objects.create(
        leg_a=first,
        leg_b=second,
        status=TransferPair.Status.SUGGESTED,
        kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.HIGH,
        reasons=["synthetic"],
    )
    confirm_transfer_pair(owner, pair.pk)
    assign_category(owner, out_leg.pk, dining(household).pk)
    assert RefundLink.objects.filter(refund=refund).exists()
    leave_household(owner)
    lent.refresh_from_db()
    assert lent.scope == Account.Scope.PRIVATE
    assert RefundLink.objects.filter(refund=refund).exists()
    rename_category(other, groceries_id, NEW_NAME)
    refund.refresh_from_db()
    assert refund.category_id == groceries_id
    link = RefundLink.objects.get(refund=refund)
    assert RefundLinkDrop.objects.filter(link=link, person=owner).exists()
    assert _refund_left_out_for(owner, refund)
    before = _history(refund)

    undo_transfer_pair(owner, pair.pk)

    pair.refresh_from_db()
    assert pair.status == TransferPair.Status.UNDONE
    assert pair.undone_at is not None
    assert pair.undone_by_id == owner.pk
    assert RefundLink.objects.filter(pk=link.pk, refund=refund, original=out_leg).exists()
    assert not RefundLinkDrop.objects.filter(link=link).exists()
    assert not _refund_left_out_for(owner, refund)
    refund.refresh_from_db()
    out_leg.refresh_from_db()
    assert out_leg.category_id == dining(household).pk
    assert refund.category_id == groceries_id
    assert [row for row in _history(refund) if row[0] == TransactionCorrectionHistory.Field.CATEGORY] == [
        row for row in before if row[0] == TransactionCorrectionHistory.Field.CATEGORY
    ]
    assert not any(NEW_NAME in str(row) for row in _history(refund))
