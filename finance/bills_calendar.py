"""Month calendar of expected charges and a running expected deposit balance."""

import logging
from datetime import date, timedelta
from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import BooleanField, Case, CharField, Exists, OuterRef, Q, Sum, Value, When
from django.db.models.functions import Cast, Concat
from django.urls import reverse
from django.utils import timezone

from .access import require_person as _person
from .access import visible_rows
from .audit_services import append_event
from .cash_flow import format_minor, selected_accounts
from .models import (
    AuditEvent,
    Account,
    Alert,
    AlertSettings,
    BalanceSnapshot,
    BillsCalendarSettings,
    FundEntry,
    SavingsGoal,
    Transaction,
)
from .funds import occurrence_tolerance_days, paid_by_transfer, visible_payments
from .months import add_months, month_end
from .balance_history import source_rank_expression
from .pass_isolation import for_each_member
from .planning_services import projection_inputs_and_ended
from .recurring_review import is_overdue
from .projection import (
    CADENCE_ONE_TIME,
    KIND_EXPENSE,
    KIND_INCOME,
    SOURCE_PLANNED,
    SOURCE_SERIES,
    occurrence_dates,
)
from .recurring_services import cadence_tolerance_days

logger = logging.getLogger(__name__)

ALERT_TITLE = "Expected balance below threshold in the next 7 days"
DEPOSIT_TYPES = (Account.Type.CHECKING, Account.Type.SAVINGS)


# How far ahead a running expected balance is computed (about two years).
MAX_FORECAST_DAYS = 731
# The "Due in the next 7 days" list and the expected-balance alert look this far ahead.
UPCOMING_DAYS = 7
# How far back to look for an item's previous occurrence: past a year, so an annual one is found.
PREVIOUS_OCCURRENCE_DAYS = 400


def deposit_accounts(principal, *, scope=""):
    query = (
        Account.objects.visible_to(principal)
        .filter(
            account_type__in=DEPOSIT_TYPES,
            status=Account.Status.ACTIVE,
            archived_at__isnull=True,
        )
        .order_by("name", "pk")
    )
    if scope:
        query = query.filter(scope=scope)
    return query


def calendar_settings_for(principal):
    person = _person(principal)
    prefs, _created = BillsCalendarSettings.objects.get_or_create(person=person)
    return prefs


@transaction.atomic
def save_calendar_settings(principal, *, account_ids, threshold_minor):
    person = _person(principal)
    if threshold_minor is not None and threshold_minor < 0:
        raise ValidationError("Threshold must be zero or greater.")
    allowed = deposit_accounts(person)
    allowed_ids = set(allowed.values_list("pk", flat=True))
    chosen = [pk for pk in account_ids if pk in allowed_ids]
    prefs = calendar_settings_for(person)
    changed = []
    if prefs.threshold_minor != threshold_minor:
        changed.append("threshold")
    if set(prefs.accounts.values_list("pk", flat=True)) != set(chosen):
        changed.append("accounts")
    prefs.threshold_minor = threshold_minor
    prefs.save(update_fields=("threshold_minor",))
    prefs.accounts.set(chosen)
    if changed:
        append_event(action=AuditEvent.Action.BILLS_CALENDAR_CHANGED, actor=person, target_id=prefs.pk,
                     changed_fields=changed)
    return prefs


def _last_charges(series_ids):
    """Each series's latest active charge as (account id, transaction id)."""
    if not series_ids:
        return {}
    from .models import RecurringSeriesMember

    best = {}
    # Only active charges on active accounts, matching the projection's own filtering.
    rows = RecurringSeriesMember.objects.filter(
        series_id__in=series_ids,
        transaction__status=Transaction.Status.ACTIVE,
        transaction__account__status=Account.Status.ACTIVE,
    ).values(
        "series_id",
        "transaction__account_id",
        "transaction__transaction_date",
        "transaction_id",
    )
    for row in rows:
        key = (row["transaction__transaction_date"], row["transaction_id"])
        current = best.get(row["series_id"])
        if current is None or key > current[0]:
            best[row["series_id"]] = (key, row["transaction__account_id"], row["transaction_id"])
    return {series_id: (account_id, txn_id) for series_id, (_key, account_id, txn_id) in best.items()}


