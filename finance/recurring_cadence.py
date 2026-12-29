"""The offer to count a bill at another cadence, and a member's answer to it (#1070, #1100).

When the charges of a confirmed bill come at another cadence than the bill's,
the Recurring page asks; nothing switches by itself. The offer is worked out
from the charges whenever it is asked for, not from what the bill holds: a
refresh can leave the new charges beside the bill as suggestions, and which of
them depends on how often it ran. A yes and a cadence set by hand are one
action, `set_recurring_cadence`.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q

from .access import DENIED, require_person
from .audit_services import personal_audience, record
from .bill_grouping import choose_copy, eligible_bill_charges, group_bills, household_only_ids, stored_charge_ids
from .models import (
    MONTH_STEPS,
    PERIODS_PER_YEAR,
    WEEK_STEP_DAYS,
    Account,
    AuditEvent,
    Person,
    RecurringExclusion,
    RecurringSeries,
    RecurringSeriesMember,
    monthly_from_annual_minor,
)
from .money_display import format_minor
from .months import add_months, month_end
from .recurring_services import (
    CADENCE_ORDER,
    MANUAL_CREATED_REASON,
    MANUAL_REASON,
    MIN_DETECTED_CHARGES,
    MONTH_END_DAY,
    cadence_copies,
    candidate_queryset,
    charge_order,
    drop_uncounted,
    follow_replaced_charges,
    lock_confirmed_series,
    note_joined_charges,
    settle_series,
    step_slops,
    cadence_interval_days,
    cadence_tolerance_days,
    in_confirmed_amount_band,
    keep_charges,
    merchant_key,
    typical_amount_minor_from,
)

Cadence = RecurringSeries.Cadence
Status = RecurringSeries.Status
MANUAL = RecurringSeriesMember.Source.MANUAL

# What an offer reads of a charge; `charge_order` needs all but the scope.
CHARGE_FIELDS = ("pk", "transaction_date", "amount_minor", "currency", "description", "account_id", "account__scope")

# How many charges at another cadence are enough to ask.
ENOUGH_CHARGES = {
    Cadence.WEEKLY: 4, Cadence.BIWEEKLY: 4, Cadence.MONTHLY: 4, Cadence.QUARTERLY: 3, Cadence.ANNUAL: 3,
}
# "Biweekly" can also be read as twice a week, so the page says each cadence in words.
EVERY = {
    Cadence.WEEKLY: "every week",
    Cadence.BIWEEKLY: "every two weeks",
    Cadence.MONTHLY: "every month",
    Cadence.QUARTERLY: "every three months",
    Cadence.ANNUAL: "every year",
}


class OfferChanged(Exception):
    """The answer was given to an offer that no longer stands."""


@dataclass(frozen=True)
class CadenceOffer:
    cadence: str
    count: int  # The latest charges that come at this cadence.
    through: date  # The newest of them.
    run: tuple  # Their ids.
    joining: int  # How many of them are not in the bill yet.
    now_minor: int  # What the totals count a month for the bill now,
    monthly_minor: int  # and after a yes.
    currency: str

    @property
    def key(self):
        """What the page showed. An answer carries it, so that it cannot reach another offer."""
        return "|".join(
            str(part) for part in (self.cadence, self.through, self.count, self.joining, self.monthly_minor)
        )

    @property
    def every(self):
        return EVERY[Cadence(self.cadence)]

    @property
    def monthly_display(self):
        return format_minor(self.monthly_minor, self.currency)

    @property
    def now_display(self):
        return format_minor(self.now_minor, self.currency)


def _on_fixed_dates(dates, cadence):
    """Whether `dates` are one for each period of `cadence`, on dates counted from the first of them.

    How late they are may differ by the cadence's tolerance. Counting from one
    date, not from charge to charge, tells every four weeks from every month.
    """
    first = dates[0]
    days = [value.day for value in dates]
    anchor = max(days) if max(days) >= MONTH_END_DAY else first.day
    late = []
    for index, value in enumerate(dates):
        if cadence in WEEK_STEP_DAYS:
            late.append((value - first).days - WEEK_STEP_DAYS[cadence] * index)
            continue
        try:
            due = add_months(first, MONTH_STEPS[cadence] * index)
        except ValueError:  # Past the calendar's end, so no charge can be on time.
            return False
        late.append((value - due.replace(day=min(anchor, month_end(due).day))).days)
    return max(late) - min(late) <= cadence_tolerance_days(cadence)


def _may_be_twice_a_month(dates):
    """Charges on two days of the month, the 1st and the 15th say, look like every two weeks at first."""
    return all(_on_fixed_dates(half, Cadence.MONTHLY) for half in (dates[0::2], dates[1::2]))


def latest_run(dates, cadence):
    """How many of the latest of `dates`, oldest first, come at `cadence` with no other charge between them."""
    count = min(len(dates), 1)
    while count < len(dates) and _on_fixed_dates(dates[-count - 1 :], cadence):
        count += 1
    return count


def cadence_of_latest(dates, current):
    """(another cadence than `current` that the latest of `dates` show, how many do), or (None, 0)."""
    for cadence in CADENCE_ORDER:
        if cadence == current:
            continue
        count = latest_run(dates, cadence)
        if count < ENOUGH_CHARGES[cadence]:
            continue
        if cadence == Cadence.BIWEEKLY and _may_be_twice_a_month(dates[-count:]):
            continue
        return cadence, count
    return None, 0


class _Charges:
    """The member's charges that an offer for one of their bills may look at, read once.

    Always for all their confirmed bills, so the page and an answer to it see the same.
    """

    def __init__(self, person):
        self.person = person
        confirmed = list(RecurringSeries.objects.filter(person=person, status=Status.CONFIRMED))
        series_list = [series for series in confirmed if series.is_active]
        self.held = stored_charge_ids([series.pk for series in series_list])
        # Another confirmed or dismissed series keeps its charges, and any series those added by hand.
        self.taken = defaultdict(set)
        self.by_hand = defaultdict(set)
        for pk, series_id, source in (
            RecurringSeriesMember.objects.filter(series__person=person, series__is_active=True)
            .filter(Q(series__status__in=(Status.CONFIRMED, Status.DISMISSED)) | Q(source=MANUAL))
            .values_list("transaction_id", "series_id", "source")
        ):
            self.taken[pk].add(series_id)
            if source == MANUAL:
                self.by_hand[series_id].add(pk)
        self.household_only = household_only_ids(RecurringSeries.objects.filter(pk__in=list(self.held)))
        self._read_other_members_bills(person, confirmed)
        self.removed = {
            (merchant_key(description), on)
            for description, on in RecurringExclusion.objects.filter(person=person).values_list(
                "transaction__description", "transaction__transaction_date"
            )
        }
        keys = {series.merchant_key for series in series_list}
        held = set().union(*self.held.values()) if self.held else set()
        self.by_merchant, self.rows, key_of = defaultdict(list), {}, {}
        # Only what an offer reads, and only near the bills' prices: the page asks on every view.
        near = Q(pk__in=held)
        for price in {abs(series.typical_amount_minor) for series in series_list}:
            near |= Q(amount_minor__range=(-(price * 5 // 4 + 1), -(price * 3 // 4)))
        for row in candidate_queryset(person).filter(near).values_list(*CHARGE_FIELDS, named=True):
            if row.description not in key_of:
                key_of[row.description] = merchant_key(row.description)
            if key_of[row.description] in keys:
                self.by_merchant[key_of[row.description]].append(row)
            if row.pk in held:
                self.rows[row.pk] = row

    def _read_other_members_bills(self, person, confirmed):
        """A charge in another member's bill is taken, unless that is this bill's own copy.

        `unclear` are the bills that `cadence_copies` leaves alone: someone has two of the linked ones.
        """
        shared = RecurringSeries.objects.shared_with(person, linkers=True).values_list("pk", "person_id")  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for the other shared_with calls in the baseline
        owner_of = dict(shared)
        others = stored_charge_ids(owner_of)
        self.copies, self.unclear = defaultdict(set), set()
        if not others:
            return
        mine = household_only_ids(RecurringSeries.objects.filter(pk__in=[series.pk for series in confirmed]))
        owner_of.update(dict.fromkeys(mine, person.pk))
        for bill in group_bills(stored_charge_ids(mine) | others):
            if len({owner_of[pk] for pk in bill}) < len(bill):
                self.unclear.update(bill)
            for pk in bill:
                self.copies[pk] = set(bill)
        for series_id, ids in others.items():
            for pk in ids:
                self.taken[pk].add(series_id)

    def removed_since(self, series, day):
        """Whether the member took a charge of the bill's merchant, from `day` or later, out of a bill."""
        return any(on >= day and key == series.merchant_key for key, on in self.removed)

    def of(self, series):
        """(the bill's own charges that count, those and the free ones that could be the bill's), oldest first."""
        own = [self.rows[pk] for pk in self.held[series.pk] if pk in self.rows]
        household_only = series.pk in self.household_only
        same_bill = {series.pk} | self.copies[series.pk]
        ids = {row.pk for row in own}
        free = [
            row
            for row in self.by_merchant[series.merchant_key]
            if row.pk not in ids
            and row.currency == series.currency
            and in_confirmed_amount_band(series.typical_amount_minor, row.amount_minor)
            and self.taken[row.pk] <= same_bill
            and (not household_only or row.account__scope == Account.Scope.HOUSEHOLD)
        ]
        return sorted(own, key=charge_order), sorted([*own, *free], key=charge_order)


