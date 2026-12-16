"""The "not matched" flag on provisional file rows (#923), read from the ledger, never stored.

Kept apart from provisional_rows so list and filter code can read it without
importing the import and sync machinery.
"""

from django.db.models import Exists, OuterRef, Q

from finance.models import ImportBatch, Transaction


def later_simplefin_row_exists():
    """An Exists() over a provisional row: SimpleFIN sent a later-dated row on its account."""
    return Exists(
        Transaction.objects.filter(
            account_id=OuterRef("account_id"),
            status=Transaction.Status.ACTIVE,
            import_batch__source=ImportBatch.Source.SIMPLEFIN,
            transaction_date__gt=OuterRef("provisional_day"),
        )
    )


def overtaken_q():
    """Active provisional rows still unmatched after SimpleFIN sent a later row (decision 2).

    Gap rows are left out, confirmed or not: their own flag asks the member
    about exactly this, and a confirmed one has been checked.
    """
    return Q(
        later_simplefin_row_exists(),
        status=Transaction.Status.ACTIVE,
        provisional_day__isnull=False,
        needs_gap_confirmation=False,
        gap_confirmed_at__isnull=True,
    )