def _recorded_by_funds(principal, transaction_ids):
    """What the funds the viewer can see say of these outflows: (bills' payments, not this item's payment).

    The first are the transactions of counted draw-downs of a fund for the item
    it is linked to, as {transaction id: (item id, occurrence date)}. The second
    are (transaction id, item id) pairs of draw-downs that paid nothing: a member
    undid it, the app put it back (which stands until the next daily pass), or
    it is half of a transfer and waits for room (#1111).
    """
    entries = FundEntry.objects.filter(
        goal__in=visible_rows(SavingsGoal, principal), transaction__in=transaction_ids, planned_item__isnull=False
    ).annotate(
        paid_nothing=Case(
            When(Q(undone_at__isnull=False) | paid_by_transfer(principal), then=True), default=False,
            output_field=BooleanField(),
        )
    ).values_list("transaction_id", "planned_item_id", "goal__funds_planned_item_id", "paid_nothing", "occurrence_date")
    recorded = {}
    refused = set()
    for transaction_id, item_id, linked_id, paid_nothing, occurrence in entries:
        if paid_nothing:
            refused.add((transaction_id, item_id))
        elif item_id == linked_id:
            recorded[transaction_id] = (item_id, occurrence)
    return recorded, refused


def _paid_expenses(principal, sources, today):
    """{planned expense id: {date: transaction id}} from the oldest day that can be late, known to its fund as paid."""
    expenses = [item.source_id for item in sources if item.source == SOURCE_PLANNED and item.kind == KIND_EXPENSE]
    if not expenses:
        return {}
    return visible_payments(
        principal, expenses, since=today - timedelta(days=occurrence_tolerance_days(CADENCE_ONE_TIME))
    )


def _recorded_for_old_date(item, recording):
    """Whether a fund recorded a payment for this item on a date that the item no longer has.

    Someone corrected the due date after it was paid. The payment can still end
    the item's late occurrence, but no other bill. One recorded for a date the
    item still has paid that date.
    """
    item_id, occurrence = recording
    return item_id == item.source_id and not occurrence_dates(
        item.start, item.end, item.cadence, occurrence, occurrence
    )


def _late_planned_expenses(principal, sources, today, selected_ids, paid):
    """Ids of the planned expenses that are a few days late and have not posted (#1069).

    An occurrence stays due for as many days as a series charge of its cadence
    (`is_overdue`); a one-time item takes the annual five, as its fund does. A
    payment that the item's fund knows of ends it, on any account the viewer
    can see (`paid`, from `visible_payments`, #1090). Without one, as for early income, the
    amount decides: an outflow of exactly the item's amount on a selected
    account, on or after the occurrence, pays it. Each outflow pays one
    occurrence, so one that a fund recorded for a bill ends no other
    (`_recorded_for_old_date` says when it still ends its own). A wrong
    match drops a bill that is still to come and leaves the forecast high
    (owner's choice of matching). With no account selected,
    whether it was paid is unknown and there is no expected balance, so nothing
    is late.
    """
    if not selected_ids:
        return set()
    late = []
    items = {}
    for item in sources:
        if item.source != SOURCE_PLANNED or item.kind != KIND_EXPENSE:
            continue
        # Shorter than any cadence, so it holds at most one occurrence.
        tolerance = timedelta(days=occurrence_tolerance_days(item.cadence))
        due = occurrence_dates(item.start, item.end, item.cadence, today - tolerance, today - timedelta(days=1))
        if due:
            late.append((due[0], item.name.lower(), item.source_id, item.amount_minor))
            items[item.source_id] = item
    if not late:
        return set()
    late = sorted(row for row in late if row[0] not in paid.get(row[2], {}))
    if not late:
        return set()
    outflows = list(
        Transaction.objects.filter(
            account_id__in=selected_ids,
            status=Transaction.Status.ACTIVE,
            amount_minor__in={-amount for *_rest, amount in late},
            transaction_date__gte=late[0][0],
            transaction_date__lte=today,
        )
        .order_by("transaction_date", "pk")
        .values_list("transaction_date", "amount_minor", "pk")
    )
    recorded, refused = _recorded_by_funds(principal, [row[2] for row in outflows])
    # The other payments that a fund knows of are from before its link.
    settled = {txn_id for dates in paid.values() for txn_id in dates.values()} - recorded.keys()
    outflows = [row for row in outflows if row[2] not in settled]
    unpaid = set()
    for due_on, _name, source_id, amount in late:
        fitting = [
            row for row in outflows
            if row[0] >= due_on and row[1] == -amount and (row[2], source_id) not in refused
            and (row[2] not in recorded or _recorded_for_old_date(items[source_id], recorded[row[2]]))
        ]
        # Its own recorded payment first: no other bill can use that one.
        payment = min(fitting, key=lambda row: row[2] not in recorded, default=None)
        if payment is None:
            unpaid.add(source_id)
        else:
            outflows.remove(payment)
    return unpaid


