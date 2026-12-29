"""The file rows that count nowhere once a SimpleFIN import is undone, and how they come back.

A SimpleFIN row retires the provisional file row of the same purchase (#923).
Undoing the SimpleFIN import archives its row and leaves the retired one
archived, so neither counts, while the file import still looks active for that
day. Undo brings nothing back by itself; the import pages name what is missing
instead (#796: no undo leaves a gap unsaid), before and after the undo.

`retired_by` alone cannot tell which rows those are. After an undo and another
sync, the new SimpleFIN row retires nothing, because the file's row is archived
already, and a second undo would go unnoticed. Nor was a row ever stored that a
file import left out because SimpleFIN had sent its day and amount; the import
keeps its day and amount (`simplefin_duplicates`, #1116). So a purchase is
missing when an active file import holds more copies of a row than still count,
and the undone import supplied that day and amount. A file row that still counts
stands for its own fingerprint only, as does a hand entry typed as the page
listed it; any other hand entry and a SimpleFIN row stand for their day and
amount. So a different purchase of the same day and amount stands in for a
missing one here. An import picks by name which of its rows it leaves out
(provisional_rows.rows_simplefin_sent, #1129), but never how many, and only
their number matters here; no description of a row it left out is kept.

Importing the file again is a way back only while it stores the missing rows
and no row that still counts under another description. An import compares with
SimpleFIN's rows by day and amount and that holds, with a link and without one
(#1116). It does not for a row entered by hand, nor for a link's own rows before
its cut-over (_Reimport). Then the rows are listed to be added by hand, except
those of 0.00: they change no total, and Add transaction takes 0.01 and more. A
row imported as 0.00 that a member corrected did count, so it is listed.
The date range of the import form does not help: it is recorded, but never
limits which rows are stored.

Only reads. Callers pass batches of accounts the member can see.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from enum import Enum, auto

from django.db.models import Count, Min, Q
from django.utils import timezone

from finance.csv_import.fingerprint import file_import_fingerprint_description, transaction_fingerprint
from finance.imported_values import imported_values
from finance.models import AccountLink, ImportBatch, Transaction
from finance.simplefin_file_days import FILE_IMPORT_SOURCES, file_owned_through
from finance.simplefin_health import link_is_failing

# Bridge serves at most this many days, counted back from the request (#640).
BRIDGE_WINDOW_DAYS = 90
# The next sync is tomorrow morning's at best, and a computer that is off or a
# bank that is down makes it later. The window moves on meanwhile, so a sync is
# promised only for rows Bridge still sends when it comes this many days later.
SYNC_DELAY_DAYS = 7
# An eighth day, because the 90 days are counted in hours: once summer time has
# ended they start an hour later on the clock, so for a sync after 23:00 a day
# later. That first day may be only partly sent, and the sync leaves it out.
PARTLY_SENT_DAYS = 1


class WayBack(Enum):
    """How rows that count nowhere come back, each one true if followed to the letter."""

    SYNC = auto()  # The next sync, or importing the file while the account is still linked.
    SYNC_ONLY = auto()  # The next sync; importing the file would not do.
    IMPORT_WHILE_LINKED = auto()  # Importing the file, as long as the account is linked.
    IMPORT = auto()  # Importing the file; the account has no link.
    BY_HAND = auto()  # Adding each row by hand; importing the file would not do.


@dataclass(frozen=True)
class CoverageHole:
    """Removed rows that an active batch still marks as covered but could not take (#796)."""

    batch: ImportBatch
    days: tuple[date, ...]
    row_count: int
    row_ids: tuple[int, ...] = ()
    # Those of `row_ids` that were imported as 0.00 and never corrected to another amount.
    zero_ids: tuple[int, ...] = ()
    # Each row's (day, amount) as SimpleFIN sent it.
    places: tuple[tuple[date, int], ...] = ()
    # Only for an undone SimpleFIN import; undoing a file always says to import the named file again.
    way: WayBack | None = None

    @property
    def zero_count(self) -> int:
        return len(self.zero_ids)


@dataclass(frozen=True)
class ReplacedRows:
    """Rows of one active file import that no longer count without a SimpleFIN import."""

    batch: ImportBatch
    # The days the file gave them, which its date range covers; a card row posts later.
    days: tuple[date, ...]
    row_count: int
    # How many of them were imported as 0.00 and never corrected to another amount.
    zero_count: int
    way: WayBack


@dataclass(frozen=True)
class HandRows:
    """`count` of the stored rows `row_ids` are to be added by hand.

    More ids than `count` are different purchases of one day and amount, of
    which SimpleFIN's remaining rows stand for the others; its descriptions
    differ, so the app cannot tell which ones are missing.
    """

    count: int
    row_ids: tuple[int, ...]


@dataclass(frozen=True)
class UndoLoss:
    rows: tuple[ReplacedRows, ...] = ()
    holes: tuple[CoverageHole, ...] = ()
    by_hand: tuple[HandRows, ...] = ()


@dataclass(frozen=True)
class _Missing:
    fingerprint: str
    day: date
    row_id: int
    # Every row it may be instead, when the app cannot tell.
    candidates: tuple[int, ...]


@dataclass
class _Ledger:
    """What the accounts hold: retired rows, what still counts, and what each file import holds."""

    # (account id, posted day, amount) -> fingerprint -> [(the day its file gave, retired_by id, row id)];
    # a copy that a file left out has no stored row, so neither id
    retired: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(list)))
    # (account id, fingerprint) -> file batch id -> copies it holds: stored, retired or skipped as duplicates
    held: dict = field(default_factory=lambda: defaultdict(Counter))
    # (account id, fingerprint) -> file rows that count
    counted: Counter = field(default_factory=Counter)
    # (account id, day, amount) -> SimpleFIN batch id -> [(row id, fingerprint)]
    synced: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(list)))
    # Ids of the SimpleFIN rows imported as 0.00 that a correction gave another amount
    raised: set = field(default_factory=set)
    # (account id, fingerprint) -> hand entries that repeat a row of an active file word for word, as the page lists them
    by_hand: Counter = field(default_factory=Counter)
    # (account id, day, amount) -> the other hand entries
    by_hand_otherwise: Counter = field(default_factory=Counter)
    batches: dict = field(default_factory=dict)


