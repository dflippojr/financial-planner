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
    PERIODS_PER_YEAR,
    Account,
    AuditEvent,
    Person,
    RecurringExclusion,
    RecurringSeries,
    RecurringSeriesMember,
    monthly_from_annual_minor,
)
from .money_display import format_minor
from .recurring_services import (
    ENOUGH_CHARGES,
    MANUAL_CREATED_REASON,
    MANUAL_REASON,
    MIN_DETECTED_CHARGES,
    REMEMBERED,
    cadence_copies,
    cadence_interval_days,
    cadence_of_latest,
    cadence_tolerance_days,
    candidate_queryset,
    charge_order,
    charges_on_schedule,
    charges_show,
    declined,
    drop_uncounted,
    follow_replaced_charges,
    in_confirmed_amount_band,
    keep_charges,
    keep_seen_dates,
    latest_run,
    lock_confirmed_series,
    merchant_key,
    misfit_since,
    note_joined_charges,
    own_dates_count,
    settle_series,
    step_slops,
    refused_among,
    stay_without_a_yes,
    suggest_charges,
    suggested_chains,
    typical_amount_minor_from,
)

Cadence = RecurringSeries.Cadence
Status = RecurringSeries.Status
MANUAL = RecurringSeriesMember.Source.MANUAL

# What an offer reads of a charge; `charge_order` needs all but the scope.
CHARGE_FIELDS = ("pk", "transaction_date", "amount_minor", "currency", "description", "account_id", "account__scope")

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
    since: date  # The oldest of them,
    through: date  # and the newest.
    run: tuple  # Their ids.
    joining: int  # How many of them are not in the bill yet.
    to_suggestion: bool  # Whether a no makes each of them after the first a suggestion beside the bill.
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


class MemberCharges:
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
        self.copies, self.unclear, self.others = defaultdict(set), set(), others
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
        ids = {row.pk for row in own}
        # Another member's bill with a charge of this one is the same bill, also when a private charge keeps them unlinked.
        same_bill = {series.pk} | self.copies[series.pk] | {pk for pk, held in self.others.items() if held & ids}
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


def _latest_at_another(series, charges, own, rows, after):
    """(another cadence, the charges that came at it), read from the latest of those after a day, or (None, [])."""
    later = [row for row in rows if row.transaction_date > after]
    cadence, count = cadence_of_latest([row.transaction_date for row in later], series.cadence)
    if cadence is None:
        # A member who takes charges out says which ones are the bill's, and a refresh can
        # leave one more of them beside it (#1100). Without that, only the first reading
        # counts: what a bill holds can depend on how often a refresh ran.
        later = [row for row in own if row.transaction_date > after]
        cadence, count = cadence_of_latest([row.transaction_date for row in later], series.cadence)
        if cadence is None or not charges.removed_since(series, later[-count].transaction_date):
            return None, []
    return cadence, later[-count:]


def _said_no_to(series, cadence, dates):
    """Whether the member said no to counting the charges on `dates` at this cadence.

    A no reaches back over a few older charges as it reaches forward over a few later
    ones: only enough of them to show the cadence by themselves are another question.
    """
    since = (series.cadence_declined or {}).get(cadence, {}).get("since")
    return since is not None and sum(on < date.fromisoformat(since) for on in dates) < ENOUGH_CHARGES[cadence]


def _question(series, charges, own, rows):
    """(another cadence, the charges that came at it) to ask the member about, or (None, []).

    A question that the member said no to is not asked again, also when charges have left
    the bill since. Another cadence is another question, and so are enough charges that
    the no was not about.
    """
    answered, held, about = series.cadence_answered_on, own, rows
    if answered is None and MANUAL_CREATED_REASON in series.reasons:
        # Whoever makes a series by hand chooses its cadence for the charges they put in,
        # and only what is left of these shows whether that still fits.
        held = about = [row for row in own if row.pk in charges.by_hand[series.pk]]
        answered = about[-1].transaction_date if about else None
        if series.cadence_declined is None and not charges.removed_since(series, own[0].transaction_date):
            held = about = []  # Made before the app stored what these charges showed.
    cadence, run = _latest_at_another(series, charges, held, about, date.min)
    if answered is not None and (cadence is None or _said_no_to(series, cadence, [row.transaction_date for row in run])):
        cadence, run = _latest_at_another(series, charges, own, rows, answered)
        # The question is a new one, but a yes is about all the latest charges at that cadence.
        whole = latest_run([row.transaction_date for row in rows], cadence) if run and run[-1] == rows[-1] else 0
        run = rows[-whole:] if whole > len(run) else run
    return cadence, run


