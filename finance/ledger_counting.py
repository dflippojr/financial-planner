"""What counts as income and spending: the one exclusion rule, and the totals built on it.

A transaction is left out of income and spending when it is marked as a
transfer to or from an untracked account, or when it is one leg of an
auto-marked or confirmed transfer or card-payment pair whose legs the viewer
can both see (`exclusion_exists_for`). A linked refund is never income; it
reduces spending in its own stored category. A refund dropped for a transfer
counts as neither income nor spending (#620, owner decision 2026-11-29). Unverified investment activity is
omitted. Every report, the edit page, bulk edit and the exports read this one
rule, so a new consumer imports it from here rather than re-deriving it. See
"Categories, transfers, and refunds" and "Cash flow over time" in
docs/data-model.md.
"""

from collections import defaultdict
from types import SimpleNamespace

from django.db.models import (
    BooleanField, Case, Count, Exists, ExpressionWrapper, F, IntegerField, OuterRef, Q, Sum, Value, When,
)
from django.db.models.functions import Coalesce

from .access import require_person
from .access import visible_rows
from .models import Account, DeletedRefundLink, RefundLink, RefundLinkDrop, Transaction, TransactionSplit, TransferPair


def refund_exclusion_exists_for(principal, *, household_only=False):
    """Neutral refunds: a member's drop, or a deleted link naming an active transfer.

    Household scope ignores member-only drops. Deleted-link provenance is
    global, as the deletion was. An archived or deleted original never makes
    its refund neutral, and an unmarked original counts normally again.
    """
    marked = TransferPair.objects.excluding_income_and_spending()  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, matching the existing marked-pair queries
    originals = (
        Q(original__untracked_transfer=True)
        | Q(original_id__in=marked.values("leg_a_id"))
        | Q(original_id__in=marked.values("leg_b_id"))
    )
    deleted = DeletedRefundLink.objects.filter(
        originals, refund_id=OuterRef("pk"), refund__refund_link__isnull=True,
        original__status=Transaction.Status.ACTIVE, original__account__status=Account.Status.ACTIVE,
    )
    neutral = Q(Exists(deleted))
    if not household_only:
        neutral |= Q(Exists(RefundLinkDrop.objects.filter(
            link__refund_id=OuterRef("pk"), person=require_person(principal),
        )))
    return ExpressionWrapper(neutral, output_field=BooleanField())


def marked_pair_leg(visible_ids, *, leg="pk"):
    """Whether the row named by `leg` is half of a marked transfer pair with both halves among `visible_ids`."""
    return Exists(
        TransferPair.objects.excluding_income_and_spending().filter(  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for the other excluding_income_and_spending calls in the baseline
            Q(leg_a_id=OuterRef(leg)) | Q(leg_b_id=OuterRef(leg)),
            leg_a_id__in=visible_ids,
            leg_b_id__in=visible_ids,
        )
    )


def exclusion_exists_for(principal, *, household_only=False, include_refunds=True):
    """Whether a row is left out of income and spending as a transfer, as `principal` sees it.

    The one exclusion rule every report uses. A row is left out when it is
    marked as a transfer to or from an untracked account (#642), which holds for
    every viewer because the mark is on the row, or when it is one leg of an
    excluded transfer pair. A row that is both is still one row, so it is left
    out once. By default a pair counts only when both legs are visible to the
    viewer. With `household_only` both legs must sit in household accounts, so a
    household-scope calculation gives every member the same answer: a pair with
    one private leg counts its household leg as income or spending, even for
    the private leg's owner. Transfer-related dropped/deleted refunds are also
    neutral; household scope ignores member-only drops. `include_refunds=False`
    is only for editing eligibility, where a neutral refund is not itself a leg.
    """
    visible = visible_rows(Transaction, principal)
    if household_only:
        visible = visible.filter(account__scope=Account.Scope.HOUSEHOLD)
    excluded = Q(untracked_transfer=True) | Q(marked_pair_leg(visible.values("pk")))
    if include_refunds:
        excluded |= Q(refund_exclusion_exists_for(principal, household_only=household_only))
    return ExpressionWrapper(excluded, output_field=BooleanField())