def _hand_entries(account_ids) -> list[set]:
    """Each hand entry of the accounts that counts, as {(account id, day, amount, fingerprint)}: as entered and as corrected since.

    The fingerprint is the one an imported row with these values has; the stored one never matches an import (#503).
    """
    rows = Transaction.objects.filter(
        account_id__in=account_ids, status=Transaction.Status.ACTIVE, import_batch__source=ImportBatch.Source.MANUAL
    )
    entered = imported_values(rows)
    return [
        {
            (account_id, day, amount, transaction_fingerprint(account_id, day, amount, words))
            for day, amount in {(day, amount), (entered.day(pk, day), entered.amount(pk, amount))}
            # A file row and a SimpleFIN row hash some descriptions differently.
            for words in {description, file_import_fingerprint_description(description)}
        }
        for pk, account_id, day, amount, description in rows.values_list(
            "pk", "account_id", "transaction_date", "amount_minor", "description"
        )
    ]


def _read_ledger(account_ids, undone_ids) -> _Ledger | None:
    """The accounts' rows, or None when no SimpleFIN row ever replaced or stood for a file row there."""
    ledger = _Ledger()
    retired = Transaction.objects.filter(
        account_id__in=account_ids, status=Transaction.Status.ARCHIVED, retired_by__isnull=False
    )
    rows = list(retired.values_list(
        "pk", "account_id", "import_batch_id", "provisional_day", "transaction_date", "amount_minor", "fingerprint",
        "retired_by_id",
    ))
    ledger.batches = ImportBatch.objects.filter(
        account_id__in=account_ids, status=ImportBatch.Status.ACTIVE, archived_at__isnull=True,
        source__in=FILE_IMPORT_SOURCES,
    ).in_bulk()
    if not rows and not any(batch.simplefin_duplicates for batch in ledger.batches.values()):
        return None
    imported = imported_values(retired)
    fingerprints = set()
    # (bucket, fingerprint) -> batch id -> copies of the row the batch holds there and did not keep
    replaced = defaultdict(Counter)
    for pk, account_id, batch_id, posted, day, amount, fingerprint, retired_by in rows:
        bucket = (account_id, posted, imported.amount(pk, amount))
        ledger.retired[bucket][fingerprint].append((imported.day(pk, day), retired_by, pk))
        replaced[bucket, fingerprint][batch_id] += 1
        fingerprints.add(fingerprint)
        if batch_id in ledger.batches:
            ledger.held[account_id, fingerprint][batch_id] += 1
    left_out = {}
    for batch in ledger.batches.values():
        for fingerprint, copies in (batch.simplefin_duplicates or {}).items():
            fingerprints.add(fingerprint)
            for copy in copies:
                bucket = (batch.account_id, date.fromisoformat(copy["posted"]), copy["amount"])
                replaced[bucket, fingerprint][batch.pk] += 1
                left_out[bucket, fingerprint] = date.fromisoformat(copy["day"])
    for (bucket, fingerprint), day in left_out.items():
        # Another file may have stored the same purchase, so only the copies beyond its rows are added.
        stored = ledger.retired[bucket][fingerprint]
        stored += [(day, None, None)] * (max(replaced[bucket, fingerprint].values()) - len(stored))
    for batch in ledger.batches.values():
        for fingerprint in fingerprints & set(batch.skipped_duplicates or {}):
            ledger.held[batch.account_id, fingerprint][batch.pk] += batch.skipped_duplicates[fingerprint]
    active = Transaction.objects.filter(account_id__in=account_ids, status=Transaction.Status.ACTIVE)
    for account_id, batch_id, fingerprint in active.filter(
        import_batch__in=ledger.batches, fingerprint__in=fingerprints
    ).values_list("account_id", "import_batch_id", "fingerprint"):
        ledger.held[account_id, fingerprint][batch_id] += 1
        ledger.counted[account_id, fingerprint] += 1
    entries = _hand_entries(account_ids)
    typed = {fingerprint for entry in entries for _account, _day, _amount, fingerprint in entry}
    # What the active files stored or skipped. An entry in SimpleFIN's words says nothing about which file row it is.
    in_files = set(Transaction.objects.filter(
        import_batch__in=ledger.batches, fingerprint__in=typed
    ).values_list("account_id", "fingerprint"))
    in_files |= {
        (batch.account_id, fingerprint)
        for batch in ledger.batches.values() for fingerprint in batch.skipped_duplicates or {}
    }
    for entry in entries:
        repeats = {(account_id, fingerprint) for account_id, _day, _amount, fingerprint in entry} & in_files
        ledger.by_hand.update(repeats)
        if not repeats:
            ledger.by_hand_otherwise.update({(account_id, day, amount) for account_id, day, amount, _words in entry})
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
    for pk, account_id, batch_id, day, amount, fingerprint in rows.filter(near).order_by("pk").values_list(
        "pk", "account_id", "import_batch_id", "transaction_date", "amount_minor", "fingerprint"
    ):
        bucket = (account_id, imported.day(pk, day), imported.amount(pk, amount))
        if bucket in ledger.retired:
            ledger.synced[bucket][batch_id].append((pk, fingerprint))
            if amount and not bucket[2]:
                ledger.raised.add(pk)


