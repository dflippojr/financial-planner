import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from .access import DENIED, visible_rows
from .category_services import apply_manual_category, assignable_categories
from .ledger_counting import editing_exclusion_exists_for
from .ledger_edits import CategoryBoundary, category_ids_of, record_text_history
from .refund_links import (
    apply_inherited_category,
    dropped_refund_links,
    linked_refunds_for_originals,
    lock_saved_drop_rows,
    restore_dropped_refund_links,
    transaction_is_linked_refund,
    track_deleted_refund_counting,
)
from .audit_services import origin, record as audit_record
from .lifecycle_services import lock_actor_household
from .models import (
    Account,
    AuditEvent,
    BulkEditUndo,
    Category,
    Tag,
    Transaction,
    TransactionCorrectionHistory,
    person_for,
)
from .rule_history import without_rules_reversed_since
from .tag_services import NOTE_TOO_LONG
from .untracked_transfers import set_mark
from .account_locks import refund_dependency_transaction, lock_refund_dependency_accounts

BULK_EDIT_CAP = 500
UNDO_MINUTES = 10
ACTION_CATEGORY = "set_category"
ACTION_ADD_TAGS = "add_tags"
ACTION_REMOVE_TAGS = "remove_tags"
ACTION_APPEND_NOTE = "append_note"
ACTION_MARK_UNTRACKED = "mark_untracked"
ACTION_UNMARK_UNTRACKED = "unmark_untracked"
UNTRACKED_ACTIONS = (ACTION_MARK_UNTRACKED, ACTION_UNMARK_UNTRACKED)
ACTIONS = (ACTION_CATEGORY, ACTION_ADD_TAGS, ACTION_REMOVE_TAGS, ACTION_APPEND_NOTE, *UNTRACKED_ACTIONS)
SKIP_INVESTMENT = "investment_activity"
SKIP_INVESTMENT_ACCOUNT = "investment_account"
SKIP_SPLIT = "split_parent"
SKIP_TRANSFER = "transfer_or_card_payment"
SKIP_LINKED_REFUND = "linked_refund"
SKIP_NOTE_TOO_LONG = "note_too_long"
SKIP_LABELS = {
    SKIP_INVESTMENT: "Investment activity",
    SKIP_INVESTMENT_ACCOUNT: "Investment accounts (already left out of income and spending)",
    SKIP_SPLIT: "Split parents (edit parts on the split page)",
    SKIP_TRANSFER: "Transfers and card payments",
    SKIP_LINKED_REFUND: "Linked refunds (follow their purchase)",
    SKIP_NOTE_TOO_LONG: "Note would exceed 2,000 characters",
}
NO_TAGS = "No tags"
OVER_CAP = "Narrow the filters; bulk edit can select at most 500 matching rows."
UNDO_UNAVAILABLE = "Undo is not available."
CHANGED_SINCE = "Undo is not available because a row changed since the bulk edit."
NO_ELIGIBLE = "No eligible transactions to update."
EMPTY_NOTE = "Enter a note line to append."
EMPTY_TAGS = "Choose at least one tag."
UNKNOWN_ACTION = "Choose a bulk edit action."


@dataclass
class BulkEditPreview:
    matching_count: int
    over_cap: bool
    selected_count: int
    selected_ids: list
    eligible_ids: list
    skip_counts: dict = field(default_factory=dict)
    action: str = ""


def _visible_active(person):
    return Transaction.objects.visible_to(person).filter(status=Transaction.Status.ACTIVE)


def _parse_ids(raw_ids):
    ids = []
    seen = set()
    for item in raw_ids or []:
        try:
            pk = int(item)
        except (TypeError, ValueError):
            continue
        if pk not in seen:
            seen.add(pk)
            ids.append(pk)
    return ids


def _tag_label(tags):
    names = sorted(tag.name for tag in tags)
    return ", ".join(names) if names else NO_TAGS


def _category_for(person, category_id):
    if not category_id:
        return None
    category = assignable_categories(person).filter(pk=category_id).first()
    if category is None:
        raise PermissionDenied(DENIED)
    return category


