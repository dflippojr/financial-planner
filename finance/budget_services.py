import re
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import prefetch_related_objects
from django.urls import reverse
from django.utils import timezone

from .access import DENIED
from .access import require_person as _person
from .access import visible_rows
from .audit_services import owned_audience, record
from .cash_flow import (
    _combine_category_spending,
    format_minor,
    selected_accounts,
    spending_by_category_report,
    spending_category_detail_url,
)
from .households import current_household
from .ledger_counting import spending_by_category_by_window
from .edit_permission_services import (
    changes_on_stored,
    check_can_edit,
    load_stored,
    save_changed_columns,
    shown_values,
    stored_columns,
)
from .input_limits import BUDGET_MONTH_FLOOR, BUDGET_FUTURE_MONTHS, MAX_CARRY_MONTHS
from .lifecycle_services import lock_actor_household
from .models import Account, AuditEvent, Budget, BudgetAmount, BudgetRolloverReset, Category
from .months import add_months, month_end, month_start
from .opened_pages import BLANK_MARK, mark_of



def validate_budget_month(value, *, today=None):
    month = month_start(value)
    latest = add_months(month_start(today or timezone.localdate()), BUDGET_FUTURE_MONTHS)
    if not BUDGET_MONTH_FLOOR <= month <= latest:
        raise ValidationError("Budget month must be from January 2000 through the next 24 months.")
    return month


DUPLICATE_BUDGET = "An active budget already exists for this category and scope."
BUDGET_ARCHIVED = "This budget is archived, so the amount was not saved."


def parse_month(raw, *, today=None):
    today = today or timezone.localdate()
    if not raw:
        return month_start(today)
    try:
        parts = str(raw).strip().split("-")
        year = int(parts[0])
        month = int(parts[1])
        day = int(parts[2]) if len(parts) >= 3 else 1
        parsed = date(year, month, day)
    except (TypeError, ValueError, IndexError):
        return month_start(today)
    return min(max(month_start(parsed), BUDGET_MONTH_FLOOR),
               add_months(month_start(today), BUDGET_FUTURE_MONTHS))


BUDGET_MONTH_FORMAT_ERROR = "Enter the effective month as YYYY-MM."
_TYPED_MONTH = re.compile(r"[0-9]{4}-[0-9]{2}(?:-[0-9]{2})?")


def parse_budget_month(raw):
    """Parse a typed YYYY-MM or YYYY-MM-DD month into a date, or raise.

    A bare YYYY-MM gives day 1; a full date keeps its typed day. Callers that
    store a budget month pass the result through validate_budget_month, which
    normalizes it to the first of the month.

    Unlike parse_month, which serves lenient URL parameters, this never swaps in
    another month: anything that is not a real month is a ValidationError.
    """
    text = str(raw or "").strip()
    if not _TYPED_MONTH.fullmatch(text):
        raise ValidationError(BUDGET_MONTH_FORMAT_ERROR)
    parts = [int(part) for part in text.split("-")]
    try:
        return date(parts[0], parts[1], parts[2] if len(parts) == 3 else 1)
    except ValueError as exc:
        raise ValidationError(BUDGET_MONTH_FORMAT_ERROR) from exc


def report_scope_for(budget):
    if budget.scope == Budget.Scope.HOUSEHOLD:
        return Account.Scope.HOUSEHOLD
    return ""


def amount_for(budget, month):
    cached = getattr(budget, "_prefetched_objects_cache", {}).get("amounts")
    if cached is not None:
        rows = [row for row in cached if row.effective_month <= month_start(month)]
        row = max(rows, key=lambda row: row.effective_month, default=None)
        return 0 if row is None else row.amount_minor
    row = (
        BudgetAmount.objects.filter(budget=budget, effective_month__lte=month_start(month))
        .order_by("-effective_month")
        .first()
    )
    return 0 if row is None else row.amount_minor


def first_effective_month(budget):
    """The month of a budget's earliest amount, or None if it has none.

    A budget counts only from this month (#851): earlier months neither show
    it, cover spending with it, alert on it nor carry rollover from it.
    """
    cached = getattr(budget, "_prefetched_objects_cache", {}).get("amounts")
    if cached is not None:
        return min((row.effective_month for row in cached), default=None)
    if budget.pk is None:
        return None
    return (
        BudgetAmount.objects.filter(budget=budget)
        .order_by("effective_month")
        .values_list("effective_month", flat=True)
        .first()
    )


