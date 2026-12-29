import hashlib
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import cast
from datetime import date, timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from finance.audit_services import record
from finance.account_locks import refund_dependency_transaction, refund_dependency_batch
from finance.calculated_balances import (
    has_calculated_expression,
    refresh_calculated_balances,
    refresh_locked_calculated_balances,
)
from finance.input_limits import MAX_DESCRIPTION_CHARS
from finance.csv_import.fingerprint import file_import_fingerprint_description, transaction_fingerprint
from finance.csv_import.parser import Preview, preview_csv
from finance.csv_import.profiles import CSV_FILE_SOURCES, OFX_MAPPING, POSTED_DATE_MAPPINGS
from finance.access import DENIED, require_person, visible_rows
from finance.imported_values import imported_values
from finance.lifecycle_services import (
    _lock_visible_account_with_pair_and_refund_counterparts,
    _visible_account_for_update,
    lock_actor_household,
    lock_ledger_writer,
)
from finance.csv_import.saved_mappings import headers_match, lock_saved_mapping, mapping_from_saved
from finance.models import (
    Account,
    AccountLink,
    AuditEvent,
    ImportBatch,
    SavedCsvMapping,
    Transaction,
    TransactionCorrectionHistory,
)
from finance.pass_isolation import database_unavailable
from finance.provisional_rows import GAP, SYNCED, classify_after_cutover, rows_simplefin_sent
from finance.replaced_file_rows import CoverageHole, HandRows, ReplacedRows, UndoLoss, loss_after_undo
from finance.simplefin_earlier_ids import rows_a_file_repeats
from finance.simplefin_file_days import FILE_IMPORT_SOURCES, row_day
from finance.simplefin_health import last_synced_days, link_is_failing

MAPPING_CHANGED = "This mapping changed; preview the file again."


@dataclass(frozen=True)
class ImportCommitResult:
    new_count: int
    duplicate_count: int
    invalid_count: int
    batch: ImportBatch


def _active_account(principal, account_id):
    # The lock query also reads whether the account has saved calculated
    # balances, so an import pays no query to learn it.
    account = _visible_account_for_update(principal, account_id, _has_calculated=has_calculated_expression())
    if account.status != Account.Status.ACTIVE or account.archived_at is not None:
        raise PermissionDenied(DENIED)
    return account


def _fingerprint_for(account, row):
    return transaction_fingerprint(
        account.pk, row.transaction_date, row.amount_minor, file_import_fingerprint_description(row.description)
    )


def _active_fingerprint_counts(account):
    """(how many active rows have each fingerprint, whether SimpleFIN supplied any of them)."""
    rows = Transaction.objects.filter(
        account=account,
        status=Transaction.Status.ACTIVE,
    ).values_list("fingerprint", "import_batch__source")
    fingerprints, synced = Counter(), False
    for fingerprint, source in rows:
        fingerprints[fingerprint] += 1
        synced = synced or source == ImportBatch.Source.SIMPLEFIN
    return fingerprints, synced


def _stored_on_their_posted_day(account, rows, digests):
    """The numbers of the `rows` a stored card row of their fingerprint and posted day stands for (#1129).

    A fingerprint holds the transaction date, so two visits of one day that
    post apart share it. Only a file that holds both has a choice to make; for
    any other this reads nothing. The rows of one posted day are taken from
    the end of the file, since a row the last import stored came after those it
    left out: so the same file again meets the same rows.
    """
    dates = defaultdict(set)
    for row in rows:
        dates[digests[row.row_number]].add(row.cutover_date)
    apart = {digests[row.row_number]: row.transaction_date for row in rows if len(dates[digests[row.row_number]]) > 1}
    if not apart:
        return set()
    stored = Counter(
        (fingerprint, row_day(source, original_fields, apart[fingerprint]))
        for fingerprint, source, original_fields in Transaction.objects.filter(
            account=account, status=Transaction.Status.ACTIVE, fingerprint__in=apart,
            import_batch__source__in=POSTED_DATE_MAPPINGS,
        ).values_list("fingerprint", "import_batch__source", "original_fields")
    )
    met = set()
    for row in reversed(rows):
        key = (digests[row.row_number], row.cutover_date)
        if stored[key] > 0:
            stored[key] -= 1
            met.add(row.row_number)
    return met


@dataclass(frozen=True)
class SimpleFinWindow:
    """The account's transactions-mode SimpleFIN link, as a file import sees it (#923).

    Rows compared on or after the cut-over import as provisional instead of
    being refused; `failing` and `last_synced` only explain the link's state
    on the preview (#735).
    """

    cutover: date
    failing: bool
    last_synced: date | None
    link: AccountLink | None = None


