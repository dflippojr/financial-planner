"""Split transactions: split one row across categories, recategorize a part, and unsplit."""

from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from .account_locks import refund_dependency_transaction, lock_refund_dependency_accounts
from .access import DENIED
from .access import require_person
from .access import visible_rows
from .category_services import assignable_categories
from .ledger_counting import with_transfer_state
from .ledger_edits import CategoryBoundary, category_ids_of, lock_owned_transactions, record_text_history
from .lifecycle_services import lock_actor_household
from .models import RefundLink, Transaction, TransactionCorrectionHistory, TransactionSplit
from .refund_links import (
    SPLIT_PART_REQUIRED,
    apply_inherited_category,
    refunds_following_originals,
)
from .transfer_pairing import household_pairing_account_ids, refresh_household_transfer_pairs


SPLIT_TRANSFER_ERROR = "Unpair the transfer before splitting."
SPLIT_REFUND_ERROR = "Unlink the refund before splitting."
SPLIT_SUM_ERROR = "Parts must add up exactly to the transaction amount."
SPLIT_SIGN_ERROR = "Each part must be non-zero and have the same sign as the transaction."
SPLIT_COUNT_ERROR = "A split needs at least two parts."
SPLIT_AMOUNT_ERROR = "Unsplit to change the amount"


@transaction.atomic
def _split_amount_display(amount_minor):
    amount = Decimal(abs(amount_minor)) / Decimal(100)
    return f"${amount:,.2f}"


def _split_history_label(parts, boundary):
    bits = [f"{boundary.label(part.category)} {_split_amount_display(part.amount_minor)}" for part in parts]
    return "Split: " + ", ".join(bits)


def _parts_with_categories(parent):
    return list(TransactionSplit.objects.filter(transaction=parent).select_related("category"))


def refunds_on_split_page(principal, parent):
    """The refunds of a purchase that its split form offers this member a part for."""
    return (
        visible_rows(Transaction, principal)
        .filter(
            refund_link__original=parent,
            status=Transaction.Status.ACTIVE,
            pk__in=visible_rows(RefundLink, principal).values("refund_id"),
        )
        .select_related("refund_link")
        .order_by("pk")
    )


def split_page_values(principal, txn):
    """What the split form shows this member: the parts as one value, and the part of each refund they see.

    A category that the form can't offer is blank. Without a form there is nothing to ask about.
    """
    if (
        with_transfer_state(principal, txn).is_excluded_transfer_for_editing
        or visible_rows(RefundLink, principal).filter(refund=txn).exists()
    ):
        return {}
    parts = _parts_with_categories(txn)
    offered = set(assignable_categories(principal).values_list("pk", flat=True))
    index = {part.pk: number for number, part in enumerate(parts)}
    return {
        "parts": tuple(
            (part.category.pk if part.category.pk in offered else None, Decimal(part.amount_minor) / 100)
            for part in parts
        ),
        **{
            f"refund_{refund.pk}_part": index.get(refund.refund_link.original_part_id)
            for refund in refunds_on_split_page(principal, txn)
        },
    }


def _normalized_parts(person, parent, parts):
    if parent.amount_minor == 0:
        raise ValidationError(SPLIT_SIGN_ERROR)
    if len(parts) < 2:
        raise ValidationError(SPLIT_COUNT_ERROR)
    parent_positive = parent.amount_minor > 0
    assignable = {item.pk: item for item in assignable_categories(person)}
    normalized = []
    total = 0
    for index, part in enumerate(parts):
        if isinstance(part, dict):
            category_id = part.get("category_id")
            amount_minor = part.get("amount_minor")
        else:
            category_id, amount_minor = part[0], part[1]
        if not amount_minor or (amount_minor > 0) != parent_positive:
            raise ValidationError(SPLIT_SIGN_ERROR)
        category = assignable.get(category_id)
        if category is None:
            raise PermissionDenied(DENIED)
        total += amount_minor
        normalized.append((index, category, amount_minor))
    if total != parent.amount_minor:
        raise ValidationError(SPLIT_SUM_ERROR)
    return normalized


