"""Read-only funding plan: when each ranked savings goal becomes affordable.

The plan takes the existing projection's monthly surplus, lets each savings fund
pay its own bill (#1090), subtracts a baseline
of everyday spending the projection does not hold (#962), holds back a one-time
safety buffer, then fills goals in rank order. It never feeds back into the
projection, and all arithmetic is integer minor units.
"""

from copy import copy
from types import SimpleNamespace

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from .access import DENIED
from .access import require_person as _person
from .audit_services import record
from .cash_flow import first_import_dates, format_minor, selected_accounts
from .fund_projection import funded_bills
from .households import current_household
from .ledger_counting import income_and_spending_by_window, spending_account_ids
from .lifecycle_services import lock_actor_household
from .models import Account, AuditEvent, RecurringSeriesMember, SavingsGoal
from .months import add_months, month_end, month_start
from .planning_services import counted_series_ids, projection_inputs_and_ended
from .projection import DEFAULT_HORIZON, HORIZONS, SOURCE_SERIES, project_cash_flow
from .savings_goal_services import goal_progress

SCOPE_ALL = ""
SCOPES = (SCOPE_ALL, SavingsGoal.Scope.PRIVATE, SavingsGoal.Scope.HOUSEHOLD)
BUFFER_MONTHS = 3
ALREADY_FUNDED = -1
BUFFER_DEFAULT = "default"
BUFFER_HOUSEHOLD = "household"
MAX_BUFFER_MINOR = 10**12

ON_TIME = "on_time"
LATE = "late"
BEYOND_HORIZON = "beyond_horizon"


def order_goals(goals):
    """Fill order: priority (unranked last), a goal only after its open dependency, then id."""
    pending = sorted(goals, key=lambda goal: (goal.priority is None, goal.priority or 0, goal.pk))
    open_ids = {goal.pk for goal in pending}
    placed = set()
    ordered = []
    while pending:
        # A dependency that is complete, archived or outside this plan no longer
        # holds the goal back. Saved goals cannot form a cycle; if one somehow
        # does, fall back to rank order rather than loop.
        chosen = next(
            (
                goal
                for goal in pending
                if goal.depends_on_id is None or goal.depends_on_id not in open_ids or goal.depends_on_id in placed
            ),
            pending[0],
        )
        pending.remove(chosen)
        placed.add(chosen.pk)
        ordered.append(chosen)
    return ordered


def _pay_bills(index, surplus, bills, remaining):
    """Pay the month's funded bills, each from its fund first; returns the surplus after the rest."""
    short = {}
    for goal_id, bill in bills.items():
        owed = bill.owed[index]
        from_fund = min(max(bill.held, 0), owed)
        bill.held -= from_fund
        if owed > from_fund:
            short[goal_id] = owed - from_fund
            surplus -= short[goal_id]
    if surplus >= 0:
        # The money for the bill was found, so the fund needs that much less.
        for goal_id in short.keys() & remaining.keys():
            remaining[goal_id] = max(remaining[goal_id] - short[goal_id], 0)
    return surplus


def fill_goals(remaining_by_goal, surplus_by_month, buffer_minor, bills=None):
    """Fill goals in the given order from each month's surplus.

    `remaining_by_goal` is an ordered list of `(goal_id, remaining_minor)`.
    The one-time buffer is set aside first from positive surplus; a negative
    month adds nothing to goals or the buffer and never undoes progress. A
    goal that needs nothing more is `ALREADY_FUNDED`; one that does not finish
    inside the horizon is `None`; otherwise its value is the month index.

    `bills` {goal id: `funded_bills` bill} are the planned expenses that funds
    pay (#1090); `surplus_by_month` must not hold them. A month's bills come
    first: the fund pays with what it holds, the plan's own money from earlier
    months included, and the rest leaves the surplus and counts toward filling
    the fund. So each bill is counted once, whether the money for it was saved
    or not. A fund with no bill left to pay takes nothing more.

    Returns `(funded_by_goal, months)`, where each month holds its surplus,
    the amount set aside for the buffer, the amount offered to goals and the
    amount they took.
    """
    bills = {goal_id: copy(bill) for goal_id, bill in (bills or {}).items()}
    funded = {}
    remaining = {}
    for goal_id, remaining_minor in remaining_by_goal:
        if remaining_minor <= 0:
            funded[goal_id] = ALREADY_FUNDED
        else:
            funded[goal_id] = None
            remaining[goal_id] = remaining_minor
    reserve = max(buffer_minor, 0)
    months = []
    for index, before_bills in enumerate(surplus_by_month):
        for goal_id in [pk for pk in remaining if pk in bills and not bills[pk].open[index]]:
            del remaining[goal_id]
        surplus = _pay_bills(index, before_bills, bills, remaining)
        positive = max(surplus, 0)
        held = min(positive, reserve)
        reserve -= held
        available = positive - held
        left = available
        for goal_id in list(remaining):
            take = min(left, remaining[goal_id])
            remaining[goal_id] -= take
            left -= take
            if goal_id in bills:
                bills[goal_id].held += take
            if remaining[goal_id] == 0:
                funded[goal_id] = index
                del remaining[goal_id]
        months.append(
            SimpleNamespace(
                surplus_minor=surplus, held_minor=held, available_minor=available, goals_minor=available - left
            )
        )
    return funded, months


