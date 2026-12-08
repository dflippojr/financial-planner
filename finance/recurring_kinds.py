"""Subscription or bill: a confirmed series' kind, its default, and one kind per household bill (#859).

The kind is stored on each series. A household bill is not a row: it is the
copies members confirmed, linked by shared charges (`bill_grouping`), and that
link can form after the kinds were written. So a change writes every copy of
the bill, and every reader takes the bill's kind from `bill_kind`, which
depends only on stored columns and so gives every member the same answer.
"""

from collections import Counter

from .models import Category, RecurringSeries, Transaction

SUBSCRIPTIONS_CATEGORY = "subscriptions"


def dominant_category_name(rows):
    """The category most of a series' charges carry, or "" when none has one.

    `rows` are (category name, category code, category source, date, id) per
    charge. A charge with no category, the Uncategorized category or a split
    names no single category and is left out. A tie goes to the tied category
    with the latest charge, then the highest charge id.
    """
    counts, latest = Counter(), {}
    for name, code, source, charged_on, pk in rows:
        if not name or code == Category.Code.UNCATEGORIZED or source == Transaction.CategorySource.SPLIT:
            continue
        counts[name] += 1
        latest[name] = max(latest.get(name, (charged_on, pk)), (charged_on, pk))
    if not counts:
        return ""
    return max(counts, key=lambda name: (counts[name], latest[name]))


def kind_for_category(name):
    """"Subscriptions" (any letter case) means subscription; any other or no category means bill."""
    if name.strip().lower() == SUBSCRIPTIONS_CATEGORY:
        return RecurringSeries.Kind.SUBSCRIPTION
    return RecurringSeries.Kind.BILL


def default_kind(series):
    """The default kind for `series`, from the dominant category of its stored charges."""
    rows = Transaction.objects.filter(recurring_memberships__series=series).values_list(
        "category__name", "category__code", "category_source", "transaction_date", "pk"
    )
    return kind_for_category(dominant_category_name(rows))


def bill_kind(copies):
    """The one kind of a bill made of `copies`.

    A kind a member chose wins over a default, the latest choice first; with
    no choice, the oldest copy's default stands. Ties go to the lowest id.
    """
    chosen = [series for series in copies if series.kind_set_at is not None]
    if chosen:
        return max(chosen, key=lambda series: (series.kind_set_at, -series.pk)).kind
    return min(copies, key=lambda series: series.pk).kind
