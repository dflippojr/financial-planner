"""The day, amount and description a transaction was imported with, before any correction (#1031).

A correction rewrites `transaction_date`, `amount_minor` and `description`.
Anything that asks "is this the same bank transaction?" must compare what the
source sent, or a corrected row stops matching its other copy and the purchase
counts twice. The source's values are the first ones the append-only correction
history replaced; a field that was never corrected still holds them.

Needs only the models, so import, sync and link code can all use it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from django.db.models import Max, Min

from finance.models import ImportBatch, Transaction, TransactionCorrectionHistory

_Field = TransactionCorrectionHistory.Field


@dataclass(frozen=True)
class ImportedValues:
    """The imported day, amount and description of each corrected row, by transaction id; other rows are absent."""

    days: dict[int, date] = field(default_factory=dict)
    amounts: dict[int, int] = field(default_factory=dict)
    descriptions: dict[int, str] = field(default_factory=dict)

    def day(self, pk: int, current: date) -> date:
        return self.days.get(pk, current)

    def amount(self, pk: int, current: int) -> int:
        return self.amounts.get(pk, current)

    def description(self, pk: int, current: str) -> str:
        return self.descriptions.get(pk, current)


def imported_values(transactions) -> ImportedValues:
    """The imported values of the corrected rows among `transactions`, a queryset or list of ids. One query."""
    values = ImportedValues()
    history = (
        TransactionCorrectionHistory.objects.filter(
            transaction__in=transactions,
            field_name__in=(_Field.TRANSACTION_DATE, _Field.AMOUNT_MINOR, _Field.DESCRIPTION),
        )
        # Newest first, so the first correction of each field is the one left standing.
        .order_by("-recorded_at", "-pk")
        .values_list("transaction_id", "field_name", "previous_date", "previous_amount_minor", "previous_description")
    )
    for pk, field_name, day, amount, description in history:
        if field_name == _Field.TRANSACTION_DATE:
            values.days[pk] = day
        elif field_name == _Field.AMOUNT_MINOR:
            values.amounts[pk] = amount
        else:
            values.descriptions[pk] = description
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


def latest_imported_days(rows) -> dict[int, date]:
    """The latest day the rows of queryset `rows` were imported with, by account id.

    At most three queries, however many rows there are. The date corrections are
    read first and on their own: inside a query over `rows`, PostgreSQL may look
    up the history of every row, corrected or not (#1044).
    """
    first_days = dict(
        TransactionCorrectionHistory.objects.filter(field_name=_Field.TRANSACTION_DATE)
        # Newest first, as in imported_values, so the first correction is the one left standing.
        .order_by("-recorded_at", "-pk")
        .values_list("transaction_id", "previous_date")
    )
    latest = dict(
        rows.exclude(pk__in=first_days).order_by().values_list("account_id").annotate(day=Max("transaction_date"))
    )
    for pk, account_id in rows.filter(pk__in=first_days).values_list("pk", "account_id"):
        latest[account_id] = max(latest.get(account_id, date.min), first_days[pk])
    return latest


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