def _missing(ledger, bucket, undone_batch_id) -> list[_Missing]:
    """The purchases in one bucket that count nowhere without the rows of one SimpleFIN import.

    An import can take away no more purchases than it supplied. A SimpleFIN row
    or a hand entry that carries the file's own description stands for that
    row, any other one for whichever is left. The rows the undone import retired itself come first.
    A row that no file stored is told by the SimpleFIN row that goes.
    """
    account_id, posted, amount = bucket
    undone = {pk for pk, _fingerprint in ledger.synced[bucket][undone_batch_id]}
    standing = Counter(
        fingerprint for batch_id, rows in ledger.synced[bucket].items() if batch_id != undone_batch_id
        for _pk, fingerprint in rows
    )
    short = []
    for fingerprint, copies in ledger.retired[bucket].items():
        need = max(ledger.held[account_id, fingerprint].values(), default=0)
        need -= ledger.counted[account_id, fingerprint] + ledger.by_hand[account_id, fingerprint]
        same_words = min(max(0, need), standing[fingerprint])
        standing[fingerprint] -= same_words
        ordered = sorted(copies, key=lambda copy: copy[1] not in undone)
        short += [
            (retired_by not in undone, nth, fingerprint, day, pk)
            for nth, (day, retired_by, pk) in enumerate(ordered[:max(0, need - same_words)])
        ]
    file_days = {day for _later, _nth, _fingerprint, day, _pk in short}
    unstored = any(row[4] is None for row in short)
    if unstored:
        # It may have been added by hand as SimpleFIN sent it, which for a card is the day it posted.
        file_days.add(posted)
    others = standing.total() + sum(ledger.by_hand_otherwise[account_id, day, amount] for day in file_days)
    count = max(0, min(len(undone), len(short) - others))
    if unstored:
        named = {row[2] for row in short}
        sent = sorted(ledger.synced[bucket][undone_batch_id], key=lambda row: row[1] not in named)
        return [
            _Missing(fingerprint, day, pk, (pk,))
            for (_later, _nth, fingerprint, day, _pk), (pk, _words) in zip(sorted(short)[:count], sent, strict=False)
        ]
    unsure = count < len(short) and len({row[2] for row in short}) > 1
    return [
        _Missing(fingerprint, day, pk, tuple(sorted(row[4] for row in short)) if unsure else (pk,))
        for _later, _nth, fingerprint, day, pk in sorted(short)[:count]
    ]


