"""Provisional file rows (#923): the "not matched" flag, read from the ledger, and settling rows no link will retire.

Needs only the models and imported_values, so list, filter, link and sharing code can use it
without importing the import and sync machinery in provisional_rows.
"""

from django.db.models import Q, Value
from django.utils import timezone

from finance.imported_values import latest_imported_days
from finance.models import AccountLink, ImportBatch, Transaction


def _before_the_latest_simplefin_day():
    """A condition on a provisional row: SimpleFIN sent a row for a later day on its account.

    The latest day is worked out here, once for each account with provisional
    rows, and by the day SimpleFIN sent, not a member's corrected date (#1044).
    Each step is a query of its own, so PostgreSQL cannot repeat it for every row.
    """
    condition = Q(Value(False))
    accounts = list(
        Transaction.objects.filter(status=Transaction.Status.ACTIVE, provisional_day__isnull=False)
        .order_by().values_list("account_id", flat=True).distinct()
    )
    if not accounts:
        return condition
    synced = Transaction.objects.filter(
        account_id__in=accounts,
        status=Transaction.Status.ACTIVE,
        import_batch__source=ImportBatch.Source.SIMPLEFIN,
    )
    for account_id, day in latest_imported_days(synced).items():
        condition |= Q(account_id=account_id, provisional_day__lt=day)
    return condition


def overtaken_q():
    """Active provisional rows still unmatched after SimpleFIN sent a later row (decision 2).

    Gap rows are left out, confirmed or not: their own flag asks the member
    about exactly this, and a confirmed one has been checked.

    Reads the ledger when called, so build it for the query that uses it.
    """
    return Q(
        _before_the_latest_simplefin_day(),
        status=Transaction.Status.ACTIVE,
        provisional_day__isnull=False,
        needs_gap_confirmation=False,
        gap_confirmed_at__isnull=True,
    )


def settle_provisional_rows(account, cutover):
    """Make the account's provisional rows dated before `cutover` permanent file rows, or all of them for None.

    A link saved with a later cut-over, or in balances mode, will never send
    those days, so the file's row is the only copy. check_cutover has already
    refused a later cut-over past any row this link supplied.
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