def simplefin_window(account, now=None) -> SimpleFinWindow | None:
    """The account's transactions-mode SimpleFIN window, or None when it has no such link."""
    link = (
        AccountLink.objects.select_related("connection")
        .filter(account=account, mode=AccountLink.Mode.TRANSACTIONS)
        .first()
    )
    if link is None:
        return None
    failing = link_is_failing(link, now)
    return SimpleFinWindow(
        cutover=link.cutover_date,
        failing=failing,
        last_synced=last_synced_days({account.pk}).get(account.pk) if failing else None,
        link=link,
    )


def classify_overlap(account, preview: Preview) -> Preview:
    """Mark valid rows as new or duplicate.

    Before a transactions-mode SimpleFIN cut-over, rows match by per-account
    fingerprint multiplicity: two identical purchases on the same day are both
    new when the account has no matching active rows, and only extras beyond
    the stored count are new on a reimport. Matching is limited to this
    account so a private ledger cannot hide overlap on a household account,
    and archived (undone) rows do not count. Rows an earlier SimpleFIN id of a
    relinked account supplied before the cut-over match by day and amount
    instead, as SimpleFIN rows after it do (#837), and so does every SimpleFIN
    row of an account that has no such link any more (#1116). Of file rows with
    one fingerprint, those a stored row shares the posted day with come first.

    On or after the cut-over, compared by the day SimpleFIN dates a row (a
    card row's posted date), rows match the rows earlier files stored by day
    and fingerprint (#999), and the active SimpleFIN rows by day and amount,
    since SimpleFIN's descriptions differ from the bank's; the new ones import
    as provisional, or as gap rows (#923).

    Rows stored by files stand for their rows before SimpleFIN's do. Of several
    rows left for one of SimpleFIN's, rows_simplefin_sent picks the one (#1129).
    """
    remaining, synced = _active_fingerprint_counts(account)
    window = simplefin_window(account)
    # A valid row always has a date, so its cut-over date is a date.
    after = [
        row for row in preview.rows
        if row.is_valid and window is not None and cast(date, row.cutover_date) >= window.cutover
    ]
    labels = {}
    earlier = {}
    if synced:
        fingerprints, earlier = rows_a_file_repeats(account, window.link if window is not None else None)
        remaining.subtract(fingerprints)
    if window is not None and after:
        fingerprints = {row.row_number: _fingerprint_for(account, row) for row in after}
        labels = classify_after_cutover(account, window.link, after, fingerprints)
    before = [row for row in preview.rows if row.is_valid and row.row_number not in labels]
    digests = {row.row_number: _fingerprint_for(account, row) for row in before}
    labels |= dict.fromkeys(_stored_on_their_posted_day(account, before, digests), "duplicate")
    remaining.subtract(digests[row.row_number] for row in before if row.row_number in labels)
    unmatched = []
    for row in before:
        if row.row_number in labels:
            continue
        digest = digests[row.row_number]
        if remaining[digest] > 0:
            remaining[digest] -= 1
            labels[row.row_number] = "duplicate"
        else:
            unmatched.append(row)
    labels |= dict.fromkeys(rows_simplefin_sent(unmatched, earlier), SYNCED)
    classified = []
    for row in preview.rows:
        if not row.is_valid:
            classified.append(row.classified("invalid"))
            continue
        label = labels.get(row.row_number)
        if label in ("duplicate", SYNCED):
            classified.append(replace(row.classified("duplicate"), synced=label == SYNCED))
        else:
            classified.append(replace(row.classified("new"), provisional=label or ""))
    return Preview(tuple(classified), simplefin_window=window)


def _original_fields(headers, source_row, mapping):
    excluded = set(mapping.excluded_original_columns)
    return {
        header: cell
        # A ragged row keeps only the cells that have a header.
        for header, cell in zip(headers, source_row.cells, strict=False)
        if header not in excluded
    }


def _require_file_source(source, mapping):
    if mapping == OFX_MAPPING:
        allowed = source == ImportBatch.Source.OFX
    else:
        allowed = source in CSV_FILE_SOURCES
    if not allowed:
        raise ValidationError("Choose a supported import source.")


