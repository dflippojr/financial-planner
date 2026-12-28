from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from .access import DENIED
from .access import require_person as _person
from .access import visible_rows
from .cash_flow import cash_flow_report, selected_accounts
from .households import current_household
from .audit_services import changed_names, owned_audience, record, snapshot
from .edit_permission_services import (
    changes_on_stored,
    check_can_edit,
    hidden_links,
    load_stored,
    save_changed_columns,
    shown_values,
    stored_choice,
    stored_columns,
    without_hidden_blanks,
)
from .bill_grouping import eligible_bill_charges, group_bills, stored_charge_ids
from .lifecycle_services import lock_actor_household
from .models import (
    MONTH_STEPS,
    Account,
    AuditEvent,
    Category,
    Membership,
    PlannedItem,
    RecurringSeries,
    RecurringSeriesMember,
    SavingsGoal,
)
from .months import month_start
from .recurring_review import is_overdue, may_have_ended
from .recurring_services import (
    ANCHOR_CHARGES,
    next_charge_date,
    projection_anchor_day,
    resolve_household_bills,
)
from .projection import (
    DEFAULT_HORIZON,
    KIND_EXPENSE,
    SOURCE_PLANNED,
    SOURCE_SERIES,
    first_projection_month,
    has_occurrence,
    project_cash_flow,
)
from .scenario import compare_projected_months, scenario_projected_months
from .savings_goal_services import goal_progress


def _planned_input(item):
    return SimpleNamespace(
        name=item.name,
        kind=item.kind,
        amount_minor=item.amount_minor,
        currency=item.currency,
        start=item.start_date,
        end=item.end_date,
        cadence=item.cadence,
        source=SOURCE_PLANNED,
        source_id=item.pk,
    )


def _replaced_from(item_start, cadence):
    """The first day a series of `cadence` no longer counts once the item replacing it starts (#1068).

    The item takes over on its first date. A monthly, quarterly or annual
    series also gives up an earlier charge in that same month, which the item's
    first payment stands in for, so no month counts the bill twice. Earlier
    weeks of a weekly or biweekly series are charges of their own and still count.
    """
    return month_start(item_start) if cadence in MONTH_STEPS else item_start


def _still_counts(item, first_day, today):
    """Whether a replaced series' input has a charge left to count on or after `first_day`.

    A view that counts from today also counts a charge a few days late (`is_overdue`).
    """
    if first_day <= today and is_overdue(item.start, item.cadence, today):
        return True
    return has_occurrence(item.start, item.end, item.cadence, first_day, item.anchor_day)


def _series_input(series, charge_dates, last_charge=None, item_start=None):
    """A series' projection input from its charges' dates, oldest first.

    `last_charge` is the bill's latest charge when it is newer than the stored
    ones. `item_start` is the first date of the planned item that replaces the
    series, if any; the series ends before it.
    """
    start = next_charge_date(charge_dates, series.cadence)
    if start is None:
        return None
    end = None
    if item_start is not None:
        replaced_from = _replaced_from(item_start, series.cadence)
        if start >= replaced_from:
            return None
        end = replaced_from - timedelta(days=1)
    return SimpleNamespace(
        name=series.display_name,
        kind=KIND_EXPENSE,
        amount_minor=abs(series.typical_amount_minor),
        currency=series.currency,
        start=start,
        end=end,
        cadence=series.cadence,
        anchor_day=projection_anchor_day(charge_dates, series.cadence),
        source=SOURCE_SERIES,
        source_id=series.pk,
        last_account_id=last_charge.account_id if last_charge else None,
        last_transaction_id=last_charge.pk if last_charge else None,
    )


def confine_recurring_series_to_accounts(series_qs, accounts):
    """Keep a series only when every member already sits in `accounts`.

    A mixed private/household series is dropped entirely when household
    accounts are outside the allowed set, so its typical amount cannot leak.
    """
    if hasattr(accounts, "values"):
        allowed_ids = accounts.values("pk")
    else:
        allowed_ids = [item.pk for item in accounts]
    hidden = RecurringSeriesMember.objects.filter(series_id=OuterRef("pk")).exclude(
        transaction__account_id__in=allowed_ids
    )
    return series_qs.exclude(Exists(hidden))


def _household_members(principal):
    """The viewer's current household and its current members' ids."""
    person = _person(principal, check_authenticated=False)
    household = current_household(person)
    if household is None:
        return None, [person.pk]
    ids = Membership.objects.filter(household=household, ended_at__isnull=True, person__isnull=False)
    return household, list(ids.values_list("person_id", flat=True))


