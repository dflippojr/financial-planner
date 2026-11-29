"""Refund observers acquire complete, revalidated account dependencies (#822)."""

from contextlib import contextmanager
import threading
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction

from finance import account_locks, bulk_edit_services, ledger_edits, refund_links, rule_services, transfer_pairing
from finance.bulk_edit_services import ACTION_MARK_UNTRACKED, apply_bulk_edit, undo_bulk_edit
from finance.category_services import assign_category
from finance.lifecycle_services import leave_household, unshare_account
from finance.models import Account, AuditEvent, Category, RefundLink, Transaction, TransferPair
from finance.refund_links import link_refund
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.test_categorization import make_account, make_household, make_person, make_transaction
from tests.lock_races import JOIN_SECONDS, race_two_transactions

pytestmark = pytest.mark.django_db(transaction=True)


def _observer_case(*, hidden=False):
    owner = make_person("owner")
    if hidden:
        other = make_person("other")
        household = make_household(owner, other)
        card = make_account(other, name="Synthetic Lower Refund", scope=Account.Scope.HOUSEHOLD, household=household)
    else:
        card = make_account(owner, name="Synthetic Lower Refund")
    checking = make_account(owner, name="Synthetic Higher Checking")
    savings = make_account(owner, name="Synthetic Highest Savings", account_type=Account.Type.SAVINGS)
    original = make_transaction(owner, checking, amount_minor=-5000, description="SYN TRANSFER TO SAVINGS")
    refund = make_transaction(owner, card, amount_minor=2000)
    link_refund(owner, refund.pk, original.pk)
    mark_untracked_transfer(owner, original.pk)
    if hidden:
        unshare_account(other, card.pk)
        leave_household(owner)
    unmark_untracked_transfer(owner, original.pk)
    counterpart = make_transaction(owner, savings, amount_minor=5000, description="SYN TRANSFER FROM CHECKING")
    assert card.pk < checking.pk < savings.pk
    return owner, original, refund, counterpart


@contextmanager
def _record_locks(monkeypatch, *, enabled=lambda: True):
    requested = []
    original = account_locks.lock_accounts

    def record(ids, **kwargs):
        ids = set(ids)
        if enabled():
            requested.append(ids)
        return original(ids, **kwargs)

    with monkeypatch.context() as scoped:
        for module in (account_locks, ledger_edits, bulk_edit_services, rule_services, transfer_pairing):
            if hasattr(module, "lock_accounts"):
                scoped.setattr(module, "lock_accounts", record)
        yield requested


@pytest.mark.parametrize("mode", ["incremental_mark", "rebuild_mark", "incremental_downgrade", "revalidate_downgrade"])
def test_every_pair_observer_locks_even_an_invisible_lower_refund_account(monkeypatch, mode):
    owner, original, refund, counterpart = _observer_case(hidden=True)
    assert not owner.memberships.filter(ended_at__isnull=True).exists()
    if "downgrade" in mode:
        transfer_pairing.refresh_transfer_pairs(owner, transaction_ids=[original.pk, counterpart.pk])
        Transaction.objects.filter(pk__in=[original.pk, counterpart.pk]).update(description="Synthetic unevidenced row")
    written = []
    record_history = refund_links.record_text_history
    with _record_locks(monkeypatch) as requested:
        def require_refund_lock(txn, actor, field, previous, new, **kwargs):
            if txn.pk == refund.pk and field == "refund_link":
                held = set().union(*requested)
                assert refund.account_id in held, "observer wrote history without locking the refund account"
                written.append(txn.pk)
            return record_history(txn, actor, field, previous, new, **kwargs)

        with patch.object(refund_links, "record_text_history", require_refund_lock), transaction.atomic():
            if mode == "revalidate_downgrade":
                transfer_pairing.revalidate_pairs_for_leg_ids(owner, [original.pk])
            else:
                transfer_pairing.refresh_transfer_pairs(
                    owner, transaction_ids=None if mode == "rebuild_mark" else [original.pk, counterpart.pk],
                )
    assert written == [refund.pk]


@pytest.mark.parametrize("membership", ["none", "left"])
def test_late_provenance_restarts_ordered_acquisition_without_a_household_mutex(monkeypatch, membership):
    owner = make_person("owner")
    if membership == "left":
        make_household(owner, make_person("other"))
        leave_household(owner)
    card = make_account(owner, name="Synthetic Lower Refund")
    checking = make_account(owner, name="Synthetic Higher Original")
    refund = make_transaction(owner, card, amount_minor=2000)
    original = make_transaction(owner, checking, amount_minor=-5000)
    mark_untracked_transfer(owner, original.pk)
    injected = False
    injecting = False
    # The public graph-discovery boundary is replaced by the canonical helper
    # in the fix. The legacy boundary reproduces the review against its base.
    module = account_locks if hasattr(account_locks, "refund_dependency_account_ids") else ledger_edits
    name = "refund_dependency_account_ids" if module is account_locks else "refund_counterpart_account_ids"
    discover = getattr(module, name)

    def discover_then_commit(*args, **kwargs):
        nonlocal injected, injecting
        result = discover(*args, **kwargs)
        if not injected:
            injected = injecting = True
            try:
                unmark_untracked_transfer(owner, original.pk)
                link_refund(owner, refund.pk, original.pk)
                mark_untracked_transfer(owner, original.pk)
            finally:
                injecting = False
        return result

    written = []
    record_history = refund_links.record_text_history
    with _record_locks(monkeypatch, enabled=lambda: not injecting) as requested:
        def require_refund_lock(txn, actor, field, previous, new, **kwargs):
            if not injecting and txn.pk == refund.pk and field == "refund_link":
                assert requested[-1] >= {card.pk, checking.pk}, "late dependency was never locked"
                written.append(txn.pk)
            return record_history(txn, actor, field, previous, new, **kwargs)

        with patch.object(module, name, discover_then_commit), patch.object(refund_links, "record_text_history", require_refund_lock):
            unmark_untracked_transfer(owner, original.pk)
    assert injected and written == [refund.pk]
    assert requested[0] == {checking.pk}
    assert requested[-1] >= {card.pk, checking.pk}
    assert not RefundLink.objects.filter(refund=refund).exists()
    assert not Transaction.objects.get(pk=original.pk).untracked_transfer