def _tags_for(person, tag_ids):
    requested = _parse_ids(tag_ids)
    if not requested:
        raise ValidationError(EMPTY_TAGS)
    tags = list(Tag.objects.visible_to(person).active().filter(pk__in=requested))
    if {tag.pk for tag in tags} != set(requested):
        raise PermissionDenied(DENIED)
    return tags


def _candidate_rows(person, matching, transaction_ids, select_matching):
    matching_count = matching.count()
    if select_matching:
        if matching_count > BULK_EDIT_CAP:
            return matching_count, True, []
        rows = list(
            matching.annotate(_edit_excluded=editing_exclusion_exists_for(person))
            .select_related("account", "category", "refund_link").prefetch_related("tags")[
                :BULK_EDIT_CAP
            ]
        )
        return matching_count, False, rows
    ids = _parse_ids(transaction_ids)
    if not ids:
        return matching_count, False, []
    if len(ids) > BULK_EDIT_CAP:
        return matching_count, True, []
    rows = list(
        _visible_active(person)
        .filter(pk__in=ids)
        .annotate(_edit_excluded=editing_exclusion_exists_for(person))
        .select_related("account", "category", "refund_link")
        .prefetch_related("tags")
        .order_by("pk")
    )
    return matching_count, False, rows


def _untracked_skip_reason(txn, action):
    if action == ACTION_MARK_UNTRACKED:
        if txn.account.account_type == Account.Type.INVESTMENT:
            return SKIP_INVESTMENT_ACCOUNT
        if transaction_is_linked_refund(txn):
            return SKIP_LINKED_REFUND
        if txn.is_excluded_transfer_for_editing and not txn.untracked_transfer:
            return SKIP_TRANSFER
    return None


def _skip_reason(txn, action, note_line=""):
    if txn.kind == Transaction.Kind.INVESTMENT_ACTIVITY:
        return SKIP_INVESTMENT
    if action in UNTRACKED_ACTIONS:
        return _untracked_skip_reason(txn, action)
    if action == ACTION_CATEGORY:
        if transaction_is_linked_refund(txn):
            return SKIP_LINKED_REFUND
        if txn.category_source == Transaction.CategorySource.SPLIT:
            return SKIP_SPLIT
        if txn.is_excluded_transfer_for_editing:
            return SKIP_TRANSFER
    if action == ACTION_APPEND_NOTE:
        current = txn.note or ""
        addition = note_line or ""
        combined = f"{current}\n{addition}" if current else addition
        if len(combined) > 2000:
            return SKIP_NOTE_TOO_LONG
    return None


def _will_change(txn, action, *, category=None, tags=None, note_line=""):
    if action == ACTION_CATEGORY:
        target_id = None if category is None else category.pk
        return txn.category_id != target_id or txn.category_source != Transaction.CategorySource.MANUAL
    if action == ACTION_ADD_TAGS:
        have = {tag.pk for tag in txn.tags.all()}
        return any(tag.pk not in have for tag in tags)
    if action == ACTION_REMOVE_TAGS:
        have = {tag.pk for tag in txn.tags.all()}
        return any(tag.pk in have for tag in tags)
    if action == ACTION_APPEND_NOTE:
        return bool(note_line)
    if action in UNTRACKED_ACTIONS:
        return txn.untracked_transfer != (action == ACTION_MARK_UNTRACKED)
    return False


def preview_bulk_edit(
    principal,
    *,
    matching,
    transaction_ids,
    select_matching,
    action,
    category_id=None,
    tag_ids=None,
    note_line="",
):
    person = person_for(principal)
    if person is None:
        raise PermissionDenied(DENIED)
    if action not in ACTIONS:
        raise ValidationError(UNKNOWN_ACTION)
    if action == ACTION_CATEGORY:
        _category_for(person, category_id)
    if action in (ACTION_ADD_TAGS, ACTION_REMOVE_TAGS):
        _tags_for(person, tag_ids)
    if action == ACTION_APPEND_NOTE:
        cleaned = (note_line or "").strip()
        if not cleaned:
            raise ValidationError(EMPTY_NOTE)
        note_line = cleaned
        if len(note_line) > 2000:
            raise ValidationError(NOTE_TOO_LONG)
    matching_count, over_cap, rows = _candidate_rows(person, matching, transaction_ids, select_matching)
    if over_cap:
        return BulkEditPreview(
            matching_count=matching_count,
            over_cap=True,
            selected_count=0,
            selected_ids=[],
            eligible_ids=[],
            skip_counts={},
            action=action,
        )
    skip_counts = {}
    eligible_ids = []
    selected_ids = sorted(txn.pk for txn in rows)
    category = _category_for(person, category_id) if action == ACTION_CATEGORY else None
    tags = _tags_for(person, tag_ids) if action in (ACTION_ADD_TAGS, ACTION_REMOVE_TAGS) else []
    for txn in rows:
        reason = _skip_reason(txn, action, note_line=note_line)
        if reason:
            skip_counts[reason] = skip_counts.get(reason, 0) + 1
            continue
        if _will_change(txn, action, category=category, tags=tags, note_line=note_line):
            eligible_ids.append(txn.pk)
    eligible_ids.sort()
    return BulkEditPreview(
        matching_count=matching_count,
        over_cap=False,
        selected_count=len(rows),
        selected_ids=selected_ids,
        eligible_ids=eligible_ids,
        skip_counts=skip_counts,
        action=action,
    )


