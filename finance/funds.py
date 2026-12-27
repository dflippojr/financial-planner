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

from collections import namedtuple
from datetime import date, timedelta

from django.db.models import Exists, OuterRef, Q, Sum

from .access import visible_rows
from .ledger_counting import exclusion_exists_for, marked_pair_leg
from .models import Account, BalanceSnapshot, FundEntry, Membership, PlannedItem, SavingsGoal, Transaction
from .balance_history import source_rank_expression
from .net_worth import signed_balance_minor
from .projection import occurrence_dates
from .recurring_services import cadence_tolerance_days, in_confirmed_amount_band, letters_key, merchant_key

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
    if cadence == PlannedItem.Cadence.ONE_TIME:
        cadence = PlannedItem.Cadence.ANNUAL
    return cadence_tolerance_days(cadence)


def fund_reader(goal):
    """The member whose view judges transfer pairs, and whether only household legs count."""
    if goal.scope == SavingsGoal.Scope.HOUSEHOLD:
        membership = (
            Membership.objects.filter(household_id=goal.household_id, ended_at__isnull=True, person__isnull=False)
            .select_related("person")
            .order_by("joined_at", "pk")
            .first()
        )
        return (membership.person if membership else None), True
    return goal.owner, False


def paid_by_transfer(principal):
    """Which fund entries have a payment that is half of a marked transfer, so it paid no bill (#1111).

    For the funds that `principal` can see. Each fund is judged as its reader
    sees it, so the answer is the same for every viewer: a household fund by
    pairs with both halves in household accounts, a private one by pairs its
    owner can see.
    """
    visible = visible_rows(Transaction, principal)
    household = visible.filter(account__scope=Account.Scope.HOUSEHOLD)
    return Q(goal__scope=SavingsGoal.Scope.HOUSEHOLD) & Q(
        marked_pair_leg(household.values("pk"), leg="transaction_id")
    ) | Q(goal__scope=SavingsGoal.Scope.PRIVATE) & Q(marked_pair_leg(visible.values("pk"), leg="transaction_id"))


def _half_of_transfer(goal):
    """`paid_by_transfer` for the entries of one fund, without looking up its reader."""
    if goal.scope == SavingsGoal.Scope.HOUSEHOLD:
        rows = Transaction.objects.filter(
            account__scope=Account.Scope.HOUSEHOLD, account__household_id=goal.household_id
        )
    else:
        rows = visible_rows(Transaction, goal.owner)
    return marked_pair_leg(rows.values("pk"), leg="transaction_id")


def transfer_draw_downs(goal):
    """The fund's counted draw-downs whose payment is half of a transfer: their money still has to go back (#1111)."""
    return FundEntry.objects.filter(
        FundEntry.counted_filter(), _half_of_transfer(goal), goal_id=goal.pk, kind=FundEntry.Kind.DRAW_DOWN
    )


def funds_with_transfers(*, transaction_ids=None, put_back=False):
    """The funds that hold a counted draw-down whose payment is in a marked pair, whoever sees that pair (#1111).

    With `put_back` also those with one that may have to be drawn down again.
    Whatever the fund's status and link: `transfer_draw_downs` and
    `put_back_draw_downs` then decide for each fund.
    """
    entries = FundEntry.objects.filter(kind=FundEntry.Kind.DRAW_DOWN, transaction__status=Transaction.Status.ACTIVE)
    if transaction_ids is not None:
        entries = entries.filter(transaction__in=transaction_ids)
    wanted = Q(undone_at__isnull=True) & Q(marked_pair_leg(Transaction.objects.values("pk"), leg="transaction_id"))
    if put_back:
        wanted |= Q(by_app=True)
    return SavingsGoal.objects.filter(
        share_of_account=True, pk__in=entries.filter(wanted).values("goal_id")
    ).order_by("pk")


def put_back_draw_downs(goal):
    """The draw-downs that the app undid and that keep their payment, to count again when it is no transfer (#1111).

    One whose payment the app let go has no transaction, and never counts again.
    """
    return FundEntry.objects.filter(
        goal_id=goal.pk, kind=FundEntry.Kind.DRAW_DOWN, by_app=True, transaction__isnull=False
    )