def _in_the_totals(person, series, copies, run, cadence):
    """What the totals count a month for a household bill: (now, after a yes).

    They count one copy, the one with the latest charge, and that need not be this member's.
    """
    rows = RecurringSeries.objects.filter(pk__in=copies, is_active=True, cancelled_at=None).select_related("person")
    by_pk = {copy.pk: copy for copy in rows}
    held = stored_charge_ids(by_pk)
    after = {pk: held[pk] | _free_for(copy, run) for pk, copy in by_pk.items()}
    ids = set().union(*after.values())
    charges = {row.pk: row for row in eligible_bill_charges(person).filter(pk__in=ids)}

    def leading(held_by):
        latest = {
            pk: max(charges[charge].transaction_date for charge in held & charges.keys()).toordinal()
            for pk, held in held_by.items()
            if held & charges.keys()
        }
        return choose_copy([by_pk[pk] for pk in latest], latest) if latest else series

    lead = leading(after)
    typical = typical_amount_minor_from([charges[pk] for pk in after[lead.pk] if pk in charges])
    return leading(held).monthly_minor, _monthly_minor(typical, cadence)


def _monthly_minor(typical_minor, cadence):
    return monthly_from_annual_minor(abs(typical_minor) * PERIODS_PER_YEAR[cadence])