class _Reimport:
    """Whether importing a file again, after one SimpleFIN import is undone, stores the missing rows and nothing twice.

    It follows classify_overlap over what the file is known to hold: the rows
    its import stored and the fingerprints it skipped. A SimpleFIN row the
    import would compare by day and amount is safe. The others are `loose`: a
    link's own rows before its cut-over, which check_cutover refuses but an old
    link may still have. A purchase that a loose row or a hand entry stands for
    would be stored a second time.
    What is not known counts as unsafe.

    `undone_ids` are the archived rows of an import just undone. They are read
    like its active rows before the undo, so the answer is the same both times.
    """

    def __init__(self, account_ids, file_batches, retired, undone_ids=()):
        self.batches = file_batches
        self.places = defaultdict(lambda: defaultdict(set))
        for (account_id, posted, amount), by_fingerprint in retired.items():
            for fingerprint, copies in by_fingerprint.items():
                # A row no file stored may have been added by hand as SimpleFIN sent it.
                days = self.places[account_id, fingerprint][posted, amount]
                days.update(day for day, _by, _pk in copies)
                if any(pk is None for _day, _by, pk in copies):
                    days.add(posted)
        self.held = defaultdict(Counter)
        for batch_id, fingerprint, copies in (
            Transaction.objects.filter(import_batch__in=file_batches).values_list("import_batch_id", "fingerprint")
            .annotate(copies=Count("pk")).order_by()
        ):
            self.held[batch_id][fingerprint] += copies
        for batch in file_batches.values():
            self.held[batch.pk].update(batch.skipped_duplicates or {})
        # An import older than the account's first provisional row (#923) may have refused rows without recording them.
        self.first_recorded = dict(
            Transaction.objects.filter(account_id__in=account_ids, retired_by__isnull=False).order_by()
            .values_list("account_id").annotate(first=Min("import_batch_id"))
        )
        rows = Transaction.objects.filter(account_id__in=account_ids)
        self.counted = Counter({
            (account_id, fingerprint): copies
            for account_id, fingerprint, copies in rows.filter(
                status=Transaction.Status.ACTIVE, import_batch__source__in=FILE_IMPORT_SOURCES
            )
            .values_list("account_id", "fingerprint").annotate(copies=Count("pk")).order_by()
        })
        self.by_hand = {
            (account_id, day, amount)
            for entry in _hand_entries(account_ids) for account_id, day, amount, _fingerprint in entry
        }
        self.links = {
            account_id: (simplefin_id, cutover)
            for account_id, simplefin_id, cutover in AccountLink.objects.filter(
                account_id__in=account_ids, mode=AccountLink.Mode.TRANSACTIONS
            ).values_list("account_id", "simplefin_account_id", "cutover_date")
        }
        self._read_simplefin(rows.filter(
            Q(status=Transaction.Status.ACTIVE) | Q(pk__in=undone_ids),
            import_batch__source=ImportBatch.Source.SIMPLEFIN,
        ))

    def _read_simplefin(self, rows):
        """What stands on each account, and the part each SimpleFIN import supplies."""
        self.standing = defaultdict(Counter)
        self.supplied = defaultdict(Counter)
        # SimpleFIN batch id -> {(day, fingerprint)}
        self.sent = defaultdict(set)
        imported = imported_values(rows)
        for pk, account_id, batch_id, simplefin_id, fingerprint, day, amount in rows.values_list(
            "pk", "account_id", "import_batch_id", "import_batch__simplefin_account_id", "fingerprint",
            "transaction_date", "amount_minor",
        ):
            day, amount = imported.day(pk, day), imported.amount(pk, amount)
            # A file row it stood for in the file's own words was skipped, so only this row tells its day.
            self.places[account_id, fingerprint][day, amount].add(day)
            self.sent[batch_id].add((day, fingerprint))
            link = self.links.get(account_id)
            if link is not None and simplefin_id == link[0] and day < link[1]:
                keys = [("loose",), ("loose", fingerprint), ("loose", day, amount), ("loose", day, amount, fingerprint)]
            else:
                keys = [("compared", day, amount)]
            self.standing[account_id].update(keys)
            self.supplied[batch_id].update(keys)

    def is_safe(self, undone_batch, wanted) -> bool:
        """Whether importing any file the undo leaves short is safe.

        `wanted` is {file batch id: Counter of its missing rows by (posted day, amount)}.
        A file that skipped a row of the undone import, or may have, is asked as well:
        the undo may name it too (#796), and one answer has to hold for all of them.
        """
        account_id = undone_batch.account_id
        concerned = set(wanted) | {
            batch.pk for batch in self.batches.values()
            if batch.account_id == account_id and self._may_have_skipped(batch, self.sent[undone_batch.pk])
        }
        standing, supplied = self.standing[account_id], self.supplied[undone_batch.pk]

        def stands(*key):
            return standing[key] - supplied[key]

        # What a row of the file with no known day and amount might repeat.
        unseen = stands("loose") > 0 or any(entry[0] == account_id for entry in self.by_hand)
        return all(
            self._file_is_safe(account_id, batch_id, wanted.get(batch_id, {}), stands, unseen)
            for batch_id in concerned
        )

    @staticmethod
    def _may_have_skipped(batch, sent) -> bool:
        """Whether the file held one of the rows `sent`; before skips were recorded, any row on its days may be one."""
        if batch.skipped_duplicates is None:
            return any(batch.date_range_start <= day <= batch.date_range_end for day, _fingerprint in sent)
        return any(fingerprint in batch.skipped_duplicates for _day, fingerprint in sent)

    def _file_is_safe(self, account_id, batch_id, missing, stands, unseen) -> bool:
        unrecorded = self.batches[batch_id].skipped_duplicates is None
        if unseen and (unrecorded or batch_id < self.first_recorded.get(account_id, batch_id)):
            return False
        brings = Counter()
        for fingerprint, copies in self.held[batch_id].items():
            new = copies - self.counted[account_id, fingerprint] - stands("loose", fingerprint)
            if new <= 0:
                continue
            places = self.places.get((account_id, fingerprint), {})
            if self._may_repeat(account_id, fingerprint, places, stands) or (unseen and not places):
                return False
            for place in places:
                brings[place] += new
        return all(brings[place] - stands("compared", *place) >= copies for place, copies in missing.items())

    def _may_repeat(self, account_id, fingerprint, places, stands) -> bool:
        """Whether a loose row under another description, or a hand entry, may stand for a row the import would store.

        For a row of 0.00 that is a hand entry of any amount: only a corrected one is ever added by hand.
        """
        def by_hand(day, amount):
            if amount:
                return (account_id, day, amount) in self.by_hand
            return any(entry[:2] == (account_id, day) for entry in self.by_hand)

        return any(
            stands("loose", *place) > stands("loose", *place, fingerprint)
            or any(by_hand(day, place[1]) for day in days)
            for place, days in places.items()
        )

    def way(self, account_id, *, safe, next_sync) -> WayBack:
        if next_sync:
            return WayBack.SYNC if safe else WayBack.SYNC_ONLY
        if not safe:
            return WayBack.BY_HAND
        return WayBack.IMPORT_WHILE_LINKED if account_id in self.links else WayBack.IMPORT