def _one_series_per_bill(rows, item_starts, member_ids, household, eligible, *, selected=None):
    """Collapse members' series for one joint bill into a single series.

    Two members may each confirm the same household bill; it must project
    once. Grouping and the choice of copy are the page's and cancel's own
    (`bill_grouping`): series belong to one bill when shared charges link them,
    directly or through a third series, so two distinct bills from one
    merchant both stay. The copy with the latest eligible charge wins (it
    holds the current price), then the lowest id, and the bill's last date
    comes from the household's current charges, not the stored series. A
    planned item replacing a series replaces the whole bill, even when that
    series is no longer active, because its charges still identify the bill.
    `item_starts` {series id: the replacing item's first date} says from when;
    the bill's series carries the earliest of them as `item_start` (#1068).
    A confirmed series that is cancelled or inactive still links the histories
    it shares charges with, as long as every charge sits in a household
    account, so private history never shapes the plan.

    `eligible` is the queryset of charges that count. `selected` narrows a
    single-account view: a bill stays only when one of its current charges, on
    any series that belongs to it or still to be caught up, sits in that
    queryset of transactions. The amount and schedule still come from the
    whole bill.
    """
    row_ids = {row.pk for row in rows}
    linkers = (
        RecurringSeries.objects.filter(
            Q(pk__in=list(item_starts))
            | Q(person_id__in=member_ids, status=RecurringSeries.Status.CONFIRMED)
        )
        .exclude(pk__in=row_ids)
    )
    linkers = confine_recurring_series_to_accounts(
        linkers, Account.objects.filter(scope=Account.Scope.HOUSEHOLD, household=household)
    )
    bills = resolve_household_bills([*rows, *linkers], eligible)
    touched = None
    if selected is not None:
        # The bill's current charges count, so a payment that moved to the
        # selected account keeps the bill in that view.
        touched = set(
            selected.filter(pk__in={txn.pk for bill in bills for txn in bill.charges}).values_list("pk", flat=True)
        )
    by_pk = {row.pk: row for row in rows}
    chosen = []
    for bill in bills:
        if touched is not None and not any(txn.pk in touched for txn in bill.charges):
            continue
        current = bill.current
        if current is None or current.pk not in by_pk:
            continue
        row = by_pk[current.pk]
        row.item_start = min(
            (item_starts[series.pk] for series in bill.copies if series.pk in item_starts), default=None
        )
        row.last_charge = bill.charges[-1]
        row.charge_dates = [txn.transaction_date for txn in bill.charges[-ANCHOR_CHARGES:]]
        chosen.append(row)
    return sorted(chosen, key=lambda row: (row.display_name, row.pk))


def _whole_bills(principal, rows, chosen):
    """The household bills, as sets of series ids, that hold a series of `chosen` (#522).

    A planned item that replaces one member's copy of a joint bill replaces the
    whole bill in the viewer's own view too, so the viewer's copy does not
    count beside the plan. Bills are grouped as in household scope: series
    built wholly from household charges, linked by shared stored charges,
    directly or through another member's confirmed copy. Two distinct bills
    from one merchant share no charge, so both stay.
    """
    if not chosen:
        return []
    household, member_ids = _household_members(principal)
    if household is None:
        return []
    candidates = RecurringSeries.objects.filter(
        Q(pk__in=list(chosen))
        | Q(pk__in=[row.pk for row in rows])
        | Q(person_id__in=member_ids, status=RecurringSeries.Status.CONFIRMED)
    )
    candidates = confine_recurring_series_to_accounts(
        candidates, Account.objects.filter(scope=Account.Scope.HOUSEHOLD, household=household)
    )
    bills = group_bills(stored_charge_ids(candidates.values_list("pk", flat=True)))
    return [set(bill) for bill in bills if not set(chosen).isdisjoint(bill)]


def _with_whole_bills(principal, chosen):
    """`chosen` widened to every series that shares a household bill with one of them."""
    return set(chosen).union(*_whole_bills(principal, [], chosen))


def _item_starts_by_bill(principal, rows, item_starts):
    """`item_starts` for every series of each replaced household bill: the earliest item's first date."""
    widened = dict(item_starts)
    for bill in _whole_bills(principal, rows, item_starts):
        first = min(item_starts[pk] for pk in bill if pk in item_starts)
        widened.update(dict.fromkeys(bill, first))
    return widened