def _goes_on_from(before, run, period):
    """Whether `run` follows the charge before it as one bill would: soon enough, and with no price step over 25%.

    `before` is that charge in a list, empty when there is none. It need not be in the
    bill: what a bill holds can depend on how often a refresh ran.
    """
    gap = timedelta(days=cadence_interval_days(period) + cadence_tolerance_days(period))
    if before and run[0].transaction_date - before[0].transaction_date > gap:
        return False
    return all(
        in_confirmed_amount_band(one.amount_minor, following.amount_minor)
        for one, following in pairwise([*before, *run])
    )


def _offer(series, charges):
    """The offer that stands for a confirmed bill, or None."""
    if series.status != Status.CONFIRMED or not series.is_active or series.cancelled_at is not None:
        return None
    if series.pk in charges.unclear:
        return None
    own, rows = charges.of(series)
    if not own:
        return None
    # Charges that a member already answered for are not asked about again.
    since = series.cadence_answered_on or date.min
    if series.cadence_answered_on is None and MANUAL_CREATED_REASON in series.reasons:
        # Whoever makes a series by hand chooses its cadence for the charges they put in.
        since = max((row.transaction_date for row in own if row.pk in charges.by_hand[series.pk]), default=date.min)
    later = [row for row in rows if row.transaction_date > since]
    cadence, count = cadence_of_latest([row.transaction_date for row in later], series.cadence)
    if cadence is None:
        # A member who takes charges out says which ones are the bill's, and a refresh can
        # leave one more of them beside it (#1100). Without that, only the first reading
        # counts: what a bill holds can depend on how often a refresh ran.
        later = [row for row in own if row.transaction_date > since]
        cadence, count = cadence_of_latest([row.transaction_date for row in later], series.cadence)
        if cadence is None or not charges.removed_since(series, later[-count].transaction_date):
            return None
    run = later[-count:]
    earlier = [row for row in rows if charge_order(row) < charge_order(run[0])]
    if not _goes_on_from(earlier[-1:], run, max((series.cadence, cadence), key=cadence_interval_days)):
        return None
    # Until one of the bill's own dates has passed without a charge, these can be a second bill beside it.
    own_period = timedelta(days=cadence_interval_days(series.cadence) + cadence_tolerance_days(series.cadence))
    if run[-1].transaction_date - run[0].transaction_date <= own_period:
        return None
    ids = {row.pk for row in own}
    joining = [row for row in run if row.pk not in ids]
    run_ids = tuple(row.pk for row in run)
    copies = charges.copies[series.pk]
    if copies - {series.pk}:
        now, monthly = _in_the_totals(charges.person, series, copies, run_ids, cadence)
    else:
        now, monthly = series.monthly_minor, _monthly_minor(typical_amount_minor_from([*own, *joining]), cadence)
    return CadenceOffer(
        cadence=cadence,
        count=count,
        through=run[-1].transaction_date,
        run=run_ids,
        joining=len(joining),
        now_minor=now,
        monthly_minor=monthly,
        currency=series.currency,
    )


