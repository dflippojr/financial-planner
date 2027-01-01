"""Recurring series: create and review."""


from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import service_or_404
from .access import visible_rows
from .models import (
    Person,
    RecurringSeries,
)
from .recurring_cadence import (
    EVERY,
    OfferChanged,
    cadence_offers,
    latest_does_not_fit,
    set_recurring_cadence,
    shown_reasons,
)
from .recurring_services import (
    ManualSeriesError,
    add_recurring_members,
    create_manual_series,
    list_manual_series_candidates,
    preview_manual_series,
    cancel_recurring_series,
    confirm_resume_recurring_series,
    confirm_recurring_series,
    kind_totals_once_per_bill,
    dismiss_price_change,
    dismiss_recurring_series,
    keep_cancelled_recurring_series,
    list_addable_transactions,
    merge_recurring_series,
    planned_items_replacing,
    refresh_recurring_series,
    set_recurring_series_kind,
    remove_recurring_member,
    household_review,
    take_lost_replacements,
    undo_cancel_recurring_series,
)
from .recurring_review import (
    build_recurring_review,
    cancellable_series_ids,
    next_charge,
    price_change_percent_for,
)
from .cash_flow import (
    format_minor,
)


def _money_display(minor, currency):
    return format_minor(minor, currency)



def _recurring_chart_data(confirmed, monthly_minor, annual_minor, monthly_display, annual_display):
    return {
        "monthly_minor": monthly_minor,
        "annual_minor": annual_minor,
        "monthly_display": monthly_display,
        "annual_display": annual_display,
        "series": [
            {
                "name": series.display_name,
                "monthly_minor": series.monthly_minor,
                "annual_minor": series.annual_minor,
                "monthly_display": series.monthly_display,
                "annual_display": series.annual_display,
            }
            for series in confirmed
        ],
    }



def _notice_unreplaced_planned_items(request, series_id, planned_names, reason="removed with its last charge"):
    """Tell the member when an action removed a bill while planned items stood in for it."""
    if not planned_names or RecurringSeries.objects.filter(pk=series_id).exists():
        return
    _say_no_longer_replaces(request, planned_names, reason)


def _say_no_longer_replaces(request, planned_names, reason=""):
    """reason says what happened to the bill, so it is only for the member whose bill it was."""
    why = f": the bill was {reason}" if reason else ""
    for name in planned_names:
        messages.info(
            request,
            f"The planned item \u201c{name}\u201d no longer replaces a bill{why}. "
            "Edit the planned item to choose another.",
        )


# Actions that change no charge, so detection would find what it found before (#958).
# The others (add, remove, merge, keep_cancelled) change a bill's charges and need the full refresh.
# set_cadence changes them only with a new cadence, and then asks for it itself, for every copy's owner.
_KEEPS_CHARGES = frozenset(
    ("confirm", "dismiss", "cancel", "undo_cancel", "confirm_resume", "set_kind", "dismiss_price", "set_cadence")
)


def _handle_recurring_post(request):
    try:
        series_id = int(request.POST.get("series_id", "0"))
    except (TypeError, ValueError) as exc:
        raise Http404 from exc
    action = request.POST.get("action")
    # The bill an action can empty; a merge can empty its target.
    emptied_id = series_id
    if action == "merge":
        try:
            emptied_id = int(request.POST.get("target_id", "0"))
        except (TypeError, ValueError) as exc:
            raise Http404 from exc
    # Read before the action: removing a bill clears the planned items' link.
    planned_names = (
        planned_items_replacing(request.user, emptied_id) if action in ("remove", "keep_cancelled", "merge") else []
    )
    # A merge always deletes its source.
    merged_names = planned_items_replacing(request.user, series_id) if action == "merge" else []
    if action == "confirm":
        service_or_404(lambda: confirm_recurring_series(request.user, series_id))
    elif action == "dismiss":
        service_or_404(lambda: dismiss_recurring_series(request.user, series_id))
    elif action == "merge":
        service_or_404(lambda: merge_recurring_series(request.user, series_id, emptied_id))
    elif action == "remove":
        try:
            transaction_id = int(request.POST.get("transaction_id", "0"))
        except (TypeError, ValueError) as exc:
            raise Http404 from exc
        service_or_404(lambda: remove_recurring_member(request.user, series_id, transaction_id))
    elif action == "add":
        transaction_ids = []
        for raw in request.POST.getlist("transaction_id"):
            try:
                transaction_ids.append(int(raw))
            except (TypeError, ValueError) as exc:
                raise Http404 from exc
        service_or_404(lambda: add_recurring_members(request.user, series_id, transaction_ids))
    elif action == "cancel":
        service_or_404(lambda: cancel_recurring_series(request.user, series_id))
    elif action == "undo_cancel":
        service_or_404(lambda: undo_cancel_recurring_series(request.user, series_id))
    elif action == "confirm_resume":
        service_or_404(lambda: confirm_resume_recurring_series(request.user, series_id))
    elif action == "keep_cancelled":
        service_or_404(lambda: keep_cancelled_recurring_series(request.user, series_id))
    elif action == "set_kind":
        kind = request.POST.get("kind", "")
        service_or_404(lambda: set_recurring_series_kind(request.user, series_id, kind))
    elif action == "dismiss_price":
        service_or_404(lambda: dismiss_price_change(request.user, series_id))
    elif action == "set_cadence":
        cadence, offered = request.POST.get("cadence", ""), request.POST.get("offered", "")
        try:
            service_or_404(lambda: set_recurring_cadence(request.user, series_id, cadence, offered=offered))
        except OfferChanged:
            messages.info(request, "Nothing was changed, because the bill has changed since this page was opened. "
                                   "Look at it again, then choose.")
    else:
        raise Http404
    _notice_unreplaced_planned_items(request, series_id, merged_names, reason="merged into another")
    _notice_unreplaced_planned_items(request, emptied_id, planned_names)
    service_or_404(lambda: refresh_recurring_series(request.user, only_if_changed=action in _KEEPS_CHARGES))
    shown = request.POST.get("shown_kind", "")
    if shown in RecurringSeries.Kind.values:
        # Keep the kind filter the member was looking at.
        return redirect(f"{reverse('recurring-review')}?kind={shown}")
    return redirect("recurring-review")