def held_up_draw_downs(goal):
    """[(draw-down, the later one that holds its date)] for payments that count again but do not have their date back.

    The next pass gives it back, unless the account has no room for what is left over (#1111).
    """
    reader, household_only = fund_reader(goal)
    if reader is None:
        return []
    entries = list(
        put_back_draw_downs(goal)
        .filter(planned_item__isnull=False, transaction__in=countable_outflows(goal, reader, household_only))
        .select_related("transaction__account")
    )
    if not entries:
        return []
    holders = {
        (row.planned_item_id, row.occurrence_date): row  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
        for row in FundEntry.objects.filter(
            FundEntry.counted_filter(), ~_half_of_transfer(goal), goal_id=goal.pk, kind=FundEntry.Kind.DRAW_DOWN,
            transaction__isnull=False,
        )
    }
    found = [(entry, holders.get((entry.planned_item_id, entry.occurrence_date))) for entry in entries]  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    return [(entry, holder) for entry, holder in found if holder is not None and holder.pk > entry.pk]


def left_over(held, holder, amount):
    """What stays in a fund that holds `held` when a payment of `amount` takes the date of the draw-down `holder`."""
    returned = -holder.amount_minor
    return returned - min(amount, max(held, 0) + returned)


def countable_outflows(goal, reader, household_only):
    """The outflows the fund may read that count as spending for it."""
    if household_only:
        accounts = Account.objects.filter(scope=Account.Scope.HOUSEHOLD, household_id=goal.household_id)
    else:
        accounts = visible_rows(Account, reader)
    return (
        Transaction.objects.filter(
            account__in=accounts,
            status=Transaction.Status.ACTIVE,
            kind=Transaction.Kind.CASH_FLOW,
            account__status=Account.Status.ACTIVE,
            account__archived_at__isnull=True,
            amount_minor__lt=0,
        )
        .annotate(_excluded=exclusion_exists_for(reader, household_only=household_only))
        .filter(_excluded=False)
    )


def candidate_transactions(goal, item, reader, household_only):
    """Outflows the fund may read that can still pay this item.

    One that a fund recorded pays nothing else, and draws no second fund down.
    One from before this fund's link draws nothing, so only the funds of its
    scope count there (`_scope_funds`): a household's bill must not show that a
    private fund recorded the payment. A counted recording for this very item
    leaves it in, for a fund linked to the item later; an undone one does not,
    since a member said that it is not this bill's payment.
    """
    recorded = FundEntry.objects.filter(transaction_id=OuterRef("pk"))
    elsewhere = recorded.filter(goal__in=_scope_funds(goal, reader)).exclude(
        planned_item_id=item.pk, undone_at__isnull=True
    )
    return (
        countable_outflows(goal, reader, household_only)
        .exclude(Q(transaction_date__gte=goal.planned_item_linked_on) & Exists(recorded))
        .exclude(Q(transaction_date__lt=goal.planned_item_linked_on) & Exists(elsewhere))
    )


def identity_matches(item, txn, *, name_letters, series_key):
    if item.category_id is not None and txn.category_id == item.category_id:
        return True
    if series_key and merchant_key(txn.description) == series_key:
        return True
    return bool(name_letters) and f" {name_letters} " in f" {letters_key(txn.description)} "


# One payment that could pay one date of a fund's bill. `rank` orders the claims, the best first.
_Claim = namedtuple("_Claim", "rank scope goal_id occurrence txn draws")


def _scope_funds(goal, reader):
    """The funds that share payments with this one (#1090).

    A household fund looks at its household's funds only, so no member can tell
    from it that another member has a private fund. A private fund looks at
    everything its owner can see.
    """
    if goal.scope == SavingsGoal.Scope.HOUSEHOLD:
        return SavingsGoal.objects.filter(scope=SavingsGoal.Scope.HOUSEHOLD, household_id=goal.household_id)
    return visible_rows(SavingsGoal, reader)


def _is_open(goal):
    """Whether the fund is one of `open_funds`, whoever looks."""
    account = goal.linked_account
    return (
        goal.status == SavingsGoal.Status.ACTIVE
        and goal.completed_at is None
        and account is not None
        and account.status == Account.Status.ACTIVE
        and account.archived_at is None
        and fund_matches_account(goal, account)
    )


