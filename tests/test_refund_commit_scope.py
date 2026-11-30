"""Dependency locks belong to the financial transaction, not its commit callbacks."""
from datetime import date
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.db.models.query import QuerySet

from finance import account_locks, lifecycle_services, transfer_pairing
from finance.csv_import.services import undo_import_batch
from finance.models import Account, ImportBatch, Membership, Transaction, TransferPair
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db(transaction=True)

# Patch where both actions look up their directly imported function.
WINDOW_RACE_PAUSE = (transfer_pairing, "lock_actor_household")


def _window_race_actions(person, transaction_ids):
    return (
        lambda: transfer_pairing.set_transfer_window_days(person, 1),
        lambda: transfer_pairing.refresh_transfer_pairs(person, transaction_ids=transaction_ids),
    )


def _archive_world():
    person = make_person("commit-owner")
    source = make_account(person)
    # An archived seed can still discover another active seed in its account.
    removed = make_transaction(person, source, amount_minor=-5000, fingerprint="a" * 64)
    surviving = make_transaction(person, source, amount_minor=-5000, description="SYN TRANSFER TO SAVINGS")
    return person, source, removed, surviving


@pytest.mark.parametrize("operation", ["undo", "archive"])
def test_commit_refresh_uses_a_new_dependency_scope_and_reacquires_accounts(operation):
    person, account, removed, _surviving = _archive_world()
    observations = []
    acquisitions = []
    refresh = transfer_pairing.refresh_transfer_pairs
    acquire = account_locks.lock_accounts

    def record_refresh(*args, **kwargs):
        observations.append(account_locks._dependency_batch.get())
        with patch.object(account_locks, "lock_accounts", side_effect=lambda ids, **kw: (
            acquisitions.append(set(ids)), acquire(ids, **kw)
        )[1]):
            return refresh(*args, **kwargs)

    with patch.object(transfer_pairing, "refresh_transfer_pairs", record_refresh):
        if operation == "undo":
            undo_import_batch(person, account.pk, removed.import_batch_id)
        else:
            lifecycle_services.archive_account(person, account.pk)
    assert observations and all(value is None for value in observations)
    assert acquisitions and any(account.pk in ids for ids in acquisitions)
    assert account_locks._dependency_batch.get() is None


