"""The days file imports own after a transactions-mode SimpleFIN cut-over (#743).

Superseded for new imports by provisional rows (#923): a file import no longer
sets `owns_simplefin_through`, and its rows on or after the cut-over are
provisional until a matching SimpleFIN row retires them. What follows still
holds for batches that already own days, so their days are never counted twice.

Before #923, a file import refused rows on or after a link's cut-over, except
while the link was failing (#735): then a file could fill the days after the
last synced row. Those days belong to the file. `commit_csv_import` stores the boundary on
the batch as `owns_simplefin_through`, only while the link is failing: the
later of the range the member confirmed and the latest day the import compared
among the rows it accepted (owner decision, option A). The range is the one
the member confirmed, not the latest row date, so a file exported partway
through its last day still owns that day; a card row that posted after the
range ended still counts by the posted date the import compared. The sync
skips SimpleFIN rows posted on or before the latest value among active
batches, as it skips rows before the cut-over, so a recovered link never
supplies a day the file already did. Undoing the batch clears it. Dates only:
nothing here compares amounts (#671, #732).

Every row day here is the date SimpleFIN would give a row: a card export's
posted date, read from `original_fields`, or the transaction date when that is
missing. It is the day the row was imported with, whatever a member has since
corrected its date to (#1031).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from django.db.models import Max

from finance.csv_import.parser import parse_posted_date
from finance.csv_import.profiles import POSTED_DATE_MAPPINGS
from finance.imported_values import imported_days, imported_values
from finance.models import ImportBatch, Transaction

FILE_IMPORT_SOURCES = (
    ImportBatch.Source.HUNTINGTON,
    ImportBatch.Source.CAPITAL_ONE,
    ImportBatch.Source.APPLE_CARD,
    ImportBatch.Source.VANGUARD,
    ImportBatch.Source.OFX,
)


def row_day(source, original_fields, transaction_date) -> date:
    """The day SimpleFIN would date a stored card-export row: its posted date, or its transaction date."""
    mapping = POSTED_DATE_MAPPINGS[source]
    cell = (original_fields or {}).get(mapping.posted_date_column)
    posted = parse_posted_date(cell, mapping.date_format) if isinstance(cell, str) else None
    return posted or transaction_date


def _file_rows(active):
    """The file-imported rows among `active`, leaving out provisional ones (#923): a sync retires those."""
    return active.filter(import_batch__source__in=FILE_IMPORT_SOURCES, provisional_day__isnull=True)


def _card_row_days(rows):
    """The day of each card-export row in `rows`, by its posted date."""
    card_rows = rows.filter(import_batch__source__in=POSTED_DATE_MAPPINGS)
    imported = imported_values(card_rows)
    for pk, source, original_fields, transaction_date in card_rows.values_list(
        "pk", "import_batch__source", "original_fields", "transaction_date"
    ).iterator():
        yield row_day(source, original_fields, imported.day(pk, transaction_date))


def latest_file_day(active, *, owned: tuple[date, date] | None = None) -> date | None:
    """The latest day an active file-imported row covers, leaving out the days in `owned`.

    `owned` is an inclusive (first, last) span of days file imports own after
    the cut-over; their rows cannot collide with a sync, which skips those days.
    """
    rows = _file_rows(active)
    span = imported_days(rows.exclude(import_batch__source__in=POSTED_DATE_MAPPINGS), outside=owned)
    latest = span[1] if span is not None else None
    for day in _card_row_days(rows):
        if owned is not None and owned[0] <= day <= owned[1]:
            continue
        if latest is None or day > latest:
            latest = day
    return latest


@dataclass(frozen=True)
class OwnedDays:
    """The days file imports own from a link's cut-over on.

    `through` is the boundary the sync honours: it skips SimpleFIN rows posted
    on or before it. `ranges` are the inclusive spans each file supplied after
    the newest SimpleFIN row before it, merged and oldest first, for display;
    a span SimpleFIN already supplied in full is left out of them.
    """

    through: date | None
    ranges: tuple[tuple[date, date], ...] = ()


def _batch_ends(account, cutover):
    """[(range start, the last day it owns)] for each active batch that owns days on or after the cut-over."""
    return list(
        ImportBatch.objects.filter(
            account=account,
            status=ImportBatch.Status.ACTIVE,
            archived_at__isnull=True,
            owns_simplefin_through__gte=cutover,
        ).values_list("date_range_start", "owns_simplefin_through")
    )


def file_owned_through(account, cutover: date) -> date | None:
    """The last day file imports own on or after `cutover`, or None when no active batch owns one."""
    ends = [end for _start, end in _batch_ends(account, cutover)]
    return max(ends) if ends else None


def file_owned_days(account, cutover: date) -> OwnedDays:
    """The boundary the sync honours, with the spans each file supplied after the cut-over."""
    spans = sorted(_batch_ends(account, cutover), key=lambda span: (span[1], span[0]))
    if not spans:
        return OwnedDays(None)
    synced = Transaction.objects.filter(
        account=account, status=Transaction.Status.ACTIVE, import_batch__source=ImportBatch.Source.SIMPLEFIN
    )
    # By the day SimpleFIN sent: a member's new date for a row does not change what each source supplied (#1047).
    redated = imported_values(synced).days
    ranges: list[tuple[date, date]] = []
    for start, end in spans:
        others = synced.exclude(pk__in=redated).filter(transaction_date__lte=end)
        sent = [day for day in redated.values() if day <= end]
        sent += [day for day in others.aggregate(day=Max("transaction_date")).values() if day is not None]
        before = max(sent, default=None)
        first = max(start, cutover, before + timedelta(days=1) if before is not None else cutover)
        if first > end:
            continue
        while ranges and first <= ranges[-1][1] + timedelta(days=1):
            first = min(first, ranges[-1][0])
            ranges.pop()
        ranges.append((first, end))
    return OwnedDays(spans[-1][1], tuple(ranges))