def excluded_transfer_ids(principal):
    """The ids of every visible row `exclusion_exists_for(principal)` leaves out.

    The set form of the same expression, shared by the reports that need the ids
    in Python, so their income and spending cannot drift from the totals.
    """
    return set(
        Transaction.objects.visible_to(principal)  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for every Transaction.objects.visible_to in the baseline
        .filter(exclusion_exists_for(principal))
        .values_list("pk", flat=True)
    )


def editing_exclusion_exists_for(principal):
    """The one editing rule: neutral refunds are not themselves transfer legs."""
    return exclusion_exists_for(principal, include_refunds=False)


def with_transfer_state(principal, financial_transaction):
    """Attach distinct counting and editing states without an unscoped fallback."""
    state = (
        Transaction.objects.filter(pk=financial_transaction.pk)
        .annotate(_excluded=exclusion_exists_for(principal), _edit_excluded=editing_exclusion_exists_for(principal))
        .values("_excluded", "_edit_excluded")
        .first()
    )
    financial_transaction._excluded = bool(state and state["_excluded"])
    financial_transaction._edit_excluded = bool(state and state["_edit_excluded"])
    return financial_transaction


def _household_only(person, accounts):
    """Whether no account in `accounts` that `person` can see is outside household scope.

    Read from the Account objects when every item is one: a private account is
    visible only to its owner (`visible_to`), and an invisible one is dropped
    from the totals. None when an item is a bare id. Deciding this in Python
    lets the totals query carry one form of the exclusion rule rather than a
    CASE over both, whose SQL took most of each call's time to compile (#884).
    """
    if not all(isinstance(item, Account) for item in accounts):
        return None
    return not any(
        item.scope == Account.Scope.PRIVATE and item.owner_id == person.pk for item in accounts
    )


def _totals_base(principal, *, date_from=None, date_to=None, accounts=None, tag=None, q=None, exclude=None):
    """Visible, countable cash-flow rows: no transfer legs, with a refund flag.

    A selection of household accounts only is a household-scope calculation,
    so transfer pairs are judged by their household legs (`exclusion_exists_for`).
    Optional `q` keeps the rows the transaction list's search matches, and
    narrows the visible set like `tag`; it never widens it. Optional `exclude`
    (transaction ids, or a query of them) leaves those rows out, together with
    every refund linked to one of them, so a refund of a left-out charge cannot
    reduce what remains. It only narrows.
    """
    person = require_person(principal)
    visible_accounts = visible_rows(Account, person)
    links = RefundLink.objects.filter(refund_id=OuterRef("pk"))
    # A link dropped for this person only (#570) is theirs alone, like the pair that dropped it.
    is_refund = Exists(links.exclude(pk__in=RefundLinkDrop.objects.filter(person=person).values("link_id")))
    household_only = False
    if accounts is not None:
        accounts = list(accounts)
        visible_accounts = visible_accounts.filter(pk__in=[getattr(item, "pk", item) for item in accounts])
        household_only = _household_only(person, accounts)
    is_transfer_leg = exclusion_exists_for(person, household_only=household_only is True)
    if household_only:
        is_refund = Exists(links)
    elif household_only is None:
        # Bare ids: decided inside the query so totals cost no extra round trip.
        not_household_only = Exists(visible_accounts.exclude(scope=Account.Scope.HOUSEHOLD))
        is_transfer_leg = Case(
            When(not_household_only, then=is_transfer_leg),
            default=exclusion_exists_for(person, household_only=True),
            output_field=BooleanField(),
        )
        is_refund = Case(When(not_household_only, then=is_refund), default=Exists(links), output_field=BooleanField())
    transactions = visible_rows(Transaction, person).filter(
        status=Transaction.Status.ACTIVE,
        kind=Transaction.Kind.CASH_FLOW,
        account_id__in=visible_accounts.values("pk"),
    )
    if tag is not None:
        from .tag_services import apply_tag_filter

        transactions = apply_tag_filter(transactions, tag)
    if q:
        from .transaction_filters import search_q

        transactions = transactions.filter(search_q(q))
    if date_from:
        transactions = transactions.filter(transaction_date__gte=date_from)
    if date_to:
        transactions = transactions.filter(transaction_date__lte=date_to)
    if exclude is not None:
        transactions = transactions.exclude(pk__in=exclude).exclude(refund_link__original_id__in=exclude)
    # The exclusion rule is only filtered on, never read, so it is an alias: an
    # annotation would also select it, and an aggregate over these rows would
    # then carry the whole rule twice (#893).
    return transactions.alias(_is_transfer_leg=is_transfer_leg).filter(_is_transfer_leg=False).annotate(
        _is_refund=is_refund,
    )