def earlier_split_label(person, txn, boundary):
    """The history label of the parts `txn` kept from an earlier split, or None if `person` could not split it so now.

    For an unlink, which splits a refund again (#1071). The rules are those of
    split_transaction, on the locked row as it is now. A pair that `person`
    can't see is no reason, so the answer does not reveal it.
    """
    if with_transfer_state(person, txn).is_excluded_transfer_for_editing:
        return None
    parts = _parts_with_categories(txn)
    try:
        _normalized_parts(person, txn, [(part.category.pk, part.amount_minor) for part in parts])
    except (PermissionDenied, ValidationError):
        return None
    return _split_history_label(parts, boundary)


def _linked_refunds_after_locks(parent, part=None):
    """The active refunds linked to `parent` (or to one of its parts), read under the writer's locks.

    Call only after lock_actor_household (and, where a person without a
    household can reach the call, the purchase's account lock), and before
    lock_owned_transactions. link_refund takes both locks before it creates a
    link, so a link that committed while this writer waited is in the list,
    and none can land after it (#982). The household lock orders members of a
    household; the account lock orders a person without one.
    """
    links = {"refund_link__original_part": part} if part is not None else {"refund_link__original": parent}
    return list(
        Transaction.objects.filter(status=Transaction.Status.ACTIVE, **links)
        .select_related("account", "category", "refund_link")
        .order_by("pk")
    )


def _visible_linked_original_refund_ids(person, parent):
    return set(
        visible_rows(RefundLink, person)
        .filter(
            original=parent,
            refund_id__in=visible_rows(Transaction, person)
            .filter(status=Transaction.Status.ACTIVE)
            .values("pk"),
        )
        .values_list("refund_id", flat=True)
    )


def _partition_linked_refunds(person, refunds, parent):
    visible_ids = _visible_linked_original_refund_ids(person, parent)
    visible = [item for item in refunds if item.pk in visible_ids]
    hidden = [item for item in refunds if item.pk not in visible_ids]
    return visible, hidden


def _default_part_for_hidden_refunds(created_parts):
    return min(created_parts.values(), key=lambda part: (-abs(part.amount_minor), part.position))


def _inherit_refund_part(person, refund, part, following_ids):
    link = refund.refund_link
    link.original_part = part
    link.save(update_fields=("original_part",))
    if refund.pk in following_ids:
        apply_inherited_category(person, refund, part.category)


def _following_refund_ids(person, refunds):
    return set(
        refunds_following_originals(person, Transaction.objects.filter(pk__in=[item.pk for item in refunds]))
        .values_list("pk", flat=True)
    )


def _apply_refund_assignments(person, visible_refunds, hidden_refunds, created_parts, refund_assignments):
    following_ids = _following_refund_ids(person, (*visible_refunds, *hidden_refunds))
    assigned = {}
    if visible_refunds:
        if refund_assignments is None:
            raise ValidationError(SPLIT_PART_REQUIRED)
        for refund in visible_refunds:
            raw = refund_assignments.get(refund.pk, refund_assignments.get(str(refund.pk)))
            if raw is None:
                raise ValidationError(SPLIT_PART_REQUIRED)
            try:
                index = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValidationError(SPLIT_PART_REQUIRED) from exc
            if index not in created_parts:
                raise ValidationError(SPLIT_PART_REQUIRED)
            assigned[refund.pk] = created_parts[index]
    default_part = _default_part_for_hidden_refunds(created_parts) if hidden_refunds else None
    for refund in visible_refunds:
        _inherit_refund_part(person, refund, assigned[refund.pk], following_ids)
    for refund in hidden_refunds:
        _inherit_refund_part(person, refund, default_part, following_ids)


def _replace_splits(parent, normalized):
    RefundLink.objects.filter(original=parent).update(original_part=None)
    parent.splits.all().delete()
    created = {}
    for index, category, amount_minor in normalized:
        created[index] = TransactionSplit.objects.create(
            transaction=parent,
            category=category,
            amount_minor=amount_minor,
            position=index,
        )
    return created