def cadence_offers(principal, series_list):
    """The offers that stand for the member's own bills in `series_list`, as {series id: CadenceOffer}."""
    person = require_person(principal)
    own = [series for series in series_list if series.person_id == person.pk and series.status == Status.CONFIRMED]
    if not own:
        return {}
    charges = _Charges(person)
    return {series.pk: offer for series in own if (offer := _offer(series, charges)) is not None}


def _held_steps(series):
    """How far each step between a series' charges is from its cadence, as `step_slops` measures it."""
    dates = sorted(member.transaction.transaction_date for member in series.members.all())
    return [slop for slop, _skipped in step_slops(dates, series.cadence)]


def latest_does_not_fit(series):
    """Whether to say, without an offer, that the bill's latest charge does not come at its cadence.

    Not once a member chose the cadence for its charges, for a series made by hand or later.
    """
    answered = series.cadence_answered_on
    if answered is None and MANUAL_CREATED_REASON in series.reasons:
        return False
    if answered is not None and any(answered >= member.transaction.transaction_date for member in series.members.all()):
        return False
    steps = _held_steps(series)
    return bool(steps) and steps[-1] > cadence_tolerance_days(series.cadence)


def shown_reasons(series):
    """A series' reasons, without "N occurrences at a monthly interval" where its charges come otherwise."""
    tolerance = cadence_tolerance_days(series.cadence)
    steps = _held_steps(series)
    if all(slop <= tolerance for slop in steps):
        return series.reasons
    fitting = 1
    while steps[-fitting] <= tolerance:
        fitting += 1
    latest = f"{fitting} " if fitting >= MIN_DETECTED_CHARGES else "not "
    said = f"{len(steps) + 1} charges, the latest {latest}at a {series.cadence} interval"
    return [said if f"occurrences at a {series.cadence} interval" in reason else reason for reason in series.reasons]


def _already_answered(series, cadence, offered):
    """Whether this very answer is stored already, as after a double tap."""
    _cadence, _, rest = offered.partition("|")
    return (
        series.cadence == cadence
        and series.cadence_answered_on is not None
        and rest.partition("|")[0] <= series.cadence_answered_on.isoformat()
    )


# A charge that only a suggestion holds, as detected, can go to a bill.
OPEN_DETECTED = Q(series__status__in=(Status.POSSIBLE, Status.SUGGESTED)) & ~Q(source=MANUAL)


