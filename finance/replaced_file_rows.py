"""The file rows that count nowhere once a SimpleFIN import is undone.

A SimpleFIN row retires the provisional file row of the same purchase (#923).
Undoing the SimpleFIN import archives its row and leaves the retired one
archived, so neither counts, while the file import still looks active for that
day. Undo brings nothing back by itself; the import pages name what is missing
instead (#796: no undo leaves a gap unsaid), before and after the undo.

`retired_by` alone cannot tell which rows those are. After an undo and another
sync, the new SimpleFIN row retires nothing, because the file's row is archived
already, and a second undo would go unnoticed. So a purchase is missing when an
active file import holds more copies of a row than still count, and the undone
import supplied that day and amount. A file row that still counts stands for
its own fingerprint only, and a SimpleFIN row for its day and amount, as in
provisional_rows.classify_after_cutover, which decides what importing the file
again would store. So a different purchase that SimpleFIN sent with the same
day and amount stands in for a missing one here, as it does there.

Only reads. Callers pass batches of accounts the member can see.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from django.db.models import Q
from django.utils import timezone

from finance.imported_values import imported_values
from finance.models import AccountLink, ImportBatch, Transaction
from finance.simplefin_file_days import FILE_IMPORT_SOURCES, file_owned_through
from finance.simplefin_health import link_is_failing

# Bridge serves at most this many days, counted back from the request (#640).
BRIDGE_WINDOW_DAYS = 90


@dataclass(frozen=True)
class ReplacedRows:
    """Rows of one active file import that no longer count without a SimpleFIN import."""

    batch: ImportBatch
    # The days the file gave them, which its date range covers; a card row posts later.
    days: tuple[date, ...]
    row_count: int
    # Whether the next sync would send these rows again.
    next_sync: bool


@dataclass(frozen=True)
class UndoLoss:
    rows: tuple[ReplacedRows, ...] = ()
    # One row of the SimpleFIN import for each missing row, which it had replaced.
    replaced_by: frozenset[int] = frozenset()


@dataclass
class _Ledger:
    """What the accounts hold: retired rows, what still counts, and what each file import holds."""

    # (account id, posted day, amount) -> fingerprint -> [(the day its file gave, retired_by id)]
    retired: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(list)))
    # (account id, fingerprint) -> file batch id -> copies it holds: stored, retired or skipped as duplicates
    held: dict = field(default_factory=lambda: defaultdict(Counter))
    # (account id, fingerprint) -> file rows that count
    counted: Counter = field(default_factory=Counter)
    # (account id, day, amount) -> SimpleFIN batch id -> its row ids
    synced: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(list)))
    batches: dict = field(default_factory=dict)


def _read_ledger(account_ids, undone_ids) -> _Ledger | None:
    """The accounts' rows, or None when no SimpleFIN row ever replaced a file row there."""
    ledger = _Ledger()
    retired = Transaction.objects.filter(
        account_id__in=account_ids, status=Transaction.Status.ARCHIVED, retired_by__isnull=False
    )
    rows = list(retired.values_list(
        "pk", "account_id", "import_batch_id", "provisional_day", "transaction_date", "amount_minor", "fingerprint",
        "retired_by_id",
    ))
    if not rows:
        return None
    ledger.batches = ImportBatch.objects.filter(
        account_id__in=account_ids, status=ImportBatch.Status.ACTIVE, archived_at__isnull=True,
        source__in=FILE_IMPORT_SOURCES,
    ).in_bulk()
    imported = imported_values(retired)
    fingerprints = set()
    for pk, account_id, batch_id, posted, day, amount, fingerprint, retired_by in rows:
        bucket = (account_id, posted, imported.amount(pk, amount))
        ledger.retired[bucket][fingerprint].append((imported.day(pk, day), retired_by))
        fingerprints.add(fingerprint)
        if batch_id in ledger.batches:
            ledger.held[account_id, fingerprint][batch_id] += 1
    for batch in ledger.batches.values():
        for fingerprint in fingerprints & set(batch.skipped_duplicates or {}):
            ledger.held[batch.account_id, fingerprint][batch.pk] += batch.skipped_duplicates[fingerprint]
    active = Transaction.objects.filter(account_id__in=account_ids, status=Transaction.Status.ACTIVE)
    for account_id, batch_id, fingerprint in active.filter(
        import_batch__in=ledger.batches, fingerprint__in=fingerprints
    ).values_list("account_id", "import_batch_id", "fingerprint"):
        ledger.held[account_id, fingerprint][batch_id] += 1
        ledger.counted[account_id, fingerprint] += 1
    _read_synced(ledger, account_ids, undone_ids)
    return ledger


