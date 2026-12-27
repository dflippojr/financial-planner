"""Sinking-fund set-asides in the cash-flow projection (#670, owner decision 5).

Each projected month, every open fund the viewer can see sets aside its
suggested amount, (target − assigned) ÷ months until it is due, worked out
from the fund's assigned amount carried forward month by month. Set-asides are
outflows of spendable cash. When the fund's planned item occurs, the fund pays
it (up to what it holds by then) and that part of the item no longer counts as
spending, so committed money is not counted twice.

Only the cash-flow page applies set-asides. The funding plan, bills calendar
and chat read the projection without them: the funding plan already fills
goals from the surplus, so subtracting set-asides there would count a fund twice.
The funding plan does let a fund pay its bill, with what it holds and what the
plan has put into it by then (`funded_bills`, owner decisions 2026-12-26, #1090).
"""

from datetime import timedelta
from types import SimpleNamespace

from .access import visible_rows
from .cash_flow import format_minor
from .fund_services import suggested_set_aside
from .funds import (
    assigned_by_goal,
    fund_due_date,
    linked_item,
    occurrence_tolerance_days,
    open_funds,
    paid_by_transfer,
    paid_occurrences,
)
from .models import FundEntry, SavingsGoal, Transaction
from .months import month_end, month_start
from .projection import KIND_EXPENSE, SOURCE_PLANNED, occurrence_dates

SOURCE_SET_ASIDE = "set_aside"


def _planned_payments(month):
    """{planned item id: minor} the month's projection spends on each planned expense."""
    paid = {}
    for contribution in month.contributions:
        if contribution.source == SOURCE_PLANNED and contribution.kind == KIND_EXPENSE:
            paid[contribution.source_id] = paid.get(contribution.source_id, 0) + contribution.amount_minor
    return paid


def _unpaid_part(item, start, payment, drawn):
    """The month's projected payment for the item, less occurrences the fund already paid early."""
    hits = occurrence_dates(item.start_date, item.end_date, item.cadence, start, month_end(start))
    if not hits:
        return payment
    unpaid = sum(1 for hit in hits if hit not in drawn)
    return payment * unpaid // len(hits)


def _drawn_by_item(goals, drawn_by_goal, recorded):
    """{item id: (item, occurrence dates already paid)}: those the open funds know of and every recorded payment."""
    by_item = {}
    for goal in goals:
        item = linked_item(goal)
        if item is not None:
            _item, dates = by_item.setdefault(item.pk, (item, set()))
            dates.update((drawn_by_goal or {}).get(goal.pk, ()))
    for item, dates in (recorded or {}).values():
        _item, known = by_item.setdefault(item.pk, (item, set()))
        known |= dates
    return by_item


def _already_paid(month, payments, paid_dates):
    """{item id: minor} of the month's payments that were made before the projection starts: not spending again."""
    settled = {}
    for item_id, (item, dates) in paid_dates.items():
        if payments.get(item_id):
            unpaid = _unpaid_part(item, month.start, payments[item_id], dates)
            if unpaid < payments[item_id]:
                settled[item_id] = payments[item_id] - unpaid
    return settled


def fund_schedule(goals, held_now, months, drawn_by_goal=None, recorded=None):
    """Per month start: set-asides [(goal, minor)], `covered` {item id: minor the fund pays} and
    `already_paid` {item id: minor of occurrences a fund paid early, which are no longer spending}.

    `months` are the projected months in order, `held_now` what each fund will
    hold when the projection starts. A fund pays its item what that month's
    projection spends on it (a scenario's changed amount included), up to what
    the fund holds by then. `recorded` {item id: (item, dates)} are the
    occurrences any visible fund already paid, read from its draw-downs
    whatever that fund's status or current link: they are no longer spending,
    and no fund pays them again. Pure: no queries beyond the goals' loaded items.
    """
    held = dict(held_now)
    schedule = {}
    paid_dates = _drawn_by_item(goals, drawn_by_goal, recorded)
    for month in months:
        set_asides = []
        covered = {}
        payments = _planned_payments(month)
        already_paid = _already_paid(month, payments, paid_dates)
        for goal in goals:
            drawn = (drawn_by_goal or {}).get(goal.pk, set())
            due = fund_due_date(goal, month.start, drawn=drawn, overdue=False)
            amount = suggested_set_aside(goal.target_amount_minor, held[goal.pk], due, on=month.start)
            if amount:
                held[goal.pk] += amount
                set_asides.append((goal, amount))
            item = linked_item(goal)
            if item is None or not payments.get(item.pk):
                continue
            payment = payments[item.pk] - already_paid.get(item.pk, 0) - covered.get(item.pk, 0)
            paid = min(held[goal.pk], payment)
            if paid > 0:
                held[goal.pk] -= paid
                covered[item.pk] = covered.get(item.pk, 0) + paid
        schedule[month.start] = SimpleNamespace(set_asides=set_asides, covered=covered, already_paid=already_paid)
    return schedule