def spending_account_ids(principal, *, date_from, date_to, accounts=None, exclude=None):
    """Accounts holding a row that `income_and_spending_by_window` counts as spending in the range.

    The same rows as the totals: no transfer legs or untracked transfers, and a
    refund counts wherever it sits. `exclude` is as for `_totals_base`.
    """
    base = _totals_base(principal, date_from=date_from, date_to=date_to, accounts=accounts, exclude=exclude)
    rows = base.filter(Q(_is_refund=True) | Q(amount_minor__lt=0)).order_by()
    return set(rows.values_list("account_id", flat=True).distinct())


def _income_spending_sums():
    """Aggregates for one group of `_totals_base` rows: a refund reduces spending."""
    plain = Q(_is_refund=False)
    return {
        "income": Coalesce(Sum("amount_minor", filter=plain & Q(amount_minor__gt=0)), 0),
        "spending": Coalesce(
            Sum(-F("amount_minor"), filter=plain & Q(amount_minor__lt=0)), 0
        )
        + Coalesce(Sum(-F("amount_minor"), filter=Q(_is_refund=True)), 0),
    }


def income_and_spending_totals(principal, *, date_from=None, date_to=None, accounts=None, tag=None, by_category=False):
    """Access-filtered income and spending for later cash-flow views.

    Transfers are excluded only when both legs are visible, and, when every
    selected account is a household account, only when both legs are in
    household accounts. Linked refunds are
    never income; they reduce spending from the refund's own stored category and
    amount even when the original purchase is no longer visible. Unverified
    investment activity is omitted. Optional `accounts` must already be visible;
    ids the viewer cannot see are dropped rather than queried. Optional `tag`
    narrows the already-visible set and never widens it.

    `spending_by_category_id` and `income_by_category_id` are filled only with
    `by_category=True`; otherwise they are None, so a caller that forgot to ask
    fails loudly rather than reading an empty map. Most callers read only the
    totals, and the category sums cost two more queries, each carrying the whole
    exclusion rule (#893).

    Computed with grouped SQL aggregates; no transaction is built as an object.
    """
    base = _totals_base(principal, date_from=date_from, date_to=date_to, accounts=accounts, tag=tag)
    sums = base.aggregate(**_income_spending_sums())
    income = sums["income"]
    spending = sums["spending"]

    spending_by_category = income_by_category = None
    if by_category:
        category_sums = _category_sums(base)
        spending_by_category = {
            cat: spend for (_, cat), (_, spend, _, spend_rows) in category_sums.items() if spend_rows
        }
        income_by_category = {cat: inc for (_, cat), (inc, _, inc_rows, _) in category_sums.items() if inc_rows}
    return SimpleNamespace(
        income_minor=income,
        spending_minor=spending,
        net_minor=income - spending,
        spending_by_category_id=spending_by_category,
        income_by_category_id=income_by_category,
    )