def _posted_ids(request):
    ids = []
    for raw in request.POST.getlist("transaction_id"):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError) as exc:
            raise Http404 from exc
    return ids



@require_http_methods(["GET", "POST"])
@never_cache
def recurring_create(request):
    """Create a confirmed series by hand: pick charges, preview, then confirm."""
    context = {"cadences": RecurringSeries.Cadence.choices, "error": None, "preview": None}
    if request.method == "POST":
        step = request.POST.get("step")
        name = request.POST.get("name", "")
        cadence = request.POST.get("cadence", "")
        ids = _posted_ids(request)
        if step not in ("preview", "confirm"):
            raise Http404
        try:
            if step == "confirm":
                service_or_404(lambda: create_manual_series(request.user, name, cadence, ids))
                return redirect("recurring-review")
            preview = service_or_404(lambda: preview_manual_series(request.user, name, cadence, ids))
            preview["amount_display"] = _money_display(preview["typical_amount_minor"], preview["currency"])
            context["preview"] = preview
        except ManualSeriesError as exc:
            context["error"] = str(exc)
        context.update(name=name, cadence=cadence)
    if context["preview"] is None:
        try:
            page = int(request.GET.get("page", "1"))
        except (TypeError, ValueError):
            page = 1
        query = request.GET.get("q", "")
        candidates, has_next = service_or_404(lambda: list_manual_series_candidates(request.user, query, page))
        context.update(
            candidates=candidates,
            query=query,
            page=max(page, 1),
            next_page=max(page, 1) + 1 if has_next else None,
            previous_page=page - 1 if page > 1 else None,
        )
        context.setdefault("name", "")
        context.setdefault("cadence", "")
    return render(request, "finance/recurring_create.html", context)



_KIND_FILTER_LABELS = (
    ("", "All"),
    (RecurringSeries.Kind.SUBSCRIPTION, "Subscriptions"),
    (RecurringSeries.Kind.BILL, "Bills"),
)


def _kind_filter(raw_kind, confirmed):
    """(the chosen kind or "" for all, the filter links with a count each, the series to list)."""
    chosen = raw_kind if raw_kind in RecurringSeries.Kind.values else ""
    base = reverse("recurring-review")
    options = [
        {
            "label": label,
            "url": f"{base}?kind={kind}" if kind else base,
            "current": kind == chosen,
            "count": sum(1 for series in confirmed if not kind or series.bill_kind == kind),
        }
        for kind, label in _KIND_FILTER_LABELS
    ]
    return chosen, options, [series for series in confirmed if not chosen or series.bill_kind == chosen]


def _attach_cadence(principal, visible, own):
    """Give each row what the page says about its cadence: the offer, a plain line without one, and its reasons."""
    offers = cadence_offers(principal, own)
    for series in visible:
        series.cadence_offer = offers.get(series.pk)
        series.shown_reasons = shown_reasons(series)
        series.every = EVERY[series.cadence]
        series.latest_does_not_fit = (
            series.cadence_offer is None and series.person_id == principal.person.pk and latest_does_not_fit(series)
        )


def _recurring_merge_selection(raw_merge, grouping_series):
    if raw_merge is None:
        return None, []
    try:
        series_id = int(raw_merge)
    except (TypeError, ValueError) as exc:
        raise Http404 from exc
    if not any(series.pk == series_id for series in grouping_series):
        raise Http404
    return series_id, [target for target in grouping_series if target.pk != series_id]



