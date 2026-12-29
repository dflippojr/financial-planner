from calendar import month_name
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import prefetch_related_objects
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import request_person as _person
from .access import service_or_404
from .budget_services import (
    BUDGET_ARCHIVED,
    NEAR_LIMIT_PERCENT,
    amount_for,
    budget_coverage,
    budget_label,
    budget_marks_after_question,
    budget_marks_for,
    budget_page_values,
    month_budget_cards,
    parse_budget_month,
    parse_coverage_scope,
    parse_month,
    reset_budget_rollover,
    save_budget,
    set_budget_archived,
    set_budget_rollover,
    validate_budget_month,
    visible_categories_by_id,
)
from .households import current_household
from .forms import BudgetForm
from .models import Budget
from .months import add_months
from .opened_pages import ASKED_FIELD, MARK_FIELD, asked_about, new_page, save_or_ask
from .post_only import post_only


def _visible_budget(user, budget_id):
    return get_object_or_404(Budget.objects.visible_to(user), pk=budget_id)


def _list_url(month, scope=""):
    query = {"month": month.isoformat()[:7]}
    if scope:
        query["scope"] = scope
    return f"{reverse('budgets')}?{urlencode(query)}"


COVERAGE_SCOPE_LABELS = (("", "All accounts"), ("private", "Private"), ("household", "Household"))


def _form(request, person, data=None, instance=None, *, month):
    household = current_household(person)
    initial = {"effective_month": month.isoformat()[:7], "scope": Budget.Scope.PRIVATE}
    if instance is not None and data is None:
        amount_minor = amount_for(instance, month)
        initial = {
            "scope": instance.scope,
            "category": instance.category,
            "amount": Decimal(amount_minor) / Decimal(100) if amount_minor else None,
            "effective_month": month.isoformat()[:7],
            "rollover_enabled": instance.rollover_enabled,
        }
    return BudgetForm(
        data,
        principal=request.user,
        has_household=household is not None,
        edit=instance is not None,
        initial=initial,
    )


@require_http_methods(["GET", "POST"])
@never_cache
def budget_list(request):
    person = _person(request)
    month = parse_month(request.GET.get("month") or request.POST.get("month"))
    scope = parse_coverage_scope(request.GET.get("scope", ""))
    form = _form(request, person, request.POST if request.method == "POST" else None, month=month)
    if request.method == "POST" and form.is_valid():
        try:
            save_budget(request.user, form.save_payload())
            return redirect(_list_url(month))
        except ValidationError as exc:
            form.add_error(None, exc)
        except PermissionDenied as exc:
            raise Http404 from exc
    cards = month_budget_cards(request.user, month)
    # Phone cards: the overall total first, then categories over their limit, then near it.
    overall_cards = [card for card in cards if card.budget.category_id is None]
    category_cards = sorted(
        (card for card in cards if card.budget.category_id is not None),
        key=lambda card: (not card.over_budget, card.percent < NEAR_LIMIT_PERCENT, -card.percent, card.name.lower()),
    )
    # Desktop side column: the same category rows, only those over or near their limit.
    attention_cards = [card for card in category_cards if card.over_budget or card.percent >= NEAR_LIMIT_PERCENT]
    previous_month = add_months(month, -1)
    next_month = add_months(month, 1)
    return render(
        request,
        "finance/budgets.html",
        {
            "cards": cards,
            "overall_cards": overall_cards,
            "category_cards": category_cards,
            "attention_cards": attention_cards,
            "add_form": form,
            "month": month,
            "month_label": f"{month_name[month.month]} {month.year}",
            "previous_url": _list_url(previous_month, scope),
            "next_url": _list_url(next_month, scope),
            "coverage": budget_coverage(request.user, month, scope=scope),
            "coverage_scopes": [
                {"label": label, "url": _list_url(month, value), "current": value == scope}
                for value, label in COVERAGE_SCOPE_LABELS
            ],
        },
    )


