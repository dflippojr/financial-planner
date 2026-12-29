"""Provisional file rows on or after a transactions-mode SimpleFIN cut-over (#923).

A file row dated on or after the cut-over, by the day SimpleFIN would date it
(a card export's posted day), imports as provisional instead of being refused.
It counts in every total like any other row until SimpleFIN sends the same
transaction: same account, same amount, same day. That SimpleFIN row always
imports and retires (archives) exactly one provisional row, so identical
purchases match one for one (owner decision 1, 2026-12-15).

Matching a file row with a SimpleFIN row compares (day, amount) buckets and
never descriptions, which differ between a bank's file and SimpleFIN. Only
which rows of one bucket go together, in a sync and in an import, goes by the
name, then by the merchant, then by age or the order of the file. So when the
names agree, a member's work stays on its purchase (#1101) and a file leaves
out the one SimpleFIN sent (#1129). The values compared are the ones each row
was imported with, never a member's correction (#1031), so a corrected row
still meets its other copy. Matching it with a row an earlier file stored
compares the fingerprint too, as before the cut-over, so two files that each
hold a different purchase of the same day and amount keep both (#999). A file
row is new only for the copies beyond the
active rows already standing for it. So a file imported after SimpleFIN sent
its rows, or reimported after its rows retired, adds nothing.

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

from collections import Counter, defaultdict, deque
from datetime import date, timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from finance.access import DENIED, require_person, visible_rows
from finance.account_locks import lock_account
from finance.audit_services import record
from finance.csv_import.parser import GAP, PROVISIONAL
from finance.csv_import.profiles import POSTED_DATE_MAPPINGS
from finance.input_limits import MAX_DESCRIPTION_CHARS
from finance.imported_values import carry_corrected_amount, imported_values, latest_imported_days
from finance.lifecycle_services import lock_actor_household
from finance.recurring_services import merchant_key, move_dismissed_charges
from finance.refund_links import drop_refund_links_to_originals, track_deleted_refund_counting
from finance.transaction_alerts import move_alerts_to_replacements
from finance.transfer_pairing import revalidate_pairs_for_leg_ids
from finance.models import (
    Account,
    AuditEvent,
    FundEntry,
    ImportBatch,
    Receipt,
    RecurringExclusion,
    RecurringSeriesMember,
    Transaction,
    TransactionTag,
)
from finance.simplefin_file_days import FILE_IMPORT_SOURCES, row_day

# A row that stands for one SimpleFIN sent; "duplicate" is one an earlier file stored.
SYNCED = "synced"

# How far before the cut-over an older file row's transaction date may fall
# while it still posted on or after it: longer than any statement cycle.
_POSTING_SLACK = timedelta(days=62)


def _simplefin_rows(account):
    return Transaction.objects.filter(
        account=account, status=Transaction.Status.ACTIVE, import_batch__source=ImportBatch.Source.SIMPLEFIN
    )


def _standing_simplefin_rows(account, cutover: date) -> dict:
    """The account's active SimpleFIN rows on or after `cutover`, as SimpleFIN sent them (#1031).

    By (day, amount), each a list of (id, description).
    """
    rows = _simplefin_rows(account)
    imported = imported_values(rows)
    standing = defaultdict(list)
    # A row a member moved to before the cut-over still stands for the day SimpleFIN sent.
    for pk, current_day, current_amount, description in rows.filter(
        Q(transaction_date__gte=cutover) | Q(pk__in=imported.days)
    ).values_list("pk", "transaction_date", "amount_minor", "description"):
        day = imported.day(pk, current_day)
        if day >= cutover:
            standing[(day, imported.amount(pk, current_amount))].append((pk, imported.description(pk, description)))
    return standing


def _standing_file_rows(account, cutover: date) -> Counter:
    """The account's active file rows on or after `cutover`, by (day, fingerprint).

    Provisional rows by their stored day, and the older file rows a failing
    link let in (#743) by the day SimpleFIN would date them. SimpleFIN rows
    are left out: they carry fingerprints as well, and one that shared a file
    row's description would otherwise stand for two file rows.
    """
    counts = Counter(
        Transaction.objects.filter(
            account=account, status=Transaction.Status.ACTIVE, provisional_day__gte=cutover
        ).values_list("provisional_day", "fingerprint")
    )
    # A card row posts on or after its transaction day; the day check below is exact.
    older = Transaction.objects.filter(
        account=account,
        status=Transaction.Status.ACTIVE,
        provisional_day__isnull=True,
        import_batch__source__in=FILE_IMPORT_SOURCES,
    )
    imported = imported_values(older)
    near = older.filter(Q(transaction_date__gte=cutover - _POSTING_SLACK) | Q(pk__in=imported.days))
    for pk, source, original_fields, transaction_date, fingerprint in near.values_list(
        "pk", "import_batch__source", "original_fields", "transaction_date", "fingerprint"
    ).iterator():
        day = imported.day(pk, transaction_date)
        if source in POSTED_DATE_MAPPINGS:
            day = row_day(source, original_fields, day)
        if day >= cutover:
            counts[(day, fingerprint)] += 1
    return counts


def _gap_days(account, link, days) -> set[date]:
    """The days among `days` SimpleFIN already covered without sending a row (decision 4).

    A day is a gap when an active batch of the link covers it, SimpleFIN sent
    no row dated that day, and SimpleFIN has sent a row dated after it: later
    data arrived, so this day's will not.
    """
    if not days:
        return set()
    # By the day SimpleFIN sent: a member's new date for a row does not change what arrived (#1044).
    synced = _simplefin_rows(account)
    latest = latest_imported_days(synced).get(account.pk)
    if latest is None:
        return set()
    candidates = {day for day in days if day < latest}
    if not candidates:
        return set()
    redated = imported_values(synced).days
    candidates -= set(redated.values())
    candidates -= set(
        synced.filter(transaction_date__in=candidates).exclude(pk__in=redated).values_list("transaction_date", flat=True)
    )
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


def classify_after_cutover(account, link, rows, fingerprints):
    """{row number: "duplicate" | SYNCED | PROVISIONAL | GAP} for valid preview rows compared on or after the cut-over.

    `fingerprints` maps each row number to the fingerprint the row would be
    stored with. A row is a duplicate of a stored file row with its day and
    fingerprint, or else of a SimpleFIN row with its day and amount (SYNCED); each
    stored row stands for one row of the file, and rows_simplefin_sent says
    for which. The rest are new and provisional, or gap rows on a gap day.

    Every row is compared with the file rows before any is compared with
    SimpleFIN's, so a SimpleFIN row is never spent on a row that a stored file
    row already stands for, whatever the file's order.
    """
    if not rows:
        return {}
    file_rows = _standing_file_rows(account, link.cutover_date)
    synced = _standing_simplefin_rows(account, link.cutover_date)
    gaps = _gap_days(account, link, {row.cutover_date for row in rows})
    result = {}
    unmatched = []
    for row in rows:
        key = (row.cutover_date, fingerprints[row.row_number])
        if file_rows[key] > 0:
            file_rows[key] -= 1
            result[row.row_number] = "duplicate"
        else:
            unmatched.append(row)
    sent = rows_simplefin_sent(unmatched, synced)
    for row in unmatched:
        if row.row_number in sent:
            result[row.row_number] = SYNCED
        else:
            result[row.row_number] = GAP if row.cutover_date in gaps else PROVISIONAL
    return result


def rows_simplefin_sent(rows, synced) -> set[int]:
    """The numbers of the file `rows` that a SimpleFIN row stands for, so the import leaves them out.

    `synced` holds SimpleFIN's rows as (id, description) by (day, amount).
    Within each, _pairs_in_bucket decides as it does for a sync, so the file's
    row with the name SimpleFIN sent is the one left out, not another purchase
    at its price (#1129). A file's text is cut here as it is when it is stored,
    and as SimpleFIN's was, so a longer one still compares equal.
    """
    filed = defaultdict(list)
    for row in rows:
        bucket = (row.cutover_date, row.amount_minor)
        if bucket in synced:
            filed[bucket].append((row.row_number, row.description[:MAX_DESCRIPTION_CHARS]))
    return {
        row_number
        for bucket, bucket_rows in filed.items()
        for row_number, _synced_id in _pairs_in_bucket(bucket_rows, synced[bucket])
    }


def retire_matched_provisional_rows(person, account, synced_rows):
    """Archive one active provisional row for each new SimpleFIN row with the same day and imported amount.

    A corrected provisional row matches by the amount its file held (#1031).
    A SimpleFIN row that equals only the corrected amount may be another
    purchase, so it retires nothing and both stay visible.

    `synced_rows` are this sync's new rows on `account`, already saved.
    `_pairs_in_bucket` says which row of a bucket retires for which SimpleFIN
    row. Returns the retired rows' ids. The sync holds the refund-dependency
    locks of the account, the lock order every archive takes.
    """
    wanted = defaultdict(list)
    for row in synced_rows:
        wanted[(row.transaction_date, row.amount_minor)].append((row.pk, row.description))
    if not wanted:
        return []
    candidates = defaultdict(list)
    on_these_days = Transaction.objects.filter(
        account=account, status=Transaction.Status.ACTIVE, provisional_day__in={day for day, _amount in wanted}
    )
    imported = imported_values(on_these_days)
    for pk, day, amount, description in (
        on_these_days.select_for_update()
        .filter(Q(amount_minor__in={amount for _day, amount in wanted}) | Q(pk__in=imported.amounts))
        .order_by("pk")
        .values_list("pk", "provisional_day", "amount_minor", "description")
    ):
        bucket = (day, imported.amount(pk, amount))
        candidates[bucket].append((pk, imported.description(pk, description)))
    pairs = [
        pair for bucket, synced in wanted.items() for pair in _pairs_in_bucket(candidates.get(bucket, ()), synced)
    ]
    if not pairs:
        return []
    retired_ids = [provisional for provisional, _synced in pairs]
    _archive_retired(person, pairs, retired_ids)
    # One event per sync and account; the rows name their SimpleFIN row in retired_by.
    record(person, AuditEvent.Action.RECORD_ARCHIVED, AuditEvent.TargetType.ACCOUNT, account.pk,
           audience={"account": account}, metadata={"row_count": len(retired_ids)}, verified=True)
    return retired_ids


def _same_text(description):
    """An imported description to compare to the letter, but with its spaces as a page shows them.

    A card's file keeps the spaces around a name, other files lose them, and
    SimpleFIN's text is stored as sent. Both sides are cut to the same length.
    """
    return " ".join(description.split())


def _letters_and_digits(description):
    """What is left of a description without its spaces, its signs and its upper and lower case."""
    return "".join(character for character in description.casefold() if character.isalnum())


def _letters_and_merchant(description):
    """The letters and digits together with the merchant key, which can be empty; None without a letter or digit."""
    letters = _letters_and_digits(description)
    return (letters, merchant_key(description)) if letters else None


def _pairs_in_bucket(filed, synced):
    """[(file row, SimpleFIN row)] for rows of one day and imported amount, as many as there can be.

    Both sides are (id or row number, imported description), the oldest or
    first of the file first. The rows go through these steps, each time in
    that order (#1101):

    1. the same description;
    2. the same letters and digits, and the same merchant key or none on both;
    3. the same merchant key;
    4. the same letters and digits under another key;
    5. any row that is left.

    Step 4 comes after the key because a key tells words apart: "SYN-MART" is
    "SYN MART 7" before it is "SYNMART". An empty text or key names nothing.
    """
    replacement = {}
    steps = (_same_text, _letters_and_merchant, merchant_key, _letters_and_digits, lambda _description: "any")
    for name_of in steps:
        taken = set(replacement.values())
        waiting = defaultdict(deque)
        for synced_id, description in synced:
            if synced_id not in taken:
                waiting[name_of(description)].append(synced_id)
        for row, description in filed:
            if row not in replacement and (name := name_of(description)) and waiting[name]:
                replacement[row] = waiting[name].popleft()
    return sorted(replacement.items())


def _archive_retired(person, pairs, retired_ids):
    """Archive the retired rows the way undo archives a batch's rows, each pointing at its SimpleFIN row."""
    now = timezone.now()
    _carry_member_work(pairs)
    move_alerts_to_replacements(pairs)
    with track_deleted_refund_counting(retired_ids, person):
        for provisional, synced in pairs:
            Transaction.objects.filter(pk=provisional, status=Transaction.Status.ACTIVE).update(
                status=Transaction.Status.ARCHIVED, archived_at=now, retired_by_id=synced, updated_at=now
            )
        drop_refund_links_to_originals(retired_ids, person)
    revalidate_pairs_for_leg_ids(person, retired_ids)


def _carry_member_work(pairs):
    """Move what a member added to a provisional row onto the SimpleFIN row that replaces it.

    The sync holds the account and both transactions here, so an action that
    changes one of the moved rows takes `lock_ledger_writer` or the account
    lock before it locks that row (#1032).

    Receipts move, and so does a sinking fund's draw-down, undone or not
    (#1032): it is the same payment, so the fund's money stays as it was and
    the payment never draws a fund again. Every member's place for the charge
    in a recurring bill they chose it for, and their removal of it from
    detection, move too (#1033), and so does its place in a suggestion they
    dismissed, together with its place in any other of their bills (#1047); any
    other charge that was only detected is left for the refresh to group again.
    A corrected amount (#1031), a hand-set
    category, a note, tags and an untracked-transfer mark are copied, so
    totals, budgets and totals by category do not shift when the row retires. A
    corrected date or description is not carried (open question on #1037). A
    split, a refund link and a transfer pair are not carried: the retired row's
    links are dropped as undo drops them.
    """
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
    # First: it finds dismissed series by the retired charges they hold, and below the ones added by hand move.
    move_dismissed_charges(pairs)
    for provisional_id, synced_id in pairs:
        old, new = provisional[provisional_id], synced_rows[synced_id]
        fields = []
        if carry_corrected_amount(old, new):
            fields.append("amount_minor")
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
        # One entry per transaction, ever: the SimpleFIN row is new, so it has none yet.
        FundEntry.objects.filter(transaction_id=provisional_id).update(transaction_id=synced_id)
        # Before the sync refreshes recurring series, so detection sees the member's choices.
        RecurringSeriesMember.objects.filter(
            transaction_id=provisional_id, source=RecurringSeriesMember.Source.MANUAL
        ).update(transaction_id=synced_id)
        RecurringExclusion.objects.filter(transaction_id=provisional_id).update(transaction_id=synced_id)


@transaction.atomic
def confirm_gap_row(principal, transaction_id):
    """Clear a gap row's needs-confirmation flag; it stays provisional and can still retire. A no-op for any other row.

    Any member who can see the row's account may confirm it, as they may edit it.
    """
    person = require_person(principal)
    lock_actor_household(person)
    account_id = (
        visible_rows(Transaction, person).filter(pk=transaction_id).values_list("account_id", flat=True).first()
    )
    if account_id is None:
        raise PermissionDenied(DENIED)
    account = lock_account(account_id, queryset=visible_rows(Account, person))
    if account is None:
        raise PermissionDenied(DENIED)
    row = Transaction.objects.select_for_update().filter(
        pk=transaction_id, account=account, status=Transaction.Status.ACTIVE
    ).first()
    if row is None:
        raise PermissionDenied(DENIED)
    if not row.needs_gap_confirmation:
        # Already confirmed, or never a gap row: nothing to change.
        return row
    row.needs_gap_confirmation = False
    row.gap_confirmed_at = timezone.now()
    row.save(update_fields=("needs_gap_confirmation", "gap_confirmed_at", "updated_at"))
    record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.TRANSACTION, row.pk,
           audience={"account": account}, fields=("gap_confirmation",), verified=True)
    return row
