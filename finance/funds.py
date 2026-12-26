"""Read helpers for sinking funds (#670): a savings goal holding a share of one account.

A share goal's current amount is the sum of its counted `FundEntry` rows. An
account's unassigned money is its balance minus every matching fund's assigned
amount. A fund matches its account only while their scopes agree: a household
fund in an account of the same household, or a private fund in its owner's own
private account. A private fund therefore never sits in an account another
member can see, so no member can see or work out another member's private
funds. A fund whose account later changed scope stops counting toward that
account and takes no new money until it is moved or its scope changes.
"""

from datetime import date, timedelta

from django.db.models import Sum

from .access import visible_rows
from .models import Account, BalanceSnapshot, FundEntry, PlannedItem, SavingsGoal, Transaction
from .balance_history import source_rank_expression
from .net_worth import signed_balance_minor
from .projection import occurrence_dates

# Cash accounts that can be split into funds.
SHARE_ACCOUNT_TYPES = (Account.Type.CHECKING, Account.Type.SAVINGS)
# Far enough ahead to find the next occurrence of any cadence (annual is the longest).
_NEXT_OCCURRENCE_DAYS = 400


def fund_matches_account(goal, account):
    """True when a share goal may hold money in `account` (same scope, same owner or household)."""
    if account is None:
        return False
    if goal.scope != account.scope:
        return False
    if goal.scope == SavingsGoal.Scope.HOUSEHOLD:
        return goal.household_id is not None and goal.household_id == account.household_id
    return goal.owner_id == account.owner_id


def latest_signed_balance(account, *, as_of):
    """The balance Net worth shows for `account` on `as_of`, or (None, None) without a snapshot.

    Same precedence as Accounts, Net worth and goal progress: the latest date on
    or before as_of, then SimpleFIN over manual over calculated.
    """
    snapshot = (
        BalanceSnapshot.objects.filter(account_id=account.pk, snapshot_date__lte=as_of)
        .annotate(_source_rank=source_rank_expression())
        .order_by("-snapshot_date", "-_source_rank", "-pk")
        .first()
    )
    if snapshot is None:
        return None, None
    return signed_balance_minor(account.account_type, snapshot.source, snapshot.amount_minor), snapshot.snapshot_date


def assigned_minor(goal, *, as_of=None):
    """A share goal's assigned amount: the sum of its counted fund entries, through `as_of` when given.

    `as_of` is for showing a past day (#1072). A change to a fund's money
    always reads every entry.
    """
    entries = FundEntry.objects.filter(goal_id=goal.pk).filter(FundEntry.counted_filter())
    if as_of is not None:
        entries = entries.filter(entry_date__lte=as_of)
    return entries.aggregate(total=Sum("amount_minor"))["total"] or 0


def assigned_by_goal(goal_ids):
    """{goal id: assigned minor} for each id, 0 for a goal without entries."""
    ids = list(goal_ids)
    totals = dict.fromkeys(ids, 0)
    rows = (
        FundEntry.objects.filter(goal_id__in=ids)
        .filter(FundEntry.counted_filter())
        .values("goal_id")
        .annotate(total=Sum("amount_minor"))
        .values_list("goal_id", "total")
    )
    for goal_id, total in rows:
        totals[goal_id] = total or 0
    return totals


def matching_funds(account):
    """Every share goal that counts toward `account`, whatever its status, oldest first.

    Archived and completed funds still hold their money until it is released.
    """
    goals = SavingsGoal.objects.filter(share_of_account=True, linked_account_id=account.pk, scope=account.scope)
    if account.scope == Account.Scope.HOUSEHOLD:
        goals = goals.filter(household_id=account.household_id)
    else:
        goals = goals.filter(owner_id=account.owner_id)
    return goals.order_by("pk")


def linked_item(goal):
    """The planned expense a share goal funds, while the link is still consistent.

    The item must be an enabled expense in the goal's own scope (the same
    household, or the goal owner's private items). Anything else, for example an
    item its owner later took private, is ignored rather than shown or matched.
    """
    if not goal.share_of_account or goal.funds_planned_item_id is None:
        return None
    item = goal.funds_planned_item
    if item is None or not item.enabled or item.kind != PlannedItem.Kind.EXPENSE:
        return None
    if item.scope != goal.scope:
        return None
    if goal.scope == SavingsGoal.Scope.HOUSEHOLD:
        if item.household_id is None or item.household_id != goal.household_id:
            return None
    elif item.owner_id != goal.owner_id:
        return None
    return item


def occurrence_tolerance_days(cadence):
    """Days either side of an occurrence a payment may post: the recurring cadence tolerance.

    A one-time item takes the annual tolerance.
    """
    from .recurring_services import cadence_tolerance_days

    if cadence == PlannedItem.Cadence.ONE_TIME:
        cadence = PlannedItem.Cadence.ANNUAL
    return cadence_tolerance_days(cadence)