def _paying_draw_downs(goal, item):
    """The counted draw-downs that paid a date of the item: a half of a transfer paid none (#1111).

    The one rule for "which draw-down pays a date". Reads across funds use its
    other form, `paid_by_transfer`. Sums of a fund's money do not: a transfer
    that waits for room paid nothing but its money is still out.
    """
    return FundEntry.objects.filter(
        FundEntry.counted_filter(), ~_half_of_transfer(goal),
        goal_id=goal.pk, planned_item_id=item.pk, kind=FundEntry.Kind.DRAW_DOWN,
    )


def _claims(goal, item, first, last, until):
    """The fund's claims: each unpaid date of its item with each payment that fits it.

    A payment fits within the posting tolerance of the date and the amount
    band, with a sign of identity. Only dates that a payment dated `first` to
    `last` can pay are looked at, none more than the tolerance before the link,
    and no payment after `until`. One dated on or after the link draws the fund
    down; an earlier one only settles the date, for an open fund.
    """
    linked_on = goal.planned_item_linked_on
    reader, household_only = fund_reader(goal)
    if reader is None:
        return []
    days = occurrence_tolerance_days(item.cadence)
    tolerance = timedelta(days=days)
    drawn = set(_paying_draw_downs(goal, item).values_list("occurrence_date", flat=True))
    occurrences = [
        hit
        for hit in occurrence_dates(
            item.start_date, item.end_date, item.cadence, max(first, linked_on) - tolerance, last + tolerance
        )
        if hit not in drawn
    ]
    if not occurrences:
        return []
    earliest = occurrences[0] - tolerance
    rows = candidate_transactions(goal, item, reader, household_only).filter(
        transaction_date__gte=earliest if _is_open(goal) else max(earliest, linked_on),
        transaction_date__lte=min(occurrences[-1] + tolerance, until or date.max),
    )
    name_letters = letters_key(item.name)
    series_key = item.replaces_series.merchant_key if item.replaces_series_id and item.replaces_series else ""
    rows = [
        txn for txn in rows
        if in_confirmed_amount_band(item.amount_minor, txn.amount_minor)
        and identity_matches(item, txn, name_letters=name_letters, series_key=series_key)
    ]
    # Another fund's draw-down for this item. It paid the date it was recorded for, while the item still has that date.
    recorded = dict(
        FundEntry.objects.filter(transaction__in=rows, planned_item=item).values_list(
            "transaction_id", "occurrence_date")
    ) if rows else {}
    claims = []
    for txn in rows:
        paid = recorded.get(txn.pk)
        if paid and not occurrence_dates(item.start_date, item.end_date, item.cadence, paid, paid):
            paid = None
        for occurrence in occurrences:
            distance = abs((txn.transaction_date - occurrence).days)
            if distance > days or (paid and paid != occurrence):
                continue
            rank = (
                txn.pk not in recorded, distance, abs(abs(txn.amount_minor) - item.amount_minor),
                txn.transaction_date, txn.pk, linked_on, occurrence, item.pk,
            )
            claims.append(_Claim(rank, goal.scope, goal.pk, occurrence, txn, txn.transaction_date >= linked_on))
    return claims


def _claims_in_reach(goal, reader, own, until):
    """`own` and every claim of the scope's funds that can change who gets those payments."""
    funds = [
        (fund, linked_item(fund))
        for fund in _scope_funds(goal, reader).filter(
            share_of_account=True, status=SavingsGoal.Status.ACTIVE, funds_planned_item__isnull=False,
            planned_item_linked_on__isnull=False,
        ).select_related("owner", "linked_account", "funds_planned_item__replaces_series")
    ]
    claims, reach = own, None
    while True:
        # A claim on a further payment can reach further claims, so look again until nothing is added.
        dates = [claim.txn.transaction_date for claim in claims]
        if reach == (min(dates), max(dates)):
            return claims
        reach = (min(dates), max(dates))
        claims = [claim for fund, item in funds if item is not None for claim in _claims(fund, item, *reach, until)]