@require_http_methods(["GET", "POST"])
@never_cache
def recurring_review(request):
    if request.method == "POST":
        return _handle_recurring_post(request)
    service_or_404(lambda: refresh_recurring_series(request.user, only_if_changed=True))
    own = list(
        visible_rows(RecurringSeries, request.user)
        .prefetch_related("members__transaction__account")
        .order_by("display_name", "pk")
    )
    # Household bills another member confirmed can be cancelled or resumed
    # here too; they stay out of suggestions, merge and charge editing.
    review = household_review(request.user, own)
    visible = sorted([*own, *review.shared_rows], key=lambda series: (series.display_name, series.pk))
    confirmed = [
        series
        for series in visible
        if series.status == RecurringSeries.Status.CONFIRMED and series.is_active and series.cancelled_at is None
    ]
    suggestions = [
        series
        for series in visible
        if series.status in (RecurringSeries.Status.POSSIBLE, RecurringSeries.Status.SUGGESTED)
    ]
    totals = kind_totals_once_per_bill(confirmed, review)
    monthly_minor, annual_minor = totals.monthly_minor, totals.annual_minor
    confirmed.sort(key=lambda series: (-series.monthly_minor, series.display_name, series.pk))
    for series in visible:
        # Every confirmed series the page lists, active or cancelled, shows and
        # changes its household bill's one kind, whichever copy the row is (#859).
        if series.status == RecurringSeries.Status.CONFIRMED:
            series.bill_kind = review.kind_of(series)
            series.bill_kind_label = RecurringSeries.Kind(series.bill_kind).label
    # The filter narrows the list only; every total and the chart keep all confirmed series.
    kind_filter, kind_options, listed = _kind_filter(request.GET.get("kind", ""), confirmed)
    currency = confirmed[0].currency if confirmed else "USD"
    monthly_display = _money_display(monthly_minor, currency)
    annual_display = _money_display(annual_minor, currency)
    kind_totals = [
        {
            "label": label,
            "monthly_minor": monthly,
            "annual_minor": annual,
            "monthly_display": _money_display(monthly, currency),
            "annual_display": _money_display(annual, currency),
        }
        for label, monthly, annual in (
            ("Subscriptions", totals.subscription_monthly_minor, totals.subscription_annual_minor),
            ("Bills", totals.bill_monthly_minor, totals.bill_annual_minor),
        )
    ]
    grouping_series = [
        series
        for series in own
        if series.is_active
        and series.status != RecurringSeries.Status.DISMISSED
        and series.cancelled_at is None
    ]
    merge_series_id, merge_targets = _recurring_merge_selection(request.GET.get("merge_series"), grouping_series)
    add_series_id = None
    add_query = request.GET.get("q", "")
    add_candidates = []
    raw_add = request.GET.get("add_series")
    if raw_add:
        try:
            add_series_id = int(raw_add)
        except (TypeError, ValueError):
            add_series_id = None
        add_row = next((series for series in grouping_series if series.pk == add_series_id), None)
        if add_row is not None:
            add_candidates = list_addable_transactions(request.user, add_row, add_query)
        else:
            add_series_id = None
    try:
        cadence_series_id = int(request.GET.get("cadence_series", "0"))
    except ValueError as exc:
        raise Http404 from exc
    _attach_cadence(request.user, visible, own)
    today = timezone.localdate()
    upcoming, price_change_rows, missed, cancelled = build_recurring_review(
        request.user, visible, today=today
    )
    for series in confirmed:
        series.next_charge = next_charge(series, today=today)
    cancellable_ids = cancellable_series_ids(request.user, [item.series for item in missed])
    # Last, since a name is given only once and this page has to show it.
    for name, own_bill in service_or_404(lambda: take_lost_replacements(request.user)):
        _say_no_longer_replaces(
            request, [name], reason="removed because none of its charges count any more" if own_bill else ""
        )
    return render(
        request,
        "finance/recurring_review.html",
        {
            "suggestions": suggestions,
            "skipped_merchants": Person.objects.values_list("recurring_skipped_merchants", flat=True).get(
                pk=request.user.person.pk
            ),
            "confirmed": listed,
            "has_confirmed": bool(confirmed),
            "kind_filter": kind_filter,
            "kind_options": kind_options,
            "kind_totals": kind_totals,
            "upcoming": upcoming,
            "price_changes": price_change_rows,
            "price_change_percent": price_change_percent_for(request.user),
            "missed_charges": missed,
            "cancellable_ids": cancellable_ids,
            "cancelled_series": cancelled,
            "monthly_display": monthly_display,
            "annual_display": annual_display,
            "monthly_minor": monthly_minor,
            "annual_minor": annual_minor,
            "add_series_id": add_series_id,
            "add_query": add_query,
            "add_candidates": add_candidates,
            "can_merge": len(grouping_series) > 1,
            "merge_series_id": merge_series_id,
            "cadence_series_id": cadence_series_id,
            "cadences": [(value, label, EVERY[value]) for value, label in RecurringSeries.Cadence.choices],
            "merge_targets": merge_targets,
            "chart_data": _recurring_chart_data(
                confirmed,
                monthly_minor,
                annual_minor,
                monthly_display,
                annual_display,
            ),
        },
    )