def _elsewhere(copy, ids):
    return RecurringSeriesMember.objects.filter(
        series__person=copy.person, series__is_active=True, transaction_id__in=ids
    ).exclude(series=copy)


def _free_for(copy, run):
    """The ids of the offer's charges that a yes adds to this copy: they count for its owner and are free there."""
    ids = set(run) - stored_charge_ids([copy.pk])[copy.pk]
    ids = set(candidate_queryset(copy.person).filter(pk__in=ids).values_list("pk", flat=True))
    return ids - set(_elsewhere(copy, ids).exclude(OPEN_DETECTED).values_list("transaction_id", flat=True))


def _take_in(copy, run):
    """Put the offer's charges that are free for this copy in as added by hand."""
    ids = _free_for(copy, run)
    given = _elsewhere(copy, ids).filter(OPEN_DETECTED)
    suggestions = set(given.values_list("series_id", flat=True))
    given.delete()
    # The owner's next refresh settles what is left of a suggestion; an empty one goes now.
    RecurringSeries.objects.filter(pk__in=suggestions, members__isnull=True).delete()
    RecurringSeriesMember.objects.bulk_create(
        RecurringSeriesMember(series=copy, transaction_id=pk, source=MANUAL) for pk in sorted(ids)
    )
    return sorted(ids)


@transaction.atomic
def set_recurring_cadence(principal, series_id, cadence, *, offered=""):
    """Store the cadence a member chose for their confirmed bill: a yes or a no to the offer, or one set by hand.

    `offered` is the key of the offer that the page showed, "" for none. When
    another one stands by now, or none, this raises OfferChanged and stores
    nothing, except that the same answer sent twice is one answer.

    A new cadence goes to every copy of a household bill, as its kind does,
    and with an offer's cadence its charges join each copy (`cadence_copies`
    says which ones). The present cadence is a no, which only this bill remembers
    (`cadence_chosen_on` stays).
    """
    if cadence not in Cadence.values:
        raise PermissionDenied(DENIED)
    person, series = lock_confirmed_series(principal, series_id, own_only=True)
    if series.cancelled_at is not None:
        raise PermissionDenied(DENIED)
    charges = _Charges(person)
    offer = _offer(series, charges)
    present = offer.key if offer else ""
    if present != offered:
        if _already_answered(series, cadence, offered):
            return series
        raise OfferChanged
    dates = [row.transaction_date for row in charges.of(series)[1]]
    answered_on = max(dates, default=None)
    if cadence == series.cadence:
        series.cadence_answered_on = answered_on
        series.save(update_fields=("cadence_answered_on", "updated_at"))
        return series
    copies = {copy.pk for copy in cadence_copies(person, series)}
    rows = RecurringSeries.objects.select_for_update(of=("self",)).filter(pk__in=copies).order_by("pk")
    locked = list(rows.select_related("person"))
    follow_replaced_charges(locked)
    run = offer.run if offer is not None and offer.cadence == cadence else ()
    for copy in locked:
        changed = copy.cadence != cadence
        copy.cadence, copy.cadence_answered_on, copy.cadence_chosen_on = cadence, answered_on, answered_on
        copy.save(update_fields=("cadence", "cadence_answered_on", "cadence_chosen_on", "updated_at"))
        if changed:
            record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.RECURRING, copy.pk,
                   audience=personal_audience(person), fields=("cadence",))
        if not copy.is_active:
            continue
        had_ids = stored_charge_ids([copy.pk])[copy.pk]
        _kept, others = drop_uncounted(copy)
        joined = []
        if copy.cancelled_at is None:
            joined = _take_in(copy, run)
            keep_charges(copy)
        settled = settle_series(copy, others=others, extra_reasons=(MANUAL_REASON,))
        if settled is not None:
            note_joined_charges(person, settled, joined, had_ids=had_ids)
        if copy.pk == series.pk:
            series = copy
    # What detection matches depends on the cadence, so each owner's next refresh detects again.
    Person.objects.filter(recurring_series__in=locked).update(recurring_inputs_signature="")
    return series