def _next_sync_reach(account_ids):
    """A function (SimpleFIN batch, day, amount) -> whether the next sync, also a late one, would bring back the batch's rows there.

    A synced row replaces a file row of its day and amount. While one still
    waits there for another purchase, the sync would only swap the two.

    Only the account id the batch came from is known to hold them: a bank that
    came back under a new id (#837) need not send what the earlier one did. A
    batch from before ids were stored counts as another id, as it does there.
    """
    first_day = {}
    oldest = timezone.localdate() - timedelta(days=BRIDGE_WINDOW_DAYS - 1 - SYNC_DELAY_DAYS - PARTLY_SENT_DAYS)
    for link in AccountLink.objects.select_related("connection").filter(
        account_id__in=account_ids, mode=AccountLink.Mode.TRANSACTIONS
    ):
        if link_is_failing(link):
            continue
        account_id = link.account_id  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
        owned = file_owned_through(account_id, link.cutover_date)
        after_files = owned + timedelta(days=1) if owned is not None else oldest
        first_day[account_id, link.simplefin_account_id] = max(oldest, link.cutover_date, after_files)

    rows = Transaction.objects.filter(
        account_id__in=account_ids, status=Transaction.Status.ACTIVE, provisional_day__isnull=False
    )
    imported = imported_values(rows)
    waiting = {
        (account_id, day, imported.amount(pk, amount))
        for pk, account_id, day, amount in rows.values_list("pk", "account_id", "provisional_day", "amount_minor")
    }

    def reaches(batch, day, amount):
        first = first_day.get((batch.account_id, batch.simplefin_account_id))
        return first is not None and day >= first and (batch.account_id, day, amount) not in waiting

    return reaches