def calendar_inputs(principal, *, scope="", today=None, selected_ids=()):
    """Projection sources for the calendar.

    A charge a few days late carries `due_on=today`, so the forecast counts it
    today instead of dropping it until it posts or is missed: a series charge
    (see `is_overdue`), and a planned expense that has not posted on the
    `selected_ids` accounts and whose fund knows of no payment (see
    `_late_planned_expenses`). `paid_dates` are the dates of a planned expense
    that its fund knows are paid, which are no longer expected (#1090).
    """
    rows, _ended = calendar_inputs_and_ended(principal, scope=scope, today=today, selected_ids=selected_ids)
    return rows


def calendar_inputs_and_ended(principal, *, scope="", today=None, selected_ids=()):
    """`calendar_inputs` with how many series the projection left out as possibly ended (#975)."""
    from .models import RecurringSeries

    today = today or timezone.localdate()
    rows = []
    sources, ended = projection_inputs_and_ended(principal, scope=scope, today=today, first_day=today)
    series_ids = [item.source_id for item in sources if item.source == SOURCE_SERIES]
    last_charges = _last_charges(series_ids)
    # A household bill another member confirmed is not on the viewer's own
    # Recurring page, so it links to its latest charge instead.
    own_series = set(RecurringSeries.objects.visible_to(principal).filter(pk__in=series_ids).values_list("pk", flat=True))
    paid = _paid_expenses(principal, sources, today)
    late_expenses = _late_planned_expenses(principal, sources, today, selected_ids, paid)
    for item in sources:
        account_id = charge_id = None
        if item.source == SOURCE_SERIES:
            account_id, charge_id = last_charges.get(item.source_id, (None, None))
            if item.last_transaction_id is not None:
                # The bill's latest charge, newer than the series' stored ones.
                account_id, charge_id = item.last_account_id, item.last_transaction_id
            if item.source_id in own_series:
                charge_id = None
            late = is_overdue(item.start, item.cadence, today)
        else:
            late = item.source_id in late_expenses
        rows.append(
            SimpleNamespace(
                name=item.name,
                kind=item.kind,
                amount_minor=item.amount_minor,
                currency=item.currency,
                start=item.start,
                end=item.end,
                cadence=item.cadence,
                anchor_day=getattr(item, "anchor_day", None),
                source=item.source,
                source_id=item.source_id,
                account_id=account_id,
                charge_transaction_id=charge_id,
                due_on=today if late else None,
                paid_dates=frozenset(paid.get(item.source_id, ()) if item.source == SOURCE_PLANNED else ()),
            )
        )
    return rows, ended


def _signed_amount(item):
    if item.kind == KIND_INCOME:
        return item.amount_minor
    return -item.amount_minor


def _item_url(item):
    if item.source == SOURCE_PLANNED:
        return reverse("planned-item-edit", args=[item.source_id])
    charge_id = getattr(item, "charge_transaction_id", None)
    if charge_id is not None:
        return reverse("transaction-edit", args=[charge_id])
    return f"{reverse('recurring-review')}#series-{item.source_id}"