def paid_occurrences(goal, item, *, since=None):
    """{occurrence date: transaction id} of the item's occurrences that are paid, as this fund sees it.

    Those that hold a counted draw-down (its transaction id is None once that
    transaction is deleted), and those that a payment from before the link
    settles (#1090), which draws nothing. `since` leaves out older occurrences
    of the second kind.
    """
    from .fund_draw_downs import payments_before_link

    drawn = dict(
        FundEntry.objects.filter(goal_id=goal.pk, planned_item_id=item.pk, kind=FundEntry.Kind.DRAW_DOWN)
        .filter(FundEntry.counted_filter())
        .values_list("occurrence_date", "transaction_id")
    )
    return payments_before_link(goal, item, since=since, taken=drawn) | drawn


def visible_payments(principal, due_by_item):
    """{planned item id: transaction id} of the due dates whose fund knows their payment (#1090).

    `due_by_item` is {item id: occurrence date}. Read as Savings goals reads
    it, from the fund linked to the item now, whatever its status. A payment on
    an account the viewer cannot see, or whose transaction was deleted, is left
    out, so nobody learns of it here.
    """
    goals = visible_rows(SavingsGoal, principal).filter(
        share_of_account=True, funds_planned_item__in=list(due_by_item)
    )
    paid = {}
    for goal in goals.select_related("owner", "funds_planned_item__replaces_series").order_by("pk"):
        item = linked_item(goal)
        if item is not None:
            due = due_by_item[item.pk]
            paid[item.pk] = paid_occurrences(goal, item, since=due).get(due)
    visible = set(visible_rows(Transaction, principal).filter(pk__in=paid.values()).values_list("pk", flat=True))
    return {item_id: txn_id for item_id, txn_id in paid.items() if txn_id in visible}


def next_occurrence(item, on_or_after, *, skip=()):
    """The planned item's first occurrence on or after a date, leaving out `skip`, or None.

    The search runs a year past the later of the date and the item's start, so an
    item that starts years from now is still found, bounded by the calendar maximum.
    """
    window_start = max(on_or_after, item.start_date)
    search_days = min(_NEXT_OCCURRENCE_DAYS, (date.max - window_start).days)
    hits = occurrence_dates(
        item.start_date,
        item.end_date,
        item.cadence,
        on_or_after,
        window_start + timedelta(days=search_days),
    )
    return next((hit for hit in hits if hit not in skip), None)


def fund_due_date(goal, today, *, drawn=None, overdue=True):
    """When a share goal's money is needed: the linked item's next unpaid occurrence, else its target date.

    An occurrence that is already paid (`paid_occurrences`: a counted
    draw-down, even one that posted a few days early, or a payment from before
    the link) no longer counts, so the date rolls forward after each payment.
    An unpaid occurrence that is overdue stays due while its payment can still
    post and draw the fund down (the cadence tolerance after it), so the date
    never rolls past a payment that is merely late; once that window closes the
    occurrence can no longer draw this fund. `overdue=False` looks only from `today` on, for a projected month whose earlier occurrences
    the projection already paid. An item with no unpaid occurrence left gives no
    date: its stored target date is the paid occurrence's. `drawn` is those
    dates when the caller already has them.
    """
    item = linked_item(goal)
    if item is not None:
        start = _unpaid_window_start(goal, item, today) if overdue else today
        if drawn is None:
            drawn = paid_occurrences(goal, item, since=start)
        return next_occurrence(item, start, skip=drawn)
    return goal.target_date


def _unpaid_window_start(goal, item, today):
    """The earliest occurrence that may still draw this fund down: within the posting tolerance before today.

    Never earlier than the tolerance before the link, since an older occurrence
    cannot draw a fund linked after it.
    """
    tolerance = timedelta(days=occurrence_tolerance_days(item.cadence))
    start = today - tolerance
    if goal.planned_item_linked_on is not None:
        start = max(start, goal.planned_item_linked_on - tolerance)
    return start


def open_funds(principal, *, scope=""):
    """Active, unfinished funds the viewer can see whose account they can see and that still match it."""
    accounts = visible_rows(Account, principal).filter(status=Account.Status.ACTIVE, archived_at__isnull=True)
    goals = visible_rows(SavingsGoal, principal).filter(
        share_of_account=True,
        status=SavingsGoal.Status.ACTIVE,
        completed_at__isnull=True,
        linked_account__in=accounts,
    )
    if scope:
        goals = goals.filter(scope=scope)
    goals = goals.select_related("linked_account", "funds_planned_item").order_by("pk")
    return [goal for goal in goals if fund_matches_account(goal, goal.linked_account)]
