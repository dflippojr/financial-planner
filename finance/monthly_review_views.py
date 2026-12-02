from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import request_person as _person
from .monthly_review import (
    earliest_review_month,
    has_changed_refund_links,
    has_changed_transfer_marks,
    has_newer_transactions,
    latest_closed_month,
    parse_review_month,
    review_for_viewer,
)
from .monthly_review_ai import review_phrasing_parked, visible_phrasing
from .months import add_months
from .post_only import post_only
from .unusual_spending_ai import visible_unusual_phrasing


def _list_url(month):
    return f"{reverse('monthly-review')}?month={month.isoformat()[:7]}"


@require_GET
@never_cache
def monthly_review(request):
    person = _person(request)
    today = timezone.localdate()
    earliest = earliest_review_month(person, today=today)
    month = parse_review_month(request.GET.get("month"), today=today, earliest=earliest)
    closed = latest_closed_month(today)
    review = review_for_viewer(person, month, today=today)
    previous_month = add_months(month, -1)
    next_month = add_months(month, 1)
    ai_paragraph, ai_label = visible_phrasing(person, review)
    unusual_paragraph, unusual_label = visible_unusual_phrasing(person, review)
    return render(
        request,
        "finance/monthly_review.html",
        {
            "review": review,
            "facts": review.facts,
            "ai_paragraph": ai_paragraph,
            "ai_label": ai_label,
            "ai_parked": "" if ai_paragraph else review_phrasing_parked(person, review),
            "unusual_paragraph": unusual_paragraph,
            "unusual_label": unusual_label,
            "month": month,
            "month_label": review.facts.get("month_label"),
            "previous_url": _list_url(previous_month) if previous_month >= earliest else None,
            "next_url": _list_url(next_month) if next_month <= closed else None,
            "regenerate_url": reverse("monthly-review-regenerate"),
            "has_newer_transactions": has_newer_transactions(person, review),
            "has_changed_transfer_marks": has_changed_transfer_marks(person, review),
            "has_changed_refund_links": has_changed_refund_links(person, review),
        },
    )


@post_only("monthly-review")
@never_cache
def monthly_review_regenerate(request):
    person = _person(request)
    today = timezone.localdate()
    earliest = earliest_review_month(person, today=today)
    month = parse_review_month(request.POST.get("month"), today=today, earliest=earliest)
    review_for_viewer(person, month, today=today, force=True)
    return redirect(_list_url(month))