def _by_split(base):
    """`base` with a `_split` flag on the rows whose parts count instead of them, and those rows alone."""
    has_parts = Exists(TransactionSplit.objects.filter(transaction_id=OuterRef("pk")))
    split_rows = Q(category_source=Transaction.CategorySource.SPLIT, _has_parts=True, _is_refund=False)
    whole = base.annotate(_has_parts=has_parts)
    return whole.annotate(_split=ExpressionWrapper(split_rows, output_field=BooleanField())), whole.filter(split_rows)


def _category_sums(base, windows=None):
    """`{(bucket, category_id): (income, spending, income_rows, spending_rows)}`.

    A split transaction contributes its parts' categories; one flagged split
    with no parts falls back to its own category, as an unsplit one does. The
    bucket is the index of the window holding the date, or 0 without windows.
    """
    whole, split_only = _by_split(base)
    sums = defaultdict(lambda: [0, 0, 0, 0])

    def add(bucket, category_id, income, spending, income_rows, spending_rows):
        entry = sums[(bucket, category_id)]
        entry[0] += income
        entry[1] += spending
        entry[2] += income_rows
        entry[3] += spending_rows

    # Split rows with parts are grouped apart rather than excluded, so this one
    # query also says whether the parts query below has anything to read. Most
    # ranges hold no split row, and then it is skipped (#893).
    plain = whole.annotate(bucket=_bucket(windows, "transaction_date"))
    any_split = False
    for row in plain.values("bucket", "category_id", "_split").annotate(
        income=Coalesce(Sum("amount_minor", filter=Q(_is_refund=False, amount_minor__gt=0)), 0),
        spending=Coalesce(Sum(-F("amount_minor"), filter=Q(_is_refund=False, amount_minor__lt=0)), 0)
        + Coalesce(Sum(-F("amount_minor"), filter=Q(_is_refund=True)), 0),
        income_rows=Count("pk", filter=Q(_is_refund=False, amount_minor__gt=0)),
        spending_rows=Count("pk", filter=Q(_is_refund=True) | Q(amount_minor__lt=0)),
    ):
        if row["_split"]:
            any_split = True
            continue
        add(row["bucket"], row["category_id"], row["income"], row["spending"], row["income_rows"], row["spending_rows"])
    if not any_split:
        return {key: tuple(value) for key, value in sums.items() if key[0] >= 0}
    parts = TransactionSplit.objects.filter(transaction_id__in=split_only.values("pk"))
    for row in (
        parts.annotate(bucket=_bucket(windows, "transaction__transaction_date"))
        .values("bucket", "category_id")
        .annotate(
            income=Coalesce(Sum("amount_minor", filter=Q(transaction__amount_minor__gt=0)), 0),
            spending=Coalesce(Sum(-F("amount_minor"), filter=Q(transaction__amount_minor__lt=0)), 0),
            income_rows=Count("pk", filter=Q(transaction__amount_minor__gt=0)),
            spending_rows=Count("pk", filter=Q(transaction__amount_minor__lt=0)),
        )
    ):
        add(row["bucket"], row["category_id"], row["income"], row["spending"], row["income_rows"], row["spending_rows"])
    return {key: tuple(value) for key, value in sums.items() if key[0] >= 0}


def _bucket(windows, field):
    if windows is None:
        return Value(0, output_field=IntegerField())
    return Case(
        *(
            When(**{f"{field}__gte": start, f"{field}__lte": end}, then=Value(index))
            for index, (start, end) in enumerate(windows)
        ),
        default=Value(-1),
        output_field=IntegerField(),
    )