def _read_synced(ledger, account_ids, undone_ids):
    """The SimpleFIN rows, active or of the undo at hand, on the days of the retired rows, by what SimpleFIN sent (#1031)."""
    rows = Transaction.objects.filter(
        Q(status=Transaction.Status.ACTIVE) | Q(pk__in=undone_ids),
        account_id__in=account_ids, import_batch__source=ImportBatch.Source.SIMPLEFIN,
    )
    imported = imported_values(rows)
    near = Q(transaction_date__in={day for _account, day, _amount in ledger.retired}) | Q(pk__in=imported.days)
    for pk, account_id, batch_id, day, amount in rows.filter(near).order_by("pk").values_list(
        "pk", "account_id", "import_batch_id", "transaction_date", "amount_minor"
    ):
        bucket = (account_id, imported.day(pk, day), imported.amount(pk, amount))
        if bucket in ledger.retired:
            ledger.synced[bucket][batch_id].append(pk)


def _missing(ledger, bucket, undone):
    """[(fingerprint, the day its file gave)] of the purchases in one bucket that count nowhere without the rows `undone`.

    `undone` are the ids of the import's rows in the bucket: it can take away
    no more purchases than it supplied. The rows it retired itself come first.
    """
    account_id = bucket[0]
    short = []
    for fingerprint, copies in ledger.retired[bucket].items():
        need = max(ledger.held[account_id, fingerprint].values(), default=0) - ledger.counted[account_id, fingerprint]
        ordered = sorted(copies, key=lambda copy: copy[1] not in undone)
        short += [
            (retired_by not in undone, nth, fingerprint, day)
            for nth, (day, retired_by) in enumerate(ordered[:max(0, need)])
        ]
    others = sum(len(rows) for rows in ledger.synced[bucket].values()) - len(undone)
    count = min(len(undone), len(short) - others)
    return [(fingerprint, day) for _later, _nth, fingerprint, day in sorted(short)[:max(0, count)]]


def _next_sync_reach(account_ids):
    """A function (SimpleFIN batch, day) -> whether the next sync would send that day's rows of the batch again.

    Only the account id the batch came from is known to hold them: a bank that
    came back under a new id (#837) need not send what the earlier one did. A
    batch from before ids were stored counts as another id, as it does there.
    """
    first_day = {}
    oldest = timezone.localdate() - timedelta(days=BRIDGE_WINDOW_DAYS - 1)
    for link in AccountLink.objects.select_related("connection").filter(
        account_id__in=account_ids, mode=AccountLink.Mode.TRANSACTIONS
    ):
        if link_is_failing(link):
            continue
        account_id = link.account_id  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
        owned = file_owned_through(account_id, link.cutover_date)
        after_files = owned + timedelta(days=1) if owned is not None else oldest
        first_day[account_id, link.simplefin_account_id] = max(oldest, link.cutover_date, after_files)

    def reaches(batch, day):
        first = first_day.get((batch.account_id, batch.simplefin_account_id))
        return first is not None and day >= first

    return reaches


def losses_of_undoing(batches, *, undone_ids=()) -> dict[int, UndoLoss]:
    """What undoing each SimpleFIN import in `batches` takes out of the totals, by batch id; imports that take nothing are left out.

    Each answer supposes that only its own import is undone. For an import
    just undone, `undone_ids` are the rows it archived, and the answer is the
    one its undo was announced with. A fixed number of queries, plus one for
    each linked account, however many imports there are.
    """
    synced = {batch.pk: batch for batch in batches if batch.source == ImportBatch.Source.SIMPLEFIN}
    account_ids = {batch.account_id for batch in synced.values()}
    ledger = _read_ledger(account_ids, undone_ids) if synced else None
    if ledger is None:
        return {}
    reaches = _next_sync_reach(account_ids)
    found = defaultdict(list)
    replaced_by = defaultdict(set)
    for bucket, by_batch in ledger.synced.items():
        account_id, posted, _amount = bucket
        for batch_id in synced.keys() & by_batch.keys():
            missing = _missing(ledger, bucket, set(by_batch[batch_id]))
            replaced_by[batch_id].update(by_batch[batch_id][:len(missing)])
            for fingerprint, day in missing:
                held = ledger.held[account_id, fingerprint]
                holder = max(held, key=lambda pk: (held[pk], pk))
                found[batch_id, holder, reaches(synced[batch_id], posted)].append(day)
    rows = defaultdict(list)
    for (batch_id, holder, next_sync), days in sorted(found.items()):
        rows[batch_id].append(ReplacedRows(ledger.batches[holder], tuple(sorted(set(days))), len(days), next_sync))
    return {batch_id: UndoLoss(tuple(lost), frozenset(replaced_by[batch_id])) for batch_id, lost in rows.items()}