def target_check(target_date, funded_index, months):
    """Compare a goal's funded month to its target month (the same month counts as on time)."""
    if target_date is None:
        return None
    target_month = month_start(target_date)
    if funded_index == ALREADY_FUNDED:
        return ON_TIME
    if funded_index is not None:
        return ON_TIME if months[funded_index].start <= target_month else LATE
    return LATE if target_month <= months[-1].start else BEYOND_HORIZON


def _scope_inputs(principal, scope, today):
    """Accounts, projection inputs and the count of possibly ended series left out, for a plan scope.

    The household plan uses household accounts and items only, so it comes out
    the same for every member whatever their private data holds.
    """
    if scope == SavingsGoal.Scope.HOUSEHOLD:
        accounts = Account.objects.visible_to(principal).filter(scope=Account.Scope.HOUSEHOLD)
        inputs, ended = projection_inputs_and_ended(principal, today=today, scope=scope, accounts=accounts)
    elif scope == SavingsGoal.Scope.PRIVATE:
        accounts = Account.objects.visible_to(principal).filter(scope=Account.Scope.PRIVATE)
        inputs, ended = projection_inputs_and_ended(
            principal, today=today, scope=scope, accounts=accounts, include_household=False
        )
    else:
        accounts = None
        inputs, ended = projection_inputs_and_ended(principal, today=today)
    return selected_accounts(principal, cash_flow_only=True, accounts=accounts), inputs, ended


def _buffer_windows(today):
    """The last complete months the default buffer averages, oldest first."""
    this_month = month_start(today)
    return [
        (add_months(this_month, -offset), month_end(add_months(this_month, -offset)))
        for offset in range(BUFFER_MONTHS, 0, -1)
    ]