def budget_started(budget, month):
    first = first_effective_month(budget)
    return first is not None and first <= month_start(month)


def _spent_from_report(budget, report):
    if budget.category_id is None:
        return report.total_spending_minor
    category = budget.category
    if category.code == Category.Code.UNCATEGORIZED:
        key = "uncategorized"
    else:
        key = str(category.pk)
    for row in report.rows:
        if row.key == key:
            return row.spending_minor
    return 0


def visible_categories_by_id(principal):
    return {item.pk: item for item in Category.objects.visible_to(principal)}


def _reports_for_months(principal, months, scope, accounts=None, named=None):
    """Budget-only report data, using the report's account and category semantics."""
    months = list(months)
    selected = selected_accounts(principal, scope=scope, cash_flow_only=True, accounts=accounts)
    if named is None:
        named = visible_categories_by_id(principal)
    totals = spending_by_category_by_window(
        principal, [(month, month_end(month)) for month in months], accounts=selected
    )
    reports = {}
    for month, (total, by_category) in zip(months, totals, strict=True):
        combined = _combine_category_spending(by_category, named)
        reports[month] = SimpleNamespace(
            total_spending_minor=total,
            rows=[SimpleNamespace(key=item["filter_value"], spending_minor=item["spending_minor"])
                  for item in combined.values()],
        )
    return reports


def last_reset_month(budget, month):
    cached = getattr(budget, "_prefetched_objects_cache", {}).get("rollover_resets")
    if cached is not None:
        return max((row.month for row in cached
                    if row.month <= month_start(month)
                    and (budget.rollover_enabled_at is None or row.created_at >= budget.rollover_enabled_at)),
                   default=None)
    resets = BudgetRolloverReset.objects.filter(budget=budget, month__lte=month_start(month))
    if budget.rollover_enabled_at is not None:
        resets = resets.filter(created_at__gte=budget.rollover_enabled_at)
    row = resets.order_by("-month").first()
    return None if row is None else row.month


def carry_start_month(budget, month):
    if not budget.rollover_enabled or budget.rollover_started_month is None:
        return None
    start = max(month_start(budget.rollover_started_month), BUDGET_MONTH_FLOOR,
                add_months(month_start(month), -MAX_CARRY_MONTHS))
    first = first_effective_month(budget)
    if first is not None and first > start:
        start = first
    reset = last_reset_month(budget, month)
    if reset is not None and reset > start:
        start = reset
    return start


def _iter_months(start, end_inclusive):
    current = month_start(start)
    last = month_start(end_inclusive)
    while current <= last:
        yield current
        current = add_months(current, 1)


def carry_for(budget, month, reports):
    start = carry_start_month(budget, month)
    if start is None:
        return 0
    prior = add_months(month, -1)
    if start > prior:
        return 0
    total = 0
    for window in _iter_months(start, prior):
        total += amount_for(budget, window) - _spent_from_report(budget, reports[window])
    return total


def drilldown_url(budget, month):
    start = month_start(month)
    end = month_end(month)
    query = {"date_from": start.isoformat(), "date_to": end.isoformat()}
    scope = report_scope_for(budget)
    if scope:
        query["scope"] = scope
    if budget.category_id is not None:
        if budget.category.code == Category.Code.UNCATEGORIZED:
            query["category"] = "uncategorized"
        else:
            query["category"] = str(budget.category_id)
    return f"{reverse('transaction-list')}?{urlencode(query)}"


def budget_label(budget, visible_category_ids):
    """A budget's name as this viewer may see it; a category that left the
    viewer's household reads as Uncategorized rather than its live name."""
    if budget.category_id is None:
        return "Overall spending"
    if budget.category_id not in visible_category_ids:
        return "Uncategorized"
    return budget.category.name


def spent_percent(spent_minor, available_minor):
    """Whole percent of the month's allowance spent, 0 to 100: one rule for every budget view."""
    if available_minor > 0:
        return min(100, max(0, round((spent_minor / available_minor) * 100)))
    return 100 if spent_minor > 0 else 0