def _lock_rows(person, transactions, *, with_refunds=False, optional_ids=()):
    """Lock the rows, plus their linked refunds when asked.

    Refunds are looked up only after the household lock: linking a refund takes
    the same lock first, so none can be linked between the lookup and the locks.
    `optional_ids` are locked in the same pass whatever their state or the
    actor's view of them, and returned apart: undo checks them itself (#797).
    """
    lock_actor_household(person)
    extra = linked_refunds_for_originals(person, transactions) if with_refunds else []
    required_ids = sorted({item.pk for item in transactions})
    all_items = list(transactions) + [item for item in extra if item.pk not in set(required_ids)]
    ids = sorted({item.pk for item in all_items})
    optional = list(Transaction.objects.filter(pk__in=optional_ids).exclude(pk__in=ids).only("pk", "account_id"))
    lock_refund_dependency_accounts({item.account_id for item in all_items + optional})
    rows = list(
        Transaction.objects.select_for_update(of=("self",))
        .select_related("account", "category", "refund_link")
        .prefetch_related("tags")
        .filter(pk__in=sorted(set(ids) | {item.pk for item in optional}))
        .order_by("pk")
    )
    locked = [txn for txn in rows if txn.pk in set(ids) and txn.status == Transaction.Status.ACTIVE]
    optional_locked = {txn.pk: txn for txn in rows if txn.pk not in set(ids)}
    if len(locked) != len(ids):
        raise PermissionDenied(DENIED)
    visible = set(_visible_active(person).filter(pk__in=required_ids).values_list("pk", flat=True))
    if visible != set(required_ids):
        raise PermissionDenied(DENIED)
    excluded = {
        pk
        for pk, is_edit_excluded in _visible_active(person)
        .filter(pk__in=required_ids)
        .annotate(_edit_excluded=editing_exclusion_exists_for(person))
        .values_list("pk", "_edit_excluded")
        if is_edit_excluded
    }
    for txn in locked:
        txn._edit_excluded = txn.pk in excluded
    return locked, extra, optional_locked


def _append_note(txn, note_line):
    current = txn.note or ""
    return f"{current}\n{note_line}" if current else note_line


def _refunds_by_original(by_id, refunds):
    grouped = {}
    for refund in refunds:
        locked_refund = by_id[refund.pk]
        grouped.setdefault(locked_refund.refund_link.original_id, []).append(locked_refund)
    return grouped


def _apply_category(person, txn, category, refunds, boundary):
    apply_manual_category(person, txn, category, boundary=boundary)
    for refund in refunds:
        apply_inherited_category(person, refund, category, boundary=boundary)


def _record_tags(txn, person, previous, new):
    """The history line of a tag change, with the tags that the member who made it can see.

    So every name in it belongs to that member's household, which is who reads it
    (TransactionCorrectionHistory.visible_to).
    """
    seen = set(
        visible_rows(Tag, person).filter(pk__in={tag.pk for tag in (*previous, *new)}).values_list("pk", flat=True)
    )
    record_text_history(
        txn,
        person,
        TransactionCorrectionHistory.Field.TAGS,
        _tag_label(tag for tag in previous if tag.pk in seen),
        _tag_label(tag for tag in new if tag.pk in seen),
    )