def _locked_saved_mapping(person, saved_csv_mapping, mapping, document):
    """Re-read the saved mapping under the household lock and require the caller parsed with it.

    A household member can edit an unused mapping between the view's read and
    this commit. Parsing with the old fields but locking the new ones would make
    every later reimport fingerprint differently, so the commit is refused.
    """
    locked = (
        SavedCsvMapping.objects.visible_to(person)
        .select_for_update()
        .filter(
            pk=saved_csv_mapping.pk,
            status=SavedCsvMapping.Status.ACTIVE,
            archived_at__isnull=True,
        )
        .first()
    )
    if locked is None:
        raise PermissionDenied(DENIED)
    if mapping_from_saved(locked) != mapping or not headers_match(locked, document.headers):
        raise ValidationError(MAPPING_CHANGED)
    return locked


@transaction.atomic
def commit_csv_import(
    principal,
    account_id,
    *,
    content,
    document,
    mapping,
    source,
    date_range_start,
    date_range_end,
    saved_csv_mapping=None,
):
    person = require_person(principal)
    own_membership, _memberships = lock_ledger_writer(person)
    account = _active_account(person, account_id)
    if saved_csv_mapping is not None:
        saved_csv_mapping = _locked_saved_mapping(person, saved_csv_mapping, mapping, document)
    # _active_account holds the account row lock, serializing concurrent imports
    # and ledger lifecycle changes without materializing the entire history.

    if date_range_end < date_range_start:
        raise ValidationError("The import date range must end on or after it starts.")
    _require_file_source(source, mapping)

    preview = classify_overlap(account, preview_csv(document, mapping))
    new_rows = [row for row in preview.rows if row.overlap_status == "new"]
    # What this file held but did not store, so undoing the batch that did
    # store it can hand the row to this one instead of leaving a gap (#796).
    skipped_duplicates = Counter(
        _fingerprint_for(account, row) for row in preview.rows if row.overlap_status == "duplicate"
    )
    # Those of them no file stored: only this tells an undo of the SimpleFIN import what this file held (#1116).
    simplefin_duplicates = defaultdict(list)
    for row in preview.rows:
        # A valid row always has both dates.
        if row.synced and row.transaction_date and row.cutover_date:
            simplefin_duplicates[_fingerprint_for(account, row)].append({
                "day": row.transaction_date.isoformat(),
                "posted": row.cutover_date.isoformat(),
                "amount": row.amount_minor,
            })
    source_file_sha256 = hashlib.sha256(content).hexdigest()
    # The batch is always written, even with no new rows: it records that the
    # member imported this date range, which Import due and Missing import read.
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=person,
        source=source,
        source_file_sha256=source_file_sha256,
        date_range_start=date_range_start,
        date_range_end=date_range_end,
        saved_csv_mapping=saved_csv_mapping,
        # Never set for a new import (#923): rows after the cut-over are provisional instead.
        skipped_duplicates=dict(skipped_duplicates),
        simplefin_duplicates=dict(simplefin_duplicates),
    )
    if saved_csv_mapping is not None:
        lock_saved_mapping(saved_csv_mapping)
    if new_rows:
        source_rows = {row.number: row for row in document.rows}
        Transaction.objects.bulk_create(
            [
                Transaction(
                    account=account,
                    import_batch=batch,
                    transaction_date=row.transaction_date,
                    amount_minor=row.amount_minor,
                    currency=row.currency,
                    description=row.description[:MAX_DESCRIPTION_CHARS],
                    kind=Transaction.Kind.CASH_FLOW,
                    source_row_number=row.row_number,
                    source_transaction_id=row.source_transaction_id,
                    fingerprint=_fingerprint_for(account, row),
                    original_fields=_original_fields(document.headers, source_rows[row.row_number], mapping),
                    provisional_day=row.cutover_date if row.provisional else None,
                    needs_gap_confirmation=row.provisional == GAP,
                )
                for row in new_rows
            ]
        )
        # Late rows dated on or before the anchor change saved calculated balances (#641).
        if own_membership is None:
            # Nothing serialized this import with a concurrent Save calculated
            # balances before the account lock, so the lock query may have
            # waited for it and read a stale answer: check again now.
            refresh_calculated_balances(person, account.pk, refuse_too_large=True)
        elif account._has_calculated:
            # Save takes the same household lock first, so the lock query
            # started after any concurrent Save committed and its answer is current.
            refresh_locked_calculated_balances(person, account, refuse_too_large=True)
    counts = {"new_count": preview.new_count, "duplicate_count": preview.duplicate_count,
              "invalid_count": preview.invalid_count, "format": source, "batch_id": batch.pk}
    if new_rows:
        record(person, AuditEvent.Action.IMPORT_COMMITTED, AuditEvent.TargetType.IMPORT_BATCH, batch.pk,
               audience={"account": account}, metadata=counts, verified=True)
    else:
        record(person, AuditEvent.Action.IMPORT_NO_NEW_ROWS, AuditEvent.TargetType.ACCOUNT, account.pk,
               audience={"account": account}, metadata=counts, verified=True)
    return ImportCommitResult(preview.new_count, preview.duplicate_count, preview.invalid_count, batch)


