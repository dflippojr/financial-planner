"""Deterministic unusual-spending flags from visible cash-flow facts."""

from calendar import month_name
from hashlib import sha256
from heapq import heappop, heappush
from decimal import ROUND_HALF_EVEN, Decimal

from django.urls import reverse

from .input_limits import MAX_UNUSUAL_FLAGS, MAX_UNUSUAL_ALERTS, MAX_DESCRIPTION_CHARS
from .alert_services import raise_alert, settings_for
from .cash_flow import (
    first_import_dates,
    format_minor,
    selected_accounts,
    spending_accounts_by_category_key,
    spending_by_category_key_by_window,
    spending_by_category_report,
    spending_category_detail_url,
)
from .ledger_counting import excluded_transfer_ids as _excluded_transfer_ids
from .models import person_for
from .models import Account, Alert, Transaction
from .months import add_months, month_end, month_start
from .recurring_services import merchant_key
from .transaction_alerts import transaction_link

KIND_CATEGORY = "category"
KIND_MERCHANT = "merchant"
KIND_NEW_MERCHANT = "new_merchant"
DEFAULT_CATEGORY_PERCENT = 50
DEFAULT_CATEGORY_FLOOR_MINOR = 5_000
MERCHANT_MULTIPLIER = Decimal("2")
MERCHANT_MIN_PRIOR = 3
BASELINE_MONTHS = 6


class BoundedFlags(list):
    def __init__(self, values=(), *, omitted_count=0):
        super().__init__(values)
        self.omitted_count = omitted_count


def _flag_rank(item):
    return (-item.get("amount_minor", item.get("month_minor", 0)),
            item["name"], item.get("transaction_id") or 0)


def bounded_flags(flags):
    omitted = getattr(flags, "omitted_count", 0) + max(0, len(flags) - MAX_UNUSUAL_FLAGS)
    return BoundedFlags(sorted(flags, key=_flag_rank)[:MAX_UNUSUAL_FLAGS], omitted_count=omitted)


def _category_thresholds(prefs):
    percent = getattr(prefs, "unusual_category_percent", None)
    floor = getattr(prefs, "unusual_category_floor_minor", None)
    if percent is None:
        percent = DEFAULT_CATEGORY_PERCENT
    if floor is None:
        floor = DEFAULT_CATEGORY_FLOOR_MINOR
    return int(percent), int(floor)


def unusual_settings_signature(principal):
    """The settings a month's flags depend on; a stored review is rebuilt when they change."""
    prefs = settings_for(person_for(principal))
    percent, floor = _category_thresholds(prefs)
    return [percent, floor, prefs.large_transaction_minor]