def test_commit_refresh_can_discover_another_account_without_replaying_import_undo():
    person, account, removed, surviving = _archive_world()
    other = make_account(person, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    counterpart = make_transaction(person, other, amount_minor=5000, description="SYN TRANSFER FROM CHECKING")
    calls = []
    archive = lifecycle_services._lock_visible_account_with_pair_and_refund_counterparts

    def count_archives(*args, **kwargs):
        calls.append(args[1])
        return archive(*args, **kwargs)

    # services imports this helper directly, so observe its service binding.
    with patch("finance.csv_import.services._lock_visible_account_with_pair_and_refund_counterparts", count_archives):
        undo_import_batch(person, account.pk, removed.import_batch_id)
    assert calls == [account.pk]
    assert ImportBatch.objects.get(pk=removed.import_batch_id).status == ImportBatch.Status.ARCHIVED
    assert Transaction.objects.get(pk=removed.pk).status == Transaction.Status.ARCHIVED
    pair = TransferPair.objects.excluding_income_and_spending().get()
    assert {pair.leg_a_id, pair.leg_b_id} == {surviving.pk, counterpart.pk}


def test_post_commit_growth_error_never_replays_a_committed_financial_action():
    person = make_person("commit-error-owner")
    account = make_account(person)
    row = make_transaction(person, account)
    attempts = []

    def failed_callback():
        raise account_locks.AccountSetGrew({account.pk})

    @account_locks.refund_dependency_transaction
    def action():
        attempts.append(True)
        account_locks.lock_refund_dependency_accounts({account.pk})
        Transaction.objects.filter(pk=row.pk).update(description="Synthetic committed correction")
        transaction.on_commit(failed_callback)

    with pytest.raises(account_locks.AccountSetGrew):
        action()
    assert attempts == [True]
    assert Transaction.objects.get(pk=row.pk).description == "Synthetic committed correction"
    assert account_locks._dependency_batch.get() is None


@pytest.mark.parametrize("discovery", ["incremental", "rebuild"])
def test_pair_discovery_and_cache_read_the_window_after_membership_lock(discovery, monkeypatch):
    person = make_person("window-owner")
    household = make_household(person)
    household.transfer_match_window_days = 5
    household.save(update_fields=("transfer_match_window_days",))
    checking = make_account(person)
    savings = make_account(person, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    left = make_transaction(person, checking, transaction_date=date(2026, 1, 2), amount_minor=-5000,
                            description="SYN TRANSFER TO SAVINGS")
    right = make_transaction(person, savings, transaction_date=date(2026, 1, 5), amount_minor=5000,
                             description="SYN TRANSFER FROM CHECKING")
    fetch = QuerySet._fetch_all
    injected = False

    def fetch_then_finish_window_change(queryset):
        nonlocal injected
        fetch(queryset)
        if queryset.model is Membership and queryset.query.select_for_update and not injected:
            injected = True
            # Emulate a locking statement that started before the mutex owner
            # committed. Joined objects still carry its pre-wait snapshot.
            # A real separate-connection barrier below covers PostgreSQL.
            from contextvars import Context
            Context().run(transfer_pairing.set_transfer_window_days, person, 1)

    monkeypatch.setattr(QuerySet, "_fetch_all", fetch_then_finish_window_change)
    transfer_pairing.refresh_transfer_pairs(person, transaction_ids=[left.pk, right.pk] if discovery == "incremental" else None)
    assert injected
    household.refresh_from_db()
    assert household.transfer_match_window_days == 1
    assert not TransferPair.objects.excluding_income_and_spending().exists()
    assert not TransferPair.objects.filter(status=TransferPair.Status.SUGGESTED).exists()


@pytest.mark.parametrize("action_index", [0, 1], ids=["window-change", "waiting-refresh"])
def test_window_race_pause_point_is_reached_with_membership_locks_before_window_change(action_index):
    person = make_person("pause-point-owner")
    household = make_household(person)
    household.transfer_match_window_days = 5
    household.save(update_fields=("transfer_match_window_days",))
    membership_id = Membership.objects.get(person=person, ended_at__isnull=True).pk
    row = make_transaction(person, make_account(person))
    actions = _window_race_actions(person, [row.pk])
    module, name = WINDOW_RACE_PAUSE
    lock = getattr(module, name)
    observed = []

    def observe_pause(*args, **kwargs):
        own, memberships = lock(*args, **kwargs)
        observed.append((own.pk, tuple(row.pk for row in memberships),
                         own.household.transfer_match_window_days, connection.in_atomic_block))
        return own, memberships

    with patch.object(module, name, observe_pause):
        actions[action_index]()
    # The same patch/action bindings used by the PG race must reach the
    # post-lock pause while the first action still has the old window.
    assert observed[:1] == [(membership_id, (membership_id,), 5, True)]
    household.refresh_from_db()
    assert household.transfer_match_window_days == (1 if action_index == 0 else 5)


def test_postgres_waiting_refresh_reloads_the_committed_window():
    if connection.vendor != "postgresql":
        pytest.skip("a statement snapshot across a membership lock wait requires PostgreSQL")
    from tests.lock_races import run_account_lock_race

    person = make_person("window-race-owner")
    household = make_household(person)
    household.transfer_match_window_days = 5
    household.save(update_fields=("transfer_match_window_days",))
    checking = make_account(person)
    savings = make_account(person, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    left = make_transaction(person, checking, transaction_date=date(2026, 1, 2), amount_minor=-5000,
                            description="SYN TRANSFER TO SAVINGS")
    right = make_transaction(person, savings, transaction_date=date(2026, 1, 5), amount_minor=5000,
                             description="SYN TRANSFER FROM CHECKING")
    first_action, competing_action = _window_race_actions(person, [left.pk, right.pk])
    run_account_lock_race(first_action, competing_action, pause_after=WINDOW_RACE_PAUSE)
    assert not TransferPair.objects.excluding_income_and_spending().exists()
    assert not TransferPair.objects.filter(status=TransferPair.Status.SUGGESTED).exists()


def test_dependency_discovery_uses_indexed_edges_not_whole_link_table_scans():
    """Adding unrelated ledger edges must not turn every acquisition into a full scan."""
    from django.test.utils import CaptureQueriesContext
    from finance.models import RefundLink

    owner = make_person("graph-plan-owner")
    source = make_account(owner)
    card = make_account(owner, name="Synthetic linked card")
    original = make_transaction(owner, source, amount_minor=-2000)
    refund = make_transaction(owner, card, amount_minor=1000)
    RefundLink.objects.create(refund=refund, original=original)
    with CaptureQueriesContext(connection) as queries:
        graph = account_locks.refund_dependency_account_ids({source.pk})
    assert graph.account_ids == {source.pk, card.pk}
    assert graph.has_live_links
    assert len(queries) == 2
    if connection.vendor == "sqlite":
        plans = []
        with connection.cursor() as cursor:
            for query in queries:
                cursor.execute("EXPLAIN QUERY PLAN " + query["sql"])
                plans.extend(row[3] for row in cursor.fetchall())
        full_edge_scans = [plan for plan in plans if any(
            f"SCAN {table}" in plan for table in (
                "finance_refundlink", "finance_deletedrefundlink", "finance_transferpair", "finance_transaction",
            )
        )]
        assert full_edge_scans == [], plans