def _tags_to_restore(person, txn, previous_tag_ids):
    """The tags that undo puts back; one that the member can't see must still be on the transaction."""
    restored = list(Tag.objects.filter(pk__in=previous_tag_ids))
    allowed = set(visible_rows(Tag, person).filter(pk__in=previous_tag_ids).values_list("pk", flat=True))
    allowed.update(txn.tags.values_list("pk", flat=True))
    if {tag.pk for tag in restored} != set(previous_tag_ids) or not allowed.issuperset(previous_tag_ids):
        raise PermissionDenied(DENIED)
    return restored


def apply_tags(person, txn, tags, *, add):
    previous = list(txn.tags.all())
    have = {tag.pk: tag for tag in previous}
    if add:
        for tag in tags:
            have[tag.pk] = tag
        next_tags = list(have.values())
    else:
        drop = {tag.pk for tag in tags}
        next_tags = [tag for tag in previous if tag.pk not in drop]
    txn.tags.set(next_tags)
    txn.save(update_fields=("updated_at",))
    _record_tags(txn, person, previous, next_tags)


def apply_note(person, txn, note_line):
    previous = txn.note or ""
    txn.note = _append_note(txn, note_line)
    txn.save(update_fields=("note", "updated_at"))
    record_text_history(
        txn,
        person,
        TransactionCorrectionHistory.Field.NOTE,
        previous,
        txn.note,
    )


def _row_snapshot(txn, action):
    payload = {
        "id": txn.pk,
        "applied_updated_at": txn.updated_at.isoformat(),
        "action": action,
        "previous_category_id": txn.category_id,
        "previous_category_source": txn.category_source,
        "previous_note": txn.note or "",
        "previous_tag_ids": sorted(tag.pk for tag in txn.tags.all()),
        "previous_untracked_transfer": txn.untracked_transfer,
    }
    return payload


def _note_refund_updated_at(links):
    """Store each dropped link's refund `updated_at` after the drop, for undo's changed-since check."""
    if not links:
        return
    stamps = dict(
        Transaction.objects.filter(pk__in=[link["refund_id"] for link in links]).values_list("pk", "updated_at")
    )
    for link in links:
        link["refund_updated_at"] = stamps[link["refund_id"]].isoformat()


def _saved_refund_ids(rows):
    return sorted({link["refund_id"] for item in rows for link in item.get("dropped_refund_links", [])})


BULK_AUDIT_FIELDS = {
    ACTION_CATEGORY: ("category",), ACTION_ADD_TAGS: ("tags",), ACTION_REMOVE_TAGS: ("tags",),
    ACTION_MARK_UNTRACKED: ("untracked_transfer",), ACTION_UNMARK_UNTRACKED: ("untracked_transfer",),
}
# Actions that change what counts as spending, so budgets and alerts refresh.
SPENDING_ACTIONS = (ACTION_CATEGORY, *UNTRACKED_ACTIONS)


def _record_bulk(person, audit_action, txns, operation_id, bulk_action):
    """One bounded event per affected account, never per row. Notes are not named (#98)."""
    counts = {}
    for txn in txns:
        counts[txn.account_id] = counts.get(txn.account_id, 0) + 1
    for account_id, count in sorted(counts.items()):
        audit_record(person, audit_action, AuditEvent.TargetType.ACCOUNT, account_id,
               audience={"account": Account(pk=account_id)}, fields=BULK_AUDIT_FIELDS.get(bulk_action, ()),
               metadata={"row_count": count}, source=AuditEvent.Source.BULK, correlation_id=operation_id)