def _follows(series, charges, run, cadence):
    """Whether `run`, charges at another cadence, goes on from the bill's charges before it."""
    earlier = [row for row in charges.of(series)[1] if charge_order(row) < charge_order(run[0])]
    return _goes_on_from(earlier[-1:], run, max((series.cadence, cadence), key=cadence_interval_days))


def _all_to_a_suggestion(series, charges, cadence, run):
    """Whether a no puts every charge since the change beside the bill, so that the page can say so.

    The first of `run` is the one that the change starts from.
    """
    sorted_out = _without_a_yes(series, charges, cadence, run)
    if sorted_out is None:
        return False
    chained = {pk for chain in suggested_chains(series, sorted_out[1]) for pk in chain.transaction_ids}
    return all(row.pk in chained for row in run[1:])


def _offer(series, charges):
    """The offer that stands for a confirmed bill, or None."""
    if series.status != Status.CONFIRMED or not series.is_active or series.cancelled_at is not None:
        return None
    if series.pk in charges.unclear:
        return None
    own, rows = charges.of(series)
    if not own:
        return None
    cadence, run = _question(series, charges, own, rows)
    if cadence is None:
        return None
    if not _follows(series, charges, run, cadence):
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
        count=len(run),
        since=run[0].transaction_date,
        through=run[-1].transaction_date,
        run=run_ids,
        joining=len(joining),
        to_suggestion=_all_to_a_suggestion(series, charges, cadence, run),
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
    charges = MemberCharges(person)
    return {series.pk: offer for series in own if (offer := _offer(series, charges)) is not None}


def _held_steps(series):
    """How far each step between a series' charges is from its cadence, as `step_slops` measures it."""
    dates = sorted(member.transaction.transaction_date for member in series.members.all())
    return [slop for slop, _skipped in step_slops(dates, series.cadence)]


def _fits(earlier, later, cadence):
    return step_slops([earlier, later], cadence)[0][0] <= cadence_tolerance_days(cadence)


def _still_as_answered(series, dates, answered_on):
    """Whether charges from after the answer go on as those that the member's no was about.

    Not once one of them came at the bill's cadence again, not when every charge from
    before the answer has left the bill, and not when the latest comes at a pace that
    the no was not about.
    """
    last = answered_on + timedelta(days=cadence_tolerance_days(series.cadence))  # A sync can move a date.
    after = [on for on in dates if on > last]
    if not after:
        return True
    before = dates[: -len(after)]
    if not before or any(_fits(one, on, series.cadence) for one, on in pairwise([before[-1], *after])):
        return False
    if any(_fits(dates[-2], dates[-1], cadence) for cadence in series.cadence_declined or {}):
        return True
    # The first one after the answer can follow an odd charge that the member knew of, sooner than the cadence.
    return len(after) == 1 and after[0] - before[-1] < timedelta(days=cadence_interval_days(series.cadence))


def latest_does_not_fit(series):
    """Whether to say, without an offer, that the bill's latest charge does not come at its cadence.

    Not when it was so already as the member chose the cadence or kept it.
    """
    if series.cadence_declined is None and MANUAL_CREATED_REASON in series.reasons:
        return False
    members = list(series.members.all())
    dates = sorted(member.transaction.transaction_date for member in members)
    since, known = misfit_since(dates, series.cadence), series.cadence_misfit_from
    if since is None:
        return False
    # A sync can move a date by a day or two.
    if known is None or known - since > timedelta(days=cadence_tolerance_days(series.cadence)):
        return True
    # A bill made by hand has no answer: the member chose its cadence for the charges they put in.
    by_hand = [member.transaction.transaction_date for member in members if member.source == MANUAL]
    answered_on = series.cadence_answered_on or max(by_hand, default=None)
    return answered_on is not None and not _still_as_answered(series, dates, answered_on)