def _whole_minor(value):
    # Stored as an integer like every other *_minor fact, so AI grounding reads it as cents.
    return int(Decimal(value).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def _median_minor(values):
    ordered = sorted(int(value) for value in values)
    count = len(ordered)
    if count == 0:
        return Decimal("0")
    middle = count // 2
    if count % 2:
        return Decimal(ordered[middle])
    return (Decimal(ordered[middle - 1]) + Decimal(ordered[middle])) / Decimal("2")


def exceeds_category_baseline(current_minor, baseline_minor, percent, floor_minor):
    if current_minor <= 0:
        return False
    baseline = Decimal(baseline_minor)
    current = Decimal(current_minor)
    ratio = Decimal(percent) / Decimal("100")
    return current >= baseline * (Decimal("1") + ratio) and current >= baseline + Decimal(floor_minor)


def exceeds_merchant_median(amount_minor, median_minor, *, prior_count):
    if prior_count < MERCHANT_MIN_PRIOR or median_minor <= 0 or amount_minor <= 0:
        return False
    return Decimal(amount_minor) > MERCHANT_MULTIPLIER * Decimal(median_minor)


def _known_from(principal, windows, end, *, accounts, tag):
    """`{row key: date}`: the first import of the accounts that carry each category, where a window predates it.

    A month that ends before that date is unknown: nothing was imported that
    could show the spending, so it is no 0.00 (#1078). A category missing here
    is known in every window. The first import is the one the Missing import
    flag uses (#713).
    """
    first_imports = first_import_dates(principal, accounts)
    oldest_start, oldest_end = windows[-1]
    if all(first <= oldest_end for first in first_imports.values()):
        return {}
    carriers = spending_accounts_by_category_key(
        principal, date_from=oldest_start, date_to=end, accounts=accounts, tag=tag
    )
    return {
        key: min(first_imports[pk] for pk in account_ids)
        for key, account_ids in carriers.items()
        if account_ids <= first_imports.keys()
    }


def _category_flags(principal, start, end, prefs, *, account=None, scope="", tag=None, accounts=None):
    percent, floor_minor = _category_thresholds(prefs)
    current_report = spending_by_category_report(
        principal,
        date_from=start,
        date_to=end,
        account=account,
        scope=scope,
        tag=tag,
        accounts=accounts,
    )
    windows = []
    for offset in range(1, BASELINE_MONTHS + 1):
        prior_start = add_months(start, -offset)
        windows.append((prior_start, month_end(prior_start)))
    history = spending_by_category_key_by_window(principal, windows, accounts=current_report.accounts, tag=tag)
    known_from = _known_from(principal, windows, end, accounts=current_report.accounts, tag=tag)
    flags = []
    for row in current_report.rows:
        first = known_from.get(row.key)
        known = [
            month.get(row.key, 0)
            for (_start, window_end), month in zip(windows, history, strict=True)
            if first is None or window_end >= first
        ]
        if not known:
            continue
        baseline = _median_minor(known)
        if not exceeds_category_baseline(row.spending_minor, baseline, percent, floor_minor):
            continue
        flags.append(
            {
                "kind": KIND_CATEGORY,
                "name": row.name,
                "key": row.key,
                "month_minor": row.spending_minor,
                "baseline_minor": _whole_minor(baseline),
                "baseline_display": format_minor(baseline),
                "baseline_months": len(known),
                "month_display": row.spending_display,
                "url": spending_category_detail_url(
                    row.key, start, end, account=account, scope=scope, tag=tag
                ),
                "item_id": f"category:{row.key}",
            }
        )
    flags.sort(key=lambda item: (-item["month_minor"], item["name"]))
    return flags


class _RunningMedian:
    """Exact integer halves: lower is a max heap, upper a min heap."""

    def __init__(self):
        self.lower = []
        self.upper = []

    def __len__(self):
        return len(self.lower) + len(self.upper)

    def add(self, amount):
        if not self.lower or amount <= -self.lower[0]:
            heappush(self.lower, -amount)
        else:
            heappush(self.upper, amount)
        if len(self.lower) > len(self.upper) + 1:
            heappush(self.upper, -heappop(self.lower))
        elif len(self.upper) > len(self.lower):
            heappush(self.lower, -heappop(self.upper))

    def median(self):
        if not self.lower:
            return Decimal("0")
        if len(self.lower) == len(self.upper):
            return (Decimal(-self.lower[0]) + Decimal(self.upper[0])) / Decimal("2")
        return Decimal(-self.lower[0])


def _charges(principal, accounts, *, date_to, excluded):
    return (
        Transaction.objects.visible_to(principal)
        .filter(
            status=Transaction.Status.ACTIVE,
            kind=Transaction.Kind.CASH_FLOW,
            amount_minor__lt=0,
            transaction_date__lte=date_to,
            account__in=accounts,
        )
        .exclude(pk__in=excluded)
        .order_by("transaction_date", "pk")
        .values_list(
            "pk", "transaction_date", "description", "amount_minor", "currency", "account_id", named=True
        )
        .iterator(chunk_size=2000)
    )


def _merchant_flag(txn, key, prior, threshold):
    amount = abs(txn.amount_minor)
    if not prior:
        if threshold is None or threshold <= 0 or amount < threshold:
            return None
        return {
            "kind": KIND_NEW_MERCHANT,
            "name": txn.description[:MAX_DESCRIPTION_CHARS],
            "merchant_key": key,
            "amount_minor": amount,
            "amount_display": format_minor(amount, txn.currency),
            "date": txn.transaction_date.isoformat(),
            "url": transaction_link(txn.pk),
            "transaction_id": txn.pk,
            "account_id": txn.account_id,
            "item_id": f"new_merchant:{key}",
        }
    baseline = prior.median()
    if not exceeds_merchant_median(amount, baseline, prior_count=len(prior)):
        return None
    return {
        "kind": KIND_MERCHANT,
        "name": txn.description[:MAX_DESCRIPTION_CHARS],
        "merchant_key": key,
        "amount_minor": amount,
        "median_minor": _whole_minor(baseline),
        "median_display": format_minor(baseline, txn.currency),
        "amount_display": format_minor(amount, txn.currency),
        "date": txn.transaction_date.isoformat(),
        "url": transaction_link(txn.pk),
        "transaction_id": txn.pk,
        "account_id": txn.account_id,
        "item_id": f"merchant:{txn.pk}",
    }


def _merchant_flags(principal, start, end, prefs, accounts, excluded):
    by_key = {}
    flags = BoundedFlags()
    # Ordered by date and ID, so same-day lower IDs are strictly earlier.
    # Evaluate before insertion: each eligible charge enters its history once.
    for txn in _charges(principal, accounts, date_to=end, excluded=excluded):
        key = merchant_key(txn.description)
        if not key:
            continue
        if key not in by_key:
            by_key[key] = _RunningMedian()
        prior = by_key[key]
        if start <= txn.transaction_date <= end:
            flag = _merchant_flag(txn, key, prior, prefs.large_transaction_minor)
            if flag is not None:
                flags.append(flag)
                if len(flags) > MAX_UNUSUAL_FLAGS:
                    flags.sort(key=_flag_rank)
                    flags.pop()
                    flags.omitted_count += 1
        prior.add(abs(txn.amount_minor))
    flags.sort(key=lambda item: (-item["amount_minor"], item["name"], item.get("transaction_id") or 0))
    return flags


def compute_unusual_flags(
    principal,
    month,
    *,
    account=None,
    scope="",
    tag=None,
    accounts=None,
):
    """Flags for one month using the viewer's visible cash-flow accounts (and optional filters)."""
    person = person_for(principal)
    start = month_start(month)
    end = month_end(start)
    prefs = settings_for(person)
    chosen = selected_accounts(
        principal,
        account=account,
        scope=scope,
        cash_flow_only=True,
        accounts=accounts,
    )
    excluded = _excluded_transfer_ids(principal)
    category_flags = _category_flags(
        principal,
        start,
        end,
        prefs,
        account=account,
        scope=scope,
        tag=tag,
        accounts=chosen,
    )
    merchant_flags = _merchant_flags(principal, start, end, prefs, chosen, excluded)
    combined = BoundedFlags(category_flags + merchant_flags, omitted_count=getattr(merchant_flags, "omitted_count", 0))
    return bounded_flags(combined)


def unusual_review_url(month):
    return f"{reverse('monthly-review')}?month={month_start(month).isoformat()[:7]}"


MAX_DEDUPE_ITEM = 150


def _dedupe_key(stamp, item_id):
    # Alert.dedupe_key holds 200 characters; only an item id too long for it is hashed,
    # so ordinary keys stay readable and stable.
    item = str(item_id)
    if len(item) > MAX_DEDUPE_ITEM:
        item = "h:" + sha256(item.encode()).hexdigest()
    return f"unusual:{stamp}:{item}"


def raise_unusual_alerts(person, month, flags):
    """Raise an alert for each flag not alerted on before.

    The caller holds the locks lock_ledger_writer takes since before it worked
    out the flags, so no sync has replaced a charge they name (#1051).
    """
    month = month_start(month)
    stamp = month.isoformat()[:7]
    created = []
    flags = flags[:MAX_UNUSUAL_ALERTS]
    accounts = {row.pk: row for row in Account.objects.filter(pk__in=[flag.get("account_id") for flag in flags if flag.get("account_id")])}
    # One alert per charge, whichever flag it raises and in whichever month: a
    # charge already alerted on is never alerted on again (#1034). SimpleFIN's
    # copy of a file row takes over the row's alert but may name the merchant,
    # or date the charge, differently.
    charge_links = [flag["url"] for flag in flags if flag.get("transaction_id")]
    raised = set(
        Alert.objects.filter(recipient=person, kind=Alert.Kind.UNUSUAL_SPENDING, link__in=charge_links)
        .values_list("link", flat=True)
    )
    for flag in flags:
        if flag.get("transaction_id") and flag["url"] in raised:
            continue
        kind = flag["kind"]
        if kind == KIND_CATEGORY:
            title = f"Unusual spending in {flag['name']} in {month_name[month.month]} {month.year}"
        elif kind == KIND_NEW_MERCHANT:
            title = f"New merchant {flag['name']} above your large-transaction threshold"
        else:
            title = f"Unusual charge at {flag['name']}"
        created.extend(
            raise_alert(
                [person],
                Alert.Kind.UNUSUAL_SPENDING,
                title,
                flag.get("url") or unusual_review_url(month),
                _dedupe_key(stamp, flag["item_id"]),
                account=accounts.get(flag.get("account_id")),
            )
        )
    return created
