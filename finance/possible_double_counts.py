"""Pairs of rows that may be one purchase stored twice, for the read-only page of possible double counts (#1058).

Until #1031 was fixed, correcting a row's date or amount could make the next
import or sync store the purchase again. A pair is two active rows on one
account, one from SimpleFIN and one from a file, whose sources sent the same
day and amount, with a date or amount correction on at least one. The rule
cannot prove that the two are one purchase, so the page says "possible".

Only reads, and only rows the viewer can see.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from finance.access import visible_rows
from finance.csv_import.profiles import POSTED_DATE_MAPPINGS
from finance.imported_values import imported_values
from finance.models import ImportBatch, Transaction
from finance.money_display import format_minor
from finance.simplefin_file_days import FILE_IMPORT_SOURCES, row_day

PAIRS_PER_PAGE = 50

_SIMPLEFIN = ImportBatch.Source.SIMPLEFIN
_COLUMNS = (
    "pk", "account_id", "import_batch__source", "transaction_date", "amount_minor", "provisional_day", "original_fields"
)


@dataclass(frozen=True)
class PossibleDoubleCount:
    """One pair: the day and amount both sources sent, the ids of the two rows, and which of them were corrected."""

    day: date
    amount_minor: int
    account_id: int
    simplefin_id: int
    file_id: int
    corrected_ids: frozenset[int]

    @property
    def amount_display(self):
        return format_minor(self.amount_minor, "USD")


def _sent(values, imported):
    """(account id, day, amount) the row's source sent, the day being the one SimpleFIN would date it."""
    pk, account_id, source, current_day, current_amount, provisional_day, original_fields = values
    day = imported.day(pk, current_day)
    if source != _SIMPLEFIN:
        # A correction never changes a provisional row's stored day.
        if provisional_day is not None:
            day = provisional_day
        elif source in POSTED_DATE_MAPPINGS:
            day = row_day(source, original_fields, day)
    return account_id, day, imported.amount(pk, current_amount)


def _match(corrected, others):
    """[(SimpleFIN row, file row)] of one bucket, each row at most once and as many pairs as there can be.

    `corrected` and `others` hold the bucket's (SimpleFIN rows, file rows). Two
    rows without a correction are never a pair, so corrected rows meet the
    uncorrected ones first and each other last.
    """
    pairs = []
    synced, filed = list(corrected[0]), list(corrected[1])
    plain_synced, plain_filed = list(others[0]), list(others[1])
    for left, right in ((synced, plain_filed), (plain_synced, filed), (synced, filed)):
        count = min(len(left), len(right))
        pairs += zip(left[:count], right[:count], strict=True)
        del left[:count], right[:count]
    return pairs


def possible_double_counts(principal) -> list[PossibleDoubleCount]:
    """The pairs on accounts `principal` can see, newest day first. Three queries at most, however many rows."""
    rows = visible_rows(Transaction, principal).filter(
        status=Transaction.Status.ACTIVE, import_batch__source__in=(_SIMPLEFIN, *FILE_IMPORT_SOURCES)
    )
    imported = imported_values(rows)
    corrected_ids = imported.days.keys() | imported.amounts.keys()
    if not corrected_ids:
        return []
    # Bucket -> (SimpleFIN row ids, file row ids), oldest first.
    corrected = defaultdict(lambda: ([], []))
    for values in rows.filter(pk__in=corrected_ids).order_by("pk").values_list(*_COLUMNS):
        corrected[_sent(values, imported)][values[2] != _SIMPLEFIN].append(values[0])
    others = defaultdict(lambda: ([], []))
    for values in (
        rows.exclude(pk__in=corrected_ids)
        .filter(
            account_id__in={account_id for account_id, _day, _amount in corrected},
            amount_minor__in={amount for _account_id, _day, amount in corrected},
        )
        .order_by("pk")
        .values_list(*_COLUMNS)
    ):
        bucket = _sent(values, imported)
        if bucket in corrected:
            others[bucket][values[2] != _SIMPLEFIN].append(values[0])
    pairs = [
        PossibleDoubleCount(
            day, amount, account_id, simplefin_id, file_id, frozenset(corrected_ids & {simplefin_id, file_id})
        )
        for (account_id, day, amount), found in corrected.items()
        for simplefin_id, file_id in _match(found, others[(account_id, day, amount)])
    ]
    return sorted(pairs, key=lambda pair: (-pair.day.toordinal(), pair.account_id, pair.simplefin_id))


def with_rows(principal, pairs):
    """[(pair, [(row, whether it was corrected)])] for one page of pairs, SimpleFIN's row first. One query.

    A pair is left out if one of its rows went since the pairs were read.
    """
    ids = {pk for pair in pairs for pk in (pair.simplefin_id, pair.file_id)}
    rows = (
        visible_rows(Transaction, principal)
        .filter(pk__in=ids, status=Transaction.Status.ACTIVE)
        .select_related("account", "import_batch")
        .in_bulk()
    )
    return [
        (pair, [(rows[pk], pk in pair.corrected_ids) for pk in (pair.simplefin_id, pair.file_id)])
        for pair in pairs
        if pair.simplefin_id in rows and pair.file_id in rows
    ]