def replaced_series_ids(principal, planned_item_ids):
    """Every series the given planned items replace, widened to whole household bills (#522).

    The series whose stored charges decide which recurring charges a plan
    takes the place of in the projection, as `visible_projection_inputs`
    decides it, whether the item has started or not.
    """
    replaced = set(
        PlannedItem.objects.filter(pk__in=list(planned_item_ids), replaces_series__isnull=False).values_list(
            "replaces_series_id", flat=True
        )
    )
    return _with_whole_bills(principal, replaced)


def counted_series_ids(principal, inputs):
    """Every series whose charges projection `inputs` already count (#962).

    A projected confirmed series counts its own charges, and a planned item
    counts the charges of the series it replaces. Both are widened to whole
    household bills, so another member's copy of a projected bill, with its own
    stored charges, is counted once too. A planned item that replaces nothing
    has no ledger rows behind it.
    """
    projected = {item.source_id for item in inputs if item.source == SOURCE_SERIES}
    planned = {item.source_id for item in inputs if item.source == SOURCE_PLANNED}
    counted = _with_whole_bills(principal, projected)
    if planned:
        counted = counted | replaced_series_ids(principal, planned)
    return counted


def visible_projection_inputs(principal, *, today, account=None, scope="", accounts=None, include_household=True):
    """Planned items and confirmed series behind the projection.

    Filters match the actual report: a scope keeps planned items and series
    of that scope; one account keeps only that account's series, because
    planned items are not tied to an account. A series that may have ended on
    `today` is left out (#975); `projection_inputs_and_ended` also counts them.
    """
    inputs, _ended = projection_inputs_and_ended(
        principal,
        today=today,
        account=account,
        scope=scope,
        accounts=accounts,
        include_household=include_household,
    )
    return inputs