@refund_dependency_transaction
def split_transaction(principal, txn_id, parts, refund_assignments=None, *, page=None):
    """Split a transaction. `page` is the OpenedPage the split came from; it stops the save to ask."""
    person = require_person(principal)
    financial_transaction = (
        visible_rows(Transaction, person)
        .filter(pk=txn_id, status=Transaction.Status.ACTIVE)
        .select_related("account", "category")
        .first()
    )
    if financial_transaction is None:
        raise PermissionDenied(DENIED)
    lock_actor_household(person)
    lock_refund_dependency_accounts(household_pairing_account_ids(person))
    refunds = _linked_refunds_after_locks(financial_transaction)
    locked = lock_owned_transactions([financial_transaction, *refunds])
    if not visible_rows(Transaction, person).filter(pk=financial_transaction.pk).exists():
        raise PermissionDenied(DENIED)
    by_id = {item.pk: item for item in locked}
    financial_transaction = by_id[financial_transaction.pk]
    refunds = [by_id[item.pk] for item in refunds]
    visible_refunds, hidden_refunds = _partition_linked_refunds(person, refunds, financial_transaction)
    if with_transfer_state(person, financial_transaction).is_excluded_transfer_for_editing:
        raise ValidationError(SPLIT_TRANSFER_ERROR)
    if RefundLink.objects.filter(refund=financial_transaction).exists():
        raise ValidationError(SPLIT_REFUND_ERROR)
    if page is not None:
        page.check(split_page_values(person, financial_transaction))
    normalized = _normalized_parts(person, financial_transaction, parts)
    boundary = CategoryBoundary(person)
    previous_label = (
        _split_history_label(_parts_with_categories(financial_transaction), boundary)
        if financial_transaction.category_source == Transaction.CategorySource.SPLIT
        else boundary.label(financial_transaction.category)
    )
    created_parts = _replace_splits(financial_transaction, normalized)
    financial_transaction.category = None
    financial_transaction.category_source = Transaction.CategorySource.SPLIT
    financial_transaction.save(update_fields=("category", "category_source", "updated_at"))
    _apply_refund_assignments(person, visible_refunds, hidden_refunds, created_parts, refund_assignments)
    new_label = _split_history_label([created_parts[index] for index, _, _ in normalized], boundary)
    record_text_history(
        financial_transaction,
        person,
        TransactionCorrectionHistory.Field.CATEGORY,
        previous_label,
        new_label,
    )
    refresh_household_transfer_pairs(person, [financial_transaction.pk])
    from finance.alert_services import schedule_after_category_change

    # A split row can no longer pair as a transfer and an unsplit one can again,
    # so other rows may start or stop counting: every category is checked.
    schedule_after_category_change([financial_transaction.pk])
    return financial_transaction