# Advisory-lock key class for a batch's running follow-up (#954); the batch id is
# the second key. The two-int4 key form never meets the single-bigint keys used elsewhere.
FOLLOW_UP_LOCK_CLASS = 954
STILL_FINISHING = "This import is still finishing; try again in a moment."


class ImportStillFinishing(ValidationError):
    """Undo was refused because a follow-up of a batch it would move rows out of or into is running (#954)."""

    def __init__(self):
        super().__init__(STILL_FINISHING)


def _follow_up_lock(batch_id, *, wait):
    """Take the batch's follow-up lock until the transaction ends; without `wait`, return whether it was free.

    SQLite has no advisory locks and serializes writers, so there it is always free.
    """
    if connection.vendor != "postgresql":
        return True
    with connection.cursor() as cursor:
        if wait:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [FOLLOW_UP_LOCK_CLASS, batch_id])
            return True
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", [FOLLOW_UP_LOCK_CLASS, batch_id])
        row = cursor.fetchone()
        return bool(row and row[0])


def refuse_while_follow_up_runs(batch_id):
    """Raise ImportStillFinishing when the batch's follow-up is running; otherwise hold its lock until commit.

    Undo calls this under the account lock and never waits, so it never waits
    on a follow-up that waits on that account lock.
    """
    if not _follow_up_lock(batch_id, wait=False):
        raise ImportStillFinishing()


@refund_dependency_batch
def categorize_imported_batch(principal, batch):
    """Match transfers, then apply enabled rules to a committed batch, once.

    Runs after the import commits: refreshing transfers locks affected
    accounts in id order, which must not happen while the import still holds
    its own account lock.

    The batch's followup_finished_at is set in this same transaction (#954), so
    the follow-up either finished with its mark or left the batch for the next
    import into the account or the daily pass. A batch read as marked is
    skipped. Two runs can start on one unmarked batch; the mark is claimed last,
    after the account locks (the order archive_batch takes), and the run that
    loses the claim rolls back its own work, including its on-commit alerts.

    Undo and a running follow-up never overlap (owner decision 2026-12-15): the
    run first takes the batch's follow-up lock, before any other lock in its
    own transaction, and holds it to the end. Undo only tries that lock, under
    the account lock, and is refused while it is held. A run that had to wait
    for an undo re-reads the batch the undo left. The claim stays as the second
    guard for a batch read before the lock.
    """
    if batch is None:
        return []
    if batch.followup_finished_at is not None:
        return []
    if not _follow_up_lock(batch.pk, wait=False):
        _follow_up_lock(batch.pk, wait=True)
        batch = ImportBatch.objects.filter(pk=batch.pk).first()
        if batch is None or batch.followup_finished_at is not None:
            return []
    person = require_person(principal)
    pending = batch.followup_pending_ids
    applied = _follow_up(person, batch.pk, pending)
    finished_at = timezone.now()
    # The claim is the one check that this run's work still stands (#954): the
    # batch is still active, so no undo archived it and moved its rows to a
    # batch that will run them, and it still owes the rows this run read, so
    # no undo moved more rows in. A run read its rows before any lock, so it
    # loses the claim and rolls back whenever an undo changed the batch.
    owed = Q(followup_pending_ids__isnull=True) if pending is None else Q(followup_pending_ids=pending)
    claimed = ImportBatch.objects.filter(
        owed, pk=batch.pk, followup_finished_at__isnull=True,
        status=ImportBatch.Status.ACTIVE, archived_at__isnull=True,
    ).update(
        followup_finished_at=finished_at, followup_pending_ids=None
    )
    if not claimed:
        # Another run finished it first: undo this run's pairs, rules,
        # suggestions and scheduled alerts with the action's own transaction.
        transaction.set_rollback(True)
        return []
    batch.followup_finished_at, batch.followup_pending_ids = finished_at, None
    return applied


