"""What a row held before the rules that changed it.

Read by rule reversal and by bulk-edit undo. Needs only the models, so both can
import it: the rule services import auto_notes, which imports bulk edit.
"""

from django.db.models import Q

from .models import BulkEditUndo, RuleApplicationEntry, Transaction, TransactionCorrectionHistory


def categories_before(entries, application):
    """Each row's category before the chain of rules now being undone, in one query.

    An earlier application reversed while this one was in place could not
    restore its row then (this one superseded it), so its snapshot is the
    one to return to. Walk back through such reversals.
    """
    if not entries:
        return {}
    # Only earlier category changes form the chain; an untracked-transfer mark
    # never changed the category (#642).
    earlier = {}
    for older in (
        RuleApplicationEntry.objects.filter(
            transaction_id__in=[entry.transaction_id for entry in entries],
            application_id__lt=application.pk, marked_untracked=False,
        )
        .select_related("application", "previous_category")
        .order_by("transaction_id", "-application_id")
    ):
        earlier.setdefault(older.transaction_id, []).append(older)  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    result = {}
    for entry in entries:
        category = entry.previous_category
        source = entry.previous_category_source
        later_applied_at = application.applied_at
        for older in earlier.get(entry.transaction_id, ()):
            if older.reversed_at is None:
                break
            if older.reversed_at <= later_applied_at:
                # Undone before the later application ran, so it was not in effect.
                continue
            category = older.previous_category
            source = older.previous_category_source
            later_applied_at = older.application.applied_at
        result[entry.transaction_id] = (category, source)
    return result


def without_rules_reversed_since(rows, since, mark_actions):
    """Bulk-edit snapshot rows as they would read without the rules reversed after `since` (#1076).

    A snapshot taken at `since` may hold a category or an untracked-transfer mark
    that a rule had made. If that application was reversed later, reversal could
    not take it off the row, which held the bulk edit's value by then, so undo
    must not bring it back. A value a member set, or one from a rule still in
    force, is returned as stored. `mark_actions` are the bulk actions that change
    the mark. The categories saved with a dropped refund link, for its unlink to
    put back (#1091), are corrected the same way. The caller holds the rows' locks.
    """
    categories = _categories_without_reversed(
        [item["id"] for item in rows if item["previous_category_source"] == Transaction.CategorySource.RULE], since
    )
    refunds = _categories_without_reversed(
        [link["refund_id"] for item in rows for link in item.get("dropped_refund_links", [])
         if link.get("category_source_before_link") == Transaction.CategorySource.RULE], since
    )
    unmarked = _marks_of_reversed_rules(
        [item["id"] for item in rows if item.get("previous_untracked_transfer")], since, mark_actions
    )
    result = []
    for item in rows:
        changes = {}
        if item["id"] in categories:
            category, source = categories[item["id"]]
            changes = {
                "previous_category_id": None if category is None else category.pk,
                "previous_category_source": source,
            }
        if item["id"] in unmarked:
            changes["previous_untracked_transfer"] = False
        if refunds and item.get("dropped_refund_links"):
            changes["dropped_refund_links"] = [
                {**link, **_stored_on_link(*refunds[link["refund_id"]])} if link["refund_id"] in refunds else link
                for link in item["dropped_refund_links"]
            ]
        result.append({**item, **changes})
    return result


def _stored_on_link(category, source):
    return {
        "category_id_before_link": None if category is None else category.pk, "category_source_before_link": source,
    }


def _categories_without_reversed(transaction_ids, since):
    """{row id: (category, source)} before the rule in force at `since`, for rows whose rule was reversed later."""
    if not transaction_ids:
        return {}
    in_force = {}
    for entry in (
        RuleApplicationEntry.objects.filter(
            Q(reversed_at__isnull=True) | Q(reversed_at__gt=since),
            transaction_id__in=transaction_ids, application__applied_at__lte=since, marked_untracked=False,
        )
        .select_related("application", "previous_category")
        .order_by("application_id")
    ):
        # The latest application wins, as it did on the row.
        in_force[entry.transaction_id] = entry  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    by_application = {}
    for entry in in_force.values():
        if entry.reversed_at is not None:
            by_application.setdefault(entry.application, []).append(entry)
    result = {}
    for application, entries in by_application.items():
        result.update(categories_before(entries, application))
    return result


def _marks_of_reversed_rules(transaction_ids, since, mark_actions):
    """The rows whose mark at `since` was made by a rule application that was reversed later.

    `since` is just after a bulk edit cleared the mark, so the only mark history
    after the application must be that edit's own; any other means a member or
    another rule had set the mark by then. An earlier bulk edit that was undone
    is no such change: it left two entries and the mark as it was. A mark on a
    file row SimpleFIN replaced is the replacing row's mark (#1075).
    """
    if not transaction_ids:
        return set()
    entries = list(
        RuleApplicationEntry.objects.filter(
            Q(transaction_id__in=transaction_ids) | Q(transaction__retired_by_id__in=transaction_ids),
            marked_untracked=True, application__applied_at__lte=since, reversed_at__gt=since,
        ).values_list("transaction_id", "transaction__retired_by_id", "application__applied_at")
    )
    if not entries:
        return set()
    changed_at = {}
    for transaction_id, recorded_at in TransactionCorrectionHistory.objects.filter(
        transaction_id__in={pk for entry in entries for pk in entry[:2] if pk is not None},
        field_name=TransactionCorrectionHistory.Field.UNTRACKED, recorded_at__lte=since,
    ).values_list("transaction_id", "recorded_at"):
        changed_at.setdefault(transaction_id, []).append(recorded_at)
    marked = set()
    for transaction_id, retired_by_id, applied_at in entries:
        row_id = retired_by_id or transaction_id
        row_ids = {transaction_id, row_id}
        later = sum(at > applied_at for pk in row_ids for at in changed_at.get(pk, ()))
        if later == 1 or (later > 1 and later == 1 + 2 * _undone_edits(row_ids, mark_actions, applied_at, since)):
            marked.add(row_id)
    return marked


def _undone_edits(row_ids, actions, after, before):
    """How many bulk edits with these actions changed one of these rows and were undone, all between two moments."""
    # The snapshot is JSON, which SQLite cannot search for a row; undone edits are few.
    snapshots = BulkEditUndo.objects.filter(
        created_at__gt=after, undone_at__lte=before, snapshot__action__in=actions,
    ).values_list("snapshot", flat=True)
    return sum(any(row["id"] in row_ids for row in snapshot.get("rows") or []) for snapshot in snapshots)
