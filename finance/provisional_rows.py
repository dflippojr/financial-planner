"""Provisional file rows on or after a transactions-mode SimpleFIN cut-over (#923).

A file row dated on or after the cut-over, by the day SimpleFIN would date it
(a card export's posted day), imports as provisional instead of being refused.
It counts in every total like any other row until SimpleFIN sends the same
transaction: same account, same amount, same day. That SimpleFIN row always
imports and retires (archives) exactly one provisional row, so identical
purchases match one for one (owner decision 1, 2026-12-15).

Matching compares (day, amount) buckets and never descriptions, which differ
between a bank's file and SimpleFIN. A file row is new only for the copies in
its bucket beyond the active rows already standing for it: SimpleFIN rows,
provisional rows and the file rows a failing link let a file supply before
this rule (#743). So a file imported after SimpleFIN sent its rows, or
reimported after its rows retired, adds nothing.

A provisional row still unmatched once SimpleFIN has sent a later-dated row on
the account is overtaken: flagged for investigation and still counted
(decision 2). The flag is read, never stored, so undoing a SimpleFIN batch
clears it. A gap row is one whose day SimpleFIN batches already cover with no
SimpleFIN row, before SimpleFIN's latest row (decision 4); it carries a stored
needs-confirmation flag the member clears (recording when). Gap rows have
their own flag and are left out of the overtaken one, before and after they
are confirmed. Confirming does not stop a later match from retiring the row.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Exists, Max, OuterRef, Q
from django.utils import timezone

from finance.access import DENIED, require_person, visible_rows
from finance.csv_import.profiles import POSTED_DATE_MAPPINGS
from finance.models import AccountLink, AuditEvent, ImportBatch, Transaction
from finance.simplefin_file_days import FILE_IMPORT_SOURCES, _row_day

PROVISIONAL = "provisional"
GAP = "gap"
PROVISIONAL_LABEL = "Provisional: replaced when SimpleFIN sends the matching transaction"
GAP_LABEL = (
    "Gap: SimpleFIN covered this day but sent no transaction for it; "
    "provisional, and needs your confirmation"
)
OVERTAKEN_LABEL = "Provisional, not matched: SimpleFIN has sent later transactions without this one"
_POSTED_SOURCES = frozenset(POSTED_DATE_MAPPINGS)
# How far before the cut-over an older file row's transaction date may fall
# while it still posted on or after it: longer than any statement cycle.
_POSTING_SLACK = timedelta(days=62)


def _simplefin_rows(account):
    return Transaction.objects.filter(
        account=account, status=Transaction.Status.ACTIVE, import_batch__source=ImportBatch.Source.SIMPLEFIN
    )


def _standing_counts(account, cutover: date) -> Counter:
    """Active rows on the account standing for a transaction on or after `cutover`, by (day, amount).

    SimpleFIN rows by their date, provisional rows by their stored day, and
    the older file rows a failing link let in (#743) by the day SimpleFIN
    would date them.
    """
    counts = Counter(
        _simplefin_rows(account).filter(transaction_date__gte=cutover).values_list("transaction_date", "amount_minor")
    )
    counts.update(
        Transaction.objects.filter(
            account=account, status=Transaction.Status.ACTIVE, provisional_day__gte=cutover
        ).values_list("provisional_day", "amount_minor")
    )
    # A card row posts on or after its transaction day; the day check below is exact.
    older = Transaction.objects.filter(
        account=account,
        status=Transaction.Status.ACTIVE,
        provisional_day__isnull=True,
        import_batch__source__in=FILE_IMPORT_SOURCES,
        transaction_date__gte=cutover - _POSTING_SLACK,
    ).values_list("import_batch__source", "original_fields", "transaction_date", "amount_minor")
    for source, original_fields, transaction_date, amount in older.iterator():
        day = _row_day(source, original_fields, transaction_date) if source in _POSTED_SOURCES else transaction_date
        if day >= cutover:
            counts[(day, amount)] += 1
    return counts


def _gap_days(account, link, days) -> set[date]:
    """The days among `days` SimpleFIN already covered without sending a row (decision 4).

    A day is a gap when an active batch of the link covers it, SimpleFIN sent
    no row dated that day, and SimpleFIN has sent a row dated after it: later
    data arrived, so this day's will not.
    """
    if not days:
        return set()
    synced = _simplefin_rows(account)
    latest = synced.aggregate(day=Max("transaction_date"))["day"]
    if latest is None:
        return set()
    candidates = {day for day in days if day < latest}
    if not candidates:
        return set()
    with_rows = set(synced.filter(transaction_date__in=candidates).values_list("transaction_date", flat=True))
    candidates -= with_rows
    if not candidates:
        return set()
    ranges = list(
        ImportBatch.objects.filter(
            account=account,
            source=ImportBatch.Source.SIMPLEFIN,
            simplefin_account_id=link.simplefin_account_id,
            status=ImportBatch.Status.ACTIVE,
            archived_at__isnull=True,
            date_range_start__lte=max(candidates),
            date_range_end__gte=min(candidates),
        ).values_list("date_range_start", "date_range_end")
    )
    return {day for day in candidates if any(start <= day <= end for start, end in ranges)}


def classify_after_cutover(account, link, rows):
    """{row number: "duplicate" | PROVISIONAL | GAP} for valid preview rows compared on or after the cut-over.

    Within each (day, amount) bucket, the file's first copies are duplicates
    of the active rows already standing for the bucket; the rest are new and
    provisional, or gap rows on a gap day.
    """
    if not rows:
        return {}
    standing = _standing_counts(account, link.cutover_date)
    gaps = _gap_days(account, link, {row.cutover_date for row in rows})
    result = {}
    for row in rows:
        bucket = (row.cutover_date, row.amount_minor)
        if standing[bucket] > 0:
            standing[bucket] -= 1
            result[row.row_number] = "duplicate"
        else:
            result[row.row_number] = GAP if row.cutover_date in gaps else PROVISIONAL
    return result


def retire_matched_provisional_rows(person, account, synced_rows):
    """Archive one active provisional row for each new SimpleFIN row with the same day and amount.

    `synced_rows` are this sync's new rows on `account`, already saved. The
    oldest provisional row in a bucket retires first. Returns the retired
    rows' ids. The sync holds the refund-dependency locks of the account, the
    lock order every archive takes.
    """
    wanted = defaultdict(list)
    for row in synced_rows:
        wanted[(row.transaction_date, row.amount_minor)].append(row.pk)
    if not wanted:
        return []
    candidates = defaultdict(list)
    for pk, day, amount in (
        Transaction.objects.select_for_update()
        .filter(
            account=account,
            status=Transaction.Status.ACTIVE,
            provisional_day__in={day for day, _amount in wanted},
            amount_minor__in={amount for _day, amount in wanted},
        )
        .order_by("pk")
        .values_list("pk", "provisional_day", "amount_minor")
    ):
        candidates[(day, amount)].append(pk)
    pairs = [
        (provisional, synced)
        for bucket, synced_ids in wanted.items()
        for provisional, synced in zip(candidates.get(bucket, ()), synced_ids, strict=False)
    ]
    if not pairs:
        return []
    retired_ids = [provisional for provisional, _synced in pairs]
    _archive_retired(person, pairs, retired_ids)
    from finance.audit_services import record

    # One event per sync and account; the rows name their SimpleFIN row in retired_by.
    record(person, AuditEvent.Action.RECORD_ARCHIVED, AuditEvent.TargetType.ACCOUNT, account.pk,
           audience={"account": account}, metadata={"row_count": len(retired_ids)}, verified=True)
    return retired_ids


def _archive_retired(person, pairs, retired_ids):
    """Archive the retired rows the way undo archives a batch's rows, each pointing at its SimpleFIN row."""
    from finance.refund_links import drop_refund_links_to_originals, track_deleted_refund_counting
    from finance.transfer_pairing import revalidate_pairs_for_leg_ids

    now = timezone.now()
    _carry_member_work(pairs)
    with track_deleted_refund_counting(retired_ids, person):
        for provisional, synced in pairs:
            Transaction.objects.filter(pk=provisional, status=Transaction.Status.ACTIVE).update(
                status=Transaction.Status.ARCHIVED, archived_at=now, retired_by_id=synced, updated_at=now
            )
        drop_refund_links_to_originals(retired_ids, person)
    revalidate_pairs_for_leg_ids(person, retired_ids)


def settle_provisional_rows(account, cutover):
    """Make the account's provisional rows dated before `cutover` permanent file rows, or all of them for None.

    A link saved with a later cut-over, or in balances mode, will never send
    those days, so the file's row is the only copy. check_cutover has already
    refused a later cut-over past any SimpleFIN row.
    """
    rows = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE, provisional_day__isnull=False)
    if cutover is not None:
        rows = rows.filter(provisional_day__lt=cutover)
    rows.update(provisional_day=None, needs_gap_confirmation=False, updated_at=timezone.now())


