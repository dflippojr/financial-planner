"""The one place that takes Account row locks (#810).

Every `SELECT ... FOR UPDATE` on accounts in finance/ goes through
lock_accounts or lock_account (tests/test_account_lock_contract.py fails on
any other). They lock in primary-key order, and while a member deletion runs
they hold its guard: the deletion locks every account it will touch in one
first pass and records that set with holding_accounts. A later request, from
any module, for an account outside the set raises AccountSetGrew before
locking, so the deletion rolls back, releasing every lock, and starts again
with a fresh first pass instead of taking a lower pk after a higher one.
Outside a deletion the guard does nothing.

Refund-history writers additionally use lock_refund_dependency_accounts: close
the live/deleted/pair graph, lock it, then re-read it. Acquisition growth rolls
back that savepoint before retrying; a later new seed restarts the enclosing
ledger action. The contract does not depend on having a household mutex.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any

from django.db import connection, transaction
from django.db.models import Value

from .models import Account, DeletedRefundLink, RefundLink, TransferPair

_held_accounts: ContextVar[frozenset | None] = ContextVar("held_accounts", default=None)


@dataclass(frozen=True)
class RefundDependencyGraph:
    account_ids: frozenset[int]
    has_live_links: bool = False
    has_deleted_links: bool = False


@dataclass
class _DependencyBatch:
    required: frozenset[int]
    reuse_link_absence: bool
    locked: RefundDependencyGraph | None = None


_dependency_batch: ContextVar[_DependencyBatch | None] = ContextVar("refund_dependency_batch", default=None)
DEPENDENCY_LOCK_ATTEMPTS = 5


class RefundDependencyUnsettled(RuntimeError):
    """The graph kept growing; no action committed with an incomplete lock set."""


class _DependencyGrew(Exception):
    def __init__(self, account_ids):
        self.account_ids = set(account_ids)


def refund_dependency_account_ids(account_ids):
    """Close the account graph through live/deleted refunds and stored pair legs.

    One UNION query per graph layer, independent of ledger row count. Include
    invisible and inactive counterparts: lifecycle changes can still reach
    their surviving refunds. Flags let batch writers avoid redundant lookups.
    """
    found = set(account_ids)
    live = deleted = False
    while found:
        links = []
        for model, label, left, right in (
            (RefundLink, "live", "refund", "original"),
            (DeletedRefundLink, "deleted", "refund", "original"),
            (TransferPair, "pair", "leg_a", "leg_b"),
        ):
            for endpoint in (left, right):
                # Separate endpoint branches let the planner start from the
                # indexed account/leg FKs. OR across two joined transactions
                # can scan whole edge/ledger tables on every acquisition.
                links.append(model.objects.filter(**{f"{endpoint}__account_id__in": found})
                             .order_by().values_list(f"{left}__account_id", f"{right}__account_id")
                             .annotate(_kind=Value(label)))
        expanded = set(found)
        for left, right, kind in links[0].union(*links[1:]):
            expanded.update((left, right))
            live |= kind == "live"
            deleted |= kind == "deleted"
        if expanded == found:
            break
        found = expanded
    return RefundDependencyGraph(frozenset(found), live, deleted)


def lock_refund_dependency_accounts(account_ids):
    """Acquire and re-read the complete graph before any ledger row locks.

    Growth rolls the acquisition savepoint back, releasing its locks before
    another globally ordered pass. Member-deletion's outer held-set guard
    propagates growth to its existing whole-transaction restart boundary.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("Refund dependency locks require the action transaction.")
    seeds = set(account_ids)
    batch = _dependency_batch.get()
    if batch is not None and batch.locked is not None:
        if seeds <= batch.locked.account_ids:
            # General actions may create links inside the locked set. Only
            # the import pipeline promises never to create them; elsewhere
            # use a conservative flag so no fresh linked-refund read is lost.
            if batch.reuse_link_absence:
                return batch.locked
            return RefundDependencyGraph(batch.locked.account_ids, True, True)
        raise AccountSetGrew(seeds | batch.locked.account_ids)
    known = seeds | (set(batch.required) if batch is not None else set())
    if not known:
        return RefundDependencyGraph(frozenset())
    for _attempt in range(DEPENDENCY_LOCK_ATTEMPTS):
        before = refund_dependency_account_ids(known)
        try:
            with transaction.atomic():
                acquired = frozenset(lock_accounts(before.account_ids, pks_only=True))
                after = refund_dependency_account_ids(known)
                if not after.account_ids <= before.account_ids:
                    raise _DependencyGrew(after.account_ids)
        except _DependencyGrew as exc:
            known.update(exc.account_ids)
            continue
        locked = RefundDependencyGraph(acquired, after.has_live_links, after.has_deleted_links)
        if batch is not None:
            batch.locked = locked
        return locked
    raise RefundDependencyUnsettled("Refund dependencies kept changing; the action was rolled back.")