@require_http_methods(["GET", "POST"])
@never_cache
def budget_edit(request, budget_id):
    person = _person(request)
    budget = _visible_budget(request.user, budget_id)
    prefetch_related_objects([budget], "amounts")  # The save compares with the amounts as read here.
    month = parse_month(request.GET.get("month") or request.POST.get("month"))
    if request.method == "POST":
        archived = budget.status == Budget.Status.ARCHIVED
        if not archived:
            saved, page = _save_budget_page(request, person, budget, month)
            # The save read the budget again under its locks.
            archived = not saved and budget.status == Budget.Status.ARCHIVED
        if archived:
            messages.error(request, BUDGET_ARCHIVED)
        if archived or saved:
            return redirect(_list_url(month))
    else:
        page = new_page("budget", budget_page_values(budget, month), _form(request, person, instance=budget, month=month))
    return render(
        request,
        "finance/budget_edit.html",
        {"budget": budget, "form": page.form, "page": page, "month": month, "cancel_url": _list_url(month)},
    )


def _save_budget_page(request, person, budget, page_month):
    """Save the amount for the month that was entered; returns (saved, page) as save_or_ask does."""
    def valid(text):
        try:
            return validate_budget_month(parse_budget_month(text))
        except ValidationError:
            return None

    post = request.POST.copy()
    asked_month = valid(asked_about(post))
    # The form refuses a month that is not valid; until then the page goes on with the one it was about.
    month = valid(post.get("effective_month")) or asked_month or page_month
    if month != asked_month:
        post.pop(ASKED_FIELD, None)  # An answer counts only for the month that its question named.
    post[MARK_FIELD] = budget_marks_for(post.get(MARK_FIELD, ""), month)

    def save(form, page):
        if page.kept_newer("amount"):
            return True  # The form changes nothing else, so there is nothing to write.
        payload = form.save_payload()
        payload["scope"] = budget.scope
        payload["category"] = budget.category
        try:
            save_budget(request.user, payload, budget=budget, page=page)
        except ValidationError as exc:
            form.add_error(None, exc)
            return False
        except PermissionDenied as exc:
            raise Http404 from exc
        return True

    saved, page = save_or_ask(
        "budget", budget_page_values(budget, month), post, save=save,
        build=lambda data: _form(request, person, data, instance=budget, month=page_month),
    )
    if page.questions:
        page.about = f"{month:%Y-%m}"
        page.marks = budget_marks_after_question(page, month)
    return saved, page


@post_only("budgets")
@never_cache
def budget_archive(request, budget_id):
    budget = _visible_budget(request.user, budget_id)
    month = parse_month(request.POST.get("month"))
    service_or_404(lambda: set_budget_archived(request.user, budget, True), also=(ValidationError,))
    return redirect(_list_url(month))


@post_only("budgets")
@never_cache
def budget_rollover_toggle(request, budget_id):
    budget = _visible_budget(request.user, budget_id)
    month = parse_month(request.POST.get("month"))
    enabled = request.POST.get("enabled") == "1"
    service_or_404(lambda: set_budget_rollover(request.user, budget, enabled, month=month), also=(ValidationError,))
    return redirect(_list_url(month))


@require_http_methods(["GET", "POST"])
@never_cache
def budget_rollover_reset(request, budget_id):
    budget = _visible_budget(request.user, budget_id)
    month = parse_month(request.GET.get("month") or request.POST.get("month"))
    if request.method == "POST":
        service_or_404(lambda: reset_budget_rollover(request.user, budget, month=month), also=(ValidationError,))
        return redirect(_list_url(month))
    return render(
        request,
        "finance/budget_rollover_reset.html",
        {
            "budget": budget,
            "budget_label": budget_label(budget, visible_categories_by_id(request.user)),
            "month": month,
            "month_label": f"{month_name[month.month]} {month.year}",
            "cancel_url": _list_url(month),
        },
    )
