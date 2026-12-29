"""Corrections to a transaction's date, description and amount.

The transaction edit view locks the rows and then calls correct_transaction.
The form only validates input; it never writes.
"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction as database_transaction
from django.utils import timezone

from .calculated_balances import refresh_calculated_balances
from .models import RefundLink, Transaction, TransactionCorrectionHistory
from .splits import SPLIT_AMOUNT_ERROR


REFUND_AMOUNT_ERROR = "Unlink the refund before changing an amount to an incompatible sign or zero."


def _correction_history_rows(transaction, actor, recorded_at, new_date, new_description, new_amount_minor):
    rows = []
    if new_date != transaction.transaction_date:
        rows.append(
            TransactionCorrectionHistory(
                transaction=transaction,
                actor=actor,
                recorded_at=recorded_at,
                field_name=TransactionCorrectionHistory.Field.TRANSACTION_DATE,
                previous_date=transaction.transaction_date,
                new_date=new_date,
            )
        )
    if new_description != transaction.description:
        rows.append(
            TransactionCorrectionHistory(
                transaction=transaction,
                actor=actor,
                recorded_at=recorded_at,
                field_name=TransactionCorrectionHistory.Field.DESCRIPTION,
                previous_description=transaction.description,
                new_description=new_description,
            )
        )
    if new_amount_minor != transaction.amount_minor:
        rows.append(
            TransactionCorrectionHistory(
                transaction=transaction,
                actor=actor,
                recorded_at=recorded_at,
                field_name=TransactionCorrectionHistory.Field.AMOUNT_MINOR,
                previous_amount_minor=transaction.amount_minor,
                new_amount_minor=new_amount_minor,
                currency=transaction.currency,
            )
        )
    return rows


def correction_page_values(transaction):
    """What the correction form of the transaction's page shows."""
    return {
        "transaction_date": transaction.transaction_date,
        "description": transaction.description,
        "amount": Decimal(transaction.amount_minor) / 100,
    }


@database_transaction.atomic
def correct_transaction(actor, transaction, cleaned_data):
    """Apply a validated correction; the caller holds the account and transaction locks.

    cleaned_data is TransactionCorrectionForm.cleaned_data. Raises ValidationError
    for a split's amount, an incompatible linked-refund amount, or an amount that
    takes a calculated balance too far; nothing is stored then, also when the
    caller's own transaction goes on. Returns the transaction unchanged when
    nothing differs.
    """
    new_date = cleaned_data["transaction_date"]
    new_description = cleaned_data["description"]
    new_amount_minor = int(cleaned_data["amount"] * 100)
    recorded_at = timezone.now()
    history_rows = _correction_history_rows(
        transaction,
        actor,
        recorded_at,
        new_date,
        new_description,
        new_amount_minor,
    )
    if not history_rows:
        return transaction
    if (
        transaction.category_source == Transaction.CategorySource.SPLIT
        and new_amount_minor != transaction.amount_minor
    ):
        raise ValidationError(SPLIT_AMOUNT_ERROR)
    # Link creation takes this transaction's lock too. Check all links, even
    # when the actor cannot see the counterpart, without reading its fields.
    if new_amount_minor != transaction.amount_minor and (
        (new_amount_minor >= 0 and RefundLink.objects.filter(original=transaction).exists())
        or (new_amount_minor <= 0 and RefundLink.objects.filter(refund=transaction).exists())
    ):
        raise ValidationError(REFUND_AMOUNT_ERROR)
    transaction.transaction_date = new_date
    transaction.description = new_description
    transaction.amount_minor = new_amount_minor
    transaction.save(update_fields=("transaction_date", "description", "amount_minor", "updated_at"))
    TransactionCorrectionHistory.objects.bulk_create(history_rows)
    refresh_calculated_balances(actor, transaction.account_id, refuse_too_large=True)
    return transaction