def _follow_up(person, batch_id, pending_ids):
    """The follow-up over the batch's active rows, or only `pending_ids` when undo reopened it (#954)."""
    from finance.transfer_pairing import refresh_transfer_pairs
    from finance.rule_services import apply_enabled_rules_to_transactions

    rows = Transaction.objects.filter(import_batch_id=batch_id, status=Transaction.Status.ACTIVE)
    if pending_ids is not None:
        rows = rows.filter(pk__in=pending_ids)
    created = list(rows)
    applied = []
    if created:
        refresh_transfer_pairs(person, transaction_ids=[row.pk for row in created])
        applied = apply_enabled_rules_to_transactions(person, created)
        from finance.category_suggestion_services import queue_category_suggestions_for

        queue_category_suggestions_for(person, created)
        from finance.alert_services import schedule_after_new_transactions

        schedule_after_new_transactions(created)
    return applied


# The daily pass leaves a batch this young to the import that is still running its follow-up.
FOLLOW_UP_GRACE = timedelta(minutes=15)


def unfinished_follow_up_batches():
    """Active file and manual batches whose follow-up has not finished, oldest first (#954).

    SimpleFIN batches are marked when created, and are excluded here as well:
    their follow-up belongs to the sync.
    """
    return (
        ImportBatch.objects.filter(
            followup_finished_at__isnull=True, status=ImportBatch.Status.ACTIVE, archived_at__isnull=True
        )
        .exclude(source=ImportBatch.Source.SIMPLEFIN)
        .order_by("pk")
    )


def _follow_up_actor(batch, fallback):
    """Who the follow-up runs as: the member who imported the batch while they can still see its account.

    Transfer matching, personal rules and suggestions all depend on what that
    member sees, so another member's run could miss a private leg. When the
    importer is gone or lost access, the fallback member is used if they can see
    the account; otherwise None, and the batch waits.
    """
    for person in (batch.imported_by, fallback):
        if person is not None and visible_rows(Account, person).filter(pk=batch.account_id).exists():
            return person
    return None


def complete_follow_up(batch, *, fallback=None, logger):
    """Run one unfinished batch's follow-up; log and report a failure instead of raising it.

    Returns True when it ran, False when it failed, and None when no member
    can run it: the batch waits, logged, without failing the daily pass every
    day. Logs name the batch and the error type only: a message could quote amounts.
    """
    actor = _follow_up_actor(batch, fallback)
    if actor is None:
        logger.warning("Import follow-up for batch %s has no member who can see its account.", batch.pk)
        return None
    try:
        categorize_imported_batch(actor, batch)
    except Exception as exc:  # One batch must not stop the others.
        if database_unavailable(exc):
            raise
        logger.error("Import follow-up for batch %s failed (%s).", batch.pk, type(exc).__name__)
        return False
    return True


def complete_import_follow_ups(principal, batch, *, logger):
    """Finish the follow-up of a just-committed batch and of its account's earlier unfinished ones (#954).

    An import that found only duplicates still completes an earlier batch the
    same file left unfinished. Earlier batches run first and each failure is
    logged and left for the daily pass; a failure of `batch` itself is raised,
    as before. Runs after the import released its account lock.
    """
    person = require_person(principal)
    earlier = unfinished_follow_up_batches().filter(account_id=batch.account_id, pk__lt=batch.pk).select_related(
        "imported_by"
    )
    for other in earlier:
        complete_follow_up(other, fallback=person, logger=logger)
    return categorize_imported_batch(person, batch)


def complete_stale_follow_ups(*, now=None, logger):
    """The daily pass: finish every batch whose follow-up has not finished for FOLLOW_UP_GRACE (#954).

    Raises FollowUpsIncomplete at the end when any batch failed, so the pass
    records the step as failed; every other batch has still run.
    """
    now = now or timezone.now()
    failed = 0
    batches = unfinished_follow_up_batches().filter(imported_at__lt=now - FOLLOW_UP_GRACE).select_related(
        "imported_by", "account__owner"
    )
    for batch in batches:
        if complete_follow_up(batch, fallback=batch.account.owner, logger=logger) is False:
            failed += 1
    if failed:
        raise FollowUpsIncomplete(failed)


class FollowUpsIncomplete(Exception):
    """Some batches' follow-up still did not finish; they are tried again on the next pass."""

    def __init__(self, count):
        super().__init__(f"Import follow-up did not finish for {count} batch(es)")