@refund_dependency_transaction
def apply_bulk_edit(
    principal,
    *,
    matching,
    transaction_ids,
    action,
    category_id=None,
    tag_ids=None,
    note_line="",
    expected_eligible_ids=None,
):
    person = person_for(principal)
    if person is None:
        raise PermissionDenied(DENIED)
    preview = preview_bulk_edit(
        person,
        matching=matching,
        transaction_ids=transaction_ids,
        select_matching=False,
        action=action,
        category_id=category_id,
        tag_ids=tag_ids,
        note_line=note_line,
    )
    if preview.over_cap:
        raise ValidationError(OVER_CAP)
    if not preview.eligible_ids:
        raise ValidationError(NO_ELIGIBLE)
    if expected_eligible_ids is not None and set(preview.eligible_ids) != set(_parse_ids(expected_eligible_ids)):
        raise ValidationError(NO_ELIGIBLE)
    if action == ACTION_APPEND_NOTE:
        note_line = (note_line or "").strip()
    category = _category_for(person, category_id) if action == ACTION_CATEGORY else None
    tags = _tags_for(person, tag_ids) if action in (ACTION_ADD_TAGS, ACTION_REMOVE_TAGS) else []
    unlocked = list(_visible_active(person).filter(pk__in=preview.eligible_ids).order_by("pk"))
    locked, refunds, _optional = _lock_rows(person, unlocked, with_refunds=action == ACTION_CATEGORY)
    by_id = {txn.pk: txn for txn in locked}
    eligible = []
    for pk in preview.eligible_ids:
        txn = by_id.get(pk)
        if txn is None:
            continue
        reason = _skip_reason(txn, action, note_line=note_line)
        if reason:
            continue
        if _will_change(txn, action, category=category, tags=tags, note_line=note_line):
            eligible.append(txn)
    if {txn.pk for txn in eligible} != set(preview.eligible_ids):
        # Eligibility moved after lock; refuse rather than write a different set.
        raise ValidationError(NO_ELIGIBLE)
    refunds_by_original = _refunds_by_original(by_id, refunds)
    # Built after the locks: the category is written only if the member still sees it.
    boundary = CategoryBoundary(person)
    previous_category_ids = category_ids_of(locked) if action == ACTION_CATEGORY else None
    snapshots = []
    operation_id = uuid.uuid4()
    with origin(AuditEvent.Source.BULK, correlation_id=operation_id, per_row=False):
        for txn in eligible:
            related = refunds_by_original.get(txn.pk, [])
            before = _row_snapshot(txn, action)
            if action == ACTION_CATEGORY:
                _apply_category(person, txn, category, related, boundary)
            elif action == ACTION_ADD_TAGS:
                apply_tags(person, txn, tags, add=True)
            elif action == ACTION_REMOVE_TAGS:
                apply_tags(person, txn, tags, add=False)
            elif action in UNTRACKED_ACTIONS:
                if action == ACTION_MARK_UNTRACKED:
                    before["dropped_refund_links"] = dropped_refund_links([txn.pk])
                set_mark(person, txn, action == ACTION_MARK_UNTRACKED)
            else:
                apply_note(person, txn, note_line)
            txn.refresh_from_db()
            before["applied_updated_at"] = txn.updated_at.isoformat()
            _note_refund_updated_at(before.get("dropped_refund_links"))
            snapshots.append(before)
    _record_bulk(person, AuditEvent.Action.BULK_APPLIED, eligible, operation_id, action)
    undo = BulkEditUndo.objects.create(
        id=operation_id,
        actor=person,
        expires_at=timezone.now() + timedelta(minutes=UNDO_MINUTES),
        snapshot={"action": action, "rows": snapshots},
    )
    if action in SPENDING_ACTIONS:
        from finance.alert_services import schedule_after_category_change

        schedule_after_category_change(
            [txn.pk for txn in eligible], previous_category_ids=previous_category_ids,
        )
    return preview, undo


def _previous_categories(boundary, rows):
    """The categories undo puts back, by id, refused as a whole before any write.

    Every one must still exist and pass the boundary, so a category the actor can
    no longer see stops the whole undo rather than part of it.
    """
    wanted = {item["previous_category_id"] for item in rows} - {None}
    categories = Category.objects.in_bulk(wanted)
    if len(categories) != len(wanted) or not all(boundary.visible(item) for item in categories.values()):
        raise PermissionDenied(DENIED)
    return categories