def projection_inputs_and_ended(
    principal, *, today, account=None, scope="", accounts=None, include_household=True, first_day=None
):
    """`visible_projection_inputs` with how many series it left out as possibly ended (#975).

    A confirmed series whose next expected charge is two or more cadence
    periods past `today` may have ended, as the Recurring review's missed card
    says (`may_have_ended`). It stays confirmed and keeps its alerts, but adds
    nothing to the projection until a new charge moves its expected date. The
    expected date comes from the series' whole history, as the Recurring page
    judges it: a household bill's current charges, otherwise every counted
    charge of the series on any account (an archived account's or an excluded
    charge is dropped from a series when Recurring refreshes it). So a view of
    one account never calls a series ended that still charges another.
    A series that is not ended projects exactly as before. The count is of
    series this view would otherwise project, one per household bill, so it
    reveals nothing the view could not already show.

    A series that a planned item replaces counts until that item starts and
    never again (#1068, `_replaced_from`). It is left out when no charge of it
    remains from `first_day`, the first day the caller counts: next month's
    first for the projection, today for the bills calendar.
    """
    first_day = first_day or first_projection_month(today)
    planned = PlannedItem.objects.visible_to(principal).filter(enabled=True)
    if scope:
        planned = planned.filter(scope=scope)
    if not include_household:
        person = _person(principal, check_authenticated=False)
        planned = planned.filter(scope=PlannedItem.Scope.PRIVATE, owner=person)
    planned_rows = list(planned.select_related("replaces_series").order_by("start_date", "pk"))
    if account is not None:
        # Planned items are left out for one account, so the series they
        # replace must stay in; otherwise the charge vanishes from both.
        planned_rows = []
    item_starts = {}
    for item in planned_rows:
        if item.replaces_series_id:
            item_starts.setdefault(item.replaces_series_id, item.start_date)  # Ordered by start date: the earliest.
    inputs = [_planned_input(item) for item in planned_rows]
    # Only members still counted in actual cash flow keep a series going: an
    # archived account or transaction must not keep projecting charges.
    selection = None
    household_only = False
    if account is not None or scope or accounts is not None:
        selection = selected_accounts(
            principal,
            account=account,
            scope=scope,
            cash_flow_only=True,
            accounts=accounts,
        )
        # A household-only selection judges transfer pairs by their household
        # legs, as the actual totals do, so every member projects the same.
        household_only = bool(selection) and all(
            item.scope == Account.Scope.HOUSEHOLD for item in selection
        )
    eligible = eligible_bill_charges(principal, household_only=household_only)
    # Every account's counted charges, before a selection narrows them, so a
    # series is judged ended on its whole history (#975).
    all_eligible = eligible
    # Only an explicit household scope shares series between members; a combined
    # view that happens to hold only household accounts stays the viewer's own.
    shared_series = household_only and scope == Account.Scope.HOUSEHOLD
    selected_charges = None
    if selection is not None:
        selected_charges = eligible.filter(account__in=selection)
    narrowed = False
    if shared_series:
        # A bill is the whole bill, whichever account a view selects: its
        # candidates, amount and schedule come from every household account,
        # and a single-account view only decides whether the bill shows.
        household_cash_flow = selected_accounts(
            principal, scope=Account.Scope.HOUSEHOLD, cash_flow_only=True
        )
        eligible = eligible.filter(account__in=household_cash_flow)
        narrowed = {item.pk for item in selection} != {item.pk for item in household_cash_flow}
        # Series are stored per person, so a household selection reads every
        # member's series whose charges all sit in household accounts. Every
        # member then projects the same bills.
        household, member_ids = _household_members(principal)
        series = RecurringSeries.objects.filter(person_id__in=member_ids)
    else:
        if selected_charges is not None:
            eligible = selected_charges
        series = RecurringSeries.objects.visible_to(principal)
    series = series.filter(
        status=RecurringSeries.Status.CONFIRMED,
        is_active=True,
        cancelled_at__isnull=True,
        members__transaction__in=eligible,
    )
    if shared_series:
        # Judge every charge against all household accounts, not just the
        # selected one, so a bill that moved between accounts stays whole.
        series = confine_recurring_series_to_accounts(
            series, selected_accounts(principal, scope=Account.Scope.HOUSEHOLD)
        )
    elif not include_household or accounts is not None:
        # Report filters select eligible charges; the allowed account set
        # independently protects every member behind a series's typical amount.
        # Earlier charges on another authorized account must not erase a series
        # that still has an eligible charge on the selected account.
        allowed = selected_accounts(
            principal,
            scope=Account.Scope.PRIVATE if not include_household else "",
            accounts=accounts,
        )
        series = confine_recurring_series_to_accounts(series, allowed)
    series_rows = list(
        # The member join repeats a series once per eligible charge.
        series.distinct().order_by("display_name", "pk")
    )
    if shared_series:
        series_rows = _one_series_per_bill(
            series_rows, item_starts, member_ids, household, eligible, selected=selected_charges if narrowed else None
        )
        # The bill is judged whole, from the same current charges as its Recurring row.
        history = {row.pk: row.charge_dates for row in series_rows}
        item_starts = {row.pk: row.item_start for row in series_rows}
    else:
        item_starts = _item_starts_by_bill(principal, series_rows, item_starts)
        ids = [row.pk for row in series_rows]
        recent = {key: dates[-ANCHOR_CHARGES:] for key, dates in _charge_dates(ids, eligible).items()}
        # Every counted charge on any account; all of them are the viewer's own.
        history = _charge_dates(ids, all_eligible)
        for row in series_rows:
            row.charge_dates = recent.get(row.pk, [])
    ended = 0
    for series in series_rows:
        item = _series_input(
            series, series.charge_dates, getattr(series, "last_charge", None), item_starts.get(series.pk)
        )
        # None when there is no charge, when the next one would fall past the
        # calendar's end, so it cannot appear in any projection window, or when
        # a planned item has taken over by then.
        if item is None or (item.end is not None and not _still_counts(item, first_day, today)):
            continue
        expected = next_charge_date(history.get(series.pk, []), series.cadence)
        if expected is not None and may_have_ended(expected, series.cadence, today):
            ended += 1
            continue
        inputs.append(item)
    return inputs, ended


def _charge_dates(series_ids, eligible):
    """Each series' eligible charge dates, oldest first, in one query."""
    dates = {}
    rows = (
        RecurringSeriesMember.objects.filter(series_id__in=series_ids, transaction__in=eligible)
        .order_by("series_id", "transaction__transaction_date", "transaction_id")
        .values_list("series_id", "transaction__transaction_date")
    )
    for series_id, transaction_date in rows:
        dates.setdefault(series_id, []).append(transaction_date)
    return dates


def projected_months_for(
    principal, *, today, horizon=DEFAULT_HORIZON, account=None, scope="", accounts=None, include_household=True
):
    inputs = visible_projection_inputs(
        principal,
        today=today,
        account=account,
        scope=scope,
        accounts=accounts,
        include_household=include_household,
    )
    return project_cash_flow(inputs, today=today, horizon=horizon)


