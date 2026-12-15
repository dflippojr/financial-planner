"""Whether a balance is older than expected for its source (#860).

Owner decision (2026-12-08): a SimpleFIN balance is stale when it is more than
7 days old; a manual balance, including an investment statement balance
entered or imported by hand, when it is more than 45 days old. A calculated
balance follows its anchor, the account's earliest SimpleFIN or manual balance
it is worked back from (finance/calculated_balances.py): it is stale exactly
when that anchor is stale under the anchor's own threshold.

Age is counted in whole days from the balance date to today, so a balance
exactly 7 (or 45) days old is still current. Staleness is only shown, as a
badge and a note: it never raises an alert or notification.
"""

from django.db.models import OuterRef, Subquery

from .balance_history import source_rank_expression
from .models import Account, BalanceSnapshot

STALE_AFTER_DAYS = {
    BalanceSnapshot.Source.SIMPLEFIN: 7,
    BalanceSnapshot.Source.MANUAL: 45,
}


def anchor_snapshots():
    """Every SimpleFIN or manual snapshot, the anchor candidate for its account first.

    The anchor is the earliest one; on one date, the one net worth would pick.
    """
    return (
        BalanceSnapshot.objects.exclude(source=BalanceSnapshot.Source.CALCULATED)
        .annotate(_source_rank=source_rank_expression())
        .order_by("snapshot_date", "-_source_rank", "-pk")
    )


def anchor_annotations(account_ref="pk"):
    """Annotations giving each account row its anchor's date and source, in the same query."""
    anchor = anchor_snapshots().filter(account_id=OuterRef(account_ref))
    return {
        "anchor_date": Subquery(anchor.values("snapshot_date")[:1]),
        "anchor_source": Subquery(anchor.values("source")[:1]),
    }


def anchors_for(account_ids):
    """{account id: (anchor source, anchor date)} for the accounts that have an anchor."""
    rows = Account.objects.filter(pk__in=list(account_ids)).annotate(**anchor_annotations()).values_list(
        "pk", "anchor_source", "anchor_date"
    )
    return {pk: (source, day) for pk, source, day in rows if day is not None}


def is_stale(source, snapshot_date, today, *, anchor_source=None, anchor_date=None):
    """Whether a balance from `snapshot_date` is stale on `today`.

    A calculated balance passes its anchor's source and date; with no anchor it
    is never flagged, since nothing can say how current it is (saved
    calculated rows are deleted once their anchor is gone).
    """
    if source == BalanceSnapshot.Source.CALCULATED:
        if anchor_source is None or anchor_date is None or anchor_source == BalanceSnapshot.Source.CALCULATED:
            return False
        return is_stale(anchor_source, anchor_date, today)
    threshold = STALE_AFTER_DAYS.get(source)
    if threshold is None:
        return False
    return (today - snapshot_date).days > threshold


def stale_count_label(count):
    """The note shown by a net worth figure, or "" when no included balance is stale."""
    if not count:
        return ""
    return f"Includes {count} stale balance{'' if count == 1 else 's'}"