@refund_dependency_transaction
def unsplit_transaction(principal, txn_id, category_id):
    person = require_person(principal)
    financial_transaction = (
        visible_rows(Transaction, person)
        .filter(pk=txn_id, status=Transaction.Status.ACTIVE)
        .select_related("account", "category")
        .first()
    )
    if financial_transaction is None:
        raise PermissionDenied(DENIED)
    if financial_transaction.category_source != Transaction.CategorySource.SPLIT:
        raise PermissionDenied(DENIED)
    # Resolve the category under the household lock, so a membership change cannot land in between.
    lock_actor_household(person)
    category = None
    if category_id:
        category = assignable_categories(person).filter(pk=category_id).first()
        if category is None:
            raise PermissionDenied(DENIED)
    lock_refund_dependency_accounts(household_pairing_account_ids(person))
    refunds = _linked_refunds_after_locks(financial_transaction)
    locked = lock_owned_transactions([financial_transaction, *refunds])
    if not visible_rows(Transaction, person).filter(pk=financial_transaction.pk).exists():
        raise PermissionDenied(DENIED)
    by_id = {item.pk: item for item in locked}
    financial_transaction = by_id[financial_transaction.pk]
    # Recheck on the locked row: an unsplit saved while this call waited for
    # the household lock is seen here, and refused as if it came second (#956).
    if financial_transaction.category_source != Transaction.CategorySource.SPLIT:
        raise PermissionDenied(DENIED)
    refunds = [by_id[item.pk] for item in refunds]
    boundary = CategoryBoundary(person)
    previous_label = _split_history_label(_parts_with_categories(financial_transaction), boundary)
    RefundLink.objects.filter(original=financial_transaction).update(original_part=None)
    TransactionSplit.objects.filter(transaction=financial_transaction).delete()
    financial_transaction.category = category
    financial_transaction.category_source = Transaction.CategorySource.MANUAL
    financial_transaction.save(update_fields=("category", "category_source", "updated_at"))
    record_text_history(
        financial_transaction,
        person,
        TransactionCorrectionHistory.Field.CATEGORY,
        previous_label,
        boundary.label(category),
    )
    following_ids = _following_refund_ids(person, refunds)
    for refund in refunds:
        if refund.pk in following_ids:
            apply_inherited_category(person, refund, category, boundary=boundary)
    refresh_household_transfer_pairs(person, [financial_transaction.pk])
    from finance.alert_services import schedule_after_category_change

    # Every category, as in split_transaction.
    schedule_after_category_change([financial_transaction.pk])
    return financial_transaction


@transaction.atomic
def assign_split_part_category(principal, part_id, category_id):
    person = require_person(principal)
    part = (
        TransactionSplit.objects.select_related("transaction", "transaction__account", "category")
        .filter(pk=part_id)
        .first()
    )
    if part is None:
        raise PermissionDenied(DENIED)
    parent = part.transaction
    if not visible_rows(Transaction, person).filter(pk=parent.pk, status=Transaction.Status.ACTIVE).exists():
        raise PermissionDenied(DENIED)
    if parent.category_source != Transaction.CategorySource.SPLIT:
        raise PermissionDenied(DENIED)
    # Resolve the category under the household lock, so a membership change cannot land in between.
    lock_actor_household(person)
    category = assignable_categories(person).filter(pk=category_id).first()
    if category is None:
        raise PermissionDenied(DENIED)
    # A person without a household has no assignable category and stops above,
    # so the household lock alone orders this read against link_refund (#982).
    refunds = _linked_refunds_after_locks(parent, part)
    locked = lock_owned_transactions([parent, *refunds])
    if not visible_rows(Transaction, person).filter(pk=parent.pk).exists():
        raise PermissionDenied(DENIED)
    by_id = {item.pk: item for item in locked}
    parent = by_id[parent.pk]
    # Recheck on the locked rows: an unsplit or a new split saved while this call waited
    # for the household lock is seen here, and refused as if it came second (#979).
    part = TransactionSplit.objects.select_for_update().filter(pk=part.pk, transaction=parent).first()
    if part is None or parent.category_source != Transaction.CategorySource.SPLIT:
        raise PermissionDenied(DENIED)
    refunds = [by_id[item.pk] for item in refunds]
    boundary = CategoryBoundary(person)
    previous_label = _split_history_label(_parts_with_categories(parent), boundary)
    previous_category_ids = category_ids_of([part, *refunds])
    part.category = category
    part.save(update_fields=("category", "updated_at"))
    new_label = _split_history_label(_parts_with_categories(parent), boundary)
    record_text_history(
        parent,
        person,
        TransactionCorrectionHistory.Field.CATEGORY,
        previous_label,
        new_label,
    )
    following_ids = _following_refund_ids(person, refunds)
    for refund in refunds:
        if refund.pk in following_ids:
            apply_inherited_category(person, refund, category, boundary=boundary)
    from finance.alert_services import schedule_after_category_change

    schedule_after_category_change([parent.pk], previous_category_ids=previous_category_ids)
    return part