@dataclass(frozen=True)
class ImportUndoResult:
    batch: ImportBatch
    # Rows moved to another active batch that also holds them, instead of being archived.
    rehomed_count: int = 0
    holes: tuple[CoverageHole, ...] = ()
    # File rows the undone SimpleFIN import had replaced, which now count nowhere.
    replaced: tuple[ReplacedRows, ...] = ()
    # The stored rows a member has to add by hand, because importing the file again would not do.
    by_hand: tuple[HandRows, ...] = ()


def undo_import_batch(principal, account_id, batch_id) -> ImportUndoResult:
    """Archive one import batch and the transactions only it accounts for.

    A row that another active file import on the account skipped as a duplicate
    stays active and moves to that batch (#796); see _rehome_rows_other_batches_skipped.
    `holes` names each remaining batch that still covers an archived row's day
    but could not take the row; see _coverage_holes. `replaced` names the file
    rows a SimpleFIN import had retired (#923), which stay archived; see
    replaced_file_rows. Manual entries are one-row
    batches too, but they are removed only through delete_manual_transaction,
    which also records the deletion in history.
    """
    return archive_batch(principal, account_id, batch_id, manual=False)


def _other_active_file_batches(account, batch):
    """Every other active file batch on the account, oldest first, locked."""
    return list(
        ImportBatch.objects.select_for_update()
        .filter(
            account=account,
            status=ImportBatch.Status.ACTIVE,
            archived_at__isnull=True,
            source__in=FILE_IMPORT_SOURCES,
        )
        .exclude(pk=batch.pk)
        .order_by("pk")
    )


def _active_counts_by_batch(account_id, fingerprints, *, excluding=None):
    """Active rows on the account per fingerprint and batch: {fingerprint: Counter({batch id: rows})}."""
    rows = Transaction.objects.filter(
        account_id=account_id, status=Transaction.Status.ACTIVE, fingerprint__in=fingerprints
    )
    if excluding is not None:
        rows = rows.exclude(import_batch=excluding)
    counts = defaultdict(Counter)
    for batch_id, fingerprint in rows.values_list("import_batch_id", "fingerprint"):
        counts[fingerprint][batch_id] += 1
    return counts


def _owe_follow_up(batch, taker, moved):
    """Carry the follow-up the moved rows never had over to the batch that takes them (#954).

    Only those rows are owed: a taker that had finished reopens for them alone
    (followup_pending_ids), so its own rows never see rules or marks again. A
    taker whose whole follow-up is still owed already covers them. Returns
    whether the taker changed.
    """
    if batch.followup_finished_at is not None:
        return False
    owed = moved if batch.followup_pending_ids is None else [pk for pk in moved if pk in set(batch.followup_pending_ids)]
    if not owed:
        return False
    if taker.followup_finished_at is not None:
        taker.followup_finished_at, taker.followup_pending_ids = None, sorted(owed)
        return True
    if taker.followup_pending_ids is not None:
        taker.followup_pending_ids = sorted(set(taker.followup_pending_ids) | set(owed))
        return True
    return False


def _rehome_rows_other_batches_skipped(person, batch, others, now):
    """Move the rows of `batch` that another active batch skipped as duplicates to that batch (#796).

    A file that held a row another batch had already stored skipped it and
    recorded its fingerprint in `skipped_duplicates`. Archiving the row with
    the batch that stored it would leave a gap that the other batch's date
    range hides, so the row moves to the oldest batch that still needs it. The
    rule is the one classify_overlap uses: fingerprints on this account,
    counted. A batch needs a row only for the skipped copies that no other
    active row on the account stands in for, so a file with two copies keeps
    two rows and no more. Every other active batch is asked, earlier or later:
    a row can come to rest on a batch committed after one that relies on it.
    Rows no batch needs are left for the caller to archive.

    Only a batch of the same source takes a row: `original_fields` is read by
    the batch's source (a card's posted date column), so a row moved to another
    source's batch would be misread. _coverage_holes reports those instead.
    Returns the ids of the moved rows. The caller holds the account lock, which
    every import and undo on the account takes.
    """
    takers = [other for other in others if other.source == batch.source and other.skipped_duplicates]
    if not takers:
        return []
    candidates = defaultdict(list)
    for pk, fingerprint in (
        Transaction.objects.filter(import_batch=batch, status=Transaction.Status.ACTIVE)
        .order_by("pk")
        .values_list("pk", "fingerprint")
    ):
        candidates[fingerprint].append(pk)
    wanted = {fingerprint for taker in takers for fingerprint in taker.skipped_duplicates} & set(candidates)
    if not wanted:
        return []
    standing = _active_counts_by_batch(batch.account_id, wanted, excluding=batch)
    history = []
    for taker in takers:
        moved = []
        for fingerprint in sorted(wanted & set(taker.skipped_duplicates)):
            elsewhere = sum(count for batch_id, count in standing[fingerprint].items() if batch_id != taker.pk)
            take = min(taker.skipped_duplicates[fingerprint] - elsewhere, len(candidates[fingerprint]))
            if take <= 0:
                continue
            moved.extend(candidates[fingerprint][:take])
            del candidates[fingerprint][:take]
            standing[fingerprint][taker.pk] += take
            # The moved rows are this batch's own now, no longer skipped.
            taker.skipped_duplicates[fingerprint] -= take
            if not taker.skipped_duplicates[fingerprint]:
                del taker.skipped_duplicates[fingerprint]
        if not moved:
            continue
        refuse_while_follow_up_runs(taker.pk)
        Transaction.objects.filter(pk__in=moved).update(import_batch=taker, updated_at=now)
        update_fields = ["skipped_duplicates"]
        if _owe_follow_up(batch, taker, moved):
            update_fields += ["followup_finished_at", "followup_pending_ids"]
        taker.save(update_fields=update_fields)
        history.extend(
            TransactionCorrectionHistory(
                transaction_id=pk,
                actor=person,
                recorded_at=now,
                field_name=TransactionCorrectionHistory.Field.IMPORT_BATCH,
                previous_description=str(batch),
                new_description=str(taker),
            )
            for pk in moved
        )
    TransactionCorrectionHistory.objects.bulk_create(history)
    return [row.transaction_id for row in history]