def progress_for(budget, month, reports, visible_category_ids):
    amount_minor = amount_for(budget, month)
    spent_minor = _spent_from_report(budget, reports[month_start(month)])
    carry_minor = carry_for(budget, month, reports)
    available_minor = amount_minor + carry_minor if budget.rollover_enabled else amount_minor
    remaining_minor = available_minor - spent_minor
    over_by_minor = max(-remaining_minor, 0)
    percent = spent_percent(spent_minor, available_minor)
    name = budget_label(budget, visible_category_ids)
    return SimpleNamespace(
        budget=budget,
        name=name,
        amount_minor=amount_minor,
        amount_display=format_minor(amount_minor),
        carry_minor=carry_minor,
        carry_display=format_minor(carry_minor),
        spent_minor=spent_minor,
        spent_display=format_minor(spent_minor),
        available_minor=available_minor,
        available_display=format_minor(available_minor),
        remaining_minor=remaining_minor,
        remaining_display=format_minor(remaining_minor),
        over_budget=over_by_minor > 0,
        over_by_minor=over_by_minor,
        over_by_display=format_minor(over_by_minor),
        percent=percent,
        drilldown_url=drilldown_url(budget, month),
        rollover_enabled=budget.rollover_enabled,
        archived=budget.status == Budget.Status.ARCHIVED,
    )


def progress_snapshot(budget, month, principal):
    return progress_snapshots([budget], month, principal)[budget.pk]


def progress_snapshots(budgets, month, principal):
    """Share report reads across a member's budgets, keeping scopes separate."""
    month = month_start(month)
    budgets = list(budgets)
    prefetch_related_objects(budgets, "category", "amounts", "rollover_resets")
    groups = {}
    for budget in budgets:
        groups.setdefault(report_scope_for(budget), []).append(budget)
    named = visible_categories_by_id(principal)
    cards = {}
    for scope, group in groups.items():
        reports = _reports_for_months(principal, _needed_months(group, month), scope, named=named)
        cards.update({budget.pk: progress_for(budget, month, reports, named) for budget in group})
    return cards


def _needed_months(budgets, month):
    needed = {month_start(month)}
    for budget in budgets:
        start = carry_start_month(budget, month)
        if start is None:
            continue
        prior = add_months(month, -1)
        if start <= prior:
            needed.update(_iter_months(start, prior))
    return sorted(needed)


def month_budget_cards(principal, month, *, include_archived=False, accounts=None, include_household=True):
    month = month_start(month)
    budgets = Budget.objects.visible_to(principal).select_related("category").prefetch_related(
        "amounts", "rollover_resets"
    )
    if not include_archived:
        budgets = budgets.filter(status=Budget.Status.ACTIVE)
    if not include_household:
        person = _person(principal, check_authenticated=False)
        budgets = budgets.filter(scope=Budget.Scope.PRIVATE, owner=person)
    budgets = [budget for budget in budgets.order_by("scope", "category__name", "pk")
               if budget_started(budget, month)]
    by_scope = {}
    for budget in budgets:
        by_scope.setdefault(report_scope_for(budget), []).append(budget)
    named = visible_categories_by_id(principal)
    cards = []
    for scope, group in by_scope.items():
        months = _needed_months(group, month)
        reports = _reports_for_months(principal, months, scope, accounts=accounts, named=named)
        for budget in group:
            cards.append(progress_for(budget, month, reports, named))
    cards.sort(key=lambda card: (card.budget.scope, card.name.lower(), card.budget.pk))
    return cards


COVERAGE_SCOPES = ("", Account.Scope.PRIVATE, Account.Scope.HOUSEHOLD)


def parse_coverage_scope(raw):
    return raw if raw in COVERAGE_SCOPES else ""


def _report_key(category):
    return "uncategorized" if category.code == Category.Code.UNCATEGORIZED else str(category.pk)


def _spending_category_url(month, *, scope, key):
    """The Spending category view for the month and scope: it applies the report's
    own transfer and refund rules, where the Transactions list judges a transfer
    by every visible leg even in Household scope."""
    return spending_category_detail_url(key, month, month_end(month), scope=scope)