def default_buffer_minor(principal, accounts, today):
    """One month of average actual spending over the last complete months (integer division)."""
    totals = income_and_spending_by_window(principal, _buffer_windows(today), accounts=accounts)
    # A net refund can make a window's spending negative; a buffer is never below zero.
    return max(0, sum(pair[1] for pair in totals) // BUFFER_MONTHS)


def _counted_charges(series_ids):
    """The stored charges of the series a plan already counts, as a query of transaction ids."""
    return RecurringSeriesMember.objects.filter(series_id__in=list(series_ids)).values("transaction_id")


def _history_start(principal, accounts):
    """When the plan's imported history begins, with the account it begins in, or `(None, None)`.

    The earliest import start over the plan's accounts, read as the Activity
    gap check reads it (`first_import_dates`): a statement's own date range,
    or the day a SimpleFIN link asked for.
    """
    starts = first_import_dates(principal, accounts) if accounts else {}
    if not starts:
        return None, None
    account_id = min(starts, key=lambda pk: (starts[pk], pk))
    return starts[account_id], account_id


def everyday_baseline(principal, accounts, inputs, today):
    """Average monthly spending the projection does not already hold (#962).

    Spending in the plan's accounts over the last complete months, counted as
    the Activity totals count it (transfer legs and untracked transfers left
    out, a linked refund reducing spending), less every stored charge of a
    series the projection counts: a projected confirmed series, or one a
    planned item replaces, widened to whole household bills. A refund linked
    to such a charge is left out with it. A month is used only when the plan's
    imported history reaches back to its first day; with no such month the
    baseline is None, never zero. Returns a namespace with the amount, the
    months used, the counted series and the account whose first import set
    the history start.
    """
    series_ids = counted_series_ids(principal, inputs)
    start, start_account_id = _history_start(principal, accounts)
    windows = [window for window in _buffer_windows(today) if start is not None and start <= window[0]]
    minor = None
    if windows:
        totals = income_and_spending_by_window(
            principal, windows, accounts=accounts, exclude=_counted_charges(series_ids)
        )
        # A net refund can make spending negative; the baseline never adds to the surplus.
        minor = max(0, sum(pair[1] for pair in totals) // len(windows))
    return SimpleNamespace(
        minor=minor,
        months=[window[0] for window in windows],
        series_ids=frozenset(series_ids),
        history_account_id=start_account_id,
    )


def months_label(months):
    """"July 2026", or "July to September 2026", or "November 2026 to January 2027"."""
    if not months:
        return ""
    first, last = months[0], months[-1]
    if first == last:
        return f"{first:%B %Y}"
    if first.year == last.year:
        return f"{first:%B} to {last:%B %Y}"
    return f"{first:%B %Y} to {last:%B %Y}"


def _buffer(principal, household, accounts, today):
    if household is not None and household.savings_buffer_minor is not None:
        return household.savings_buffer_minor, BUFFER_HOUSEHOLD
    return default_buffer_minor(principal, accounts, today), BUFFER_DEFAULT


def _plan_goals(principal, scope):
    goals = SavingsGoal.objects.visible_to(principal).filter(
        status=SavingsGoal.Status.ACTIVE, completed_at__isnull=True
    )
    if scope:
        goals = goals.filter(scope=scope)
    return list(goals.select_related("owner", "depends_on", "funds_planned_item"))


def _goal_row(goal, progress, *, funded_index, months):
    # A fund for a planned item is due at the item's next unpaid date, as on Savings goals (#1072).
    check = target_check(progress.due_date, funded_index, months)
    funded_month = months[funded_index].start if funded_index not in (None, ALREADY_FUNDED) else None
    return SimpleNamespace(
        goal=goal,
        target_display=progress.target_amount_display,
        current_display=progress.current_amount_display,
        remaining_minor=progress.remaining_minor,
        remaining_display=progress.remaining_display,
        already_funded=funded_index == ALREADY_FUNDED,
        funded_month=funded_month,
        within_horizon=funded_index is not None,
        due_date=progress.due_date,
        check=check,
        flagged=goal.time_sensitive and check == LATE,
        depends_on_name=goal.depends_on.name if goal.depends_on_id is not None else None,
    )


def build_funding_plan(principal, *, today, scope=SCOPE_ALL, horizon=DEFAULT_HORIZON):
    """Per-goal affordability dates plus the assumptions behind them."""
    if scope not in SCOPES:
        raise ValueError("Unknown plan scope.")
    if horizon not in HORIZONS:
        raise ValueError("Horizon must be 3, 6, 12, or 24 months.")
    person = _person(principal, check_authenticated=False)
    household = current_household(person)
    goals = [] if scope == SavingsGoal.Scope.HOUSEHOLD and household is None else _plan_goals(principal, scope)
    accounts, inputs, ended = _scope_inputs(principal, scope, today)
    months = project_cash_flow(inputs, today=today, horizon=horizon)
    funds = funded_bills(principal, months, today=today, scope=scope)
    buffer_minor, buffer_source = _buffer(principal, household, accounts, today)
    everyday = everyday_baseline(principal, accounts, inputs, today)
    household_only = scope == SavingsGoal.Scope.HOUSEHOLD
    progress_by_id = {
        goal.pk: goal_progress(principal, goal, today=today, household_only=household_only) for goal in goals
    }
    # A fund whose planned item has no date left to pay has nothing more to save
    # for: like a completed goal, it takes no surplus and holds back no other.
    progress_by_id = {pk: progress for pk, progress in progress_by_id.items() if not progress.finished}
    ordered = order_goals([goal for goal in goals if goal.pk in progress_by_id])
    bills = {pk: bill for pk, bill in funds.bills.items() if pk in progress_by_id}
    funded, filled = fill_goals(
        [(goal.pk, progress_by_id[goal.pk].remaining_minor) for goal in ordered],
        [
            month.net_minor + paid + sum(bill.owed[index] for bill in bills.values()) - (everyday.minor or 0)
            for index, (month, paid) in enumerate(zip(months, funds.already_paid, strict=True))
        ],
        buffer_minor,
        bills,
    )
    rows = [
        _goal_row(goal, progress_by_id[goal.pk], funded_index=funded[goal.pk], months=months) for goal in ordered
    ]
    return SimpleNamespace(
        scope=scope,
        horizon=horizon,
        today=today,
        rows=rows,
        flagged=[row for row in rows if row.flagged],
        months=[
            SimpleNamespace(
                start=month.start,
                surplus_minor=fill.surplus_minor,
                goals_minor=fill.goals_minor,
                surplus_display=format_minor(fill.surplus_minor),
                held_display=format_minor(fill.held_minor),
                available_display=format_minor(fill.available_minor),
            )
            for month, fill in zip(months, filled, strict=True)
        ],
        buffer_minor=buffer_minor,
        buffer_display=format_minor(buffer_minor),
        buffer_source=buffer_source,
        everyday_minor=everyday.minor,
        everyday_display=format_minor(everyday.minor) if everyday.minor is not None else None,
        everyday_months=everyday.months,
        everyday_months_label=months_label(everyday.months),
        everyday_series_ids=everyday.series_ids,
        everyday_history_account_id=everyday.history_account_id,
        can_set_buffer=household is not None,
        needs_household=household is None and scope == SavingsGoal.Scope.HOUSEHOLD,
        # What the plan read, for plan_account_ids.
        accounts=accounts,
        inputs=inputs,
        ended_series=ended,
        paid_bill_account_ids=frozenset(funds.account_ids),
        linked_account_ids=frozenset(
            progress.linked_account.pk for progress in progress_by_id.values() if progress.linked_account is not None
        ),
    )


def plan_account_ids(principal, plan):
    """Every account a funding plan's numbers came from (#682).

    The surplus and default buffer are computed over the scope's live cash-flow
    accounts, so each counts even when it adds nothing. An archived or
    non-cash-flow account counts only when its rows fed the plan: a stored
    charge of a projected recurring series, a stored charge of a series a
    planned item replaces (whose history decides which charges leave the
    projection), or, for the default buffer or the everyday-spending baseline,
    a row it counts as spending in the months it averages. The account whose
    first import starts the plan's history counts too, because it decides
    which months the baseline may use. Each open goal's visible linked account counts too,
    because its balance sets what is left to fund, and goals fill from one
    surplus in rank order. So do the accounts behind a bill that is already
    paid, which the surplus leaves out (#1090).
    """
    ids = {
        account.pk
        for account in plan.accounts
        if account.status == Account.Status.ACTIVE and account.archived_at is None
    }
    ids |= plan.linked_account_ids | plan.paid_bill_account_ids
    for item in plan.inputs:
        if item.source == SOURCE_SERIES and item.last_account_id is not None:
            ids.add(item.last_account_id)
    # The same counted series the baseline leaves out: projected and replaced
    # series, widened to whole household bills.
    if plan.everyday_series_ids:
        ids |= set(
            RecurringSeriesMember.objects.filter(series_id__in=plan.everyday_series_ids).values_list(
                "transaction__account_id", flat=True
            )
        )
    if plan.buffer_source == BUFFER_DEFAULT and plan.accounts:
        windows = _buffer_windows(plan.today)
        ids |= spending_account_ids(
            principal, date_from=windows[0][0], date_to=windows[-1][1], accounts=plan.accounts
        )
    if plan.everyday_history_account_id is not None:
        ids.add(plan.everyday_history_account_id)
    if plan.everyday_months:
        ids |= spending_account_ids(
            principal,
            date_from=plan.everyday_months[0],
            date_to=month_end(plan.everyday_months[-1]),
            accounts=plan.accounts,
            exclude=_counted_charges(plan.everyday_series_ids),
        )
    return ids


def set_savings_buffer(principal, buffer_minor):
    """Set the household's safety buffer; None restores the default formula."""
    person = _person(principal, check_authenticated=False)
    if buffer_minor is not None and not 0 <= buffer_minor <= MAX_BUFFER_MINOR:
        raise ValidationError("Enter a buffer of zero or more.")
    with transaction.atomic():
        household = current_household(person)
        if household is None:
            raise PermissionDenied(DENIED)
        lock_actor_household(person)
        household.refresh_from_db(fields=["savings_buffer_minor"])
        if household.savings_buffer_minor == buffer_minor:
            return household
        household.savings_buffer_minor = buffer_minor
        household.save(update_fields=("savings_buffer_minor", "updated_at"))
        record(
            person,
            AuditEvent.Action.RECORD_EDITED,
            AuditEvent.TargetType.SETTING,
            household.pk,
            audience={"household": household},
            fields=("buffer",),
        )
    return household
