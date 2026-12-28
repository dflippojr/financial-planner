from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import request_person as _person
from .access import service_or_404
from .access import visible_rows
from .households import current_household
from .forms import PlannedItemForm
from .models import PlannedItem, SavingsGoal
from .opened_pages import new_page, save_or_ask
from .post_only import post_only
from .savings_goal_services import goal_progress
from .planning_services import (
    PLANNED_PAGE_GROUPS,
    hidden_item_links,
    item_page_values,
    save_planned_item,
    set_planned_item_enabled,
)


def _attach_funding_cards(user, items):
    """Give each planned expense its funding goal's progress (#670) when the viewer sees that goal."""
    today = timezone.localdate()
    by_item = {
        goal.funds_planned_item_id: goal
        for goal in visible_rows(SavingsGoal, user)
        .filter(share_of_account=True, funds_planned_item_id__in=[item.pk for item in items])
        .select_related("owner", "funds_planned_item", "linked_account")
    }
    for item in items:
        goal = by_item.get(item.pk)
        item.funding_card = goal_progress(user, goal, today=today) if goal is not None else None


def _visible_item(user, item_id):
    return get_object_or_404(PlannedItem.objects.visible_to(user), pk=item_id)


def _prefill_from_query(query):
    initial = {}
    for key in ("name", "kind", "amount", "start_date", "end_date", "cadence", "scope"):
        value = query.get(key)
        if value:
            initial[key] = value
    return initial


def _form(request, person, data=None, instance=None, extra_initial=None):
    household = current_household(person)
    initial = None
    if instance is not None and data is None:
        initial = item_page_values(request.user, instance)
    if extra_initial:
        initial = {**(initial or {}), **extra_initial}
    return PlannedItemForm(
        data,
        principal=request.user,
        has_household=household is not None,
        household_only=instance is not None and instance.owner_id != person.pk,
        current_series_id=instance.replaces_series_id if instance is not None else None,
        initial=initial,
    )


@require_http_methods(["GET", "POST"])
@never_cache
def planned_item_list(request):
    person = _person(request)
    extra = _prefill_from_query(request.GET) if request.method == "GET" else None
    form = _form(request, person, request.POST if request.method == "POST" else None, extra_initial=extra)
    if request.method == "POST" and form.is_valid():
        service_or_404(lambda: save_planned_item(request.user, form.save_payload()), also=(ValidationError,))
        return redirect("planned-items")
    items = list(PlannedItem.objects.visible_to(request.user).order_by("start_date", "name", "pk"))
    _attach_funding_cards(request.user, items)
    return render(
        request,
        "finance/planned_items.html",
        {"items": items, "add_form": form},
    )


@require_http_methods(["GET", "POST"])
@never_cache
def planned_item_edit(request, item_id):
    person = _person(request)
    item = _visible_item(request.user, item_id)
    values = item_page_values(request.user, item)
    if request.method == "POST":
        hidden = set()

        def build(data):
            nonlocal hidden
            hidden = hidden_item_links(request.user, item)  # What the form cannot show, as of this read.
            return _form(request, person, data, instance=item)

        def save(form, page):
            service_or_404(
                lambda: save_planned_item(request.user, form.save_payload(), item=item, hidden=hidden, page=page),
                also=(ValidationError,),
            )
            return True

        saved, page = save_or_ask(
            "planned item", values, request.POST, build=build, save=save, groups=PLANNED_PAGE_GROUPS
        )
        if saved:
            return redirect("planned-items")
    else:
        form = _form(request, person, instance=item, extra_initial=_prefill_from_query(request.GET))
        page = new_page("planned item", values, form)
    return render(request, "finance/planned_item_edit.html", {"item": item, "form": page.form, "page": page})


@post_only("planned-items")
@never_cache
def planned_item_disable(request, item_id):
    item = _visible_item(request.user, item_id)
    service_or_404(lambda: set_planned_item_enabled(request.user, item, False), also=(ValidationError,))
    return redirect("planned-items")


@post_only("planned-items")
@never_cache
def planned_item_enable(request, item_id):
    item = _visible_item(request.user, item_id)
    service_or_404(lambda: set_planned_item_enabled(request.user, item, True), also=(ValidationError,))
    return redirect("planned-items")