def budget_coverage(principal, month, *, scope=""):
    """Category-budgeted spending against the month's total, with the gap by category (#725).

    The total and the per-category amounts are the Spending page's own report for
    the month and account scope, so refunds, transfers and untracked transfers
    count exactly as they do there. Only category budgets cover spending (owner
    decision on #725); an overall budget never does. A budget covers the accounts
    it measures: a private budget every account the viewer sees, a household
    budget household accounts only, so with All accounts a category with only a
    household budget leaves its private-account spending in the gap.
    """
    month = month_start(month)
    scope = parse_coverage_scope(scope)
    report = spending_by_category_report(principal, date_from=month, date_to=month_end(month), scope=scope)
    budgets = (
        visible_rows(Budget, principal)
        .filter(status=Budget.Status.ACTIVE, category__isnull=False)
        # A budget covers spending only from its first amount (#851).
        .filter(amounts__effective_month__lte=month)
        .select_related("category")
        .distinct()
    )
    private_keys = set()
    household_keys = set()
    for budget in budgets:
        key = _report_key(budget.category)
        (private_keys if budget.scope == Budget.Scope.PRIVATE else household_keys).add(key)
    household_keys -= private_keys
    # What a household budget leaves uncovered, by category: private-account spending.
    # Under All accounts this is the Private report, never All minus the Household
    # report: both All and Private judge transfers and refunds by every visible leg,
    # while a household-only selection judges them by household legs alone (#297),
    # so a household-to-private transfer is spending there and nothing here.
    private_spending = {}
    if household_keys and scope == "":
        private = spending_by_category_report(
            principal, date_from=month, date_to=month_end(month), scope=Account.Scope.PRIVATE
        )
        private_spending = {row.key: row.spending_minor for row in private.rows}
    budgeted_minor = 0
    gap_rows = []
    for row in report.rows:
        if row.key in private_keys:
            covered = row.spending_minor
        elif row.key in household_keys and scope == Account.Scope.HOUSEHOLD:
            covered = row.spending_minor
        elif row.key in household_keys and scope == "":
            covered = row.spending_minor - private_spending.get(row.key, 0)
        else:
            covered = 0
        budgeted_minor += covered
        gap_minor = row.spending_minor - covered
        if gap_minor == 0:
            continue
        # With All accounts, a household budget covers the shared accounts; what is left is private.
        partial = scope == "" and row.key in household_keys
        gap_rows.append(SimpleNamespace(
            key=row.key,
            name=row.name,
            spending_minor=gap_minor,
            spending_display=format_minor(gap_minor),
            private_only=partial,
            drilldown_url=_spending_category_url(
                month, scope=Account.Scope.PRIVATE if partial else scope, key=row.key
            ),
        ))
    gap_rows.sort(key=lambda item: (-item.spending_minor, item.name.lower()))
    total_minor = report.total_spending_minor
    gap_total = total_minor - budgeted_minor
    spending_query = {"date_from": month.isoformat(), "date_to": month_end(month).isoformat(), "grouping": "month"}
    if scope:
        spending_query["scope"] = scope
    return SimpleNamespace(
        scope=scope,
        total_spending_minor=total_minor,
        total_spending_display=format_minor(total_minor),
        budgeted_minor=budgeted_minor,
        budgeted_display=format_minor(budgeted_minor),
        gap_minor=gap_total,
        gap_display=format_minor(gap_total),
        gap_rows=gap_rows,
        spending_url=f"{reverse('spending-by-category')}?{urlencode(spending_query)}",
    )


NEAR_LIMIT_PERCENT = 85


def dashboard_budget_summary(principal, *, today=None):
    today = today or timezone.localdate()
    month = month_start(today)
    cards = month_budget_cards(principal, month)
    over_count = sum(1 for card in cards if card.over_budget)
    remaining_count = len(cards) - over_count
    overall_cards = [card for card in cards if card.budget.category_id is None]
    # One meter per overall budget, never a sum: a private budget already counts
    # household accounts, so adding a household one would count them twice.
    meters = [
        _budget_meter(card.spent_minor, card.available_minor, today, carry_minor=card.carry_minor,
                      label=f"{card.budget.get_scope_display()} overall", scope=card.budget.scope)
        for card in overall_cards
    ]
    if not meters and cards:
        # The fallback (#847): spending within category budgets against their sum, each
        # category once (#866). A private budget already measures household accounts, so
        # where both scopes budget a category the private one counts, as coverage does (#725).
        counted = one_budget_per_category(cards)
        over_category_count = sum(1 for card in counted if card.over_budget)
        meters = [_budget_meter(sum(card.spent_minor for card in counted),
                                sum(card.available_minor for card in counted), today,
                                label="This month", caption="Sum of category budgets", fallback=True,
                                over_category_count=over_category_count)]
    # Phone home shows the few budgets that need a look first: over, the furthest over
    # for their size first (#866), then closest to the limit.
    top_cards = sorted(cards, key=_attention_order)
    return SimpleNamespace(
        month=month,
        cards=cards,
        top_cards=top_cards[:3],
        attention_cards=[card for card in top_cards if card.over_budget or card.percent >= NEAR_LIMIT_PERCENT],
        count=len(cards),
        over_count=over_count,
        remaining_count=remaining_count,
        meters=meters,
    )