def _find_missing(synced, ledger) -> dict[int, list]:
    """{SimpleFIN batch id: [(bucket, [_Missing])]} for the imports whose undo leaves purchases uncounted."""
    found = defaultdict(list)
    for bucket, by_batch in ledger.synced.items():
        for batch_id in synced.keys() & by_batch.keys():
            missing = _missing(ledger, bucket, batch_id)
            if missing:
                found[batch_id].append((bucket, missing))
    return found


def _loss(batch, found, holes, ledger, reaches, reimport) -> UndoLoss:
    """The missing rows of one undo by the file that holds them, each with its way back.

    One answer about importing holds for every file of the undo: a row two
    files hold would come back twice if one said "by hand" and the other "import".
    """
    wanted = defaultdict(Counter)
    grouped = defaultdict(list)
    raised = {}
    for bucket, missing in found:
        account_id, posted, amount = bucket
        raised[bucket] = [pk for pk, _fingerprint in ledger.synced[bucket][batch.pk] if pk in ledger.raised][:len(missing)]
        for nth, row in enumerate(missing):
            held = ledger.held[account_id, row.fingerprint]
            holder = max(held, key=lambda pk: (held[pk], pk))
            wanted[holder][posted, amount] += 1
            grouped[holder, reaches(batch, posted, amount)].append((row.day, not amount and nth >= len(raised[bucket])))
    safe = reimport.is_safe(batch, wanted)

    def way(next_sync):
        return reimport.way(batch.account_id, safe=safe, next_sync=next_sync)

    rows = tuple(
        ReplacedRows(
            ledger.batches[holder], tuple(sorted({day for day, _zero in group})), len(group),
            sum(zero for _day, zero in group), way(next_sync),
        )
        for (holder, next_sync), group in sorted(grouped.items())
    )
    holes = tuple(replace(hole, way=way(all(reaches(batch, *place) for place in hole.places))) for hole in holes)
    by_hand = {}
    for bucket, missing in found:
        _account_id, posted, amount = bucket
        if way(reaches(batch, posted, amount)) is not WayBack.BY_HAND:
            continue
        by_hand.update({(pk,): HandRows(1, (pk,)) for pk in raised[bucket]})
        if amount:
            for row_ids, count in Counter(row.candidates for row in missing).items():
                by_hand[row_ids] = HandRows(count, row_ids)
    for hole in holes:
        if hole.way is WayBack.BY_HAND:
            by_hand.update({(pk,): HandRows(1, (pk,)) for pk in hole.row_ids if pk not in hole.zero_ids})
    return UndoLoss(rows, holes, tuple(by_hand.values()))