def held_when_projection_starts(goals, assigned, drawn_by_goal, *, today):
    """Each fund's assigned amount less the payments its item still owes this month.

    The projection starts next month, so an occurrence of the linked item this
    month, or a late one whose payment can still post (within the posting
    tolerance), that has not drawn the fund down yet is expected to, up to what
    the fund holds. An occurrence too early to draw this fund (before it was
    linked, less the posting tolerance) is not.
    """
    held = dict(assigned)
    for goal in goals:
        item = linked_item(goal)
        if item is None:
            continue
        drawn = drawn_by_goal.get(goal.pk, set())
        tolerance = timedelta(days=occurrence_tolerance_days(item.cadence))
        earliest = min(month_start(today), today - tolerance)
        if goal.planned_item_linked_on is not None:
            earliest = max(earliest, goal.planned_item_linked_on - tolerance)
        for hit in occurrence_dates(item.start_date, item.end_date, item.cadence, earliest, month_end(today)):
            if hit not in drawn:
                held[goal.pk] -= min(max(held[goal.pk], 0), item.amount_minor)
    return held


def _with_overlay(month, entry):
    contributions = []
    spending = month.spending_minor
    for contribution in month.contributions:
        planned = contribution.source == SOURCE_PLANNED and contribution.kind == KIND_EXPENSE
        paid = entry.covered.get(contribution.source_id, 0) if planned else 0
        early = entry.already_paid.get(contribution.source_id, 0) if planned else 0
        if paid or early:
            early = min(early, contribution.amount_minor)
            paid = min(paid, contribution.amount_minor - early)
            remaining = contribution.amount_minor - early - paid
            spending -= early + paid
            contribution = SimpleNamespace(
                **{
                    **vars(contribution),
                    "amount_minor": remaining,
                    "amount_display": format_minor(remaining),
                    "paid_from_fund_minor": paid,
                    "paid_from_fund_display": format_minor(paid) if paid else "",
                    "already_paid_minor": early,
                    "already_paid_display": format_minor(early) if early else "",
                }
            )
        contributions.append(contribution)
    for goal, amount in entry.set_asides:
        spending += amount
        contributions.append(
            SimpleNamespace(
                source=SOURCE_SET_ASIDE,
                source_id=goal.pk,
                name=goal.name,
                kind=KIND_EXPENSE,
                cadence="monthly",
                occurrence_count=1,
                amount_minor=amount,
                amount_display=format_minor(amount, goal.currency),
            )
        )
    net = month.income_minor - spending
    return SimpleNamespace(
        **{
            **vars(month),
            "spending_minor": spending,
            "spending_display": format_minor(spending),
            "net_minor": net,
            "net_display": format_minor(net),
            "contributions": tuple(contributions),
            "set_aside_minor": sum(amount for _goal, amount in entry.set_asides),
        }
    )


def _recorded_payments(principal, *, scope=""):
    """{item id: (item, paid dates)} from every counted draw-down of a fund the viewer can see.

    Read from each draw-down's recorded item, whatever the fund's status or
    current link: a fund completed, archived, unlinked or relinked after paying
    an occurrence early still paid it, so the projection must not count that
    occurrence as spending again.
    """
    goals = visible_rows(SavingsGoal, principal)
    if scope:
        goals = goals.filter(scope=scope)
    entries = (
        FundEntry.objects.filter(goal__in=goals, kind=FundEntry.Kind.DRAW_DOWN, planned_item__isnull=False)
        .filter(FundEntry.counted_filter())
        .exclude(paid_by_transfer(principal))
        .select_related("planned_item")
        .order_by("pk")
    )
    paid = {}
    for entry in entries:
        _item, dates = paid.setdefault(entry.planned_item_id, (entry.planned_item, set()))  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
        dates.add(entry.occurrence_date)
    return paid