def _expected_on_day(sources, on_date):
    hits = []
    for item in sources:
        if on_date == getattr(item, "due_on", None) or (
            on_date not in getattr(item, "paid_dates", ())
            and occurrence_dates(item.start, item.end, item.cadence, on_date, on_date, getattr(item, "anchor_day", None))
        ):
            delta = _signed_amount(item)
            hits.append(
                SimpleNamespace(
                    name=item.name,
                    kind=item.kind,
                    source=item.source,
                    source_id=item.source_id,
                    account_id=item.account_id,
                    amount_minor=delta,
                    amount_display=format_minor(delta, item.currency),
                    url=_item_url(item),
                    expected=True,
                )
            )
    hits.sort(key=lambda row: (row.name.lower(), row.source, row.source_id))
    return hits


def _actuals_by_day(principal, month_start, last, *, today, scope=""):
    """The visible posted rows of the month's days before `today`, as {date: items in id order}, from one query."""
    if month_start >= today:
        return {}
    query = (
        Transaction.objects.visible_to(principal)
        .filter(
            status=Transaction.Status.ACTIVE,
            kind=Transaction.Kind.CASH_FLOW,
            transaction_date__gte=month_start,
            transaction_date__lte=last,
            transaction_date__lt=today,
            account__status=Account.Status.ACTIVE,
            account__archived_at__isnull=True,
        )
        .select_related("account")
        .order_by("transaction_date", "pk")
    )
    if scope:
        accounts = selected_accounts(principal, scope=scope, cash_flow_only=True)
        query = query.filter(account__in=accounts)
    by_day = {}
    for txn in query:
        by_day.setdefault(txn.transaction_date, []).append(
            SimpleNamespace(
                name=txn.description,
                kind="actual",
                source="actual",
                source_id=txn.pk,
                account_id=txn.account_id,
                amount_minor=txn.amount_minor,
                amount_display=format_minor(txn.amount_minor, txn.currency),
                url=reverse("transaction-edit", args=[txn.pk]),
                expected=False,
            )
        )
    return by_day


def _latest_snapshots(accounts, *, as_of):
    if not accounts:
        return {}
    account_ids = [account.pk for account in accounts]
    rows = (
        BalanceSnapshot.objects.filter(account_id__in=account_ids, snapshot_date__lte=as_of)
        .annotate(_source_rank=source_rank_expression())
        .order_by("account_id", "-snapshot_date", "-_source_rank", "-pk")
    )
    latest = {}
    for snapshot in rows:
        if snapshot.account_id not in latest:
            latest[snapshot.account_id] = snapshot
    return latest


def accounts_without_snapshot(accounts, *, as_of):
    """Selected accounts with no balance snapshot yet: their balance is unknown, not zero."""
    known = _latest_snapshots(accounts, as_of=as_of)
    return [account for account in accounts if account.pk not in known]


def starting_balance_minor(accounts, *, as_of):
    """Each account's latest snapshot plus the transactions posted after it, through `as_of`.

    The forecast skips expected items that have already posted (see
    `_posted_on`), so a payment made today, or a paycheck a few days early, is
    counted once.
    """
    snapshots = _latest_snapshots(accounts, as_of=as_of)
    total = 0
    for account_id, snapshot in snapshots.items():
        since = Transaction.objects.filter(
            account_id=account_id,
            status=Transaction.Status.ACTIVE,
            transaction_date__gt=snapshot.snapshot_date,
            transaction_date__lte=as_of,
        ).aggregate(total=Sum("amount_minor"))["total"]
        total += snapshot.amount_minor + (since or 0)
    return total


def _income_tolerance(cadence):
    # A one-time item has no cadence to slip against, so only a same-day deposit matches it.
    if cadence == CADENCE_ONE_TIME:
        return 0
    return cadence_tolerance_days(cadence)


def _previous_occurrence(item, on_date):
    earlier = occurrence_dates(
        item.start,
        item.end,
        item.cadence,
        max(item.start, on_date - timedelta(days=PREVIOUS_OCCURRENCE_DAYS)),
        on_date - timedelta(days=1),
        getattr(item, "anchor_day", None),
    )
    return earlier[-1] if earlier else None