def remember_charges(series, charges, *, offer=None, sorted_out=None):
    """Store what a bill's charges showed when the member chose its cadence or kept it, so that is not asked again.

    `cadence_declined` gets the other cadence at which they came, with the date of the first charge
    that did, and `cadence_misfit_from` where the row starts to be quiet about a latest charge that
    does not fit. `sorted_out` is what `_sort_without_a_yes` put beside the bill: refreshes leave those
    charges there. What the member said no to before stays, except the cadence that the bill has now.
    """
    own, rows = charges.of(series)
    showed, _misfit = charges_show([row.transaction_date for row in rows], series.cadence)
    if offer is not None and offer.cadence != series.cadence:
        showed = {offer.cadence: offer.since}
    said = {cadence: before for cadence, before in (series.cadence_declined or {}).items() if cadence != series.cadence}
    for cadence, on in showed.items():
        before = said.get(cadence) or declined()
        said[cadence] = before | {"since": min(on.isoformat(), before["since"] or on.isoformat())}
    if sorted_out is not None and sorted_out.cadence != series.cadence:
        before = said.get(sorted_out.cadence) or declined()
        known = [date.fromisoformat(on) for on in before["beside"]]
        found, missing = refused_among(sorted_out.cadence, known, sorted_out.beside)
        there = {*found, *sorted_out.beside}  # Those that an earlier answer put there stay in the list once.
        said[sorted_out.cadence] = declined(None, [*missing, *(row.transaction_date for row in there)], own_dates_stay=sorted_out.own_dates_stay) | {"since": before["since"]}
    misfit = misfit_since([row.transaction_date for row in own], series.cadence)
    series.cadence_declined = said
    series.cadence_misfit_from = min((on for on in (misfit, *showed.values()) if on is not None), default=None)
    keep_seen_dates(series)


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
    asked, _, rest = offered.partition("|")
    return (
        series.cadence == cadence
        and series.cadence_answered_on is not None
        and (asked == cadence or asked in (series.cadence_declined or {}))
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


def _free_from_suggestions(copy, ids):
    """Take these charges off the suggestions of the copy's owner that hold them as detected."""
    given = _elsewhere(copy, ids).filter(OPEN_DETECTED)
    suggestions = set(given.values_list("series_id", flat=True))
    given.delete()
    # The owner's next refresh settles what is left of a suggestion; an empty one goes now.
    RecurringSeries.objects.filter(pk__in=suggestions, members__isnull=True).delete()


def _take_in(copy, run):
    """Put the offer's charges that are free for this copy in as added by hand."""
    ids = _free_for(copy, run)
    _free_from_suggestions(copy, ids)
    RecurringSeriesMember.objects.bulk_create(
        RecurringSeriesMember(series=copy, transaction_id=pk, source=MANUAL) for pk in sorted(ids)
    )
    return sorted(ids)


def _latest_run(series, charges, offer):
    """(another cadence, the bill's latest charges at it), those of the offer or, without one, whatever was answered."""
    rows = charges.of(series)[1]
    if offer is not None:
        ids = set(offer.run)
        return offer.cadence, [row for row in rows if row.pk in ids]
    cadence, count = cadence_of_latest([row.transaction_date for row in rows], series.cadence, to_ask=False)
    return cadence, rows[-count:] if cadence else []


def _without_a_yes(series, charges, cadence, run):
    """(the ids that the bill keeps, those of `run` that go beside it), or None when an answer sorts nothing.

    What a refresh left in the bill depends on how often it ran, so an answer sorts the charges once, the
    same way each time: the bill keeps its charges up to the change, and those after it are a
    suggestion beside it. Only here is that chosen, for the answer and for what the page says about it.
    Charges on the bill's own dates stay where they can be the bill's and the rest a second
    bill (`stay_without_a_yes`), and one that a member added by hand stays.
    """
    if not run:
        return None
    own, rows = charges.of(series)
    stay = stay_without_a_yes(series, {row.pk for row in own}, rows, cadence, run)
    if stay is None:
        return None
    stay |= charges.by_hand[series.pk]
    return stay, [row for row in run if row.pk not in stay]


@dataclass(frozen=True)
class SortedOut:
    """What an answer without a yes did with the charges at the other cadence."""

    cadence: str
    beside: list  # The charges that went beside the bill,
    joined: list  # and the ids of those that joined it.
    own_dates_stay: bool


def _sort_without_a_yes(copy, charges, cadence, run):
    """Give a bill and the suggestion beside it their charges when the member did not choose the charges' cadence.

    Returns a SortedOut, or None when there is nothing to sort.
    """
    if not run:
        # Too few yet to tell, but what comes later takes none of the bill's own charges out.
        own = charges.of(copy)[0]
        on_time = charges_on_schedule(copy, {row.pk for row in own}, own)
        copy.members.filter(transaction_id__in=on_time).update(source=MANUAL)
        return None
    sorted_out = _without_a_yes(copy, charges, cadence, run)
    if sorted_out is None:
        return None
    stay, beside = sorted_out
    ids = {row.pk for row in beside}
    copy.members.filter(transaction_id__in=ids).delete()
    joined = _take_in(copy, stay)
    keep_charges(copy)
    _free_from_suggestions(copy, ids)
    suggest_charges(copy, beside)
    return SortedOut(cadence, beside, joined, own_dates_count(copy, cadence, run))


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
    charges = MemberCharges(person)
    offer = _offer(series, charges)
    present = offer.key if offer else ""
    if present != offered:
        if _already_answered(series, cadence, offered):
            return series
        raise OfferChanged
    dates = [row.transaction_date for row in charges.of(series)[1]]
    answered_on = max(dates, default=None)
    if cadence == series.cadence:
        had_ids = stored_charge_ids([series.pk])[series.pk]
        sorted_out = _sort_without_a_yes(series, charges, *_latest_run(series, charges, offer))
        if sorted_out is not None:
            settle_series(series)
            note_joined_charges(person, series, sorted_out.joined, had_ids=had_ids)
        series.cadence_answered_on = answered_on
        remember_charges(series, MemberCharges(person), offer=offer, sorted_out=sorted_out)
        series.save(update_fields=("cadence_answered_on", "cadence_chosen_on", *REMEMBERED, "updated_at"))
        Person.objects.filter(pk=person.pk).update(recurring_inputs_signature="")
        return series
    copies = {copy.pk for copy in cadence_copies(person, series)}
    rows = RecurringSeries.objects.select_for_update(of=("self",)).filter(pk__in=copies).order_by("pk")
    locked = list(rows.select_related("person"))
    follow_replaced_charges(locked)
    latest_cadence, latest = _latest_run(series, charges, offer)
    yes = latest_cadence == cadence and (offer is not None or _follows(series, charges, latest, cadence))
    run = [row.pk for row in latest] if yes else []
    for copy in locked:
        changed = copy.cadence != cadence
        had_ids = stored_charge_ids([copy.pk])[copy.pk]
        sorted_out = None
        if not yes and copy.is_active and copy.cancelled_at is None:
            theirs = MemberCharges(copy.person)
            sorted_out = _sort_without_a_yes(copy, theirs, *_latest_run(copy, theirs, None))
        copy.cadence, copy.cadence_answered_on, copy.cadence_chosen_on = cadence, answered_on, answered_on
        copy.save(update_fields=("cadence", "cadence_answered_on", "cadence_chosen_on", "updated_at"))
        if changed:
            record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.RECURRING, copy.pk,
                   audience=personal_audience(person), fields=("cadence",))
        if not copy.is_active:
            continue
        _kept, others = drop_uncounted(copy)
        joined = sorted_out.joined if sorted_out else []
        if copy.cancelled_at is None:
            joined += _take_in(copy, run)
            keep_charges(copy)
        settled = settle_series(copy, others=others, extra_reasons=(MANUAL_REASON,))
        if settled is not None:
            if settled.is_active:  # One left without charges has nothing to remember.
                own_offer = offer if copy.pk == series.pk else None  # Its first charge can be a private one.
                remember_charges(copy, MemberCharges(copy.person), offer=own_offer, sorted_out=sorted_out)
                copy.save(update_fields=("cadence_answered_on", "cadence_chosen_on", *REMEMBERED, "updated_at"))
            note_joined_charges(person, settled, joined, had_ids=had_ids)
        if copy.pk == series.pk:
            series = copy
    # What detection matches depends on the cadence, so each owner's next refresh detects again.
    Person.objects.filter(recurring_series__in=locked).update(recurring_inputs_signature="")
    return series
