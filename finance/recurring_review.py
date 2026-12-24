"""Upcoming charges, price-change flags, and missed-charge review for recurring series."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from .cash_flow import format_minor
from .import_due import import_only_accounts
from .models import (
    Account,
    Alert,
    AlertSettings,
    ImportBatch,
    RecurringPriceAcknowledgement,
    RecurringSeries,
    person_for,
)
from .recurring_services import cadence_interval_days, cadence_tolerance_days, next_charge_date

# A member's AlertSettings.recurring_price_percent; this is its default.
DEFAULT_PRICE_CHANGE_PERCENT = 10
# The usual price is the median of at most this many charges before the latest.
PRICE_BASELINE_CHARGES = 12
MIN_PRIOR_CHARGES = 2
UPCOMING_DAYS = 30
# A missed card says "May have ended" once this many cadence periods pass with no charge (#850).
ENDED_AFTER_PERIODS = 2


def _ordered_transactions(series):
    # A household bill's row reads the bill's current household charges, so it
    # does not wait for the owning member's series to refresh.
    bill_charges = getattr(series, "bill_charges", None)
    if bill_charges is not None:
        return bill_charges
    members = getattr(series, "_prefetched_objects_cache", {}).get("members")
    if members is None:
        members = series.members.select_related("transaction", "transaction__account").all()
    rows = [member.transaction for member in members]
    rows.sort(key=lambda row: (row.transaction_date, row.pk))
    return rows


def last_charge_date(series):
    rows = _ordered_transactions(series)
    if not rows:
        return None
    return rows[-1].transaction_date


def next_expected_date(series):
    # None when there is no charge, or when the last one is so far in the
    # future that the next would fall past the end of the calendar.
    return next_charge_date([row.transaction_date for row in _ordered_transactions(series)], series.cadence)


def _counts_in_review(series):
    return (
        series.status == RecurringSeries.Status.CONFIRMED
        and series.is_active
        and series.cancelled_at is None
    )


def series_accounts(series):
    seen = {}
    for txn in _ordered_transactions(series):
        seen[txn.account_id] = txn.account
    return list(seen.values())


def missing_import_on(principal, accounts, on_date):
    if not accounts:
        return False
    covered = set(
        ImportBatch.objects.visible_to(principal)
        .filter(
            status=ImportBatch.Status.ACTIVE,
            account__in=accounts,
            date_range_start__lte=on_date,
            date_range_end__gte=on_date,
        )
        .exclude(source=ImportBatch.Source.MANUAL)
        .values_list("account_id", flat=True)
    )
    return any(account.pk not in covered for account in accounts)


def awaiting_import(accounts, on_date):
    """An account the series charges is imported by hand and its statements stop before on_date (#964).

    The charge may simply sit in the month not imported yet, and the import-due
    alert (#428) asks for that month, so no missed-charge alert is raised. A
    synced account, or one never imported from a statement, is not waited on.
    """
    if not accounts:
        return False
    return (
        import_only_accounts(Account.objects.filter(pk__in=[account.pk for account in accounts]))
        .filter(last_covered__lt=on_date)
        .exists()
    )


def is_overdue(expected, cadence, today):
    """Past its expected date but still inside the cadence tolerance, so not yet missed.

    Review calls such a charge "due" and the bills calendar counts it today.
    """
    late_days = (today - expected).days
    return 0 < late_days <= cadence_tolerance_days(cadence)


def _within_cadence_tolerance(actual, expected, cadence):
    return abs((actual - expected).days) <= cadence_tolerance_days(cadence)


def _has_charge_near(series, expected):
    return any(
        _within_cadence_tolerance(txn.transaction_date, expected, series.cadence)
        for txn in _ordered_transactions(series)
    )


def _median_abs(values):
    ordered = sorted(abs(value) for value in values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return Decimal(ordered[middle])
    return (Decimal(ordered[middle - 1]) + Decimal(ordered[middle])) / 2


def _percent_display(ratio):
    percent = (ratio * Decimal(100)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{percent}%"


@dataclass(frozen=True)
class UpcomingCharge:
    series: RecurringSeries
    expected_on: object
    amount_minor: int
    amount_display: str
    due: bool = False


@dataclass(frozen=True)
class PriceChange:
    series: RecurringSeries
    previous_minor: int
    new_minor: int
    previous_display: str
    new_display: str
    percent_display: str
    charge_date: object
    ratio: Decimal


@dataclass(frozen=True)
class MissedCharge:
    series: RecurringSeries
    expected_on: object
    amount_display: str
    missing_import: bool
    # Two or more cadence periods past the expected date with no charge (#850).
    may_have_ended: bool = False


def upcoming_charge(series, *, today):
    if not _counts_in_review(series):
        return None
    expected = next_expected_date(series)
    if expected is None:
        return None
    horizon = today + timedelta(days=UPCOMING_DAYS)
    due = is_overdue(expected, series.cadence, today)
    if (expected < today and not due) or expected > horizon:
        return None
    return UpcomingCharge(
        series=series,
        expected_on=expected,
        amount_minor=series.typical_amount_minor,
        amount_display=series.amount_display,
        due=due,
    )


@dataclass(frozen=True)
class NextCharge:
    """A confirmed series' next expected charge as its Confirmed row shows it.

    `state` is "upcoming" (today or later), "due" (late but inside the cadence
    tolerance, as the Upcoming list says) or "missed" (late past it, as Needs
    attention says). `expected_on` is None, and `state` empty, when there is
    no expected date.
    """

    expected_on: object = None
    state: str = ""


def next_charge(series, *, today):
    """The date `upcoming_charge` and `missed_charge` judge, with no horizon (#849)."""
    expected = next_expected_date(series)
    if expected is None:
        return NextCharge()
    if expected >= today:
        return NextCharge(expected, "upcoming")
    if is_overdue(expected, series.cadence, today):
        return NextCharge(expected, "due")
    return NextCharge(expected, "missed")


def _dismissals(groups, *, person_ids=None):
    """Members' dismissed price-change amounts per group, as [{person id: set of amount_minor}].

    Each group is (the pks of a bill's copies, the pks of the flagged run: the
    latest charges at the latest amount). A member's dismissal counts when it
    is on one of the copies, or, on any series, when the charge it dismissed
    is in the flagged run, so it survives a copy leaving the bill when its
    account turns private. A series with a private charge never joins a bill,
    so a dismissal never spreads through it to a different charge (#523).
    `person_ids` limits the members read.
    """
    series_ids = set().union(set(), *(copies for copies, _run in groups))
    charge_ids = set().union(set(), *(run for _copies, run in groups))
    rows = RecurringPriceAcknowledgement.objects.filter(
        Q(series_id__in=series_ids) | Q(transaction_id__in=charge_ids)
    )
    if person_ids is not None:
        rows = rows.filter(person_id__in=person_ids)
    by_series, by_charge = {}, {}
    for series_id, txn_id, person_id, amount_minor in rows.values_list(
        "series_id", "transaction_id", "person_id", "amount_minor"
    ):
        by_series.setdefault(series_id, set()).add((person_id, amount_minor))
        if txn_id is not None:
            by_charge.setdefault(txn_id, set()).add((person_id, amount_minor))
    result = []
    for copies, run in groups:
        found = {}
        for pairs in [*(by_series.get(pk, ()) for pk in copies), *(by_charge.get(pk, ()) for pk in run)]:
            for person_id, amount_minor in pairs:
                found.setdefault(person_id, set()).add(amount_minor)
        result.append(found)
    return result


def _flagged_run_ids(series):
    rows = _ordered_transactions(series)
    return tuple(txn.pk for txn in _latest_price_run(rows)) if rows else ()


def acknowledged_amounts(principal, series_list):
    """The amounts this member dismissed as price-change flags, as {series id: frozenset of amount_minor}.

    Each member dismisses on their own, so another member's dismissal never
    hides this member's flag. Copies group into bills as in the daily alerts
    (`household_bills`), and `_dismissals` decides which dismissals count, so
    the page, the digest and the alerts agree (#523).
    """
    from .bill_grouping import group_bills, household_only_ids, stored_charge_ids

    person = person_for(principal)
    if person is None or not series_list:
        return {}
    if not RecurringPriceAcknowledgement.objects.filter(person=person).exists():
        return {}
    # Every copy the daily pass groups, not only the rows shown: a copy
    # outside `series_list` (a digest week's quiet series) may still link a
    # dismissed copy to a shown one.
    own = RecurringSeries.objects.visible_to(person).filter(status=RecurringSeries.Status.CONFIRMED)
    household = household_only_ids(own)
    household |= set(RecurringSeries.objects.shared_with(principal, linkers=True).values_list("pk", flat=True))
    copies_of = {}
    for bill in group_bills(stored_charge_ids(household)):
        copies_of.update((pk, tuple(bill)) for pk in bill)
    found = _dismissals(
        [(copies_of.get(series.pk, (series.pk,)), _flagged_run_ids(series)) for series in series_list],
        person_ids=[person.pk],
    )
    return {
        series.pk: frozenset(dismissed[person.pk])
        for series, dismissed in zip(series_list, found, strict=True)
        if dismissed.get(person.pk)
    }


def price_drift(series, acknowledged=()):
    """The latest charge measured against the median of the charges before it.

    Returns a PriceChange whatever the size of the drift, or None when there is
    no baseline (fewer than two prior charges or a zero median) or the member
    already dismissed this amount (one of `acknowledged`). Callers apply a
    threshold with exceeds_percent.
    """
    if not _counts_in_review(series):
        return None
    rows = _ordered_transactions(series)
    prior = rows[:-1][-PRICE_BASELINE_CHARGES:]
    if len(prior) < MIN_PRIOR_CHARGES:
        return None
    latest = rows[-1]
    if latest.amount_minor in acknowledged:
        return None
    median = _median_abs(item.amount_minor for item in prior)
    if median == 0:
        return None
    ratio = (Decimal(abs(latest.amount_minor)) - median) / median
    usual = int(median.to_integral_value(rounding=ROUND_HALF_UP))
    return PriceChange(
        series=series,
        previous_minor=-usual,
        new_minor=latest.amount_minor,
        previous_display=format_minor(usual, series.currency),
        new_display=format_minor(abs(latest.amount_minor), series.currency),
        percent_display=_percent_display(ratio),
        charge_date=latest.transaction_date,
        ratio=ratio,
    )


def exceeds_percent(change, percent):
    """Strictly greater: a drift of exactly the threshold does not flag."""
    return abs(change.ratio) * 100 > percent


def price_change(series, percent=DEFAULT_PRICE_CHANGE_PERCENT, acknowledged=()):
    change = price_drift(series, acknowledged)
    if change is None or not exceeds_percent(change, percent):
        return None
    return change


def price_change_percent_for(principal):
    person = person_for(principal)
    if person is None:
        return DEFAULT_PRICE_CHANGE_PERCENT
    value = (
        AlertSettings.objects.filter(person=person).values_list("recurring_price_percent", flat=True).first()
    )
    return value or DEFAULT_PRICE_CHANGE_PERCENT


def may_have_ended(expected, cadence, today):
    """Two or more whole cadence periods past the expected date: the series may have stopped."""
    return (today - expected).days >= ENDED_AFTER_PERIODS * cadence_interval_days(cadence)


def missed_charge(series, principal, *, today):
    if not _counts_in_review(series):
        return None
    expected = next_expected_date(series)
    if expected is None:
        return None
    if (expected - today).days >= -cadence_tolerance_days(series.cadence):
        return None
    if _has_charge_near(series, expected):
        return None
    accounts = series_accounts(series)
    return MissedCharge(
        series=series,
        expected_on=expected,
        amount_display=series.amount_display,
        missing_import=missing_import_on(principal, accounts, expected),
        may_have_ended=may_have_ended(expected, series.cadence, today),
    )


def resumed_transactions(series):
    if series.cancelled_at is None:
        return []
    cutoff = timezone.localdate(series.cancelled_at)
    return [txn for txn in _ordered_transactions(series) if txn.transaction_date > cutoff]


def is_resumed(series):
    return bool(resumed_transactions(series))


def upcoming_charges(series_list, *, today):
    rows = [item for series in series_list if (item := upcoming_charge(series, today=today))]
    rows.sort(key=lambda item: (item.expected_on, item.series.display_name, item.series.pk))
    return rows


def price_changes(series_list, percent=DEFAULT_PRICE_CHANGE_PERCENT, acknowledged=None):
    """Flagged rows; `acknowledged` is the viewer's {series id: dismissed amounts} (`acknowledged_amounts`)."""
    acknowledged = acknowledged or {}
    rows = [
        item for series in series_list
        if (item := price_change(series, percent, acknowledged.get(series.pk, ())))
    ]
    rows.sort(key=lambda item: (item.charge_date, item.series.display_name, item.series.pk), reverse=True)
    return rows


def cancellable_series_ids(principal, series_list):
    """The ids among `series_list` the viewer may cancel: the cancel action's own `actionable_by` check.

    A missed card offers Mark cancelled only for these (#850).
    """
    return set(
        RecurringSeries.objects.actionable_by(principal)  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped
        .filter(pk__in=[series.pk for series in series_list])
        .values_list("pk", flat=True)
    )


def missed_charges(series_list, principal, *, today):
    rows = [item for series in series_list if (item := missed_charge(series, principal, today=today))]
    rows.sort(key=lambda item: (item.expected_on, item.series.display_name, item.series.pk))
    return rows


def _alert_audience(series):
    from .alert_services import audience_for_account

    accounts = series_accounts(series)
    if not accounts:
        return [series.person], None
    if all(account.scope == Account.Scope.HOUSEHOLD for account in accounts):
        account = accounts[0]
        return audience_for_account(account), account
    private = next((account for account in accounts if account.scope == Account.Scope.PRIVATE), accounts[0])
    return [series.person], private


def _quoted_accounts(series):
    """Every account an alert named after `series` quotes: its charges' and its name's.

    A bill is judged by the charges it counts now, but its title takes the
    stored name of one copy.
    So the accounts of every charge stored on that copy count too.
    """
    accounts = {account.pk: account for account in series_accounts(series)}
    for member in series.members.all():
        accounts.setdefault(member.transaction.account_id, member.transaction.account)
    return list(accounts.values())


@dataclass(frozen=True)
class _AlertSource:
    """What review alerts judge: a series on its own, or one household bill through its current copy.

    `copies` are every copy of the bill (just `series` when it stands alone).
    Price alerts are keyed `{price_prefix}:{amount}` and missed alerts
    `{missed_prefix}:missed:{date}`.
    """

    series: RecurringSeries
    copies: tuple
    price_prefix: str
    missed_prefix: str
    is_bill: bool = False


def _latest_price_run(charges):
    """The latest run of charges at the latest amount, oldest first."""
    run = []
    for txn in reversed(charges):
        if run and txn.amount_minor != run[0].amount_minor:
            break
        run.insert(0, txn)
    return run


def _price_run_start(charges):
    """The first charge of the latest run at the latest amount.

    Keying a bill's price alert on it raises a rise once, not again with every
    later charge at the same new price.
    """
    return _latest_price_run(charges)[0]


def _alert_sources(principal, series_list):
    """One source per household bill holding a series in `series_list`, and one per other series.

    Members may each confirm their own copy of one household bill. Grouped
    with `bill_grouping`, the bill raises one alert per recipient, keyed on its
    shared charges instead of a copy, so every member's daily pass raises the
    same alert (#523).
    """
    from .recurring_services import household_bills

    own_ids = {series.pk for series in series_list}
    bills = [
        bill for bill in household_bills(principal, series_list)
        if any(series.pk in own_ids for series in bill.copies)
    ]
    in_bills = {series.pk for bill in bills for series in bill.copies}
    sources = [
        _AlertSource(series, (series,), f"recurring:{series.pk}", f"recurring:{series.pk}")
        for series in series_list
        if series.pk not in in_bills
    ]
    for bill in bills:
        current = bill.current
        if current is None or not bill.charges:
            continue
        current.bill_charges = bill.charges
        sources.append(_AlertSource(
            current,
            tuple(bill.copies),
            f"recurring:bill:{_price_run_start(bill.charges).pk}",
            f"recurring:bill:{bill.charges[-1].pk}",
            is_bill=True,
        ))
    return sources


def _earlier_prefixes(source, *, price):
    """Key prefixes the same alert had under the other grouping.

    A bill's copy may have been alerted under its per-series key, before bills
    were grouped or while its account was private. A series standing alone may
    have been alerted under its bill's key while its account was shared. A
    price alert's bill key names the first charge of the run at the new price,
    which moves earlier when a newly confirmed copy brings an older charge at
    that price, so every charge of the run counts.
    """
    prefixes = [f"recurring:{series.pk}" for series in source.copies] if source.is_bill else []
    charges = _ordered_transactions(source.series)
    if charges:
        anchors = _latest_price_run(charges) if price else [charges[-1]]
        prefixes.extend(f"recurring:bill:{txn.pk}" for txn in anchors)
    return prefixes


def _without_earlier_alert(recipients, source, suffix, *, price):
    """Recipients not already alerted about this under an earlier key (see `_earlier_prefixes`)."""
    keys = [f"{prefix}:{suffix}" for prefix in _earlier_prefixes(source, price=price)]
    if not recipients or not keys:
        return recipients
    already = set(
        Alert.objects.filter(recipient__in=recipients, dedupe_key__in=keys).values_list("recipient_id", flat=True)
    )
    return [person for person in recipients if person.pk not in already]


def raise_recurring_review_alerts(principal, series_list, *, today):
    from .alert_services import raise_alert, settings_for

    created = []
    link = reverse("recurring-review")
    percents = {}

    def recipient_percent(person):
        if person.pk not in percents:
            percents[person.pk] = settings_for(person).recurring_price_percent
        return percents[person.pk]

    sources = _alert_sources(principal, series_list)
    changes = [(source, change) for source in sources if (change := price_drift(source.series))]
    dismissals = _dismissals(
        [(tuple(series.pk for series in source.copies), _flagged_run_ids(source.series)) for source, _ in changes]
    )
    for (source, change), dismissed in zip(changes, dismissals, strict=True):
        audience, account = _alert_audience(source.series)
        # Each recipient's own threshold and dismissal decide whether they hear of it.
        recipients = [
            person for person in audience
            if exceeds_percent(change, recipient_percent(person))
            and change.new_minor not in dismissed.get(person.pk, ())
        ]
        recipients = _without_earlier_alert(recipients, source, change.new_minor, price=True)
        if not recipients:
            continue
        title = (
            f"{source.series.display_name} changed from {change.previous_display} to {change.new_display}"
        )
        created.extend(
            raise_alert(
                recipients,
                Alert.Kind.RECURRING_PRICE,
                title,
                link,
                f"{source.price_prefix}:{change.new_minor}",
                account=account,
                source_accounts=_quoted_accounts(source.series),
            )
        )
    for source in sources:
        missed = missed_charge(source.series, principal, today=today)
        if missed is None or awaiting_import(series_accounts(source.series), missed.expected_on):
            continue
        recipients, account = _alert_audience(source.series)
        expected = missed.expected_on.isoformat()
        recipients = _without_earlier_alert(recipients, source, f"missed:{expected}", price=False)
        if not recipients:
            continue
        title = f"{source.series.display_name} was expected on {expected} and was not seen"
        created.extend(
            raise_alert(
                recipients,
                Alert.Kind.RECURRING_MISSED,
                title,
                link,
                f"{source.missed_prefix}:missed:{expected}",
                account=account,
                source_accounts=_quoted_accounts(source.series),
            )
        )
    return created


def build_recurring_review(principal, series_list, *, today):
    upcoming = upcoming_charges(series_list, today=today)
    changes = price_changes(
        series_list, price_change_percent_for(principal), acknowledged_amounts(principal, series_list)
    )
    missed = missed_charges(series_list, principal, today=today)
    cancelled = [
        SimpleNamespace(series=series, resumed=is_resumed(series), resumed_transactions=resumed_transactions(series))
        for series in series_list
        if series.status == RecurringSeries.Status.CONFIRMED and series.cancelled_at is not None
    ]
    return upcoming, changes, missed, cancelled