def one_budget_per_category(cards):
    """Category budget cards with one per category: the private budget where both scopes have one."""
    private_categories = {card.budget.category_id for card in cards if card.budget.scope == Budget.Scope.PRIVATE}
    return [
        card for card in cards
        if card.budget.category_id is not None
        and (card.budget.scope == Budget.Scope.PRIVATE or card.budget.category_id not in private_categories)
    ]


def _attention_order(card):
    """Over budget first, by over-by over the available total, largest first; a card with
    nothing (or less) available and any spending ranks above every finite ratio. Then the
    rest by percent spent; ties by name."""
    if card.over_budget:
        if card.available_minor <= 0:
            return (0, 0, 0, card.name.lower())
        return (0, 1, -Fraction(card.over_by_minor, card.available_minor), card.name.lower())
    return (1, 0, -card.percent, card.name.lower())


def _budget_meter(spent_minor, available_minor, today, *, label, carry_minor=0, scope="", caption="",
                  fallback=False, over_category_count=0):
    """One home "this month" meter (#847): spent of the month's total, with the pace to date.

    The total is available_minor, what the month allows (the amount plus any rollover
    carry): the base the Budgets page measures percent, left and over by against, so
    "of", the bar, the percent and "over by" always agree. Pace uses it too: expected
    spend to date is total x day of month / days in month, in whole minor units.
    """
    days = month_end(today).day
    remaining_minor = available_minor - spent_minor
    over_by_minor = max(-remaining_minor, 0)
    percent = spent_percent(spent_minor, available_minor)
    pace_minor = available_minor * today.day // days
    pace_delta_minor = spent_minor - pace_minor
    if pace_delta_minor > 0:
        pace_state = "over"
    elif pace_delta_minor < 0:
        pace_state = "under"
    else:
        pace_state = "on"
    return SimpleNamespace(
        label=label,
        scope=scope,
        caption=caption,
        fallback=fallback,
        over_category_count=over_category_count,
        spent_minor=spent_minor,
        spent_display=format_minor(spent_minor),
        amount_minor=available_minor,
        amount_display=format_minor(available_minor),
        carry_minor=carry_minor,
        carry_display=format_minor(abs(carry_minor)),
        remaining_minor=remaining_minor,
        remaining_display=format_minor(remaining_minor),
        over_budget=over_by_minor > 0,
        over_by_minor=over_by_minor,
        over_by_display=format_minor(over_by_minor),
        percent=percent,
        day=today.day,
        days_in_month=days,
        pace_minor=pace_minor,
        pace_display=format_minor(pace_minor),
        pace_percent=round(today.day * 100 / days, 1),
        pace_state=pace_state,
        pace_delta_minor=abs(pace_delta_minor),
        pace_delta_display=format_minor(abs(pace_delta_minor)),
    )


def _ensure_unique_active(person, *, scope, household, category, budget=None):
    qs = Budget.objects.filter(status=Budget.Status.ACTIVE, scope=scope, category=category)
    if scope == Budget.Scope.PRIVATE:
        qs = qs.filter(owner=person)
    else:
        qs = qs.filter(household=household)
    if budget is not None:
        qs = qs.exclude(pk=budget.pk)
    if qs.exists():
        raise ValidationError(DUPLICATE_BUDGET)


_FROM = "from-"  # In the marks of the edit page: the amount from a month on.


def budget_page_values(budget, month):
    """What the edit page shows as the amount for `month`, and every month that has an amount of its own.

    The member can enter another month than the page was opened for, and the save
    replaces the amount of that one. The months have no field; only their marks go along.
    """
    amounts = {
        row.effective_month: Decimal(row.amount_minor) / 100
        for row in BudgetAmount.objects.filter(budget=budget).order_by("effective_month")
    }
    until = [amount for start, amount in amounts.items() if start <= month_start(month)]
    return {
        "amount": until[-1] if until else None,
        **{f"{_FROM}{start:%Y-%m}": amount for start, amount in amounts.items()},
    }