def losses_of_undoing(batches) -> dict[int, UndoLoss]:
    """What undoing each SimpleFIN import in `batches` takes out of the totals, by batch id; imports that take nothing are left out.

    Each answer supposes that only its own import is undone. A fixed number of
    queries, plus one for each linked account, however many imports there are.
    """
    synced = {batch.pk: batch for batch in batches if batch.source == ImportBatch.Source.SIMPLEFIN}
    account_ids = {batch.account_id for batch in synced.values()}
    ledger = _read_ledger(account_ids, ()) if synced else None
    found = _find_missing(synced, ledger) if ledger is not None else {}
    if ledger is None or not found:
        return {}
    reaches = _next_sync_reach(account_ids)
    reimport = _Reimport(account_ids, ledger.batches, ledger.retired)
    return {
        batch_id: _loss(synced[batch_id], missing, (), ledger, reaches, reimport)
        for batch_id, missing in sorted(found.items())
    }


def loss_after_undo(batch, removed_ids, find_holes: Callable[[list[int]], tuple[CoverageHole, ...]]) -> UndoLoss:
    """What undoing the SimpleFIN import `batch`, which archived the rows `removed_ids`, took out of the totals.

    The rows are the ones losses_of_undoing announced. `find_holes` names the
    file imports that still cover the removed rows it is given (#796); a row is
    named once, and a missing file row says more than the hole its replacement leaves.
    """
    ledger = _read_ledger({batch.account_id}, removed_ids) or _Ledger()
    found = _find_missing({batch.pk: batch}, ledger).get(batch.pk, [])
    explained = set()
    for bucket, missing in found:
        # A removed row in the file's own words is the one its warning would name again.
        named = {row.fingerprint for row in missing}
        removed = sorted(ledger.synced[bucket][batch.pk], key=lambda row: row[1] not in named)
        explained.update(pk for pk, _fingerprint in removed[:len(missing)])
    holes = find_holes([pk for pk in removed_ids if pk not in explained])
    if not found and not holes:
        return UndoLoss()
    files = {**{hole.batch.pk: hole.batch for hole in holes}, **ledger.batches}
    reimport = _Reimport({batch.account_id}, files, ledger.retired, removed_ids)
    return _loss(batch, found, holes, ledger, _next_sync_reach({batch.account_id}), reimport)