def test_skipped_refund_restoration_keeps_undo_audit_bounded_and_correlated():
    owner = make_person("owner")
    household = make_household(owner)
    income = Category.objects.get(household=household, name="Income")
    accounts = [make_account(owner, name=f"Synthetic Original {n}") for n in range(2)]
    card = make_account(owner, name="Synthetic Refunds")
    originals, refunds = [], []
    for number, account in enumerate(accounts):
        original = make_transaction(owner, account, amount_minor=-5000-number)
        refund = make_transaction(owner, card, amount_minor=2000+number)
        link_refund(owner, refund.pk, original.pk)
        originals.append(original)
        refunds.append(refund)
    _preview, undo = apply_bulk_edit(owner, matching=Transaction.objects.none(), transaction_ids=[x.pk for x in originals],
                                     action=ACTION_MARK_UNTRACKED)
    for refund in refunds:
        assign_category(owner, refund.pk, income.pk)
    previous = list(AuditEvent.objects.values_list("pk", flat=True))

    undo_bulk_edit(owner, undo.pk)

    events = list(AuditEvent.objects.exclude(pk__in=previous))
    assert len(events) == 2
    assert {event.action for event in events} == {AuditEvent.Action.BULK_UNDONE}
    assert {event.source for event in events} == {AuditEvent.Source.BULK}
    assert {str(event.correlation_id) for event in events} == {str(undo.pk)}
    assert {event.account_id for event in events} == {account.pk for account in accounts}
    assert not RefundLink.objects.filter(refund__in=refunds).exists()


@pytest.mark.parametrize("downgrade", [False, True])
def test_postgres_refresh_and_lower_refund_mark_serialize_without_a_household(downgrade):
    if connection.vendor != "postgresql":
        pytest.skip("the FK/account-lock interleaving requires PostgreSQL")
    owner, original, refund, counterpart = _observer_case()
    if downgrade:
        transfer_pairing.refresh_transfer_pairs(owner, transaction_ids=[original.pk, counterpart.pk])
        Transaction.objects.filter(pk__in=[original.pk, counterpart.pk]).update(description="Synthetic unevidenced row")
    errors = race_two_transactions(
        lambda: transfer_pairing.refresh_transfer_pairs(owner, transaction_ids=[original.pk, counterpart.pk]),
        lambda: mark_untracked_transfer(owner, refund.pk),
        transfer_pairing, "_unmark_exclusion" if downgrade else "_snapshot_and_mark",
    )
    assert errors == {"first": None, "competing": None}
    assert Transaction.objects.get(pk=refund.pk).untracked_transfer


def test_postgres_committed_late_dependency_restarts_before_writing_refund_history(monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("separate-connection committed dependency growth requires PostgreSQL")
    owner = make_person("owner")
    card, checking = make_account(owner), make_account(owner, name="Synthetic Higher Original")
    refund = make_transaction(owner, card, amount_minor=2000)
    original = make_transaction(owner, checking, amount_minor=-5000)
    mark_untracked_transfer(owner, original.pk)
    module = account_locks if hasattr(account_locks, "refund_dependency_account_ids") else ledger_edits
    name = "refund_dependency_account_ids" if module is account_locks else "refund_counterpart_account_ids"
    discover = getattr(module, name)
    main = threading.current_thread()
    injected = False
    errors = []

    def commit_provenance():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '15s'")
                cursor.execute("SET statement_timeout = '20s'")
            unmark_untracked_transfer(owner, original.pk)
            link_refund(owner, refund.pk, original.pk)
            mark_untracked_transfer(owner, original.pk)
        except Exception as exc:  # noqa: BLE001 - surfaced in the test thread
            errors.append(exc)
        finally:
            connections.close_all()

    def discover_then_commit(*args, **kwargs):
        nonlocal injected
        result = discover(*args, **kwargs)
        if threading.current_thread() is main and not injected:
            injected = True
            worker = threading.Thread(target=commit_provenance, daemon=True)
            worker.start()
            worker.join(timeout=JOIN_SECONDS)
            assert not worker.is_alive(), "late dependency writer did not finish before acquisition"
            assert errors == []
        return result

    with _record_locks(monkeypatch, enabled=lambda: threading.current_thread() is main) as requested:
        with patch.object(module, name, discover_then_commit):
            unmark_untracked_transfer(owner, original.pk)
    assert requested[0] == {checking.pk}
    assert requested[-1] >= {card.pk, checking.pk}
    assert not Transaction.objects.get(pk=original.pk).untracked_transfer