def _funds_when_projection_starts(principal, *, today, scope):
    """The open funds, the occurrences each one's item already has paid, and what each will hold.

    The paid occurrences are {goal id: {occurrence date: transaction id}}.
    """
    goals = open_funds(principal, scope=scope)
    paid = {}
    for goal in goals:
        item = linked_item(goal)
        if item is not None:
            late_from = today - timedelta(days=occurrence_tolerance_days(item.cadence))
            paid[goal.pk] = paid_occurrences(goal, item, since=min(month_start(today), late_from))
    held = held_when_projection_starts(goals, assigned_by_goal([goal.pk for goal in goals]), paid, today=today)
    return goals, paid, held


def funded_bills(principal, months, *, today, scope=""):
    """What the funding plan needs to count each fund and its bill once, as the cash-flow page does (#1090).

    `already_paid` holds, per month, the planned expenses that a payment has
    settled, which leave nobody's surplus again. `bills` {goal id: bill} holds
    for each open fund of a planned expense what the fund `held` when the
    projection starts, what its item still has `owed` in each month, and in
    which months the item is `open`: an unpaid occurrence lies in that month or
    later, so there is something to save for. `account_ids` are the accounts of
    the payments already made and of the funds that recorded them.
    """
    goals, paid, held = _funds_when_projection_starts(principal, today=today, scope=scope)
    paid_dates = _drawn_by_item(goals, paid, _recorded_payments(principal, scope=scope))
    bills = {
        goal.pk: SimpleNamespace(held=held[goal.pk], owed=[], open=[])
        for goal in goals if linked_item(goal) is not None
    }
    already_paid = []
    paid_items = set()
    for month in months:
        payments = _planned_payments(month)
        settled = _already_paid(month, payments, paid_dates)
        already_paid.append(sum(settled.values()))
        paid_items |= set(settled)
        for goal in goals:
            item = linked_item(goal)
            if item is None:
                continue
            _item, dates = paid_dates[item.pk]
            bills[goal.pk].owed.append(payments.get(item.pk, 0) - settled.get(item.pk, 0))
            bills[goal.pk].open.append(fund_due_date(goal, month.start, drawn=dates, overdue=False) is not None)
    return SimpleNamespace(
        already_paid=already_paid,
        bills=bills,
        account_ids=_payment_account_ids(principal, paid_items, goals, paid) if paid_items else set(),
    )


def _payment_account_ids(principal, item_ids, goals, paid):
    """The accounts behind the payments of these items: the payments' own and those of the funds that recorded them."""
    rows = FundEntry.objects.filter(
        FundEntry.counted_filter(), goal__in=visible_rows(SavingsGoal, principal), kind=FundEntry.Kind.DRAW_DOWN,
        planned_item__in=item_ids,
    ).exclude(paid_by_transfer(principal)).values_list("goal__linked_account_id", "transaction__account_id")
    ids = {account_id for row in rows for account_id in row}
    before_link = [
        txn_id for goal in goals if goal.funds_planned_item_id in item_ids for txn_id in paid.get(goal.pk, {}).values()
    ]
    ids |= set(Transaction.objects.filter(pk__in=before_link).values_list("account_id", flat=True))
    return ids - {None}


def apply_fund_set_asides(principal, months, *, today, scope=""):
    """Projected months with each visible fund's set-asides added and its planned item paid from the fund."""
    if not months:
        return months
    goals, paid, held = _funds_when_projection_starts(principal, today=today, scope=scope)
    recorded = _recorded_payments(principal, scope=scope)
    if not goals and not recorded:
        return months
    schedule = fund_schedule(goals, held, months, paid, recorded)
    return tuple(_with_overlay(month, schedule[month.start]) for month in months)