def _early_income(sources, on_date, selected_ids):
    """Planned income from `on_date` on whose deposit already posted, as (source, id, date) keys.

    An occurrence within its cadence tolerance after `on_date` (today) is
    skipped when a deposit of the same amount posted on a selected account
    between (occurrence - tolerance) and today, after the previous occurrence,
    and that deposit has not already been matched (#508). A wrong match drops
    income that is still to come and leaves the forecast low, never high.
    """
    planned = [
        item
        for item in sources
        if item.source == SOURCE_PLANNED and item.kind == KIND_INCOME and item.amount_minor > 0
    ]
    if not planned or not selected_ids:
        return set()
    occurrences = []
    for item in planned:
        tolerance = _income_tolerance(item.cadence)
        for occurrence in occurrence_dates(
            item.start,
            item.end,
            item.cadence,
            on_date,
            on_date + timedelta(days=tolerance),
            getattr(item, "anchor_day", None),
        ):
            occurrences.append((occurrence, item.name.lower(), item.source_id, item, tolerance))
    if not occurrences:
        return set()
    occurrences.sort(key=lambda row: row[:3])
    widest = max(row[4] for row in occurrences)
    deposits = list(
        Transaction.objects.filter(
            account_id__in=selected_ids,
            status=Transaction.Status.ACTIVE,
            amount_minor__gt=0,
            transaction_date__gte=on_date - timedelta(days=widest),
            transaction_date__lte=on_date,
        )
        .order_by("transaction_date", "pk")
        .values_list("pk", "transaction_date", "amount_minor")
    )
    used = set()
    posted = set()
    for occurrence, _name, _source_id, item, tolerance in occurrences:
        earliest = occurrence - timedelta(days=tolerance)
        previous = _previous_occurrence(item, occurrence)
        for pk, posted_on, amount in deposits:
            if pk in used or amount != item.amount_minor or posted_on < earliest:
                continue
            if previous is not None and posted_on <= previous:
                continue
            used.add(pk)
            posted.add((SOURCE_PLANNED, item.source_id, occurrence))
            break
    return posted


def _posted_on(sources, on_date, selected_ids):
    """Expected items already counted in the starting balance, as (source, id, date) keys.

    The forecast errs low, so a shortfall is not hidden (one exception: a wrong
    match in `_late_planned_expenses`):
    - recurring series link to their transactions, so a charge posted today is skipped exactly;
    - planned income is skipped on its expected day when a deposit of the same amount already
      posted, today or up to its cadence tolerance early (see `_early_income`; a wrong match
      leaves the forecast low);
    - planned expenses due today are applied (a bill already paid today runs the
      forecast low until tomorrow), unless their fund knows of the payment (#1090). One that is late and has posted is no longer among
      the sources' charges for today (see `_late_planned_expenses`).
    """
    from .models import RecurringSeriesMember

    todays = Transaction.objects.filter(
        account_id__in=selected_ids,
        status=Transaction.Status.ACTIVE,
        transaction_date=on_date,
    )
    charged_series = set(
        RecurringSeriesMember.objects.filter(transaction__in=todays).values_list("series_id", flat=True)
    )
    posted = {
        (item.source, item.source_id, on_date)
        for item in _expected_on_day(sources, on_date)
        if item.source == SOURCE_SERIES and item.source_id in charged_series
    }
    return posted | _early_income(sources, on_date, selected_ids)


def _balance_delta_on_day(sources, on_date, selected_ids, skip=frozenset()):
    total = 0
    for item in _expected_on_day(sources, on_date):
        if (item.source, item.source_id, on_date) in skip:
            continue
        if item.source == SOURCE_SERIES and item.account_id not in selected_ids:
            continue
        if item.source == SOURCE_PLANNED or (item.source == SOURCE_SERIES and item.account_id in selected_ids):
            total += item.amount_minor
    return total