def _coverage_holes(batch, others, removed_ids):
    """Each remaining batch that still covers a just-archived row but could not take it (#796).

    The one place an undo answers for every other active file batch, earlier or
    later, so no undo leaves a gap unsaid. Re-homing has already given each
    same-source batch with a record the rows it needs. Two kinds of batch are
    left. A batch of another source recorded the row but cannot take it; it has
    a hole while fewer active rows with the fingerprint remain on the account
    than its file held. A batch from before migration 0093 (`skipped_duplicates`
    null) recorded nothing, so every removed row whose import-time day is
    inside its range may be one it held, and the batch is named whether it was
    committed before or after the undone one (owner decision 2026-11-25). That
    warns more often than needed while such batches remain, and is still best
    effort: nothing stored can show a row such a file held outside the range
    the member confirmed for it. The days a hole names are import-time days,
    the ones the batch marks covered.
    """
    unknown = [other for other in others if other.skipped_duplicates is None]
    recorded = [other for other in others if other.skipped_duplicates and other.source != batch.source]
    if not removed_ids or not (unknown or recorded):
        return ()
    # A row is matched by the day it was imported with, which its fingerprint
    # was built from: the first date its correction history replaced, or its
    # current date when the date was never corrected. A row moved out of a
    # batch's range afterwards is still that batch's row.
    imported = imported_values(removed_ids)
    rows = list(Transaction.objects.filter(pk__in=removed_ids).values_list(
        "pk", "fingerprint", "transaction_date", "amount_minor"
    ))
    removed = sorted(
        (
            (pk, fingerprint, imported.day(pk, day))
            for pk, fingerprint, day, _amount in rows
        ),
        key=lambda row: (row[2], row[0]),
    )
    zero = {pk for pk, _fingerprint, _day, amount in rows if amount == imported.amount(pk, amount) == 0}
    places = {pk: (imported.day(pk, day), imported.amount(pk, amount)) for pk, _fingerprint, day, amount in rows}
    fingerprints = {fingerprint for _pk, fingerprint, _day in removed}
    active = _active_counts_by_batch(batch.account_id, fingerprints) if recorded else {}
    holes = []
    for other in sorted(unknown + recorded, key=lambda found: found.pk):
        uncovered = []
        if other.skipped_duplicates is None:
            uncovered = [
                (pk, day) for pk, _fingerprint, day in removed
                if other.date_range_start <= day <= other.date_range_end
            ]
        else:
            short = {
                fingerprint: other.skipped_duplicates[fingerprint]
                - sum(count for batch_id, count in active[fingerprint].items() if batch_id != other.pk)
                for fingerprint in fingerprints & set(other.skipped_duplicates)
            }
            for pk, fingerprint, day in removed:
                if short.get(fingerprint, 0) > 0:
                    short[fingerprint] -= 1
                    uncovered.append((pk, day))
        if uncovered:
            days = tuple(sorted({day for _pk, day in uncovered}))
            row_ids = tuple(pk for pk, _day in uncovered)
            holes.append(CoverageHole(
                other, days, len(uncovered), row_ids, tuple(pk for pk in row_ids if pk in zero),
                tuple(places[pk] for pk in row_ids),
            ))
    return tuple(holes)