def _carry_member_work(pairs):
    """Move what a member added to a provisional row onto the SimpleFIN row that replaces it.

    Receipts move. A hand-set category, a note, tags and an untracked-transfer
    mark are copied, so totals by category and budgets do not shift when the
    row retires. A split, a refund link and a transfer pair are not carried:
    the retired row's links are dropped as undo drops them.
    """
    from finance.models import Receipt, TransactionTag

    provisional = {
        row.pk: row
        for row in Transaction.objects.select_related("category").filter(pk__in=[pk for pk, _synced in pairs])
    }
    synced_rows = {row.pk: row for row in Transaction.objects.filter(pk__in=[pk for _p, pk in pairs])}
    tags = defaultdict(list)
    for transaction_id, tag_id in TransactionTag.objects.filter(
        transaction_id__in=provisional
    ).values_list("transaction_id", "tag_id"):
        tags[transaction_id].append(tag_id)
    for provisional_id, synced_id in pairs:
        old, new = provisional[provisional_id], synced_rows[synced_id]
        fields = []
        if old.category_source == Transaction.CategorySource.MANUAL and old.category is not None:
            new.category, new.category_source = old.category, Transaction.CategorySource.MANUAL
            fields += ["category", "category_source"]
        if old.note and not new.note:
            new.note = old.note
            fields.append("note")
        if old.untracked_transfer and new.kind != Transaction.Kind.INVESTMENT_ACTIVITY:
            new.untracked_transfer = True
            fields.append("untracked_transfer")
        if fields:
            new.save(update_fields=(*fields, "updated_at"))
        TransactionTag.objects.bulk_create(
            [TransactionTag(transaction_id=synced_id, tag_id=tag_id) for tag_id in tags[provisional_id]],
            ignore_conflicts=True,
        )
        Receipt.objects.filter(transaction_id=provisional_id).update(transaction_id=synced_id)