def _refund_dependency_action(function, *, reuse_link_absence):
    """Restart the action, not a late acquisition, when another seed is found."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        if _dependency_batch.get() is not None or _held_accounts.get() is not None:
            # The enclosing action/member deletion owns the restart boundary.
            with transaction.atomic():
                return function(*args, **kwargs)
        required = set()
        for _attempt in range(DEPENDENCY_LOCK_ATTEMPTS):
            body_returned = False
            try:
                with transaction.atomic():
                    token = _dependency_batch.set(_DependencyBatch(frozenset(required), reuse_link_absence))
                    try:
                        result = function(*args, **kwargs)
                    finally:
                        # Atomic exit commits and runs on_commit callbacks. They
                        # must start a fresh action and reacquire released locks.
                        _dependency_batch.reset(token)
                    body_returned = True
            except AccountSetGrew as exc:
                if body_returned:
                    # An exception from atomic exit/callbacks is not evidence
                    # that the financial action rolled back. Never replay it.
                    raise
                required.update(exc.account_ids)
            else:
                return result
        raise RefundDependencyUnsettled("Refund dependencies kept changing; the action was rolled back.")
    return wrapped


def refund_dependency_transaction(function):
    """One atomic ledger action, including nested pairing and refund observers."""
    return _refund_dependency_action(function, reuse_link_absence=False)


def refund_dependency_batch(function):
    """Share verified locks across import pairing/rules in one atomic attempt.

    This pipeline can delete links, but never creates links to a new account.
    Reuse is scoped to the action, never a connection/request cache. An added
    seed outside the locked component restarts the entire pipeline transaction.
    """
    return _refund_dependency_action(function, reuse_link_absence=True)


class AccountSetGrew(Exception):
    """A member deletion attempt needs a lock its first pass did not take, so it starts again."""

    def __init__(self, account_ids, household_ids=frozenset()):
        super().__init__("member deletion account set grew")
        self.account_ids = set(account_ids)
        self.household_ids = set(household_ids)


@contextmanager
def holding_accounts(account_ids):
    """While inside, every account lock must name only these accounts (a member deletion's first pass)."""
    token = _held_accounts.set(frozenset(account_ids))
    try:
        yield
    finally:
        _held_accounts.reset(token)


def _require_held_accounts(account_ids):
    held = _held_accounts.get()
    if held is None:
        return
    wanted = set(account_ids)
    if not wanted <= held:
        raise AccountSetGrew(held | wanted)


def lock_accounts(account_ids, *, queryset=None, of_self=False, pks_only=False) -> list[Any]:
    """Lock these accounts in pk order and return the locked rows (or their pks with `pks_only`).

    `queryset` narrows what is locked and read, for example to the accounts a
    member can see, or adds annotations; only rows it returns are locked.
    `of_self` locks the account rows alone when the queryset joins others.
    The guard checks the requested ids, before any lock is taken. Rows are
    typed Any, as the scoped managers' querysets are (QuerySet.as_manager()).
    """
    ids = sorted({pk for pk in account_ids if pk is not None})
    if not ids:
        return []
    _require_held_accounts(ids)
    base = Account.objects.all() if queryset is None else queryset
    rows = base.select_for_update(of=("self",) if of_self else ()).filter(pk__in=ids).order_by("pk")
    if pks_only:
        return list(rows.values_list("pk", flat=True))
    return list(rows)


def lock_account(account_id, *, queryset=None, of_self=False) -> Any:
    """Lock one account as lock_accounts does; returns it, or None when `queryset` leaves it out."""
    rows = lock_accounts((account_id,), queryset=queryset, of_self=of_self)
    return rows[0] if rows else None


def update_accounts(queryset, **fields):
    """Run `queryset.update(**fields)` on Account rows, checking the guard first (review r6 on #811).

    An UPDATE takes each row's lock like `SELECT ... FOR UPDATE`, so inside a
    member deletion every account it would write must be held. The rows are
    read first and the guard checks them; the UPDATE then keeps the queryset's
    own filter and is limited to those rows. Returns the number updated.
    """
    ids = list(queryset.values_list("pk", flat=True))
    if not ids:
        return 0
    _require_held_accounts(ids)
    return queryset.filter(pk__in=ids).update(**fields)


def delete_accounts(queryset):
    """Delete these Account rows, checking the guard first, as update_accounts does."""
    ids = list(queryset.values_list("pk", flat=True))
    if not ids:
        return 0, {}
    _require_held_accounts(ids)
    return queryset.filter(pk__in=ids).delete()
