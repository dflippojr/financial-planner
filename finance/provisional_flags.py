"""Provisional file rows (#923): the "not matched" flag, read from the ledger, and settling rows no link will retire.

Needs only the models and imported_values, so list, filter, link and sharing code can use it
without importing the import and sync machinery in provisional_rows.
"""

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from finance.imported_values import redated_transaction_ids, with_imported_day
from finance.models import AccountLink, ImportBatch, Transaction


def later_simplefin_row_exists():
    """A condition on a provisional row: SimpleFIN sent a row for a later day on its account.

    A row a member redated counts by the day SimpleFIN sent (#1044). It gets its
    own Exists(), so the rows nobody redated still use the index on the date.
    """
    synced = Transaction.objects.filter(
        account_id=OuterRef("account_id"),
        status=Transaction.Status.ACTIVE,
        import_batch__source=ImportBatch.Source.SIMPLEFIN,
    )
    redated = with_imported_day(synced.filter(pk__in=redated_transaction_ids()))
    return Q(
        Exists(synced.filter(transaction_date__gt=OuterRef("provisional_day")).exclude(pk__in=redated_transaction_ids()))
    ) | Q(Exists(redated.filter(imported_day__gt=OuterRef("provisional_day"))))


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


def settle_provisional_rows(account, cutover):
    """Make the account's provisional rows dated before `cutover` permanent file rows, or all of them for None.

    A link saved with a later cut-over, or in balances mode, will never send
    those days, so the file's row is the only copy. check_cutover has already
    refused a later cut-over past any SimpleFIN row.
    """
    rows = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE, provisional_day__isnull=False)
    if cutover is not None:
        rows = rows.filter(provisional_day__lt=cutover)
    rows.update(provisional_day=None, needs_gap_confirmation=False, updated_at=timezone.now())


def settle_unlinked_accounts(account_ids):
    """Make provisional rows permanent on each account no transactions-mode link reaches any more.

    Nothing will retire them: an unlinked, re-pointed or disconnected account,
    or one whose link went with a sharing change, gets no more SimpleFIN rows,
    so the file's row is the only copy.
    """
    linked = set(
        AccountLink.objects.filter(mode=AccountLink.Mode.TRANSACTIONS).values_list("account_id", flat=True)
    )
    for account_id in sorted(set(account_ids) - linked):
        settle_provisional_rows(account_id, None)
