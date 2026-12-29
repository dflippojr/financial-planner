"""Rows an account keeps from an earlier SimpleFIN id (#837).

When a bank reconnects in SimpleFIN Bridge, its accounts can get new ids. The
member unlinks the old id and links the new one to the same account, whose rows
from the old id stay. The new id sends its own transaction ids, so those cannot
tell which rows the old id already supplied. What the bank sent can: the day,
the amount and the description, where each stored row stands for one row of the
feed (the multiplicity rule file imports use), so two equal purchases still
both count.

A row belongs to an earlier id when its batch names another remote account id
than the one asked about; a batch from before ids were stored counts as one.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from finance.imported_values import imported_days, imported_values
from finance.models import ImportBatch, Transaction
from finance.simplefin_file_days import FILE_IMPORT_SOURCES


def simplefin_rows(account):
    return Transaction.objects.filter(
        account=account, status=Transaction.Status.ACTIVE, import_batch__source=ImportBatch.Source.SIMPLEFIN
    )


def earlier_id_rows(account, simplefin_account_id):
    """The account's active SimpleFIN rows that `simplefin_account_id` did not supply."""
    return simplefin_rows(account).exclude(import_batch__simplefin_account_id=simplefin_account_id)


def sent_key(fingerprint, day, original_fields):
    """What identifies a SimpleFIN row under any remote id: the day, amount and description the bank sent.

    The fingerprint holds exactly these and no correction changes it. A
    converted row (#441) compares the amount in its own currency instead: the
    rate for its day may be published after the row first synced.
    """
    fx = original_fields.get("fx")
    if not fx:
        return fingerprint
    return day, fx["currency"], Decimal(original_fields["amount"]), original_fields["description"]


def earlier_id_counts(account, simplefin_account_id) -> Counter:
    """How many rows of earlier ids stand for each `sent_key`."""
    rows = earlier_id_rows(account, simplefin_account_id)
    imported = imported_values(rows)
    return Counter(
        sent_key(fingerprint, imported.day(pk, day), original_fields)
        for pk, fingerprint, day, original_fields in rows.values_list(
            "pk", "fingerprint", "transaction_date", "original_fields"
        ).iterator()
    )


@dataclass(frozen=True)
class Overlap:
    """The rows of earlier ids a cut-over would make SimpleFIN send again."""

    account_name: str
    count: int
    first: date
    last: date
    # The first cut-over that reads none of them again, or None when the id's own rows rule it out (#671).
    day_after: date | None


def overlap_with_earlier_ids(account, simplefin_account_id, cutover: date) -> Overlap | None:
    """The rows of earlier ids on or after `cutover`, by the day SimpleFIN sent, or None when there are none."""
    rows = earlier_id_rows(account, simplefin_account_id)
    imported = imported_values(rows)
    days = [imported.day(pk, day) for pk, day in rows.values_list("pk", "transaction_date")]
    again = [day for day in days if day >= cutover]
    if not again:
        return None
    day_after = max(again) + timedelta(days=1)
    own = imported_days(simplefin_rows(account).filter(import_batch__simplefin_account_id=simplefin_account_id))
    if own is not None and own[0] < day_after:
        day_after = None
    return Overlap(account.name, len(again), min(again), max(again), day_after)


def unread_days(account_id, simplefin_account_id, start: date) -> tuple[date, date] | None:
    """The days before `start` on which an earlier id may have missed a purchase, first and last, or None (#1118).

    The last day it sent a row for may have gone on after its final sync, and
    nothing reads that day again. A file import that covers the days up to
    `start` and goes past that day holds what posted then.
    """
    days = imported_days(earlier_id_rows(account_id, simplefin_account_id))
    if days is None or days[1] >= start:
        return None
    first, last = days[1], start - timedelta(days=1)
    covered = ImportBatch.objects.filter(
        account=account_id, status=ImportBatch.Status.ACTIVE, archived_at__isnull=True,
        source__in=FILE_IMPORT_SOURCES, date_range_start__lte=first, date_range_end__gte=last,
        date_range_end__gt=first,
    )
    return None if covered.exists() else (first, last)


class EarlierIdOverlaps(Exception):
    """Links not saved yet because their cut-overs read rows of earlier ids again; `overlaps` is by SimpleFIN account id."""

    def __init__(self, overlaps: dict[str, Overlap]):
        super().__init__("A cut-over date reads transactions of an earlier SimpleFIN link again.")
        self.overlaps = overlaps


def rows_a_file_repeats(account, link) -> tuple[Counter, dict]:
    """The SimpleFIN rows a file import has to match itself: no link sends them again.

    With a transactions-mode link, the rows of earlier ids dated before its
    cut-over. Without one (`link` is None), every row an earlier link left (#1116).

    They come twice over: counted by fingerprint, so the import can leave them
    out of its own fingerprint match, and as (id, description) by the (day,
    amount) SimpleFIN sent, which is how a file row meets a SimpleFIN row after
    the cut-over as well (provisional_rows.rows_simplefin_sent), since the
    bank's file describes a transaction differently.
    """
    rows = simplefin_rows(account) if link is None else earlier_id_rows(account, link.simplefin_account_id)
    imported = imported_values(rows)
    fingerprints, sent = Counter(), defaultdict(list)
    for pk, fingerprint, current_day, amount, description in rows.values_list(
        "pk", "fingerprint", "transaction_date", "amount_minor", "description"
    ):
        day = imported.day(pk, current_day)
        if link is None or day < link.cutover_date:
            fingerprints[fingerprint] += 1
            sent[(day, imported.amount(pk, amount))].append((pk, imported.description(pk, description)))
    return fingerprints, sent