@refund_dependency_transaction
def undo_bulk_edit(principal, undo_id):
    person = person_for(principal)
    if person is None:
        raise PermissionDenied(DENIED)
    record = BulkEditUndo.objects.visible_to(person).filter(pk=undo_id).first()
    if record is None:
        raise PermissionDenied(DENIED)
    if record.undone_at is not None or record.expires_at <= timezone.now():
        raise ValidationError(UNDO_UNAVAILABLE)
    rows = record.snapshot.get("rows") or []
    ids = [item["id"] for item in rows]
    if not ids:
        raise ValidationError(UNDO_UNAVAILABLE)
    action = record.snapshot.get("action")
    unlocked = list(_visible_active(person).filter(pk__in=ids))
    if len(unlocked) != len(ids):
        raise ValidationError(CHANGED_SINCE)
    locked, refunds, saved_refunds = _lock_rows(
        person, unlocked, with_refunds=action == ACTION_CATEGORY, optional_ids=_saved_refund_ids(rows)
    )
    if action in SPENDING_ACTIONS:
        # Under the row locks: a rule reversed since the bulk edit stays reversed (#1076).
        rows = without_rules_reversed_since(rows, record.created_at, UNTRACKED_ACTIONS)
    # After the household lock: a membership exit either committed first and is
    # seen here, or waits for this undo to finish.
    boundary = CategoryBoundary(person)
    previous_categories = {}
    if action == ACTION_CATEGORY:
        # Still before any write.
        previous_categories = _previous_categories(boundary, rows)
    by_id = {txn.pk: txn for txn in locked}
    # Members and pairs that saved refund link drops name, locked before anything reads them (#797).
    locked_drop_rows = lock_saved_drop_rows(
        [link for item in rows for link in item.get("dropped_refund_links", [])]
    )
    for item in rows:
        txn = by_id.get(item["id"])
        if txn is None:
            raise ValidationError(CHANGED_SINCE)
        if txn.updated_at.isoformat() != item["applied_updated_at"]:
            raise ValidationError(CHANGED_SINCE)
    refunds_by_original = _refunds_by_original(by_id, refunds)
    if action == ACTION_CATEGORY:
        # A refund that still inherits its purchase's category follows it back. One
        # recategorized by hand since the bulk edit is a change undo must not discard.
        for item in rows:
            purchase = by_id[item["id"]]
            for refund in refunds_by_original.get(purchase.pk, []):
                if (
                    refund.category_source != Transaction.CategorySource.INHERITED
                    or refund.category_id != purchase.category_id
                ):
                    raise ValidationError(CHANGED_SINCE)
    replaced_category_ids = category_ids_of(locked) if action == ACTION_CATEGORY else None
    with origin(AuditEvent.Source.BULK, correlation_id=record.pk, per_row=False):
        with track_deleted_refund_counting(ids, person):
            for item in rows:
                txn = by_id[item["id"]]
                if action == ACTION_CATEGORY:
                    previous = previous_categories.get(item["previous_category_id"])
                    if not boundary.write(txn, previous, item["previous_category_source"]):
                        raise PermissionDenied(DENIED)
                    for refund in refunds_by_original.get(txn.pk, []):
                        apply_inherited_category(person, refund, txn.category, boundary=boundary)
                elif action in (ACTION_ADD_TAGS, ACTION_REMOVE_TAGS):
                    previous = list(txn.tags.all())
                    restored = _tags_to_restore(person, txn, item["previous_tag_ids"])
                    txn.tags.set(restored)
                    txn.save(update_fields=("updated_at",))
                    _record_tags(txn, person, previous, restored)
                elif action == ACTION_APPEND_NOTE:
                    previous = txn.note or ""
                    txn.note = item["previous_note"]
                    txn.save(update_fields=("note", "updated_at"))
                    record_text_history(
                        txn,
                        person,
                        TransactionCorrectionHistory.Field.NOTE,
                        previous,
                        txn.note,
                    )
                elif action in UNTRACKED_ACTIONS:
                    set_mark(person, txn, item["previous_untracked_transfer"])
                    # Full undo (#679): links the mark dropped come back unless a row moved since.
                    # Undo records written before #797 have no saved links.
                    restore_dropped_refund_links(
                        txn, item.get("dropped_refund_links", []), saved_refunds, locked_drop_rows, person
                    )
    record.undone_at = timezone.now()
    record.save(update_fields=("undone_at",))
    _record_bulk(person, AuditEvent.Action.BULK_UNDONE, [by_id[item["id"]] for item in rows], record.pk, action)
    if action in SPENDING_ACTIONS:
        from finance.alert_services import schedule_after_category_change

        schedule_after_category_change(ids, previous_category_ids=replaced_category_ids)
    return record