def _share_out(claims):
    """Give each payment to one date and each date one payment, best claim first: (the claims that win, the payments used).

    A date whose payment has yet to draw its fund down is also settled by one
    from before the link that nothing else took.
    """
    won = {}
    used = set()
    for claim in claims:
        if (claim.goal_id, claim.occurrence) not in won and claim.txn.pk not in used:
            won[claim.goal_id, claim.occurrence] = [claim]
            used.add(claim.txn.pk)
    for claim in claims:
        winners = won.get((claim.goal_id, claim.occurrence), [])
        if not claim.draws and claim.txn.pk not in used and len(winners) == 1 and winners[0].draws:
            winners.append(claim)
            used.add(claim.txn.pk)
    return [claim for winners in won.values() for claim in winners], used


def matched_payments(goal, item, *, until=None):
    """(payments that settle a date, payments to draw the fund down for), each {occurrence date: transaction} (#1090).

    One rule for every payment that no fund has recorded yet: it pays at most
    one date of one bill, and a date takes one payment. The claims of all
    active funds of the scope are taken best first: the nearest day, then the
    nearest amount. So neither the order of the funds nor the page that asks
    changes the result. The household's bills come before private ones, which
    can only see them, and a payment that a fund recorded for the item before
    others.

    A payment from before the link settles its date and draws nothing. It can be
    the charge of another bill of the same merchant, so one that fits better
    draws the fund down later; until it is recorded, the earlier one still
    settles the date, unless another bill took it.
    """
    linked_on = goal.planned_item_linked_on
    if linked_on is None or goal.status != SavingsGoal.Status.ACTIVE:
        return {}, {}
    # A page only needs what is settled, which lies around the link.
    own = _claims(goal, item, linked_on, until or linked_on - timedelta(days=1), until)
    if not own or (until is None and all(claim.draws for claim in own)):
        return {}, {}
    claims = sorted(_claims_in_reach(goal, fund_reader(goal)[0], own, until))
    household = SavingsGoal.Scope.HOUSEHOLD
    winners, used = _share_out([claim for claim in claims if claim.scope == household])
    if goal.scope != household:
        winners, _used = _share_out(
            [claim for claim in claims if claim.scope != household and claim.txn.pk not in used]
        )
    settled = {}
    draws = {}
    for claim in winners:
        if claim.goal_id == goal.pk:
            (draws if claim.draws else settled)[claim.occurrence] = claim.txn
    return settled, draws


def paid_occurrences(goal, item, *, since=None):
    """{occurrence date: transaction id} of the item's occurrences that are paid, as this fund sees it.

    Those that hold a counted draw-down (its transaction id is None once that
    transaction is deleted), and those that a payment from before the link
    settles (#1090), which draws nothing, until a payment that fits better
    draws the fund down for it. `since` leaves out older occurrences of the
    second kind.
    """
    drawn = dict(_paying_draw_downs(goal, item).values_list("occurrence_date", "transaction_id"))
    settled, _draws = matched_payments(goal, item)
    return {due: txn.pk for due, txn in settled.items() if since is None or due >= since} | drawn


def visible_payments(principal, item_ids, *, since):
    """{planned item id: {occurrence date: transaction id}} that the items' funds know are paid (#1090).

    Occurrences from `since` on, read as Savings goals reads them, from the
    fund linked to the item now, whatever its status. A payment on an account
    the viewer cannot see, or whose transaction was deleted, is left out, so
    nobody learns of it here.
    """
    goals = visible_rows(SavingsGoal, principal).filter(share_of_account=True, funds_planned_item__in=item_ids)
    paid = {}
    for goal in goals.select_related("owner", "funds_planned_item__replaces_series").order_by("pk"):
        item = linked_item(goal)
        if item is not None:
            known = paid_occurrences(goal, item, since=since)
            paid[item.pk] = {due: txn_id for due, txn_id in known.items() if due >= since and txn_id is not None}
    ids = {txn_id for dates in paid.values() for txn_id in dates.values()}
    if not ids:
        return {}
    visible = set(visible_rows(Transaction, principal).filter(pk__in=ids).values_list("pk", flat=True))
    return {
        item_id: {due: txn_id for due, txn_id in dates.items() if txn_id in visible} for item_id, dates in paid.items()
    }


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
    goals = goals.select_related("owner", "linked_account", "funds_planned_item").order_by("pk")
    return [goal for goal in goals if fund_matches_account(goal, goal.linked_account)]
