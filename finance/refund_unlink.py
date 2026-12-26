"""A member's undo of a refund link (#1071), which gives the refund its own category back (#1091).

Apart from refund_links, because it splits a refund again and refreshes its
transfer pairs: splits and transfer_pairing both import refund_links.
"""

from django.core.exceptions import PermissionDenied, ValidationError

from .access import DENIED
from .access import require_person
from .access import visible_rows
from .account_locks import refund_dependency_transaction, lock_refund_dependency_accounts
from .alert_services import schedule_after_category_change
from .ledger_edits import CategoryBoundary, lock_accounts_and_transactions, record_text_history
from .lifecycle_services import lock_actor_household
from .models import Category, RefundLink, Transaction, TransactionCorrectionHistory, TransactionSplit
from .refund_links import locked_refund_links
from .splits import earlier_split_label
from .transfer_pairing import household_pairing_account_ids, refresh_household_transfer_pairs


REFUND_NOT_LINKED = "There is no refund link here to undo. It may have been unlinked already."


def _visible_refund_link(person, refund_id):
    """The refund's link while this member may undo it: they see both rows and the link counts for them."""
    return visible_rows(RefundLink, person).filter(refund_id=refund_id).select_related("refund", "original").first()


@refund_dependency_transaction
def unlink_refund(principal, refund_id):
    """Undo one refund link, for a member who could make it (#1071).

    The refund counts for every viewer as if it had never been linked, and the
    original's other refunds stay linked. A drop caused by a transfer keeps its
    refund neutral through `DeletedRefundLink`; a member's unlink says the two
    rows never belonged together, so it stores no such provenance and its
    history names no original, which `repair_refund_links` would classify.

    A link that is gone, whose purchase this member cannot see, or that was
    dropped for them alone gets the same refusal, so none reveals the others.

    Returns whether the refund lost the split it had before the link, because
    its parts no longer fit the row.
    """
    person = require_person(principal)
    if not visible_rows(Transaction, person).filter(pk=refund_id, status=Transaction.Status.ACTIVE).exists():
        raise PermissionDenied(DENIED)
    link = _visible_refund_link(person, refund_id)
    if link is None:
        raise ValidationError(REFUND_NOT_LINKED)
    if link.category_source_before_link == Transaction.CategorySource.SPLIT:
        # The pair refresh below reads these accounts, as in split_transaction.
        lock_actor_household(person)
        lock_refund_dependency_accounts(household_pairing_account_ids(person))
    # The locks and order of link_refund (household, accounts, both rows), then also the original's links.
    locked = lock_accounts_and_transactions(person, [link.refund, link.original])
    still_linked = {item.pk for item in locked_refund_links([link.original_id])}
    # Read again under the locks: another request may have unlinked or relinked the refund,
    # or marked a pair that dropped the link for this member.
    current = _visible_refund_link(person, refund_id)
    if link.pk not in still_linked or current != link:
        raise ValidationError(REFUND_NOT_LINKED)
    refund = next(item for item in locked if item.pk == refund_id)
    RefundLink.objects.filter(pk=link.pk).delete()
    record_text_history(refund, person, TransactionCorrectionHistory.Field.REFUND_LINK, "linked", "unlinked")
    split_lost = _restore_category_from_before_link(person, refund, current)
    if refund.category_source == Transaction.CategorySource.SPLIT:
        # A split row is no transfer leg: a suggestion, or a pair this member can't see, gives way.
        refresh_household_transfer_pairs(person, [refund.pk])
    schedule_after_category_change([refund.pk])
    return split_lost


def _restore_category_from_before_link(person, refund, link):
    """Give an unlinked refund back the category of its own that the purchase's replaced (#1091); one it holds stays.

    It becomes uncategorized, which rules and suggestions can reach again, when
    it had none, when nothing is stored (a link from before #1091), and when the
    category is deleted or of a household this member has left.

    A split comes back only if the member could make it now: the amount may have
    been corrected and the row marked as a transfer while it was linked, which a
    split row refuses. Parts that no longer count are deleted. Returns whether
    a split was lost that way.
    """
    parts = TransactionSplit.objects.filter(transaction=refund)
    if refund.category_source != Transaction.CategorySource.INHERITED:
        # Still a change to the row: undoing an older bulk edit must not relink it.
        refund.save(update_fields=("updated_at",))
        # The refund may have stayed split: a member who can't see the purchase's category linked it.
        if refund.category_source != Transaction.CategorySource.SPLIT:
            parts.delete()
        return False
    category_id, source = link.category_id_before_link, link.category_source_before_link
    category = Category.objects.filter(pk=category_id).first()
    unset = Transaction.CategorySource.UNSET
    if source is None or (category is None and category_id is not None):
        category, source = None, unset
    boundary = CategoryBoundary(person)
    if source == Transaction.CategorySource.SPLIT:
        split_label = earlier_split_label(person, refund, boundary)
        if split_label is not None:
            def record_split(txn, actor, field_name, previous, _new):
                record_text_history(txn, actor, field_name, previous, split_label)

            boundary.write(refund, None, source, record_split)
            return False
    split_lost = source == Transaction.CategorySource.SPLIT
    if split_lost or not boundary.write(refund, category, source):
        boundary.write(refund, None, unset)
    parts.delete()
    return split_lost