@refund_dependency_transaction
def archive_batch(principal, account_id, batch_id, *, manual) -> ImportUndoResult:
    """Archive one active batch of the given kind (manual entry or import)."""
    person = require_person(principal)
    lock_actor_household(person)
    if not Account.objects.visible_to(person).filter(pk=account_id).exists():
        raise PermissionDenied(DENIED)
    # A manual entry's batch holds its one row for good, so its rows can seed
    # the ordered counterpart locks. An import's cannot: until the account lock
    # is held, a concurrent undo may re-home a row into the batch (#796), and a
    # counterpart account missed here would be reached later out of order. Every
    # row of the account seeds the locks instead; rows never change account.
    manual_leg_ids = None
    if manual:
        manual_leg_ids = list(
            Transaction.objects.filter(import_batch_id=batch_id, account_id=account_id).values_list("pk", flat=True)
        )
    account = _lock_visible_account_with_pair_and_refund_counterparts(person, account_id, seed_leg_ids=manual_leg_ids)
    if account.status != Account.Status.ACTIVE or account.archived_at is not None:
        raise PermissionDenied(DENIED)
    batch = (
        ImportBatch.objects.select_for_update()
        .filter(
            pk=batch_id,
            account=account,
            status=ImportBatch.Status.ACTIVE,
            archived_at__isnull=True,
        )
        .first()
    )
    if batch is None or (batch.source == ImportBatch.Source.MANUAL) != manual:
        raise PermissionDenied(DENIED)
    if not manual:
        # Its rows move out only after its own follow-up stopped running (#954).
        # A manual entry moves no rows; the finish claim covers its deletion.
        refuse_while_follow_up_runs(batch.pk)
    from finance.receipt_services import delete_receipts_for_transactions

    now = timezone.now()
    # Read under the account lock, before any row leaves the batch.
    seed_leg_ids = list(Transaction.objects.filter(import_batch=batch).values_list("pk", flat=True))
    # Deleting a manual entry removes that entry, whatever a file also holds.
    others = [] if manual else _other_active_file_batches(account, batch)
    rehomed_ids = _rehome_rows_other_batches_skipped(person, batch, others, now)
    removed_ids = list(
        Transaction.objects.filter(import_batch=batch, status=Transaction.Status.ACTIVE).values_list("pk", flat=True)
    )
    delete_receipts_for_transactions(removed_ids)
    from finance.refund_links import drop_refund_links_to_originals, track_deleted_refund_counting
    from finance.transfer_pairing import refresh_transfer_pairs, revalidate_pairs_touching_import_batch

    with track_deleted_refund_counting(removed_ids, person):
        Transaction.objects.select_for_update().filter(
            import_batch=batch,
            status=Transaction.Status.ACTIVE,
        ).update(status=Transaction.Status.ARCHIVED, archived_at=now)

        drop_refund_links_to_originals(removed_ids, person)
    from finance.models import BalanceSnapshot

    BalanceSnapshot.objects.filter(import_batch=batch).delete()
    batch.status = ImportBatch.Status.ARCHIVED
    batch.archived_at = now
    # An undone file hands the days it owned back to SimpleFIN (#743).
    batch.owns_simplefin_through = None
    batch.save(update_fields=("status", "archived_at", "owns_simplefin_through"))
    refresh_calculated_balances(person, account.pk)
    revalidate_pairs_touching_import_batch(person, batch_id)
    transaction.on_commit(lambda: refresh_transfer_pairs(person, transaction_ids=seed_leg_ids))
    if not manual:
        record(person, AuditEvent.Action.IMPORT_UNDONE, AuditEvent.TargetType.IMPORT_BATCH, batch.pk,
               audience={"account": account},
               metadata={"batch_id": batch.pk, "row_count": len(removed_ids), "rehomed_count": len(rehomed_ids),
                         "format": batch.source})
    def find_holes(row_ids):
        return _coverage_holes(batch, others, row_ids)

    if batch.source == ImportBatch.Source.SIMPLEFIN:
        loss = loss_after_undo(batch, removed_ids, find_holes)
    else:
        loss = UndoLoss(holes=find_holes(removed_ids))
    return ImportUndoResult(batch, len(rehomed_ids), loss.holes, loss.rows, loss.by_hand)