def budget_marks_for(marks, month):
    """The marks of a budget's page with the mark of its amount as it was for `month` when the page was opened."""
    months = {name: mark for name, _, mark in (part.partition(":") for part in marks.split()) if name.startswith(_FROM)}
    if not months:
        return marks
    until = [name for name in sorted(months) if name <= f"{_FROM}{month:%Y-%m}"]
    amount = months[until[-1]] if until else BLANK_MARK
    return " ".join([f"amount:{amount}", *(f"{name}:{mark}" for name, mark in months.items())])


def budget_marks_after_question(page, month):
    """The marks of a page that came back with a question: it named the amount for `month` only."""
    return f"{page.marks} {_FROM}{month:%Y-%m}:{mark_of(page.values['amount'])}"


def save_budget(principal, payload, *, budget=None, page=None):
    """Create a budget, or set its amount from a month on.

    An edit starts from the budget as stored. It writes the amount when it differs from
    the one read before the locks, or when the month has no amount of its own yet.
    `page` is the OpenedPage the edit came from; it stops the save to ask. An archived
    budget is refused before that, as no answer could save it.
    """
    try:
        with transaction.atomic():
            return _save_budget(principal, payload, budget, page)
    except IntegrityError as exc:
        raise ValidationError(DUPLICATE_BUDGET) from exc


def _save_budget(principal, payload, budget, page):
    person = _person(principal, check_authenticated=False)
    stored = shown_amount = None
    if budget is not None:
        shown_amount = amount_for(budget, payload["effective_month"])
        shown = shown_values(budget, (("scope",),))
        lock_actor_household(person)
        load_stored(budget, Budget.objects.select_for_update(of=("self",)))
        payload = changes_on_stored(payload, shown, budget, (("scope",),))
        stored = stored_columns(budget)
        check_can_edit(person, budget)
        if budget.status == Budget.Status.ARCHIVED:
            raise ValidationError(BUDGET_ARCHIVED)
        if page is not None:
            page.check(budget_page_values(budget, payload["effective_month"]))
        if budget.scope != payload.get("scope", budget.scope) and budget.owner_id != person.pk:
            raise PermissionDenied(DENIED)
        incoming_category = payload.get("category")
        incoming_id = None if incoming_category is None else incoming_category.pk
        if budget.category_id != incoming_id:
            raise ValidationError("A budget's category cannot be changed. Archive it and add a new one.")
    household = current_household(person)
    scope = payload["scope"] if budget is None else payload.get("scope", budget.scope)
    if scope == Budget.Scope.HOUSEHOLD:
        if household is None:
            raise ValidationError("Join a household before adding a household budget.")
        assigned_household = household
    else:
        assigned_household = None
    category = payload.get("category")
    if category is not None:
        if not Category.objects.visible_to(principal).filter(pk=category.pk).exists():
            raise PermissionDenied(DENIED)
        if assigned_household is not None and category.household_id != assigned_household.pk:
            raise PermissionDenied(DENIED)
    effective_month = validate_budget_month(payload["effective_month"])
    amount_minor = payload["amount_minor"]
    if amount_minor <= 0:
        raise ValidationError("Budget amount must be greater than zero.")
    if budget is None:
        budget = Budget(owner=person)
    _ensure_unique_active(
        person,
        scope=scope,
        household=assigned_household,
        category=category,
        budget=budget,
    )
    is_new = stored is None
    was_household = not is_new and budget.scope == Budget.Scope.HOUSEHOLD
    changed = ["scope"] if not is_new and budget.scope != scope else []
    budget.scope = scope
    budget.household = assigned_household
    if stored is None:
        budget.category = category
        if payload.get("rollover_enabled"):
            budget.rollover_enabled = True
            budget.rollover_started_month = effective_month
            budget.rollover_enabled_at = timezone.now()
        budget.save()
    else:
        save_changed_columns(budget, stored)
    own_amount = BudgetAmount.objects.filter(budget=budget, effective_month=effective_month).first()
    if own_amount is None or amount_minor != shown_amount:
        if not is_new and (own_amount is None or own_amount.amount_minor != amount_minor):
            changed.append("amount")
        BudgetAmount.objects.update_or_create(
            budget=budget,
            effective_month=effective_month,
            defaults={"amount_minor": amount_minor, "currency": "USD"},
        )
    if is_new or changed:
        record(person, AuditEvent.Action.RECORD_CREATED if is_new else AuditEvent.Action.RECORD_EDITED,
               AuditEvent.TargetType.BUDGET, budget.pk, audience=owned_audience(budget), fields=changed)
    if was_household and budget.scope != Budget.Scope.HOUSEHOLD:
        from .chat.services import delete_conversations_without_access

        delete_conversations_without_access(budget_ids=(budget.pk,))
    return budget