def month_weeks(year, month):
    start = date(year, month, 1)
    end = month_end(start)
    cursor = start - timedelta(days=start.weekday())
    weeks = []
    while True:
        week = []
        for _ in range(7):
            week.append(cursor)
            cursor += timedelta(days=1)
        weeks.append(week)
        if cursor > end and cursor.weekday() == 0:
            break
    return weeks


def expected_balances_by_day(sources, *, start_balance, selected_ids, from_date, through_date):
    """Inclusive running expected balances from from_date through through_date.

    `start_balance` already includes what posted through from_date, so expected
    items that have posted are skipped: that day's series charges, and planned
    income that posted on or a few days before its expected day.
    """
    running = start_balance
    balances = {}
    day = from_date
    posted = _posted_on(sources, from_date, selected_ids)
    while day <= through_date:
        running += _balance_delta_on_day(sources, day, selected_ids, posted)
        balances[day] = running
        day += timedelta(days=1)
    return balances


def build_month(
    principal,
    *,
    year,
    month,
    today=None,
    scope="",
    account_ids=None,
    threshold_minor=None,
):
    today = today or timezone.localdate()
    month_start = date(year, month, 1)
    last = month_end(month_start)
    selected = list(deposit_accounts(principal, scope=scope))
    wanted = set(account_ids or [])
    selected = [account for account in selected if account.pk in wanted]
    selected_ids = {account.pk for account in selected}
    sources, ended = calendar_inputs_and_ended(principal, scope=scope, today=today, selected_ids=selected_ids)
    missing_balance = accounts_without_snapshot(selected, as_of=today) if selected else []
    start_balance = starting_balance_minor(selected, as_of=today) if selected and not missing_balance else None
    through = last if last >= today else today
    balances = {}
    if start_balance is not None and selected:
        balances = expected_balances_by_day(
            sources,
            start_balance=start_balance,
            selected_ids=selected_ids,
            from_date=today,
            # Running balances stop at the forecast horizon, so a far-future month is cheap.
            through_date=min(max(through, today + timedelta(days=7)), today + timedelta(days=MAX_FORECAST_DAYS)),
        )
    actuals = _actuals_by_day(principal, month_start, last, today=today, scope=scope)
    days = []
    for day in (month_start + timedelta(days=offset) for offset in range((last - month_start).days + 1)):
        if day < today:
            items = actuals.get(day, [])
        else:
            items = _expected_on_day(sources, day)
        balance = balances.get(day) if day >= today else None
        below = (
            balance is not None
            and threshold_minor is not None
            and balance < threshold_minor
        )
        days.append(
            SimpleNamespace(
                date=day,
                in_month=True,
                past=day < today,
                items=items,
                balance_minor=balance,
                balance_display=format_minor(balance) if balance is not None else None,
                below_threshold=below,
            )
        )
    day_map = {row.date: row for row in days}
    weeks = []
    for week_dates in month_weeks(year, month):
        cells = []
        for cell_date in week_dates:
            if cell_date in day_map:
                cells.append(day_map[cell_date])
            else:
                cells.append(
                    SimpleNamespace(
                        date=cell_date,
                        in_month=False,
                        past=cell_date < today,
                        items=(),
                        balance_minor=None,
                        balance_display=None,
                        below_threshold=False,
                    )
                )
        weeks.append(cells)
    upcoming = []
    first_below = None
    for offset in range(UPCOMING_DAYS):
        day = today + timedelta(days=offset)
        items = day_map[day].items if day in day_map else _expected_on_day(sources, day)
        upcoming.extend(SimpleNamespace(date=day, item=item) for item in items)
        balance = balances.get(day)
        if first_below is None and balance is not None and threshold_minor is not None and balance < threshold_minor:
            first_below = SimpleNamespace(date=day, balance_display=format_minor(balance))
    previous_month = add_months(month_start, -1)
    next_month = add_months(month_start, 1)
    return SimpleNamespace(
        year=year,
        month=month,
        label=month_start.strftime("%B %Y"),
        today=today,
        days=days,
        weeks=weeks,
        selected_accounts=selected,
        start_balance_minor=start_balance,
        missing_balance_names=[account.name for account in missing_balance],
        beyond_forecast=start_balance is not None and month_start > today + timedelta(days=MAX_FORECAST_DAYS),
        start_balance_display=format_minor(start_balance) if start_balance is not None else None,
        threshold_minor=threshold_minor,
        threshold_display=format_minor(threshold_minor) if threshold_minor is not None else None,
        upcoming=upcoming,
        first_below=first_below,
        ended_series=ended,
        prev_year=previous_month.year,
        prev_month=previous_month.month,
        next_year=next_month.year,
        next_month=next_month.month,
    )


