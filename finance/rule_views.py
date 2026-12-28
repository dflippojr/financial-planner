from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import first_message
from .access import service_or_404
from .auto_notes import clean_note_line, preview_token
from .auto_note_views import note_undo_for, remember_note_undo
from .category_services import ensure_household_categories
from .households import current_household
from .forms import CategoryRuleForm
from .models import CategoryRule, Person
from .opened_pages import new_page, save_or_ask
from .post_only import post_only
from .rule_services import (
    RULE_PAGE_GROUPS,
    apply_rule,
    apply_rule_note_to_existing,
    list_unreachable_applications,
    list_visible_applications,
    list_visible_rules,
    personal_rule_is_inactive,
    preview_rule,
    reverse_application,
    rule_note_preview,
    rule_page_values,
    save_category_rule,
    set_rule_enabled,
)


def _amount_to_minor(amount):
    if amount is None:
        return None
    return int(amount * 100)


def _save_from_form(request, form, rule_id=None, page=None):
    return save_category_rule(
        request.user,
        rule_id=rule_id,
        owner_kind=form.cleaned_data["owner_kind"],
        description_contains=form.cleaned_data["description_contains"],
        account_id=None if form.cleaned_data["account"] is None else form.cleaned_data["account"].pk,
        min_amount_minor=_amount_to_minor(form.cleaned_data["min_amount"]),
        max_amount_minor=_amount_to_minor(form.cleaned_data["max_amount"]),
        category_id=None if form.cleaned_data["category"] is None else form.cleaned_data["category"].pk,
        priority=form.cleaned_data["priority"],
        enabled=form.cleaned_data["enabled"],
        action=form.cleaned_data["rule_action"],
        note=form.cleaned_data.get("note") or "",
        page=page,
    )


@require_http_methods(["GET", "POST"])
@never_cache
def category_rule_list(request):
    person = Person.objects.filter(user=request.user).first()
    if person is None:
        raise Http404
    household = current_household(person)
    unreachable = list_unreachable_applications(request.user)
    if household is None:
        return render(
            request,
            "finance/category_rules.html",
            {"household": None, "rules": [], "form": None, "unreachable_applications": unreachable},
        )
    ensure_household_categories(household)
    initial = None
    if request.method != "POST":
        initial = {}
        contains = (request.GET.get("description_contains") or "").strip()
        if contains:
            initial["description_contains"] = contains
        category = request.GET.get("category")
        if category:
            initial["category"] = category
    form = CategoryRuleForm(request.POST if request.method == "POST" else None, principal=request.user, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            rule = service_or_404(lambda: _save_from_form(request, form))
        except ValidationError as exc:
            form.add_error(None, first_message(exc, "The rule could not be saved."))
        else:
            return redirect("category-rule-detail", rule_id=rule.pk)
    return render(
        request,
        "finance/category_rules.html",
        {
            "household": household,
            "rules": list_visible_rules(request.user),
            "form": form,
            "unreachable_applications": unreachable,
        },
    )


@post_only("category-rule-list")
@never_cache
def category_rule_application_reverse(request, application_id):
    """Undo an application whose rule this person can no longer open."""
    service_or_404(lambda: reverse_application(request.user, application_id))
    return redirect("category-rule-list")


def _toggle_rule(request, rule, enabled):
    service_or_404(lambda: set_rule_enabled(request.user, rule.pk, enabled))
    return redirect("category-rule-detail", rule_id=rule.pk)


def _note_as_saved(form, _page):
    """The note is stored with single spaces, so a form sent twice counts as saved."""
    return {"note": clean_note_line(form.cleaned_data["note"])} if "note" in form.cleaned_data else {}


def _post_save_rule(request, rule, values):
    """Save the rule, or ask; returns (saved, page) as save_or_ask does."""
    def save(form, page):
        try:
            service_or_404(lambda: _save_from_form(request, form, rule_id=rule.pk, page=page))
        except ValidationError as exc:
            form.add_error(None, first_message(exc, "The rule could not be saved."))
            return False
        return True

    return save_or_ask(
        "rule", values, request.POST, save=save, groups=RULE_PAGE_GROUPS, fill=_note_as_saved,
        build=lambda data: CategoryRuleForm(data, principal=request.user),
    )


def _post_apply_rule(request, rule, errors):
    try:
        version = request.POST.get("rule_version") or None
        service_or_404(lambda: apply_rule(request.user, rule.pk, previewed_version=version))
    except ValidationError as exc:
        errors["apply"] = first_message(exc, "The rule could not be applied.")
        return None
    return redirect("category-rule-detail", rule_id=rule.pk)


def _post_apply_rule_note(request, rule, errors):
    """Add the rule's note to the existing matches the page previewed (#684)."""
    try:
        changed, undo = service_or_404(lambda: apply_rule_note_to_existing(
            request.user, rule.pk, previewed_version=request.POST.get("rule_version") or "",
            expected_token=request.POST.get("preview_token") or "",
        ))
    except ValidationError as exc:
        errors["note"] = first_message(exc, "The note could not be added.")
        return None
    remember_note_undo(request, f"rule:{rule.pk}", undo, len(changed))
    return redirect("category-rule-detail", rule_id=rule.pk)


def _post_reverse_rule(request):
    try:
        application_id = int(request.POST.get("application_id", "0"))
    except (TypeError, ValueError) as exc:
        raise Http404 from exc
    service_or_404(lambda: reverse_application(request.user, application_id))
    return redirect("category-rule-detail", rule_id=int(request.resolver_match.kwargs["rule_id"]))


def _posted_rule_detail(request, rule, action, errors):
    if action == "disable":
        return _toggle_rule(request, rule, False)
    if action == "enable":
        return _toggle_rule(request, rule, True)
    if action == "apply":
        return _post_apply_rule(request, rule, errors)
    if action == "apply_note":
        return _post_apply_rule_note(request, rule, errors)
    if action == "reverse":
        return _post_reverse_rule(request)
    return None


@require_http_methods(["GET", "POST"])
@never_cache
def category_rule_detail(request, rule_id):
    person = Person.objects.filter(user=request.user).first()
    if person is None:
        raise Http404
    rule = CategoryRule.objects.visible_to(request.user).select_related("category", "account").filter(pk=rule_id).first()
    if rule is None:
        raise Http404
    rule.inactive = personal_rule_is_inactive(rule)
    action = request.POST.get("action") if request.method == "POST" else None
    values = rule_page_values(request.user, rule)
    errors = {}
    if action == "save":
        saved, page = _post_save_rule(request, rule, values)
        if saved:
            return redirect("category-rule-detail", rule_id=rule.pk)
    else:
        page = new_page("rule", values, CategoryRuleForm(principal=request.user, initial=values))
        posted = _posted_rule_detail(request, rule, action, errors)
        if posted is not None:
            return posted
    rule, matches = service_or_404(lambda: preview_rule(request.user, rule.pk))
    rule.inactive = personal_rule_is_inactive(rule)
    note_rows, note_left_out = service_or_404(lambda: rule_note_preview(request.user, rule))
    note_token = preview_token(note_rows)
    return render(
        request,
        "finance/category_rule_detail.html",
        {
            "rule": rule,
            "form": page.form,
            "page": page,
            "matches": matches,
            "match_count": len(matches),
            "applications": list_visible_applications(request.user, rule),
            "apply_error": errors.get("apply"),
            "note_rows": note_rows,
            "note_left_out": note_left_out,
            "note_token": note_token,
            "note_error": errors.get("note"),
            "note_undo": note_undo_for(request, f"rule:{rule.pk}"),
        },
    )