def later_simplefin_row_exists():
    """An Exists() over a provisional row: SimpleFIN sent a later-dated row on its account."""
    return Exists(
        Transaction.objects.filter(
            account_id=OuterRef("account_id"),
            status=Transaction.Status.ACTIVE,
            import_batch__source=ImportBatch.Source.SIMPLEFIN,
            transaction_date__gt=OuterRef("provisional_day"),
        )
    )


def overtaken_q():
    """Active provisional rows still unmatched after SimpleFIN sent a later row (decision 2).

    Gap rows are left out, confirmed or not: their own flag asks the member
    about exactly this, and a confirmed one has been checked.
    """
    return Q(
        later_simplefin_row_exists(),
        status=Transaction.Status.ACTIVE,
        provisional_day__isnull=False,
        needs_gap_confirmation=False,
        gap_confirmed_at__isnull=True,
    )


@transaction.atomic
def confirm_gap_row(principal, transaction_id):
    """Clear a gap row's needs-confirmation flag; it stays provisional and can still retire.

    Any member who can see the row's account may confirm it, as they may edit it.
    """
    from finance.audit_services import record
    from finance.lifecycle_services import _visible_account_for_update, lock_actor_household

    person = require_person(principal)
    lock_actor_household(person)
    account_id = (
        visible_rows(Transaction, person).filter(pk=transaction_id).values_list("account_id", flat=True).first()
    )
    if account_id is None:
        raise PermissionDenied(DENIED)
    account = _visible_account_for_update(person, account_id)
    row = Transaction.objects.select_for_update().filter(
        pk=transaction_id, account=account, status=Transaction.Status.ACTIVE, needs_gap_confirmation=True
    ).first()
    if row is None:
        raise PermissionDenied(DENIED)
    row.needs_gap_confirmation = False
    row.gap_confirmed_at = timezone.now()
    row.save(update_fields=("needs_gap_confirmation", "gap_confirmed_at", "updated_at"))
    record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.TRANSACTION, row.pk,
           audience={"account": account}, fields=("gap_confirmation",), verified=True)
    return row


def transactions_link(account):
    """The account's transactions-mode SimpleFIN link, or None."""
    return AccountLink.objects.filter(account=account, mode=AccountLink.Mode.TRANSACTIONS).first()