def spending_by_category_by_window(principal, windows, *, accounts=None, tag=None):
    """Per-window `(spending_minor, {category_id: spending_minor})`, two queries in all.

    Windows must not overlap. The same rules as `income_and_spending_totals`.
    """
    windows = list(windows)
    if not windows:
        return []
    base = _totals_base(
        principal,
        date_from=min(start for start, _ in windows),
        date_to=max(end for _, end in windows),
        accounts=accounts,
        tag=tag,
    )
    categories = [{} for _ in windows]
    for (bucket, category_id), (_, spending, _, spending_rows) in _category_sums(base, windows).items():
        if spending_rows:
            categories[bucket][category_id] = spending
    return [(sum(item.values()), item) for item in categories]


def spending_accounts_by_category(principal, *, date_from, date_to, accounts=None, tag=None):
    """`{category_id: {account_id, ...}}`: the accounts whose rows give each category its spending in the range.

    The same rows, and the same split parts, as `spending_by_category_by_window` counts.
    """
    base = _totals_base(principal, date_from=date_from, date_to=date_to, accounts=accounts, tag=tag)
    spent = base.filter(Q(_is_refund=True) | Q(amount_minor__lt=0)).order_by()
    whole, split_rows = _by_split(spent)
    by_category = defaultdict(set)
    any_split = False
    for account_id, category_id, is_split in whole.values_list("account_id", "category_id", "_split").distinct():
        if is_split:
            any_split = True
        else:
            by_category[category_id].add(account_id)
    if any_split:
        parts = TransactionSplit.objects.filter(transaction_id__in=split_rows.values("pk")).order_by()
        for account_id, category_id in parts.values_list("transaction__account_id", "category_id").distinct():
            by_category[category_id].add(account_id)
    return dict(by_category)


def income_and_spending_by_account(principal, accounts, *, date_from=None, date_to=None):
    """`{account_id: (income_minor, spending_minor)}` for the given visible accounts."""
    base = _totals_base(principal, date_from=date_from, date_to=date_to, accounts=accounts)
    grouped = {
        row["account_id"]: (row["income"], row["spending"])
        for row in base.values("account_id").annotate(**_income_spending_sums())
    }
    return {getattr(item, "pk", item): grouped.get(getattr(item, "pk", item), (0, 0)) for item in accounts}


def income_and_spending_by_tag(principal, tags, *, date_from=None, date_to=None, accounts=None):
    """`{tag_id: (income_minor, spending_minor)}`; a transaction counts under each of its tags."""
    base = _totals_base(principal, date_from=date_from, date_to=date_to, accounts=accounts)
    wanted = [getattr(item, "pk", item) for item in tags]
    grouped = {
        row["tag_id"]: (row["income"], row["spending"])
        for row in base.filter(tags__in=wanted)
        .annotate(tag_id=F("tags"))
        .values("tag_id")
        .annotate(**_income_spending_sums())
    }
    return {tag_id: grouped.get(tag_id, (0, 0)) for tag_id in wanted}


def income_and_spending_by_window(principal, windows, *, accounts=None, tag=None, q=None, exclude=None):
    """Income and spending for each `(start, end)` window in one grouped query.

    Windows must not overlap. Returns one `(income_minor, spending_minor)` pair
    per window, in order, with zeros for windows that have no activity. Optional
    `q` counts only the rows the transaction list's search matches. Optional
    `exclude` leaves out those rows and the refunds linked to them (`_totals_base`).
    """
    windows = list(windows)
    if not windows:
        return []
    base = _totals_base(
        principal,
        date_from=min(start for start, _ in windows),
        date_to=max(end for _, end in windows),
        accounts=accounts,
        tag=tag,
        q=q,
        exclude=exclude,
    )
    bucket = Case(
        *(
            When(transaction_date__gte=start, transaction_date__lte=end, then=Value(index))
            for index, (start, end) in enumerate(windows)
        ),
        default=Value(-1),
        output_field=IntegerField(),
    )
    totals = {
        row["bucket"]: (row["income"], row["spending"])
        for row in base.annotate(bucket=bucket).values("bucket").annotate(**_income_spending_sums())
    }
    return [totals.get(index, (0, 0)) for index in range(len(windows))]