def visible_savings_goal_dates(principal, *, today, scope=""):
    """Active visible goals with a date, soonest first, with the remaining amount and percent saved.

    The date is the one Savings goals shows: a fund for a planned item is due at
    the item's next unpaid date, and is left out once none is left (#1072).
    """
    goals = SavingsGoal.objects.visible_to(principal).filter(
        Q(target_date__isnull=False) | Q(share_of_account=True, funds_planned_item__isnull=False),
        status=SavingsGoal.Status.ACTIVE,
        completed_at__isnull=True,
    )
    if scope:
        goals = goals.filter(scope=scope)
    # As in the Savings plan, a household view ignores a private balance behind a goal.
    household_only = scope == SavingsGoal.Scope.HOUSEHOLD
    rows = []
    for goal in goals.select_related("owner", "funds_planned_item").order_by("name", "pk"):
        progress = goal_progress(principal, goal, today=today, household_only=household_only)
        if progress.due_date is None:
            continue
        rows.append(
            SimpleNamespace(
                name=goal.name,
                target_date=progress.due_date,
                remaining_display=progress.remaining_display,
                percent=progress.percent,
            )
        )
    return tuple(sorted(rows, key=lambda row: row.target_date))


def cash_flow_with_projection(
    principal,
    *,
    date_from,
    date_to,
    grouping,
    account=None,
    scope="",
    today,
    horizon=DEFAULT_HORIZON,
    tag=None,
    scenario_changes=(),
):
    report = cash_flow_report(
        principal,
        date_from=date_from,
        date_to=date_to,
        grouping=grouping,
        account=account,
        scope=scope,
        today=today,
        tag=tag,
        actuals_only=True,
    )
    inputs, ended = projection_inputs_and_ended(principal, today=today, account=account, scope=scope)
    report.projected_periods = project_cash_flow(inputs, today=today, horizon=horizon)
    report.scenario_projected_periods = scenario_projected_months(
        inputs, scenario_changes, today=today, horizon=horizon
    )
    if account is None:
        # Sinking-fund set-asides are outflows of spendable cash (#670). Like
        # planned items, they are left out of a single-account view.
        from .fund_projection import apply_fund_set_asides

        report.projected_periods = apply_fund_set_asides(
            principal, report.projected_periods, today=today, scope=scope
        )
        report.scenario_projected_periods = apply_fund_set_asides(
            principal, report.scenario_projected_periods, today=today, scope=scope
        )
    report.projection_has_set_asides = any(
        getattr(period, "set_aside_minor", 0) for period in report.projected_periods
    )
    report.scenario_comparison = compare_projected_months(
        report.projected_periods, report.scenario_projected_periods
    )
    report.projection_excludes_planned_items = account is not None
    report.horizon = horizon
    report.scenario_changes = tuple(scenario_changes)
    report.savings_goal_dates = visible_savings_goal_dates(principal, today=today, scope=scope)
    report.projection_inputs = inputs
    report.projection_ended_series = ended
    return report


PLANNED_AUDIT_FIELDS = {
    "scope": "scope", "name": "name", "kind": "kind", "amount": "amount_minor", "date": "start_date",
    "cadence": "cadence", "category": "category_id", "enabled": "enabled", "interval": "end_date",
}


# The item fields a form carries; each group is saved together (see changes_on_stored).
PLANNED_FORM_GROUPS = (
    ("scope",), ("name",), ("kind",), ("amount_minor",), ("start_date", "end_date", "cadence"),
    ("category",), ("replaces_series",),
)
# A payload without one of these keys counts as one that sends it blank.
PLANNED_CLEARED_WHEN_ABSENT = {"end_date": None, "category": None, "replaces_series": None}


def hidden_item_links(principal, item):
    """The links of the item that its edit form cannot offer this member; see hidden_links."""
    return hidden_links(item, {
        "category": visible_rows(Category, principal),
        "replaces_series": visible_rows(RecurringSeries, principal),
    })


# Fields of the edit page that share one question, as they are saved together.
PLANNED_PAGE_GROUPS = (("start_date", "end_date", "cadence"),)


