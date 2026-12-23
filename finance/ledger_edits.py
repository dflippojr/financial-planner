"""Helpers every ledger edit shares: correction history, row locks, and who sees a pair's legs.

Both lock helpers lock accounts, then transactions, each in pk order, so every
caller locks in the same order. Only lock_accounts_and_transactions takes the
actor's household lock first; callers of lock_owned_transactions take it
themselves with lock_actor_household before calling.
"""

from django.core.exceptions import PermissionDenied
from django.utils import timezone

from .access import DENIED
from .access import visible_rows
from .audit_services import record_correction
from .lifecycle_services import lock_actor_household
from .models import Account, Category, Membership, Transaction, TransactionCorrectionHistory
from .account_locks import lock_refund_dependency_accounts, refund_dependency_account_ids


def history_label(category):
    return "Uncategorized" if category is None else category.name


def category_ids_of(rows):
    """The categories (None: uncategorized) these rows or split parts hold now; read it before a write moves them."""
    return {row.category_id for row in rows}


class CategoryBoundary:
    """The one place that decides which categories an actor may write onto a row or read.

    Every category write on a transaction (manual, inherited by a linked refund,
    restored by an undo) and every category label shown to a member goes through
    here. A category the actor cannot see (one from a household they left) is
    never written by them, and its name, current or old, reads as uncategorized.
    Build it after taking the actor's household and account locks, so the
    membership it reads is the one held for the write. `actor` None is operator
    maintenance, which no member drives: it sees every category.
    """

    def __init__(self, actor):
        self.actor = actor
        self._visible_ids = None

    def visible(self, category):
        """Whether the actor sees the category: None (uncategorized) always counts as visible."""
        if category is None or self.actor is None:
            return True
        if self._visible_ids is None:
            self._visible_ids = set(visible_rows(Category, self.actor).values_list("pk", flat=True))
        return category.pk in self._visible_ids

    def label(self, category):
        """The category's name as the actor may read it: a hidden one reads as uncategorized."""
        return history_label(category if self.visible(category) else None)

    def write(self, txn, category, source, record_history=None):
        """Put `category` on `txn` with `source`, and record its history in labels the actor can read.

        Refuses, writing nothing and keeping the row's own category and source,
        when the actor cannot see `category`. Returns whether it wrote.
        """
        if not self.visible(category):
            return False
        previous = txn.category
        txn.category = category
        txn.category_source = source
        txn.save(update_fields=("category", "category_source", "updated_at"))
        (record_history or record_text_history)(
            txn,
            self.actor,
            TransactionCorrectionHistory.Field.CATEGORY,
            self.label(previous),
            self.label(category),
        )
        return True


def category_visible_to(person, category):
    """Whether this person can see the category: None (uncategorized) always counts as visible."""
    return CategoryBoundary(person).visible(category)


def visible_history_label(person, category):
    """The history label this person may read: a category they cannot see reads as uncategorized."""
    return CategoryBoundary(person).label(category)


def record_text_history(transaction, actor, field_name, previous, new, *, refund_original_id=None):
    if previous == new:
        return
    history = TransactionCorrectionHistory.objects.create(
        transaction=transaction,
        actor=actor,
        recorded_at=timezone.now(),
        field_name=field_name,
        previous_description=previous,
        new_description=new,
        refund_original_id=refund_original_id,
    )
    record_correction(transaction, actor, history)
    return history


def lock_accounts_and_transactions(person, transactions):
    lock_actor_household(person)
    accounts = {item.account_id for item in transactions}
    lock_refund_dependency_accounts(accounts)
    ids = sorted(item.pk for item in transactions)
    locked = list(
        Transaction.objects.select_for_update(of=("self",))
        .select_related("account", "category")
        .filter(pk__in=ids, status=Transaction.Status.ACTIVE)
        .order_by("pk")
    )
    if len(locked) != len(ids):
        raise PermissionDenied(DENIED)
    visible = set(visible_rows(Transaction, person).filter(pk__in=ids).values_list("pk", flat=True))
    if visible != set(ids):
        raise PermissionDenied(DENIED)
    return locked


def lock_owned_transactions(transactions):
    accounts = {item.account_id for item in transactions}
    lock_refund_dependency_accounts(accounts)
    ids = sorted(item.pk for item in transactions)
    locked = list(
        Transaction.objects.select_for_update(of=("self",))
        .select_related("account", "category")
        .filter(pk__in=ids, status=Transaction.Status.ACTIVE)
        .order_by("pk")
    )
    if len(locked) != len(ids):
        raise PermissionDenied(DENIED)
    return locked


def account_viewer_ids(account):
    """Members who see an account's rows now, as `Account.objects.visible_to` decides."""
    if account.scope == Account.Scope.PRIVATE:
        return {account.owner_id}
    return set(
        Membership.objects.filter(household_id=account.household_id, ended_at__isnull=True).values_list(
            "person_id", flat=True
        )
    )


def legs_seeing_viewers(leg_accounts):
    return set.intersection(*(account_viewer_ids(account) for account in leg_accounts))


def every_viewer_always_sees_legs(account, leg_accounts, see_both_legs):
    """Every viewer of `account` sees both legs, now and after any member joins.

    A private account's owner must see them; a household account needs both legs
    in that household, since a later member would see only the household's accounts.
    """
    if account.scope == Account.Scope.HOUSEHOLD:
        return all(
            leg_account.scope == Account.Scope.HOUSEHOLD and leg_account.household_id == account.household_id
            for leg_account in leg_accounts
        )
    return account.owner_id in see_both_legs


def record_member_history(txn, actor, person_id, field_name, previous, new):
    # Listed only to `person_id`; no audit event, so no one else learns of it.
    TransactionCorrectionHistory.objects.create(
        transaction=txn,
        actor=actor,
        recorded_at=timezone.now(),
        field_name=field_name,
        previous_description=previous,
        new_description=new,
        only_for_id=person_id,
    )


def refund_counterpart_account_ids(transaction_ids):
    """Account lock graph for live links and deleted-link counting dependencies."""
    accounts = Transaction.objects.filter(pk__in=transaction_ids).values_list("account_id", flat=True)
    return set(refund_dependency_account_ids(accounts).account_ids)
