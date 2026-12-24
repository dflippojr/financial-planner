"""The day and amount a transaction was imported with, before any correction (#1031).

A correction rewrites `transaction_date` and `amount_minor`. Anything that asks
"is this the same bank transaction?" must compare what the source sent, or a
corrected row stops matching its other copy and the purchase counts twice. The
source's values are the first ones the append-only correction history replaced;
a field that was never corrected still holds them.

Needs only the models, so import, sync and link code can all use it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from django.db.models import F, Max, Min, OuterRef, Subquery
from django.db.models.functions import Coalesce

from finance.models import ImportBatch, Transaction, TransactionCorrectionHistory

_Field = TransactionCorrectionHistory.Field


@dataclass(frozen=True)
class ImportedValues:
    """The imported day and amount of each corrected row, by transaction id; other rows are absent."""

    days: dict[int, date] = field(default_factory=dict)
    amounts: dict[int, int] = field(default_factory=dict)

    def day(self, pk: int, current: date) -> date:
        return self.days.get(pk, current)

    def amount(self, pk: int, current: int) -> int:
        return self.amounts.get(pk, current)


def redated_transaction_ids():
    """The ids of all transactions with a corrected date, as a subquery."""
    return TransactionCorrectionHistory.objects.filter(field_name=_Field.TRANSACTION_DATE).values("transaction_id")


def with_imported_day(transactions):
    """Annotate `imported_day`, the day each of `transactions` was imported with, for use inside a query."""
    first_date_correction = TransactionCorrectionHistory.objects.filter(
        transaction_id=OuterRef("pk"), field_name=_Field.TRANSACTION_DATE
    ).order_by("recorded_at", "pk")
    return transactions.annotate(
        imported_day=Coalesce(Subquery(first_date_correction.values("previous_date")[:1]), F("transaction_date"))
    )


def imported_values(transactions) -> ImportedValues:
    """The imported values of the corrected rows among `transactions`, a queryset or list of ids. One query."""
    values = ImportedValues()
    history = (
        TransactionCorrectionHistory.objects.filter(
            transaction__in=transactions, field_name__in=(_Field.TRANSACTION_DATE, _Field.AMOUNT_MINOR)
        )
        # Newest first, so the first correction of each field is the one left standing.
        .order_by("-recorded_at", "-pk")
        .values_list("transaction_id", "field_name", "previous_date", "previous_amount_minor")
    )
    for pk, field_name, day, amount in history:
        if field_name == _Field.TRANSACTION_DATE:
            values.days[pk] = day
        else:
            values.amounts[pk] = amount
    return values


def imported_days(rows, *, outside: tuple[date, date] | None = None) -> tuple[date, date] | None:
    """The (earliest, latest) day the rows of queryset `rows` were imported with, or None when there are none.

    `outside` is an inclusive span of days to leave out. A manual entry has no
    other copy at a bank, so its current date is its day.
    """
    corrected = imported_values(rows.exclude(import_batch__source=ImportBatch.Source.MANUAL)).days
    current = rows.exclude(pk__in=corrected)
    if outside is not None:
        current = current.exclude(transaction_date__range=outside)
    bounds = current.aggregate(first=Min("transaction_date"), last=Max("transaction_date"))
    days = [day for day in corrected.values() if outside is None or not outside[0] <= day <= outside[1]]
    days += [day for day in bounds.values() if day is not None]
    return (min(days), max(days)) if days else None


def carry_corrected_amount(old: Transaction, new: Transaction) -> bool:
    """Put the member's corrected amount of `old` on `new`, the source's own copy of it, with its history.

    The history comes along, so `new` still shows who changed the amount and
    still matches by the amount it was imported with. Returns whether `new` changed.
    """
    if old.amount_minor == new.amount_minor:
        return False
    history = old.correction_history.filter(field_name=_Field.AMOUNT_MINOR).order_by("recorded_at", "pk")  # pyright: ignore[reportAttributeAccessIssue] - reverse accessor, not visible to pyright
    TransactionCorrectionHistory.objects.bulk_create([
        TransactionCorrectionHistory(
            transaction=new, actor_id=entry.actor_id, recorded_at=entry.recorded_at, field_name=entry.field_name,
            previous_amount_minor=entry.previous_amount_minor, new_amount_minor=entry.new_amount_minor,
            currency=entry.currency,
        )
        for entry in history
    ])
    new.amount_minor = old.amount_minor
    return True