def item_page_values(principal, item):
    """What the edit page shows this member; a link the form can't offer is blank, as no link is."""
    blank = hidden_item_links(principal, item)
    return {
        "name": item.name,
        "kind": item.kind,
        "amount": Decimal(item.amount_minor) / 100,
        "start_date": item.start_date,
        "end_date": item.end_date,
        "cadence": item.cadence,
        "scope": item.scope,
        "category": None if "category" in blank else item.category_id,
        "replaces_series": None if "replaces_series" in blank else item.replaces_series_id,
    }


@transaction.atomic
def save_planned_item(principal, payload, *, item=None, hidden=None, page=None):
    """Create or edit a planned item.

    An edit starts from the item as stored and the payload that changes_on_stored leaves.
    `hidden` is hidden_item_links as the request read the item; without it, as of this call.
    `page` is the OpenedPage the edit came from: it stops the save when the member
    must be asked about a newer value.
    """
    person = _person(principal, check_authenticated=False)
    lock_actor_household(person)
    payload = PLANNED_CLEARED_WHEN_ABSENT | payload
    if item is None:
        item = PlannedItem(owner=person)
        before = stored = None
        unseen = set()
    else:
        shown = shown_values(item, PLANNED_FORM_GROUPS)
        hidden = hidden_item_links(person, item) if hidden is None else hidden
        if payload.get("scope", item.scope) != item.scope:
            hidden = hidden - {"category"}  # A move to another scope chooses its category anew.
        payload = without_hidden_blanks(payload, hidden)
        load_stored(item, PlannedItem.objects.select_for_update(of=("self",)))
        check_can_edit(person, item)
        if page is not None:
            page.check(item_page_values(person, item))
        payload = changes_on_stored(payload, shown, item, PLANNED_FORM_GROUPS)
        before = snapshot(item, PLANNED_AUDIT_FIELDS)
        unseen = hidden_item_links(person, item)
        stored = stored_columns(item)
    household = current_household(person)
    scope = payload["scope"] if stored is None else payload.get("scope", item.scope)
    if scope == PlannedItem.Scope.HOUSEHOLD:
        if household is None:
            raise ValidationError("Join a household before adding a household planned item.")
        assigned_household = household
    else:
        assigned_household = None
    if stored is not None and item.owner_id != person.pk and scope != PlannedItem.Scope.HOUSEHOLD:
        raise PermissionDenied(DENIED)
    was_household = stored is not None and item.scope == PlannedItem.Scope.HOUSEHOLD
    item.scope = scope
    item.household = assigned_household
    item.currency = "USD"
    for name in ("name", "kind", "amount_minor", "start_date", "end_date", "cadence"):
        if stored is None or name in payload:
            setattr(item, name, payload[name])
    if "category" in payload:
        item.category = stored_choice(visible_rows(Category, person), payload["category"], item.category_id)  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    if "replaces_series" in payload:
        item.replaces_series = stored_choice(
            visible_rows(RecurringSeries, person), payload["replaces_series"], item.replaces_series_id  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
        )
    if "enabled" in payload:
        item.enabled = payload["enabled"]
    if stored is None:
        item.save()
        record(person, AuditEvent.Action.RECORD_CREATED, AuditEvent.TargetType.PLANNED_ITEM, item.pk,
               audience=owned_audience(item))
        return item
    save_changed_columns(item, stored)
    changed = changed_names(before, snapshot(item, PLANNED_AUDIT_FIELDS), unseen)
    if changed == ["enabled"]:
        _record_enabled(person, item)
    elif changed:
        record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.PLANNED_ITEM, item.pk,
               audience=owned_audience(item), fields=changed)
    if was_household and item.scope != PlannedItem.Scope.HOUSEHOLD:
        from .chat.services import delete_conversations_without_access

        delete_conversations_without_access(planned_item_ids=(item.pk,))
    return item


def _record_enabled(person, item):
    record(person, AuditEvent.Action.RECORD_ENABLED if item.enabled else AuditEvent.Action.RECORD_DISABLED,
           AuditEvent.TargetType.PLANNED_ITEM, item.pk, audience=owned_audience(item), fields=["enabled"])


@transaction.atomic
def set_planned_item_enabled(principal, item, enabled):
    """Switch the stored item on or off, and write nothing else of it."""
    person = _person(principal, check_authenticated=False)
    lock_actor_household(person)
    load_stored(item, PlannedItem.objects.select_for_update(of=("self",)))
    check_can_edit(person, item)
    if item.enabled == enabled:
        return
    item.enabled = enabled
    item.save(update_fields=("enabled", "updated_at"))
    _record_enabled(person, item)