# The expected-balance alert of a member's current low spell. A pass that finds
# no day below the threshold re-keys it, so the next spell raises a new one (#927).
SPELL_OPEN_KEY = "expected_balance:open"
SPELL_CLOSED_PREFIX = "expected_balance:closed:"
# A selected account has no balance yet, so whether any day is low is unknown.
_UNKNOWN = object()


def _low_day_in_next_days(principal, *, today, days):
    prefs = calendar_settings_for(principal)
    if prefs.threshold_minor is None:
        return None
    selected_ids = list(prefs.accounts.values_list("pk", flat=True))
    selected = list(deposit_accounts(principal).filter(pk__in=selected_ids))
    if not selected:
        return None
    if accounts_without_snapshot(selected, as_of=today):
        return _UNKNOWN
    chosen = {account.pk for account in selected}
    sources = calendar_inputs(principal, today=today, selected_ids=chosen)
    start_balance = starting_balance_minor(selected, as_of=today)
    through = today + timedelta(days=days - 1)
    balances = expected_balances_by_day(
        sources,
        start_balance=start_balance,
        selected_ids=chosen,
        from_date=today,
        through_date=through,
    )
    for offset in range(days):
        day = today + timedelta(days=offset)
        if balances[day] < prefs.threshold_minor:
            return day
    return None


def first_below_in_next_days(principal, *, today=None, days=UPCOMING_DAYS):
    day = _low_day_in_next_days(principal, today=today or timezone.localdate(), days=days)
    return None if day is _UNKNOWN else day


def evaluate_expected_balance_alert(principal, *, today=None):
    """Raise one alert per low spell: when the next 7 days first hold a day below
    the threshold, and again only after an evaluation found no such day.

    An evaluation that cannot compute the balance (a selected account without a
    snapshot) leaves the spell as it was.
    """
    from .alert_services import raise_alert

    today = today or timezone.localdate()
    person = _person(principal)
    with transaction.atomic():
        # One evaluation per member at a time, so the daily pass and a page view
        # cannot both decide a spell is new or ended.
        prefs, _created = AlertSettings.objects.get_or_create(person=person)
        AlertSettings.objects.select_for_update().filter(pk=prefs.pk).first()
        first = _low_day_in_next_days(person, today=today, days=UPCOMING_DAYS)
        if first is _UNKNOWN:
            return []
        if first is None:
            Alert.objects.filter(recipient=person, dedupe_key=SPELL_OPEN_KEY).update(
                dedupe_key=Concat(Value(SPELL_CLOSED_PREFIX), Cast("pk", output_field=CharField()))
            )
            return []
        return raise_alert(
            [person],
            Alert.Kind.EXPECTED_BALANCE,
            ALERT_TITLE,
            reverse("bills-calendar"),
            SPELL_OPEN_KEY,
        )


def evaluate_expected_balance_alerts(*, today=None):
    today = today or timezone.localdate()
    # A member who turned the alert off mid-spell is still evaluated, so the
    # spell can end; raise_alert creates nothing for a disabled kind.
    open_spell = Alert.objects.filter(recipient=OuterRef("person"), dedupe_key=SPELL_OPEN_KEY)
    people = [
        prefs.person
        for prefs in AlertSettings.objects.filter(Q(expected_balance_enabled=True) | Exists(open_spell))
        .select_related("person")
        .order_by("pk")
    ]
    results = for_each_member(
        people,
        lambda person: evaluate_expected_balance_alert(person, today=today),
        label="Expected balance alert",
        logger=logger,
    )
    return [alert for alerts in results for alert in alerts]