def set_budget_archived(principal, budget, archived):
    person = _person(principal, check_authenticated=False)
    check_can_edit(person, budget)
    if archived:
        if budget.status == Budget.Status.ARCHIVED:
            return budget
        budget.status = Budget.Status.ARCHIVED
        budget.archived_at = timezone.now()
    else:
        _ensure_unique_active(
            person,
            scope=budget.scope,
            household=budget.household,
            category=budget.category,
            budget=budget,
        )
        budget.status = Budget.Status.ACTIVE
        budget.archived_at = None
    try:
        with transaction.atomic():
            budget.save(update_fields=("status", "archived_at", "updated_at"))
            record(person, AuditEvent.Action.RECORD_ARCHIVED if archived else AuditEvent.Action.RECORD_RESTORED,
                   AuditEvent.TargetType.BUDGET, budget.pk, audience=owned_audience(budget), fields=("status",))
    except IntegrityError as exc:
        raise ValidationError(DUPLICATE_BUDGET) from exc
    return budget


def _new_rollover_period_start(budget):
    """Start a rollover period strictly after every existing reset.

    A reset and re-enabling can share a clock tick, so "now" alone would let
    an old reset count in the new period.
    """
    started = timezone.now()
    latest = (
        BudgetRolloverReset.objects.filter(budget=budget)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    if latest is not None and latest >= started:
        started = latest + timedelta(microseconds=1)
    return started


@transaction.atomic
def set_budget_rollover(principal, budget, enabled, *, month):
    person = _person(principal, check_authenticated=False)
    check_can_edit(person, budget)
    month = validate_budget_month(month)
    was_enabled = budget.rollover_enabled
    if enabled:
        turning_on = not budget.rollover_enabled
        budget.rollover_enabled = True
        if budget.rollover_started_month is None:
            # Never before the first amount, so no carry builds from months it did not exist (#851).
            first = first_effective_month(budget)
            budget.rollover_started_month = month if first is None else max(month, first)
        if turning_on:
            budget.rollover_enabled_at = _new_rollover_period_start(budget)
    else:
        budget.rollover_enabled = False
        budget.rollover_started_month = None
    budget.save(
        update_fields=("rollover_enabled", "rollover_started_month", "rollover_enabled_at", "updated_at")
    )
    if was_enabled != bool(enabled):
        record(person, AuditEvent.Action.ROLLOVER_TOGGLED, AuditEvent.TargetType.BUDGET, budget.pk,
               audience=owned_audience(budget), fields=("rollover",))
    return budget


def reset_budget_rollover(principal, budget, *, month):
    person = _person(principal, check_authenticated=False)
    check_can_edit(person, budget)
    month = validate_budget_month(month)
    try:
        with transaction.atomic():
            # Replace rather than update, so created_at marks this reset and it counts
            # in the current rollover period (which ignores resets created earlier).
            BudgetRolloverReset.objects.filter(budget=budget, month=month).delete()
            reset = BudgetRolloverReset.objects.create(budget=budget, month=month, actor=person)
            # Never earlier than the current period's start, so a reset made in the
            # same clock tick as re-enabling still counts in the new period.
            if budget.rollover_enabled_at is not None and reset.created_at < budget.rollover_enabled_at:
                BudgetRolloverReset.objects.filter(pk=reset.pk).update(created_at=budget.rollover_enabled_at)
            record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.BUDGET, budget.pk,
                   audience=owned_audience(budget), fields=("rollover",), metadata={"history_id": reset.pk})
    except IntegrityError as exc:
        raise ValidationError("Could not reset rollover for this month.") from exc
    return budget
