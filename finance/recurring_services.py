from bisect import bisect_left, bisect_right, insort
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from itertools import pairwise, permutations
from operator import attrgetter
from typing import NamedTuple
from decimal import Decimal
from hashlib import sha256
import logging
import re

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .access import DENIED
from .access import require_person
from .access import visible_rows
from .ledger_counting import exclusion_exists_for
from .audit_services import personal_audience, record
from .auto_notes import (
    NO_NOTE_TO_ADD,
    append_note_lines,
    apply_line_to_existing,
    bills_shared_with,
    recurring_source,
    rows_needing_line,
    validate_note_line,
)
from .bill_grouping import (
    charges_in,
    choose_copy,
    eligible_bill_charges,
    group_bills,
    household_only_ids,
    stored_charge_ids,
)
from .lifecycle_services import lock_actor_household, lock_ledger_writer
from .models import (
    MONTH_STEPS,
    WEEK_STEP_DAYS,
    Account,
    AuditEvent,
    Household,
    LostReplacementNotice,
    Membership,
    Person,
    PlannedItem,
    RecurringExclusion,
    RecurringPriceAcknowledgement,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
    TransactionCorrectionHistory,
    monthly_from_annual_minor,
)
from .months import add_months, month_end
from .recurring_kinds import bill_kind, default_kind
from .shared_words import SHARED_WORDS

logger = logging.getLogger(__name__)

MANUAL_REASON = "grouping edited manually"
MANUAL_CREATED_REASON = "created manually by the member, not detected"
# Detection needs three occurrences to suggest a series (fewer stay "possible");
# a member who picks the charges by hand is a strong enough signal for two
# (2026-10-09, #264).
MIN_DETECTED_CHARGES = 3
MIN_MANUAL_SERIES_CHARGES = 2
MANUAL_PICKER_PAGE_SIZE = 50
MAX_AMOUNT_VARIANCE = Decimal("0.25")
# Outlier removal makes the search superlinear in a merchant's charges, so a
# merchant with more charges than this is left out of detection (and listed on
# the page) rather than holding a request for minutes.
MAX_CHARGES_PER_MERCHANT = 600
# Bump when detection rules change so every household detects again.
DETECTION_VERSION = "7"
CADENCE_DAYS = {
    RecurringSeries.Cadence.WEEKLY: (7, 3),
    RecurringSeries.Cadence.BIWEEKLY: (14, 3),
    RecurringSeries.Cadence.MONTHLY: (30, 3),
    RecurringSeries.Cadence.QUARTERLY: (91, 4),
    RecurringSeries.Cadence.ANNUAL: (365, 5),
}
CADENCE_ORDER = (
    RecurringSeries.Cadence.WEEKLY,
    RecurringSeries.Cadence.BIWEEKLY,
    RecurringSeries.Cadence.MONTHLY,
    RecurringSeries.Cadence.QUARTERLY,
    RecurringSeries.Cadence.ANNUAL,
)


def cadence_interval_days(cadence):
    return CADENCE_DAYS[cadence][0]


def cadence_tolerance_days(cadence):
    return CADENCE_DAYS[cadence][1]


# A shorter word may be initials; a shorter mixed token is more likely a name (3M, H2O, A24).
MIN_MERCHANT_WORD = 3
MIN_REFERENCE_CODE = 4


def _cut_to_key(words):
    # Cut here, not at save time, so grouping and the stored key always agree.
    return " ".join(words)[: RecurringSeries._meta.get_field("merchant_key").max_length].rstrip()


def letters_key(text):
    """Every run of letters in a text, codes included, for finding one text inside another.

    What merchant_key drops depends on the words before it, so a name's
    merchant key need not appear in the key of a description that holds it.
    """
    return _cut_to_key(re.findall(r"[a-z]+", text.casefold()))


def merchant_key(description):
    """The letters of a description that name its merchant, without a changing reference code (#925).

    A word that mixes letters and digits is dropped as a code when it has
    MIN_REFERENCE_CODE characters or more and a word naming the merchant
    stands before it: one of MIN_MERCHANT_WORD letters or more that is not in
    SHARED_WORDS. The letters of a mixed word that was kept count too, each
    run by itself, so "7ELEVEN" names a merchant. Any other mixed word keeps
    its letters: it may be the merchant's own name. So a description loses no
    word unless a merchant's word stays in its key.
    """
    words = []
    merchant_named = False
    for token in re.findall(r"[a-z0-9]+", description.casefold()):
        letters = re.findall(r"[a-z]+", token)
        mixed = bool(letters) and letters != [token]
        if mixed and merchant_named and len(token) >= MIN_REFERENCE_CODE:
            continue
        words += letters
        merchant_named = merchant_named or any(
            len(word) >= MIN_MERCHANT_WORD and word not in SHARED_WORDS for word in letters
        )
    return _cut_to_key(words)


# A bill due at the end of the month keeps its day after a month too short
# for it: one on the 31st expects Mar 31 after a charge on Feb 28, and a charge
# that slipped to Apr 1 stands for Mar 31 (#505). The anchor day comes from
# this many latest charges, and only month-end days count toward it, so a bill
# due mid-month still steps from its last charge.
ANCHOR_CHARGES = 3
MONTH_END_DAY = 28


def _on_day(value: date, day: int) -> date:
    return value.replace(day=min(day, month_end(value).day))


def _anchor_day(recent, cadence):
    """The month-end day a calendar cadence keeps, from its latest charges' dates, or None."""
    if cadence not in MONTH_STEPS:
        return None
    tolerance = cadence_tolerance_days(cadence)
    late = [value.day for value in recent if value.day >= MONTH_END_DAY]
    slipped = [value for value in recent if value.day <= tolerance]
    # A bill due on the 1st that once posted early on the 30th stays a 1st bill.
    if not late or len(late) < len(slipped):
        return None
    return max(late)


@lru_cache(maxsize=65536)
def _anchored(value: date, cadence: str, anchor_day: int | None) -> tuple:
    """The date `value` stands for and the day of month to keep from it.

    A charge within the cadence tolerance of the anchored date in its own
    month, early or late, or of the one in the month before (a charge that
    slipped past the month end) stands for that date and keeps the anchor.
    Any other charge keeps its own day.
    """
    if anchor_day is not None:
        tolerance = cadence_tolerance_days(cadence)
        candidates = [_on_day(value, anchor_day)]
        if (value.year, value.month) != (1, 1):
            candidates.append(_on_day(add_months(value, -1), anchor_day))
        nearest = min(candidates, key=lambda candidate: abs((value - candidate).days))
        if abs((value - nearest).days) <= tolerance:
            return nearest, anchor_day
    return value, value.day


@lru_cache(maxsize=65536)
def add_cadence(value: date, cadence: str, anchor_day: int | None = None) -> date | None:
    """The next expected date, or None when it would fall past the calendar's end.

    `anchor_day` is the month-end day a monthly, quarterly or annual bill keeps
    (see `_anchor_day`); without it the step keeps `value`'s own day.
    """
    days = WEEK_STEP_DAYS.get(cadence)
    months = MONTH_STEPS.get(cadence)
    if days is None and months is None:
        raise ValueError("Unknown cadence")
    try:
        if days is not None:
            return value + timedelta(days=days)
        nominal, day = _anchored(value, cadence, anchor_day)
        return _on_day(add_months(nominal, months), day)
    except (OverflowError, ValueError):
        return None


def next_charge_date(dates, cadence):
    """The date after the last of `dates` (oldest first), or None when there is none."""
    dates = list(dates)
    if not dates:
        return None
    return add_cadence(dates[-1], cadence, _anchor_day(dates[-ANCHOR_CHARGES:], cadence))


def projection_anchor_day(dates, cadence):
    """The day of month projected charges after `dates` keep, or None to keep the start's own day."""
    dates = list(dates)
    anchor_day = _anchor_day(dates[-ANCHOR_CHARGES:], cadence) if dates else None
    if anchor_day is None:
        return None
    return _anchored(dates[-1], cadence, anchor_day)[1]


def charge_order(row):
    """Detection's order of charges, and what decides every tie between two of them (#1050).

    By date, amount (the larger first), currency, account and description
    before the id: a sync gives the same purchases new ids, and that must not
    move a charge from one bill to another, nor swap it for another member's.
    The id only picks between charges that are alike in all of these, where
    either one gives the same bill, and it keeps the one stored first.

    The limit: two charges alike in all but their description, such as two
    memberships at one merchant, stay apart only while their descriptions sort
    the same way. SimpleFIN's can sort the other way round than the file's.
    """
    return row.transaction_date, -abs(row.amount_minor), row.currency, row.account_id, row.description, row.pk


def _median_minor(values):
    ordered = sorted(abs(value) for value in values)
    return ordered[len(ordered) // 2]


def amounts_within_tolerance(minors):
    values = list(minors)
    if not values:
        return False
    median = _median_minor(values)
    if median == 0:
        return False
    limit = Decimal(median) * MAX_AMOUNT_VARIANCE
    return all(abs(Decimal(abs(value) - median)) <= limit for value in values)


def _in_confirmed_amount_band(confirmed_typical, detected_typical):
    """True when detected_typical is within 25% of confirmed_typical (the level).

    The limit is always 25% of that level, not 25% of the larger of the two
    amounts. Pairwise clustering via amounts_within_tolerance still uses the
    cluster median, which for two values is the larger one.
    """
    center = abs(confirmed_typical)
    if center == 0:
        return False
    limit = Decimal(center) * MAX_AMOUNT_VARIANCE
    return abs(Decimal(abs(detected_typical) - center)) <= limit


# The public name, for a fund's payment (`funds.match_payments`).
in_confirmed_amount_band = _in_confirmed_amount_band


def typical_amount_minor_from(transactions):
    ordered = sorted(transactions, key=charge_order)
    window = ordered[-3:] if len(ordered) > 3 else ordered
    return -_median_minor(item.amount_minor for item in window)


def _step_ratio(left_minor, right_minor):
    center = Decimal(abs(left_minor))
    if center == 0:
        return Decimal("1")
    return abs(Decimal(abs(right_minor)) - center) / center


def _largest_consecutive_step(chain):
    if len(chain) < 2:
        return Decimal("0")
    return max(_step_ratio(left.amount_minor, right.amount_minor) for left, right in pairwise(chain))


def _current_level(accepted):
    return _median_minor(item.amount_minor for item in accepted[-2:])


def _evaluate_rolling_chain(chain):
    ordered = sorted(chain, key=charge_order)
    accepted = []
    breakers = []
    for index, item in enumerate(ordered):
        if not accepted:
            accepted.append(item)
            continue
        level = _current_level(accepted)
        if _in_confirmed_amount_band(level, item.amount_minor):
            accepted.append(item)
            continue
        nxt = ordered[index + 1] if index + 1 < len(ordered) else None
        if (
            len(accepted) >= 2
            and nxt is not None
            and _in_confirmed_amount_band(item.amount_minor, nxt.amount_minor)
            and not _in_confirmed_amount_band(level, nxt.amount_minor)
        ):
            accepted = [item]
            continue
        center = Decimal(abs(level)) or Decimal(1)
        score = abs(Decimal(abs(item.amount_minor)) - Decimal(abs(level))) / center
        breakers.append((score, charge_order(item), item))
    return not breakers, breakers


def _chain_passes_rolling_band(chain):
    passed, _breakers = _evaluate_rolling_chain(chain)
    return passed


def _worst_rolling_band_breaker(chain):
    _passed, breakers = _evaluate_rolling_chain(chain)
    farthest = _farthest_from_chain_median(chain)
    remaining = [item for item in chain if item.pk != farthest.pk]
    if len(remaining) >= 2 and _chain_passes_rolling_band(remaining):
        return farthest
    if breakers:
        return max(breakers)[2]
    return farthest


def _same_day_key(item):
    return (item.transaction_date, abs(item.amount_minor))


def _collapse_same_day(transactions):
    by_key = {}
    for item in sorted(transactions, key=charge_order):
        by_key.setdefault((item.transaction_date, abs(item.amount_minor)), item)
    return list(by_key.values())


def _day_class(value, cadence):
    """All `_anchor_day` reads of a date: its month-end day, an early-month slip, or neither."""
    if value.day >= MONTH_END_DAY:
        return value.day
    return -1 if value.day <= cadence_tolerance_days(cadence) else 0


class _ChainState(NamedTuple):
    length: int
    previous: int
    previous_key: tuple | None
    recent: tuple  # the chain's latest dates, newest first


def _ranked_states(by_key):
    """A charge's chain states, longest first, then the earliest previous charge, as a single best chain would rank them."""
    return sorted(by_key.items(), key=lambda item: (-item[1].length, item[1].previous))


def _longest_chain(ordered, dates, cadence):
    """Longest cadence chain. `ordered` is sorted by charge_order; `dates` is its dates.

    A month-end bill's next date depends on its anchor day, which comes from
    the chain's latest charges, so each charge keeps its best chain for every
    state a chain can reach it in: the anchor it steps with, and the class of
    the charge before it (`_day_class`), which with the next charge decides
    the next anchor. A bill due mid-month has one state per charge.

    A step may also pass over one expected charge that never posted, a
    skipped or waived period (#924), and land within the tolerance of the
    date after it. It may do so only from a chain of two or more charges
    whose own last step was not a skip, so two missing periods in a row end
    the chain, and charges every other period (bimonthly, twice a year) never
    read as the shorter cadence. The charge after a skipped period must be
    within the amount band of the one before it: a price step (#124) across
    a gap is more likely a different plan. The state key carries whether the
    step into the charge was a skip.
    """
    tolerance = cadence_tolerance_days(cadence)
    days = [value.toordinal() for value in dates]
    # states[index][(anchor, previous charge's class, reached by a skip)] is
    # that charge's best chain in that state.
    states: list[dict[tuple, _ChainState]] = [{(_anchor_day((value,), cadence), None, False): _ChainState(1, -1, None, (value,))} for value in dates]
    for start, source in enumerate(dates):
        # Several states of one charge share an anchor and so the same windows.
        windows = {}

        def window(anchor, skip, start=start, source=source, windows=windows):
            """The [low, high) range of charges near the expected date, or the one a period later."""
            if (anchor, skip) not in windows:
                target = add_cadence(source, cadence, anchor)
                if skip and target is not None:
                    target = add_cadence(target, cadence, anchor)
                if target is None:
                    windows[anchor, skip] = (0, 0)
                else:
                    # A step can only land within the cadence tolerance, so look at
                    # that window of the sorted dates instead of every later charge.
                    expected = target.toordinal()
                    low = bisect_left(days, expected - tolerance, start + 1)
                    windows[anchor, skip] = (low, bisect_right(days, expected + tolerance, low))
            return windows[anchor, skip]

        for key, state in _ranked_states(states[start]):
            for skip in (False, True) if state.length >= 2 and not key[2] else (False,):
                low, high = window(key[0], skip)
                for end in range(low, high):
                    if skip and not _in_confirmed_amount_band(ordered[start].amount_minor, ordered[end].amount_minor):
                        # A price step and a missing period together read as another plan.
                        continue
                    extended = (dates[end], *state.recent[: ANCHOR_CHARGES - 1])
                    next_key = (_anchor_day(extended, cadence), _day_class(source, cadence), skip)
                    current = states[end].get(next_key)
                    if current is None or state.length + 1 > current.length:
                        states[end][next_key] = _ChainState(state.length + 1, start, key, extended)
    best = None
    for index, by_key in enumerate(states):
        key, state = _ranked_states(by_key)[0]
        if best is None or state.length > best[0]:
            best = (state.length, index, key)
    if best is None or best[0] < 2:
        return []
    chain = []
    _length, index, key = best
    while True:
        chain.append(ordered[index])
        state = states[index][key]
        if state.previous_key is None:
            # The chain's first charge.
            break
        index, key = state.previous, state.previous_key
    chain.reverse()
    return chain


def step_slops(dates, cadence):
    """Each step's distance in days from its expected date, and whether it skipped a period.

    A charge within the cadence tolerance of the date one period after the
    expected one stands for that date (#924), under detection's own rule:
    only after two or more charges, and not right after another skip.
    Any other step is measured against the expected date.
    """
    tolerance = cadence_tolerance_days(cadence)
    steps = []
    for index in range(1, len(dates)):
        prior = dates[:index]
        expected = next_charge_date(prior, cadence)
        if expected is None:  # Past the calendar's end, so the charge cannot be on time.
            steps.append((cadence_interval_days(cadence), False))
            continue
        slop = abs((dates[index] - expected).days)
        skip_allowed = index >= 2 and not (steps and steps[-1][1])
        if slop > tolerance and skip_allowed:
            skipped_to = add_cadence(expected, cadence, _anchor_day(prior[-ANCHOR_CHARGES:], cadence))
            if skipped_to is not None and abs((dates[index] - skipped_to).days) <= tolerance:
                steps.append((abs((dates[index] - skipped_to).days), True))
                continue
        steps.append((slop, False))
    return steps


# How many charges at another cadence are enough to ask.
ENOUGH_CHARGES = {
    RecurringSeries.Cadence.WEEKLY: 4,
    RecurringSeries.Cadence.BIWEEKLY: 4,
    RecurringSeries.Cadence.MONTHLY: 4,
    RecurringSeries.Cadence.QUARTERLY: 3,
    RecurringSeries.Cadence.ANNUAL: 3,
}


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


def may_be_twice_a_month(dates):
    """Charges on two days of the month, the 1st and the 15th say, look like every two weeks at first."""
    return all(_on_fixed_dates(half, RecurringSeries.Cadence.MONTHLY) for half in (dates[0::2], dates[1::2]) if half)


def latest_run(dates, cadence):
    """How many of the latest of `dates`, oldest first, come at `cadence` with no other charge between them.

    Several on one day are all in it or all not.
    """
    days = sorted(set(dates))
    count = min(len(days), 1)
    while count < len(days) and _on_fixed_dates(days[-count - 1 :], cadence):
        count += 1
    return sum(on >= days[-count] for on in dates) if days else 0


def cadence_of_latest(dates, current, *, to_ask=True):
    """(another cadence than `current` that the latest of `dates` show, how many do), or (None, 0).

    With to_ask, not every two weeks while the charges may also come twice a month. Several on one day
    count as one for whether they are enough, and all go with that day.
    """
    days = sorted(set(dates))
    for cadence in CADENCE_ORDER:
        if cadence == current:
            continue
        count = latest_run(days, cadence)
        if count < ENOUGH_CHARGES[cadence]:
            continue
        if to_ask and cadence == RecurringSeries.Cadence.BIWEEKLY and may_be_twice_a_month(days[-count:]):
            continue
        return cadence, sum(on >= days[-count] for on in dates)
    return None, 0


def misfit_since(dates, cadence):
    """The date before the latest of `dates`, oldest first, when the step between the two is not the cadence's, or None."""
    steps = step_slops(dates, cadence)
    return dates[-2] if steps and steps[-1][0] > cadence_tolerance_days(cadence) else None


# The two fields that keep what charges_show found.
REMEMBERED = ("cadence_declined", "cadence_misfit_from")


def declined(since=None, beside=(), *, own_dates_stay=False):
    """What `cadence_declined` holds for one other cadence.

    `since` is the date of the first charge that came at it as the member was asked or made the series,
    None when they were not asked. `beside` are the dates of the charges that the answer put beside the
    bill, one for each. With own_dates_stay those on the bill's own dates stayed in it.
    """
    return {"since": since and since.isoformat(), "beside": [on.isoformat() for on in sorted(beside)], "own_dates_stay": own_dates_stay}


def stored_answers(series):
    """`cadence_declined`: {another cadence: what `declined` gives}, and {} when it has any other shape, as if nobody answered."""
    said = series.cadence_declined or {}
    try:
        for cadence, one in said.items():
            RecurringSeries.Cadence(cadence)
            for on in (one["since"] or "0001-01-01", *one["beside"]):
                date.fromisoformat(on)
            one["own_dates_stay"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return {}
    return said


def charges_show(dates, cadence):
    """What charges on `dates`, oldest first, show instead of `cadence`: what a series stores at a member's choice.

    ({another cadence at which the latest ones came: the date of the first that did}, the date from
    which they do not come at `cadence`), which is ({}, None) when they do.
    """
    other, count = cadence_of_latest(dates, cadence)
    misfit = misfit_since(dates, cadence)
    if other is None:
        return {}, misfit
    since = dates[-count]
    return {other: since}, min(since, misfit or since)


def _confidence_and_reasons(chain, cadence):
    minors = [item.amount_minor for item in chain]
    exact = len({abs(value) for value in minors}) == 1
    step = _largest_consecutive_step(chain)
    dates = [item.transaction_date for item in chain]
    steps = step_slops(dates, cadence)
    max_slop = max((slop for slop, _skip in steps), default=0)
    skipped = sum(skip for _slop, skip in steps)
    count = len(chain)
    if exact:
        amount_reason = "amounts match exactly"
    else:
        amount_reason = f"amounts change by up to {int(step * 100)}% between charges (within 25%)"
    reasons = [
        f"{count} occurrences at a {cadence} interval",
        amount_reason,
        f"dates within {max_slop} day(s) of expected",
    ]
    if skipped:
        reasons.append(f"{skipped} skipped {cadence} period" + ("s" if skipped > 1 else ""))
    first_abs = abs(chain[0].amount_minor)
    last_abs = abs(chain[-1].amount_minor)
    if first_abs and _step_ratio(chain[0].amount_minor, chain[-1].amount_minor) > MAX_AMOUNT_VARIANCE:
        direction = "rose" if last_abs >= first_abs else "fell"
        overall = int(_step_ratio(chain[0].amount_minor, chain[-1].amount_minor) * 100)
        reasons.append(f"price {direction} {overall}% overall")
    if count < MIN_DETECTED_CHARGES:
        return RecurringSeries.Confidence.LOW, tuple(reasons), RecurringSeries.Status.POSSIBLE
    if exact and max_slop <= 1:
        confidence = RecurringSeries.Confidence.HIGH
    elif exact or max_slop <= 2:
        confidence = RecurringSeries.Confidence.MEDIUM
    else:
        confidence = RecurringSeries.Confidence.LOW
    return confidence, tuple(reasons), RecurringSeries.Status.SUGGESTED


def _display_name(chain, current=None):
    """The most common description, the oldest on a tie; `current`, a stored name, wins a tie it is in.

    Charges that each carry their own reference code all tie, and a series
    must not be renamed because an older one joined it.
    """
    # Descriptions are unbounded; the stored name is not.
    limit = RecurringSeries._meta.get_field("display_name").max_length
    counts = Counter((item.description.strip() or merchant_key(item.description))[:limit] for item in chain)
    name, most = counts.most_common(1)[0]
    return current if current is not None and counts[current] == most else name


def _fingerprint(transaction_ids):
    payload = ",".join(str(pk) for pk in sorted(transaction_ids))
    return sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DetectedSeries:
    merchant_key: str
    display_name: str
    cadence: str
    typical_amount_minor: int
    currency: str
    confidence: str
    reasons: tuple
    status: str
    transaction_ids: tuple
    fingerprint: str


def _cluster_by_amount(transactions):
    clusters = []
    sizes = []
    for item in sorted(transactions, key=lambda row: (abs(row.amount_minor), charge_order(row))):
        value = abs(item.amount_minor)
        for cluster, size in zip(clusters, sizes, strict=True):
            # Same test as amounts_within_tolerance on cluster + item. Items
            # arrive in ascending amount, so only the first and the new value
            # can sit furthest from the median.
            count = len(cluster) + 1
            median = cluster[count // 2] if count // 2 < len(cluster) else value
            if median and (median - cluster[0]) * 4 <= median and (value - median) * 4 <= median:
                cluster.append(value)
                size.append(item)
                break
        else:
            clusters.append([value])
            sizes.append([item])
    return sizes


def _detected_series(key, cadence, chain):
    ordered = sorted(chain, key=charge_order)
    confidence, reasons, status = _confidence_and_reasons(ordered, cadence)
    typical = typical_amount_minor_from(ordered)
    ids = tuple(item.pk for item in ordered)
    return DetectedSeries(
        merchant_key=key,
        display_name=_display_name(chain),
        cadence=cadence,
        typical_amount_minor=typical,
        currency=chain[0].currency,
        confidence=confidence,
        reasons=reasons,
        status=status,
        transaction_ids=ids,
        fingerprint=_fingerprint(ids),
    )


def _accept_chain(key, cadence, chain, detected, used):
    detected.append(_detected_series(key, cadence, chain))
    used.update(item.pk for item in chain)


class _CadenceChains:
    """Longest chain per cadence for a pool of charges, kept across removals.

    Dropping charges that are not on a cadence's chain cannot change that
    chain, so only the cadences whose chain lost a charge are searched again.
    This holds because whether one charge may follow another, a skip
    included (#924), depends only on those two charges and the chain before.
    """

    def __init__(self, transactions):
        self._by_pk = {item.pk: item for item in transactions}
        self._key_counts = Counter(_same_day_key(item) for item in transactions)
        self._set_collapsed(_collapse_same_day(transactions))
        self._chains = {}

    def _set_collapsed(self, collapsed):
        self._collapsed = collapsed
        self._dates = [item.transaction_date for item in collapsed]

    def remove(self, removed_pks):
        removed = [self._by_pk.pop(pk) for pk in removed_pks]
        shared = False
        for item in removed:
            key = _same_day_key(item)
            self._key_counts[key] -= 1
            shared = shared or self._key_counts[key] > 0
        if shared:
            # A duplicate steps in for a removed row: nothing is reusable.
            self._chains = {}
            self._set_collapsed(_collapse_same_day(self._by_pk.values()))
            return
        self._chains = {
            cadence: chain
            for cadence, chain in self._chains.items()
            if not any(item.pk in removed_pks for item in chain)
        }
        self._set_collapsed([item for item in self._collapsed if item.pk not in removed_pks])

    def pick(self):
        best = []
        best_cadence = None
        for cadence in CADENCE_ORDER:
            if cadence not in self._chains:
                self._chains[cadence] = _longest_chain(self._collapsed, self._dates, cadence)
            chain = self._chains[cadence]
            if len(chain) < 2:
                continue
            if len(chain) > len(best):
                best = chain
                best_cadence = cadence
                continue
            if len(chain) == len(best) and best_cadence is not None:
                if cadence_interval_days(cadence) > cadence_interval_days(best_cadence):
                    best = chain
                    best_cadence = cadence
        if best_cadence is None:
            return None, []
        return best_cadence, best


def _pick_cadence_chain(cluster):
    return _CadenceChains(cluster).pick()


def _farthest_from_chain_median(chain):
    median = Decimal(_median_minor(item.amount_minor for item in chain))
    return min(chain, key=lambda item: (-abs(Decimal(abs(item.amount_minor)) - median), charge_order(item)))


def _pick_tolerant_cadence_chain(candidates):
    pool_size = len(candidates)
    chains = _CadenceChains(candidates)
    while pool_size >= 2:
        cadence, chain = chains.pick()
        if cadence is None:
            return None, []
        if _chain_passes_rolling_band(chain):
            return cadence, chain
        outlier = _worst_rolling_band_breaker(chain)
        chains.remove({outlier.pk})
        pool_size -= 1
    return None, []


def _used_transaction_ids(series_list):
    used = set()
    for series in series_list:
        used.update(series.transaction_ids)
    return used


def _group_by_merchant(transactions):
    grouped = defaultdict(list)
    for item in transactions:
        key = merchant_key(item.description)
        if key:
            grouped[key].append(item)
    return grouped


def _split_chain_by_amount(key, chain, detected, used):
    """Accept each amount cluster of a mixed chain that is itself a valid series."""
    split_any = False
    for cluster in _cluster_by_amount(chain):
        sub_cadence, sub_chain = _pick_cadence_chain(cluster)
        # Two occurrences still make a "possible" series (#17 decisions).
        if sub_cadence is None or len(sub_chain) < 2:
            continue
        if not amounts_within_tolerance(item.amount_minor for item in sub_chain):
            continue
        _accept_chain(key, sub_cadence, sub_chain, detected, used)
        split_any = True
    return split_any


def _detect_for_merchant(key, group, detected):
    used = set()
    while True:
        candidates = [item for item in group if item.pk not in used]
        if len(candidates) < 2:
            return
        cadence, chain = _pick_tolerant_cadence_chain(candidates)
        if cadence is not None:
            _accept_chain(key, cadence, chain, detected, used)
            continue
        # Outlier exclusion could not form a tolerant chain; split remaining
        # charges by amount the way mixed-chain fallback already did.
        cadence, chain = _pick_cadence_chain(candidates)
        if cadence is None:
            return
        if not _split_chain_by_amount(key, candidates, detected, used):
            used.update(item.pk for item in chain)


def _chain_order(chain):
    """Detection's order: longest first."""
    return -len(chain.transaction_ids), chain.merchant_key, chain.cadence


def _drop_overlaps(detected):
    detected.sort(key=_chain_order)
    chosen = []
    for item in detected:
        if set(item.transaction_ids) & _used_transaction_ids(chosen):
            continue
        chosen.append(item)
    return chosen


def detect_recurring_series_with_skips(transactions):
    """Detected series plus the merchant keys left out for having too many charges."""
    detected = []
    skipped = []
    for key, group in _group_by_merchant(transactions).items():
        if len(group) > MAX_CHARGES_PER_MERCHANT:
            skipped.append(key)
            continue
        _detect_for_merchant(key, group, detected)
    return _drop_overlaps(detected), sorted(skipped)


def candidate_queryset(person):
    excluded_ids = RecurringExclusion.objects.filter(person=person).values("transaction_id")
    return (
        Transaction.objects.visible_to(person)
        .filter(
            status=Transaction.Status.ACTIVE,
            kind=Transaction.Kind.CASH_FLOW,
            amount_minor__lt=0,
        )
        .exclude(pk__in=excluded_ids)
        .annotate(_excluded=exclusion_exists_for(person))
        .filter(_excluded=False)
    )


def candidate_transactions(principal):
    person = require_person(principal)
    return list(candidate_queryset(person).select_related("account").order_by("transaction_date", "pk"))


_DETECTION_FIELDS = ("pk", "transaction_date", "amount_minor", "currency", "description", "account_id")


def _inputs_signature(person):
    """Fingerprint of everything detection reads from a person's charges."""
    return _digest(candidate_queryset(person).order_by("pk").values_list(*_DETECTION_FIELDS).iterator(chunk_size=5000))


def _signature_of(candidates):
    """_inputs_signature of the charges in candidates, without reading them again."""
    values = attrgetter(*_DETECTION_FIELDS)
    return _digest(values(row) for row in sorted(candidates, key=attrgetter("pk")))


def _digest(rows):
    digest = sha256(DETECTION_VERSION.encode("utf-8"))
    for row in rows:
        digest.update(repr(row).encode("utf-8"))
    return digest.hexdigest()


def grouping_candidate_transactions(principal):
    """Eligible charges for add, including rows excluded only from detection."""
    person = require_person(principal)
    return list(_grouping_queryset(person).select_related("account").order_by("transaction_date", "pk"))


def _grouping_queryset(person):
    return (
        Transaction.objects.visible_to(person)
        .filter(
            status=Transaction.Status.ACTIVE,
            kind=Transaction.Kind.CASH_FLOW,
            amount_minor__lt=0,
        )
        .annotate(_excluded=exclusion_exists_for(person))
        .filter(_excluded=False)
    )


def _active_member_transaction_ids(person, *, exclude_series_id=None, include_dismissed=False):
    query = RecurringSeriesMember.objects.filter(series__person=person, series__is_active=True)
    if not include_dismissed:
        query = query.exclude(series__status=RecurringSeries.Status.DISMISSED)
    if exclude_series_id is not None:
        query = query.exclude(series_id=exclude_series_id)
    return set(query.values_list("transaction_id", flat=True))


def _assign_fingerprint(series, member_ids):
    fingerprint = _fingerprint(member_ids)
    if _fingerprint_taken(series.person, fingerprint, exclude_pk=series.pk):
        return
    series.fingerprint = fingerprint


def _member_transactions(series):
    return [
        member.transaction
        for member in series.members.select_related("transaction").order_by(
            "transaction__transaction_date", "transaction_id"
        )
    ]


def _counted_ids(person, transaction_ids):
    """The ids among transaction_ids of charges that count for person right now."""
    ids = set(transaction_ids)
    if not ids:
        return ids
    return set(candidate_queryset(person).filter(pk__in=ids).values_list("pk", flat=True))


def drop_uncounted(series):
    """Take the charges that do not count off a series.

    Returns the charges it keeps, oldest first, and whether one it lost was not
    its owner's own. Read when called, not from what detection read before the
    household lock: a charge may be corrected to 0.00 or marked as a transfer
    in between.
    """
    held = set(series.members.values_list("transaction_id", flat=True))
    counted = candidate_queryset(series.person).filter(pk__in=held)
    kept = sorted(counted, key=charge_order) if held else []
    lost = held - {row.pk for row in kept}
    if not lost:
        return kept, False
    # Judged before the member rows go.
    others = _others_charges(series.person, lost)
    RecurringSeriesMember.objects.filter(series=series, transaction_id__in=lost).delete()
    series._member_transaction_ids = None
    return kept, others


def settle_series(series, *, others=False, anew=False, extra_reasons=()):
    """Bring a series in line with its charges, after any change to them: the only way a series is recomputed.

    Charges that do not count are dropped first, so none of them reaches the
    name, usual amount or reasons. A series left with none is removed when it
    lost a charge that was not its owner's own (others, or one dropped here),
    and is kept, inactive, otherwise. One that keeps some keeps its merchant
    and name as far as those carry them (_keep_carried_identity), so a merged
    series is not renamed after its larger half; both are taken anew when it
    lost another member's charge, or with anew (_take_identity), by the same
    rule however the charge was lost. The cadence of a confirmed one stays
    (_take_cadence). Returns None for a removed series.
    """
    # Everything below uses these rows. A member with no household has no lock to
    # hold off a correction, so a second read could find an amount of 0.
    kept, lost_others = drop_uncounted(series)
    others = others or lost_others
    if not kept:
        if others:
            RecurringSeries.objects.filter(pk=series.pk).delete()
            return None
        if series.is_active:
            series.is_active = False
            series.save(update_fields=("is_active", "updated_at"))
        return series
    if others or anew:
        _take_identity(series, kept)
    else:
        _keep_carried_identity(series, kept)
    return _recompute_series_from_members(series, kept, extra_reasons=extra_reasons)


def _recompute_series_from_members(series, transactions, *, extra_reasons=()):
    """Set a series' usual amount, reasons and fingerprint from its charges; only settle_series calls this."""
    ordered = sorted(transactions, key=charge_order)
    confidence, reasons, status = _confidence_and_reasons(ordered, series.cadence)
    reason_list = list(reasons)
    for reason in extra_reasons:
        if reason not in reason_list:
            reason_list.append(reason)
    created_manually = MANUAL_CREATED_REASON in (series.reasons or [])
    if created_manually:
        # A member's assertion is never high-confidence detection.
        confidence = RecurringSeries.Confidence.LOW
        reason_list.append(MANUAL_CREATED_REASON)
        reason_list.extend(irregular_history_notes(ordered, series.cadence))
    elif (
        series.members.filter(source=RecurringSeriesMember.Source.MANUAL).exists()
        and MANUAL_REASON not in reason_list
    ):
        reason_list.append(MANUAL_REASON)
    series.typical_amount_minor = typical_amount_minor_from(ordered)
    series.confidence = confidence
    series.reasons = reason_list
    series.currency = ordered[0].currency
    series.is_active = True
    if series.status not in (RecurringSeries.Status.CONFIRMED, RecurringSeries.Status.DISMISSED):
        series.status = status
    _assign_fingerprint(series, [row.pk for row in ordered])
    series.save()
    return series


def irregular_history_notes(ordered, cadence):
    """Plain-language flags for history that detection itself would not accept."""
    tolerance = cadence_tolerance_days(cadence)
    notes = []
    dates = [item.transaction_date for item in ordered]
    if any(slop > tolerance for slop, _skip in step_slops(dates, cadence)):
        notes.append(f"irregular history: some dates are more than {tolerance} days from a {cadence} interval")
    if not _chain_passes_rolling_band(ordered):
        notes.append("irregular history: some amounts change by more than 25%")
    return notes


def _detected_items(detected):
    if isinstance(detected, DetectedSeries):
        return (detected,)
    return tuple(detected)


def _apply_detection(series, detected, *, preserve_identity=False):
    items = _detected_items(detected)
    primary = items[0]
    chain_ids = {pk for item in items for pk in item.transaction_ids}
    _kept, others = drop_uncounted(series)
    # Detected charges that count but left the schedule go too.
    series.members.filter(source=RecurringSeriesMember.Source.DETECTED).exclude(transaction_id__in=chain_ids).delete()
    held = set(series.members.values_list("transaction_id", flat=True))
    # A dismissed series keeps its charges: once one chain can step over a
    # skipped period (#924), it must not hand them to a neighbouring series.
    claimed_elsewhere = _active_member_transaction_ids(
        series.person, exclude_series_id=series.pk, include_dismissed=True
    )
    joined = sorted(_counted_ids(series.person, chain_ids - held - claimed_elsewhere))
    RecurringSeriesMember.objects.bulk_create(
        RecurringSeriesMember(
            series=series,
            transaction_id=pk,
            source=RecurringSeriesMember.Source.DETECTED,
        )
        for pk in joined
    )
    if not preserve_identity:
        # Every chain is of the series' own merchant and cadence, so the longest
        # gives the spelling. It can run through charges another series holds,
        # so only the ones this series holds name it.
        primary_ids = set(primary.transaction_ids)
        spelled = [row for row in _member_transactions(series) if row.pk in primary_ids]
        if spelled and not series.name_typed:
            series.display_name = _display_name(spelled, series.display_name)
        _take_cadence(series, primary.cadence)
    series.currency = primary.currency
    extra = (MANUAL_REASON,) if _ids_with_manual_charges([series]) else ()
    settled = settle_series(series, others=others, extra_reasons=extra)
    if settled is not None:
        note_joined_charges(series.person, series, joined)
    series._member_transaction_ids = None


def note_joined_charges(actor, series, transaction_ids, *, had_ids=()):
    """Add a confirmed series' note to charges that just joined it (#684).

    Only charges imported after the note was last set get it, so a refresh that
    absorbs an older charge, a merge, or adding an old charge by hand never
    changes a past note; the series' note page adds it to those on confirm.
    Charges `_without_note` names are left out; had_ids are the charges the
    series, and one merged into it, had before the change that added these.
    """
    if not transaction_ids or not series.note or series.note_updated_at is None:
        return
    if series.status != RecurringSeries.Status.CONFIRMED:
        return
    rows = list(
        Transaction.objects.select_for_update(of=("self",))
        .filter(pk__in=transaction_ids, status=Transaction.Status.ACTIVE, created_at__gte=series.note_updated_at)
        .order_by("pk")
    )
    left_out = _without_note(series, rows, had_ids=had_ids)
    append_note_lines(
        actor, [(txn, series.note, recurring_source(series)) for txn in rows if txn.pk not in left_out]
    )


def _without_note(series, rows, *, had_ids=()):
    """The ids among `rows` that do not get the series' note.

    A joint charge gets it only when the note was saved while every charge was
    joint (note_household), however many members the household has now, and when
    every other member who can see the charge can see the bill. The bill is
    judged from the stored members, so callers add a joining charge first, and
    from had_ids, charges that may be off the bill since: a member must be able
    to see those too.
    """
    ids = [txn.pk for txn in rows]
    if not ids:
        return set()
    if not _note_saved_for_household(series):
        joint = Transaction.objects.filter(pk__in=ids, account__scope=Account.Scope.HOUSEHOLD)
        return set(joint.values_list("pk", flat=True))
    person = series.person
    households = Membership.objects.filter(person=person, ended_at__isnull=True).values("household_id")
    others = Person.objects.filter(
        memberships__household_id__in=households, memberships__ended_at__isnull=True
    ).exclude(pk=person.pk)
    left_out = set()
    had = set(had_ids)
    for other in others:
        visible = visible_rows(Transaction, other)
        seen = set(visible.filter(pk__in=ids).values_list("pk", flat=True))
        if not seen - left_out:
            continue
        in_household = visible.filter(pk__in=had, account__scope=Account.Scope.HOUSEHOLD)
        if in_household.count() < len(had) or not bills_shared_with(other, [series.pk]):
            left_out |= seen
    return left_out


def _bill_household(series):
    """The owner's current household when every charge the series holds is on its joint accounts, else None."""
    household = Household.objects.filter(
        memberships__person=series.person, memberships__ended_at__isnull=True
    ).first()
    if household is None:
        return None
    joint = Account.objects.filter(scope=Account.Scope.HOUSEHOLD, household=household)
    if series.members.exclude(transaction__account__in=joint).exists():
        return None
    return household


def _note_saved_for_household(series):
    """Whether the note was last saved while every charge was joint, in the owner's current household."""
    return series.note_household is not None and Membership.objects.filter(
        person=series.person, household=series.note_household, ended_at__isnull=True
    ).exists()


def _fingerprint_taken(person, fingerprint, *, exclude_pk):
    return RecurringSeries.objects.filter(person=person, fingerprint=fingerprint).exclude(pk=exclude_pk).exists()


def _match_confirmed(confirmed, detected, kept_ids):
    for series in confirmed:
        if series.pk in kept_ids:
            continue
        if series.merchant_key != detected.merchant_key or series.cadence != detected.cadence:
            continue
        if _in_confirmed_amount_band(series.typical_amount_minor, detected.typical_amount_minor):
            return series
    return None


def _find_open_match(open_rows, open_by_fingerprint, kept_ids, item):
    match = open_by_fingerprint.get(item.fingerprint)
    # A row already refreshed this pass belongs to another chain now.
    if match is not None and match.pk not in kept_ids:
        return match
    for series in open_rows:
        if series.pk in kept_ids:
            continue
        if series.merchant_key == item.merchant_key and series.cadence == item.cadence:
            return series
    return None


def _create_series(person, detected):
    created = RecurringSeries.objects.create(
        person=person,
        merchant_key=detected.merchant_key,
        display_name=detected.display_name,
        cadence=detected.cadence,
        typical_amount_minor=detected.typical_amount_minor,
        currency=detected.currency,
        status=detected.status,
        confidence=detected.confidence,
        reasons=list(detected.reasons),
        fingerprint=detected.fingerprint,
    )
    RecurringSeriesMember.objects.bulk_create(
        RecurringSeriesMember(
            series=created,
            transaction_id=pk,
            source=RecurringSeriesMember.Source.DETECTED,
        )
        for pk in detected.transaction_ids
    )
    return created


def _member_transaction_ids(series):
    """A series' member ids, read once per row until _apply_detection changes them."""
    ids = getattr(series, "_member_transaction_ids", None)
    if ids is None:
        ids = set(series.members.values_list("transaction_id", flat=True))
        series._member_transaction_ids = ids
    return ids


# The cadences whose dates take in every date of a bill's own: two bills every two weeks look like one every week.
WITHIN = {
    RecurringSeries.Cadence.BIWEEKLY: (RecurringSeries.Cadence.WEEKLY,),
    RecurringSeries.Cadence.QUARTERLY: (RecurringSeries.Cadence.MONTHLY,),
    RecurringSeries.Cadence.ANNUAL: (RecurringSeries.Cadence.MONTHLY, RecurringSeries.Cadence.QUARTERLY),
}


def on_its_dates(cadence, before, rows):
    """The ids of the charges in `rows`, oldest first, that come on a bill's own dates after its charges `before`."""
    dates, found = [row.transaction_date for row in before], set()
    for row in rows:
        if row.transaction_date > dates[-1]:
            slop, _skipped = step_slops([*dates, row.transaction_date], cadence)[-1]
            if slop <= cadence_tolerance_days(cadence):
                dates.append(row.transaction_date)
                found.add(row.pk)
    return found


def charges_on_schedule(series, held, rows):
    """The ids among `rows`, charges of one merchant, that detection finds at the bill's cadence with one in `held`.

    With nothing in `held`, as after an undone import, those of any chain at that cadence.
    """
    chains, _skipped = detect_recurring_series_with_skips(rows)
    found = [set(chain.transaction_ids) for chain in chains if chain.cadence == series.cadence]
    return set().union(*(ids for ids in found if ids & held or not held))


def own_dates_count(series, cadence, run):
    """Whether charges of `run`, at another cadence, on the bill's own dates can be the bill's, and the rest a second bill.

    So they can where the other cadence takes in all of the bill's dates, or while they may come twice a month.
    """
    return cadence in WITHIN.get(series.cadence, ()) or (
        series.cadence == RecurringSeries.Cadence.MONTHLY
        and cadence == RecurringSeries.Cadence.BIWEEKLY
        and may_be_twice_a_month([row.transaction_date for row in run])
    )


def stay_without_a_yes(series, held, rows, cadence, run):
    """The ids of the charges that a bill keeps when its member did not say yes to `cadence`, or None.

    `held` are the ids that it has now, `rows` all charges that could be the bill's, oldest first, and `run` the
    latest of them, which came at `cadence`. The others of `run` came after the change and go beside the
    bill. None when no charge came at the bill's cadence before the change.
    """
    until = charge_order(run[0])
    before = [row for row in rows if charge_order(row) <= until]
    # The first of `run` can hide the bill's own cadence, when it makes a chain at a third one with these.
    scheduled = charges_on_schedule(series, held, before) or charges_on_schedule(series, held, before[:-1])
    if not scheduled:
        return None
    stay = scheduled | {row.pk for row in before if row.pk in held and charge_order(row) < until}
    if own_dates_count(series, cadence, run):
        stay |= on_its_dates(series.cadence, [row for row in before if row.pk in stay], run)
    return stay


def gone_from(person, series, dates, rows):
    """{a day of `dates`: (when it was stored, when its import was undone or None) for each charge on it that is gone}.

    Gone is a charge of the bill's merchant that is not in `rows` but could be: it was taken out, is a
    transfer, has another amount since, or its import was undone. So one that never had an amount like
    the bill's is not gone, and neither is one that a sync replaced.
    """
    known, gone = {row.pk for row in rows}, defaultdict(list)
    there = visible_rows(Transaction, person).filter(transaction_date__in=dates, retired_by=None)
    corrected = TransactionCorrectionHistory.objects.filter(transaction__in=there, previous_amount_minor__lt=0)
    amounts = [*there.values_list("pk", "amount_minor"), *corrected.values_list("transaction_id", "previous_amount_minor")]
    like = {pk for pk, amount in amounts if amount < 0 and _in_confirmed_amount_band(series.typical_amount_minor, amount)}
    for row in there.filter(pk__in=like - known):
        if merchant_key(row.description) == series.merchant_key:
            gone[row.transaction_date].append((row.created_at, row.archived_at))
    return gone


def refused_among(cadence, dates, rows, elsewhere=(), *, gone=None, held=()):
    """(those of `rows`, in charge_order, that an answer put beside the bill on `dates`, the dates left without one).

    A date stands in `dates` once for each such charge. The charge on it is the one, of two on one
    card that day the one stored first, as they are alike. When there is none, as after its day was corrected, the
    nearest one within the cadence's tolerance stands for it, unless a series in `elsewhere` holds that.
    One that the bill holds (`held`) stands for none, so the bill's own stay. For a charge that is
    `gone` (`gone_from`), one from another day stands only if its import was undone, and only one that
    came after that or was there before the undone one: two imports of it, for example.
    """
    on_day = defaultdict(list)
    for row in rows:
        on_day[row.transaction_date.toordinal()].append(row)
    found, missing = [], sorted(dates)
    tolerance = cadence_tolerance_days(cadence)

    def can_stand_for(row, on, apart):
        went = any(undone is None or stored <= row.created_at < undone for stored, undone in (gone or {}).get(on, ()))
        return row.pk not in held and not (apart and (went or row.pk in elsewhere))

    for apart in sorted(range(-tolerance, tolerance + 1), key=abs):
        without = []
        for on in missing:
            there = [row for row in on_day[on.toordinal() + apart] if can_stand_for(row, on, apart)]
            if there:
                on_day[on.toordinal() + apart].remove(there[0])
                found.append(there[0])
            else:
                without.append(on)
        missing = without
    return found, missing


def dates_beside(series):
    """{another cadence: the dates of the charges at it that answers put beside the bill}."""
    return {
        cadence: [date.fromisoformat(on) for on in said["beside"]]
        for cadence, said in stored_answers(series).items()
        if said["beside"]
    }


def _comes_next(cadence, dates, on):
    """Whether a charge on `on` comes at `cadence` after those before it on `dates`, one skipped period included."""
    before = dates[: bisect_left(dates, on)][-ANCHOR_CHARGES - 2 :]  # A step depends on no older ones.
    return bool(before) and step_slops([*before, on], cadence)[-1][0] <= cadence_tolerance_days(cadence)


def _on_a_date_of(cadence, dates, on):
    """Whether `on` is about a date that the charges before it on `dates` go on to, however many are missing."""
    before = dates[: bisect_left(dates, on)][-ANCHOR_CHARGES:]
    if not before:
        return False
    tolerance = cadence_tolerance_days(cadence)
    if cadence in WEEK_STEP_DAYS:
        late = (on - before[-1]).days % WEEK_STEP_DAYS[cadence]
        return min(late, WEEK_STEP_DAYS[cadence] - late) <= tolerance
    start, day = _anchored(before[-1], cadence, _anchor_day(before, cadence))
    step = MONTH_STEPS[cadence]
    periods = ((on.year - start.year) * 12 + on.month - start.month) // step
    for count in range(max(periods - 1, 1), periods + 2):
        try:
            due = _on_day(add_months(start, count * step), day)
        except (OverflowError, ValueError):  # Past the calendar's end.
            return False
        if abs((on - due).days) <= tolerance:
            return True
    return False


def _is_taken(cadence, dates, on):
    """Whether one of the charges on `dates` stands for the same period of `cadence` as one on `on`."""
    index = bisect_left(dates, on)
    return any(abs((near - on).days) <= cadence_tolerance_days(cadence) for near in dates[max(index - 1, 0) : index + 1])


def _own_after_an_answer(series, by_hand, elsewhere, rows, gone):
    """(the ids of the bill's charges among `rows`, those that an answer put beside it), or None.

    `rows` are all charges that could be the bill's, in charge_order, also those that another
    series holds (`elsewhere`, by which), so it makes no difference what the member does with the suggestion.
    `gone` is what gone_from says about the days of the refused ones.
    None when nothing is beside the bill because of an answer: detection decides as ever.

    What the answer put beside the bill stays there. Another charge is the bill's when it comes on one
    of its dates and not as the next of the others too: without that one they would miss one. At a cadence
    that the bill never came at, that takes the next date or the one after it. Where charges
    on the bill's own dates stay in it, one that fits both is the bill's. So are three in a row at its
    cadence. A period that has its charge takes no second one.
    """
    listed = dates_beside(series)
    free = [row for row in rows if row.pk not in by_hand]
    added = {row.transaction_date for row in rows if row.pk in by_hand}
    out, refused = set(), False
    for cadence, dates in listed.items():
        found, missing = refused_among(cadence, dates, free, elsewhere, gone=gone, held=_member_transaction_ids(series))
        out |= {row.pk for row in found}
        refused = refused or bool(found) or not added.issuperset(missing)
    if not refused:  # The member put them all into the bill since.
        return None
    # The stored dates say what comes next beside the bill, whatever happened to the charges on them since.
    beside = {cadence: list(dates) for cadence, dates in listed.items()}
    own_first = {cadence for cadence in listed if stored_answers(series)[cadence]["own_dates_stay"]}
    sides = set().union(*(elsewhere.get(pk, ()) for pk in out))
    first = min(min(dates) for dates in listed.values())
    # The change starts from the bill's last charge before them, also for a charge whose day was corrected since.
    start = max((on for on in added if on < first), default=first - timedelta(days=1))
    before = [row for row in rows if row.transaction_date <= start and row.pk not in elsewhere]
    held = {row.pk for row in before} & (by_hand | _member_transaction_ids(series))
    own = by_hand | held | charges_on_schedule(series, held, before)
    # One that went beside the bill and that the member added since does not say which dates are the bill's.
    theirs = set().union(*listed.values())
    dates = [row.transaction_date for row in rows if row.pk in own and row.transaction_date not in theirs]
    # A cadence set by hand that the bill never came at meets a later charge after a gap only by chance.
    never = len(dates) > 1 and not any(_comes_next(series.cadence, dates[:at], dates[at]) for at in range(1, len(dates)))
    on_its_date = _comes_next if never else _on_a_date_of
    seen = []
    for row in rows:
        on = row.transaction_date
        if on <= start:
            continue
        if not seen or seen[-1].transaction_date != on:  # Two on one day count once in a row of three.
            seen.append(row)
        holders = elsewhere.get(row.pk)
        if row.pk in own or row.pk in out or (holders and not holders & sides):  # Another bill's says nothing here.
            continue
        # The others can go on after a longer gap too: then the one before shows their pace.
        previous = [
            one.transaction_date
            for one in seen[-2:-1]
            if one.pk not in own and (one.pk not in out or one.transaction_date in theirs)
        ]
        fits = {
            cadence
            for cadence in beside
            if any(_comes_next(cadence, others, on) for others in ([start, *beside[cadence]], previous))
            and not _is_taken(cadence, beside[cadence], on)
        }
        if not holders and fits <= own_first and on_its_date(series.cadence, dates, on) and not _is_taken(series.cadence, dates, on):
            own.add(row.pk)
            insort(dates, on)
            seen[-1] = row  # Of two on this day it is the bill's.
            on_its_date = _on_a_date_of
        else:
            for cadence in fits:
                insort(beside[cadence], on)
        latest = seen[-MIN_DETECTED_CHARGES:]
        if len(latest) == MIN_DETECTED_CHARGES and not out & {one.pk for one in latest}:
            if _on_fixed_dates([one.transaction_date for one in latest], series.cadence):
                own |= {one.pk for one in latest}
                dates = sorted({*dates, *(one.transaction_date for one in latest)})
                on_its_date = _on_a_date_of
    return own - set(elsewhere), out


def _split_after_an_answer(person, confirmed, detected, skipped, rows_by_pk):
    """Give each bill with an answer that put charges beside it its own charges first (#1070).

    Returns (the chains of all other charges, {a bill's own chain: that bill}, {the id of a charge that an answer put beside a bill: that bill}).
    Without it, the chain that shares charges with the bill and with the suggestion would go to one
    of them whole, whatever the member answered.
    """
    answered = [series for series in confirmed if series.cadence_answered_on and dates_beside(series)]
    if not answered:
        return detected, {}, {}
    elsewhere, by_hand = defaultdict(set), defaultdict(set)
    chosen = Q(series__status__in=(RecurringSeries.Status.CONFIRMED, RecurringSeries.Status.DISMISSED))
    manual = RecurringSeriesMember.Source.MANUAL
    for pk, holder, source in RecurringSeriesMember.objects.filter(
        chosen | Q(source=manual), series__person=person, series__is_active=True
    ).values_list("transaction_id", "series_id", "source"):
        elsewhere[pk].add(holder)
        if source == manual:
            by_hand[holder].add(pk)
    by_merchant = _group_by_merchant(rows_by_pk.values())
    own_chains, refused, taken, merchants = {}, {}, set(), set()
    for series in answered:
        if series.merchant_key in skipped:
            continue
        held = by_hand[series.pk] & rows_by_pk.keys()
        others = {pk: holders - {series.pk} for pk, holders in elsewhere.items() if holders != {series.pk}}
        rows = [
            row
            for row in by_merchant.get(series.merchant_key, ())
            if row.pk not in taken
            and row.currency == series.currency
            and _in_confirmed_amount_band(series.typical_amount_minor, row.amount_minor)
        ]
        rows = sorted({*rows, *(rows_by_pk[pk] for pk in held)}, key=charge_order)
        gone = gone_from(person, series, set().union(*dates_beside(series).values()), rows)
        shares = _own_after_an_answer(series, held, others, rows, gone)
        if shares is None:
            continue
        own, out = shares
        if own:
            own_chains[_detected_series(series.merchant_key, series.cadence, [rows_by_pk[pk] for pk in own])] = series
        taken |= own
        refused |= dict.fromkeys(out, series)
        merchants |= {series.merchant_key, *(merchant_key(rows_by_pk[pk].description) for pk in own)}
    if not merchants:
        return detected, {}, {}
    rest = [row for key in merchants for row in by_merchant[key] if row.pk not in taken]
    found, _skipped = detect_recurring_series_with_skips(rest)
    return [item for item in detected if item.merchant_key not in merchants] + found, own_chains, refused


def with_the_ones_left(chains, refused, rows_by_pk):
    """`chains`, where each charge that an answer put beside a bill and that is in none of them is in the nearest one.

    As the charges on the bill's own dates stay in the bill, one before a gap can miss the chain of
    the later ones. The second of two charges on one day is in no chain either.
    """
    left = refused - _used_transaction_ids(chains)
    keys = {merchant_key(rows_by_pk[pk].description) for pk in left}
    near = [chain for chain in chains if chain.merchant_key in keys and refused & set(chain.transaction_ids)]
    if not near:
        return chains
    joining = defaultdict(set)
    for pk in left:
        on = rows_by_pk[pk].transaction_date
        gaps = [min(abs((rows_by_pk[one].transaction_date - on).days) for one in chain.transaction_ids) for chain in near]
        joining[near[gaps.index(min(gaps))]].add(pk)
    return [
        _detected_series(chain.merchant_key, chain.cadence, [rows_by_pk[pk] for pk in {*chain.transaction_ids, *joining[chain]}])
        if chain in joining
        else chain
        for chain in chains
    ]


def _not_refusing(series_list, item, refused):
    """The series whose member did not say no to one of the chain's charges (`refused`: {such a charge: the bill})."""
    out = {refused[pk].pk for pk in item.transaction_ids if pk in refused}
    return [series for series in series_list if series.pk not in out]


def _overlapping_owner(series_list, item):
    """The active series sharing the most transactions with a detected chain.

    Shared transactions mean the same subscription, even after corrected
    amounts or new occurrences change its fingerprint and amount band, so it
    must never become a second, overlapping series. The exception, two chains
    that ran side by side, is split before (_keep_side_by_side_apart).
    """
    detected_ids = set(item.transaction_ids)
    best, best_overlap = None, 0
    for series in series_list:
        if series.status == RecurringSeries.Status.DISMISSED:
            continue
        overlap = len(detected_ids & _member_transaction_ids(series))
        if overlap > best_overlap:
            best, best_overlap = series, overlap
    return best


def _confirmed_target(person, item, confirmed, kept_ids):
    target = _overlapping_owner(confirmed, item) or _match_confirmed(confirmed, item, kept_ids)
    if target is not None and _fingerprint_taken(person, item.fingerprint, exclude_pk=target.pk):
        return None
    return target


def _ran_side_by_side(rows, others):
    """Whether the times of two groups of charges, each oldest first, overlap."""
    if not rows or not others:
        return False
    return rows[0].transaction_date <= others[-1].transaction_date and others[0].transaction_date <= rows[-1].transaction_date


def _split_side_by_side(owner, items, rows_by_pk):
    """For each chain that `owner` refuses: the chain of the charges it holds, and the chains found in the rest."""
    members = _member_transaction_ids(owner)
    rows = {item: [rows_by_pk[pk] for pk in item.transaction_ids] for item in items}
    held = {item: [row for row in rows[item] if row.pk in members] for item in items}
    own_price = {
        item: _in_confirmed_amount_band(owner.typical_amount_minor, item.typical_amount_minor) for item in items
    }
    kept, refused = [], {}
    for item in sorted(items, key=lambda item: (own_price[item], charge_order(held[item][-1])), reverse=True):
        if all(
            _ran_side_by_side(held[item], held[other]) or not _ran_side_by_side(rows[item], rows[other])
            for other in kept
        ):
            kept.append(item)
            continue
        rest = []
        _detect_for_merchant(item.merchant_key, [row for row in rows[item] if row.pk not in members], rest)
        refused[item] = _detected_series(item.merchant_key, item.cadence, held[item]), rest
    return refused


def _keep_side_by_side_apart(confirmed, open_rows, detected, dismissed_fingerprints, rows_by_pk):
    """Let no stored bill take two chains that ran side by side (#1104).

    For a month detection can mix two bills in both of its chains. A bill
    stored cleanly then shares charges with each, and with both in it the
    bill would look like a merge and stay mixed. It keeps the chain at its own
    price, or else the one with the latest charge it holds. Of the other chain
    it keeps the charges it holds, and the rest is judged on its own.

    A bill takes both when it held both side by side already, or has a charge
    that a member added by hand, as every merge leaves one.

    The rest can share charges with another bill that also takes a chain, so
    all chains are judged again until no bill refuses one. A bill refuses only
    a chain that it holds a charge of, and those charges are settled then.
    So every round leaves fewer charges to judge, and the rounds end.
    """
    owners = confirmed + open_rows
    chains = [(item, False) for item in detected]  # Each with whether it is settled.
    while True:
        chains_of = defaultdict(list)
        for item, settled in chains:
            if not settled and item.fingerprint not in dismissed_fingerprints:
                owner = _preferred_owner(confirmed, owners, item)
                if owner is not None:
                    chains_of[owner].append(item)
        shared = [owner for owner, items in chains_of.items() if len(items) > 1]
        edited = _ids_with_manual_charges(shared) if shared else set()
        refused = {}
        for owner in shared:
            if owner.pk not in edited:
                refused |= _split_side_by_side(owner, chains_of[owner], rows_by_pk)
        if not refused:
            return sorted((item for item, _settled in chains), key=_chain_order)
        judged, chains = chains, []
        for item, settled in judged:
            if item in refused:
                own, rest = refused[item]
                chains += [(own, True), *((part, False) for part in rest)]
            else:
                chains.append((item, settled))


def _apply_overlapping_detections(confirmed, open_rows, detected, *, own_chains, refused, dismissed_fingerprints, kept_ids):
    """Attach every overlapping chain for a series before pruning detected members.

    Refresh detects $100 and $130 as two clusters. After a merge both still
    overlap the surviving series; applying either cluster with deletion would
    drop the other amount's detected members and undo the merge. Chains that
    must not share a bill were split before, by _keep_side_by_side_apart.
    `own_chains` says which bill a chain was worked out for, also when it holds none of the charges now.
    """
    pending = defaultdict(list)
    unmatched = []
    owners = confirmed + open_rows
    for item in detected:
        overlap = own_chains.get(item)
        if overlap is None and item.fingerprint in dismissed_fingerprints:
            continue
        overlap = overlap or _preferred_owner(
            _not_refusing(confirmed, item, refused), _not_refusing(owners, item, refused), item
        )
        if overlap is None:
            unmatched.append(item)
            continue
        pending[overlap.pk].append(item)
    by_pk = {series.pk: series for series in owners}
    first = {series.pk for series in own_chains.values()}  # A suggestion can take only what its bill has let go.
    for series_pk, items in sorted(pending.items(), key=lambda entry: entry[0] not in first):
        series = by_pk[series_pk]
        _release_from_open_rows(series, items, open_rows)
        preserve_identity = any(
            series.merchant_key != item.merchant_key or series.cadence != item.cadence for item in items
        )
        _apply_detection(series, items, preserve_identity=preserve_identity)
        kept_ids.add(series.pk)
    return unmatched


def _preferred_owner(confirmed, owners, item):
    """The series a detected chain refreshes.

    A confirmed series of the chain's own merchant, cadence and amount band
    keeps the chain even when a suggestion holds more of its charges, as
    when one bill was stored as two halves before #924. When two such
    confirmed series hold its charges (both halves were confirmed), the one
    holding the latest of them is the live bill and takes new charges; the
    other keeps its own. Otherwise the series sharing the most charges wins.
    """
    same_bill = [
        series
        for series in confirmed
        if series.merchant_key == item.merchant_key
        and series.cadence == item.cadence
        and _in_confirmed_amount_band(series.typical_amount_minor, item.typical_amount_minor)
    ]
    # transaction_ids is ordered by date, so the first held from the end is the latest.
    for pk in reversed(item.transaction_ids):
        holder = next((series for series in same_bill if pk in _member_transaction_ids(series)), None)
        if holder is not None:
            return holder
    return _overlapping_owner(owners, item)


def _release_from_open_rows(target, items, open_rows):
    """Take the target's chains' detected charges off other suggestions before it is applied.

    One chain can now cover charges an earlier detection split between two
    stored rows (a skipped period, #924). The target cannot take charges
    another active row holds, so a suggestion gives them up; a suggestion
    left with no members is then dropped as stale. Charges a member added by
    hand, and confirmed series, are never touched.
    """
    others = [row for row in open_rows if row.pk != target.pk]
    if not others:
        return
    chain_ids = {pk for item in items for pk in item.transaction_ids}
    RecurringSeriesMember.objects.filter(
        series__in=others,
        transaction_id__in=chain_ids,
        source=RecurringSeriesMember.Source.DETECTED,
    ).delete()
    for row in others:
        row._member_transaction_ids = None


def move_dismissed_charges(pairs):
    """Keep every member's dismissals when SimpleFIN's rows replace charges in them (#1047).

    `pairs` are (retired id, replacement id). A dismissal holds while the
    dismissed series has every charge of a chain, or by the ids of its charges,
    so both follow the purchase. Later charges can form a longer bill that
    holds the same charges, open or confirmed; the member's place for them
    there moves too, because a refresh never adds a charge a dismissed series
    holds to another one (_apply_detection). The caller is the sync, which
    holds the locks that lock_ledger_writer takes.
    """
    replacements = dict(pairs)
    held = list(RecurringSeriesMember.objects.filter(transaction_id__in=replacements).select_related("series"))
    dismissed = [member for member in held if member.series.status == RecurringSeries.Status.DISMISSED]
    if not dismissed:
        return
    # Per person: another member's dismissal says nothing about this one's bills.
    covered = {(member.series.person_id, member.transaction_id) for member in dismissed}  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attributes
    moving = [member for member in held if (member.series.person_id, member.transaction_id) in covered]  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attributes
    for member in moving:
        member.transaction_id = replacements[member.transaction_id]  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    RecurringSeriesMember.objects.bulk_update(moving, ("transaction",))
    # The refresh after the sync settles the other series; a dismissed one is never refreshed.
    moved = {member.series_id for member in dismissed}  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    for series in RecurringSeries.objects.select_for_update(of=("self",)).filter(pk__in=moved).order_by("pk"):
        members = RecurringSeriesMember.objects.filter(series=series)
        _assign_fingerprint(series, members.values_list("transaction_id", flat=True))
        series.save(update_fields=("fingerprint", "updated_at"))


def follow_replaced_charges(rows):
    """Move these locked series' places for charges a sync has replaced to the SimpleFIN rows (#958).

    The sync moves only the places a member chose; the refresh after it groups
    the detected ones again. Between the two, and for another member's bills
    until their own next refresh, a series still holds the replaced row. An
    action that judged that row would dismiss or remove a charge that is gone,
    or settle the bill without it, so each action that judges a series' charges
    calls this first, under its locks.
    """
    held = RecurringSeriesMember.objects.filter(series__in=rows)
    replaced = list(held.filter(transaction__retired_by__isnull=False).select_related("transaction"))
    if not replaced:
        return
    taken = set(held.values_list("series_id", "transaction_id"))
    moving, spare = [], []
    for member in replaced:
        replacement_id = member.transaction.retired_by_id  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
        if (member.series_id, replacement_id) in taken:  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
            spare.append(member.pk)
        else:
            member.transaction_id = replacement_id  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
            moving.append(member)
    RecurringSeriesMember.objects.filter(pk__in=spare).delete()
    RecurringSeriesMember.objects.bulk_update(moving, ("transaction",))
    touched = {member.series_id for member in replaced}  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    for series in rows:
        if series.pk in touched:
            series._member_transaction_ids = None
            _assign_fingerprint(series, held.filter(series=series).values_list("transaction_id", flat=True))
            series.save(update_fields=("fingerprint", "updated_at"))


def _confirmed_charges(person):
    """For each charge of a confirmed bill: the member's own bill that holds it, and the day it was cancelled.

    A household bill that another member cancelled counts as cancelled too,
    also when this member never confirmed it; the bill is None then. A charge
    that a sync has replaced is named by the row that replaced it.
    """
    held = {}
    own = RecurringSeries.objects.filter(person=person, status=RecurringSeries.Status.CONFIRMED)
    others = RecurringSeries.objects.shared_with(person).filter(cancelled_at__isnull=False)  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for the other shared_with call in the baseline
    for bills in (own, others):
        for pk, replacement, series_id, cancelled_at in RecurringSeriesMember.objects.filter(
            series__in=bills
        ).values_list("transaction_id", "transaction__retired_by_id", "series_id", "series__cancelled_at"):
            bill, cancelled_on = held.get(replacement or pk, (series_id if bills is own else None, None))
            held[replacement or pk] = (bill, cancelled_on or (cancelled_at and timezone.localdate(cancelled_at)))
    return held


def _goes_on(earlier, later, beside, cadence, held):
    """Whether `earlier` and `later` are one bill that ran beside the charges of `beside`, another bill.

    They must join at the very same amount and without a break in the
    cadence: an amount only near it can be the other bill's new price. The
    two charges of the part that ran beside `beside`, next to the join, must
    lie within its time. One charge is not enough: a bill can be charged
    twice in the month its price changes.

    `held` is from _confirmed_charges. The first later charge decides for a
    cancelled bill: dated after the cancel, it is more likely the other
    bill's, and none of them moves, unless the cancelled bill already holds
    it. Dated before, the bill goes on, also with the charges after the cancel,
    as when they arrive one by one. As for "resumed?" the charge's date counts,
    not when it arrived, since a sync replaces every row. A bill goes on over a
    skipped period only when this member confirmed it or another one cancelled
    it, so both members' lists treat that bill alike.
    """
    known = {held[item.pk] for item in earlier if item.pk in held}
    if held.get(later[0].pk) not in known and any(
        cancelled_on and later[0].transaction_date > cancelled_on for _bill, cancelled_on in known
    ):
        return False
    tolerance = timedelta(days=cadence_tolerance_days(cadence))
    start, end = beside[0].transaction_date - tolerance, beside[-1].transaction_date + tolerance
    shared = earlier[-2:] if beside[-1].transaction_date < later[0].transaction_date else later[:2]
    if len(shared) < 2 or not all(start <= item.transaction_date <= end for item in shared):
        return False
    if earlier[-1].amount_minor != later[0].amount_minor:
        return False
    if not _in_confirmed_amount_band(shared[0].amount_minor, shared[1].amount_minor):
        return False
    joined = earlier + later
    slops = step_slops([item.transaction_date for item in joined], cadence)
    if slops[len(earlier) - 1][1] and not known:
        return False
    return all(slop <= tolerance.days for slop, _skipped in slops) and _chain_passes_rolling_band(joined)


def _untangle(chains, held):
    """Give a chain's charges after a price step to the bill that they continue (#1104).

    A chain may go on at another price, because a bill's price rises and
    falls (#124). With several bills of one merchant the longest chain can
    run from one that ended into one that goes on, and the charges that the
    second already had beside the first are left as a chain of their own. That
    chain shows the mistake: the charges after the step continue it at its own
    price. The same holds backwards, for a bill that starts beside another.
    A bill alone never leaves such a chain, so its price may still change.
    A confirmed bill that holds both sides of the step already stays as it is.
    """
    chains = list(chains)
    moved = True
    while moved:
        moved = False
        for (index, (cadence, chain)), (other, (other_cadence, bill)) in permutations(enumerate(chains), 2):
            if cadence != other_cadence:
                continue
            for cut in range(2, len(chain) - 1):
                before, after = chain[:cut], chain[cut:]
                if _in_confirmed_amount_band(before[-1].amount_minor, after[0].amount_minor):
                    continue
                bill_before, bill_after = (held.get(item.pk, (None,))[0] for item in (before[-1], after[0]))
                if bill_before is not None and bill_before == bill_after:
                    continue
                if bill[-1].transaction_date < after[0].transaction_date and _goes_on(
                    bill, after, before, cadence, held
                ):
                    chains[index], chains[other] = (cadence, before), (cadence, bill + after)
                elif before[-1].transaction_date < bill[0].transaction_date and _goes_on(
                    before, bill, after, cadence, held
                ):
                    chains[index], chains[other] = (cadence, after), (cadence, before + bill)
                else:
                    continue
                moved = True
                break
            if moved:
                break
    return chains


def _with_left_over(chain, cadence, left_over):
    """A chain that lost a part, with the charges at its ends that the part had taken the place of."""
    for item in left_over:
        longer = sorted([*chain, item], key=charge_order)
        beside = {longer[0]: longer[1], longer[-1]: longer[-2]}.get(item)
        if beside is None or beside.amount_minor != item.amount_minor:
            continue
        slops = step_slops([row.transaction_date for row in longer], cadence)
        if all(slop <= cadence_tolerance_days(cadence) for slop, _skipped in slops):
            chain = longer
    return chain


def _untangle_detected(detected, held, rows_by_pk):
    """Apply _untangle to the detected chains of each merchant that has more than one."""
    by_merchant = defaultdict(list)
    for item in detected:
        by_merchant[item.merchant_key].append(item)
    result = []
    for key, found in by_merchant.items():
        if len(found) > 1:
            chains = [(item.cadence, [rows_by_pk[pk] for pk in item.transaction_ids]) for item in found]
            untangled = _untangle(chains, held)
            if untangled != chains:
                used = _used_transaction_ids(found)
                left_over = [
                    row for row in rows_by_pk.values() if row.pk not in used and merchant_key(row.description) == key
                ]
                for index, (was, (cadence, chain)) in enumerate(zip(chains, untangled, strict=True)):
                    if chain is not was[1]:
                        chain = _with_left_over(chain, cadence, left_over)
                        left_over = [row for row in left_over if row not in chain]
                        found[index] = _detected_series(key, cadence, chain)
        result.extend(found)
    return result


def _dismissed_holders(person):
    """For each charge a dismissed series holds, the set of those series."""
    holders = defaultdict(set)
    for transaction_id, series_id in RecurringSeriesMember.objects.filter(
        series__person=person, series__is_active=True, series__status=RecurringSeries.Status.DISMISSED
    ).values_list("transaction_id", "series_id"):
        holders[transaction_id].add(series_id)
    return {pk: frozenset(ids) for pk, ids in holders.items()}


def _cut_at_dismissed_gaps(detected, holders, rows_by_pk):
    """Cut each chain at a skipped period next to a dismissed run (#924).

    Before #924 a chain ended at a skipped period, so a dismissed run and
    the charges across the gap from it were separate chains: the dismissal
    held by fingerprint and the other charges were judged on their own. A
    chain is cut at each skip step with a dismissed series' charges on one
    side and anything else on the other (another dismissed series, or
    charges no dismissed series holds), and each part is detected alone, as
    before. A skip step with no dismissed charge on either side still
    joins, and a chain with no skip step (ordinary growth) is untouched.
    """
    result = []
    for item in detected:
        labels = [holders.get(pk, frozenset()) for pk in item.transaction_ids]
        if not any(labels):
            result.append(item)
            continue
        rows = [rows_by_pk[pk] for pk in item.transaction_ids]
        steps = step_slops([row.transaction_date for row in rows], item.cadence)
        cuts = [
            index
            for index in range(1, len(rows))
            if steps[index - 1][1] and labels[index] != labels[index - 1]
        ]
        if not cuts:
            result.append(item)
            continue
        found = []
        for start, end in zip([0, *cuts], [*cuts, len(rows)], strict=True):
            _detect_for_merchant(item.merchant_key, rows[start:end], found)
        # Each part is smaller than the chain it came from, so this ends.
        result.extend(_cut_at_dismissed_gaps(_drop_overlaps(found), holders, rows_by_pk))
    return result


def _upsert_detected(
    person,
    item,
    *,
    dismissed_fingerprints,
    confirmed,
    open_rows,
    open_by_fingerprint,
    kept_ids,
):
    if item.fingerprint in dismissed_fingerprints:
        return
    overlap = _overlapping_owner(confirmed + open_rows, item)
    if overlap is not None:
        preserve_identity = overlap.merchant_key != item.merchant_key or overlap.cadence != item.cadence
        _apply_detection(overlap, item, preserve_identity=preserve_identity)
        kept_ids.add(overlap.pk)
        return
    target = _confirmed_target(person, item, confirmed, kept_ids)
    if target is None:
        target = _find_open_match(open_rows, open_by_fingerprint, kept_ids, item)
    if target is not None:
        if not _fingerprint_taken(person, item.fingerprint, exclude_pk=target.pk):
            _apply_detection(target, item)
            kept_ids.add(target.pk)
        return
    claimed = _active_member_transaction_ids(person)
    if claimed & set(item.transaction_ids):
        return
    # A chain made only of charges the member dismissed keeps that dismissal,
    # even when it now joins two dismissed halves of one bill (#924).
    dismissed_ids = _active_member_transaction_ids(person, include_dismissed=True) - claimed
    if set(item.transaction_ids) <= dismissed_ids:
        return
    # A charge may have stopped counting since detection read it; the next
    # refresh judges the ones left.
    if _counted_ids(person, item.transaction_ids) != set(item.transaction_ids):
        return
    # Another row (for example a confirmed series already refreshed this
    # pass) owns the fingerprint: never create a duplicate.
    if not _fingerprint_taken(person, item.fingerprint, exclude_pk=None):
        kept_ids.add(_create_series(person, item).pk)


def _drop_stale_open_rows(open_rows, kept_ids):
    stale = [series for series in open_rows if series.pk not in kept_ids]
    if not stale:
        return
    manual_ids = _ids_with_manual_charges(stale)
    # Only a charge that still counts keeps a suggestion.
    others = {series.pk: drop_uncounted(series)[1] for series in stale if series.pk in manual_ids}
    manual_ids = _ids_with_manual_charges(stale)
    for series in stale:
        if series.pk in manual_ids:
            settle_series(series, others=others[series.pk])
            kept_ids.add(series.pk)
    drop = [series.pk for series in stale if series.pk not in manual_ids]
    RecurringSeriesMember.objects.filter(series__in=drop).delete()
    RecurringSeries.objects.filter(pk__in=drop).delete()


def _ids_with_manual_charges(series_list):
    return set(
        RecurringSeriesMember.objects.filter(
            series__in=series_list,
            source=RecurringSeriesMember.Source.MANUAL,
        ).values_list("series_id", flat=True)
    )


def _reconcile_unmatched_confirmed(confirmed, kept_ids):
    """Bring confirmed series no detection refreshed in line with their charges.

    A series left with none of its charges is removed when a charge it lost
    was not its owner's own (see _own_charges), however it lost it: an
    unshare, a member leaving, an undo or archive, or a charge that stopped
    counting (marked as a transfer, paired, given another kind). Its name,
    amount and note came from that member's charges; if they count again,
    detection only suggests the bill. A series emptied only of the owner's
    own charges is kept, inactive, so a cancelled bill stays listed. A series
    that keeps some charges takes its values from them (see settle_series).
    """
    # A transaction belongs to one series: anything a refreshed series now
    # holds no longer counts toward an unmatched one.
    claimed = set(
        RecurringSeriesMember.objects.filter(series_id__in=kept_ids)
        .exclude(series__status=RecurringSeries.Status.DISMISSED)
        .values_list("transaction_id", flat=True)
    )
    for series in confirmed:
        if series.pk in kept_ids:
            continue
        taken = claimed.intersection(series.members.values_list("transaction_id", flat=True))
        others = bool(taken) and _others_charges(series.person, taken)
        if taken:
            RecurringSeriesMember.objects.filter(series=series, transaction_id__in=taken).delete()
        settle_series(series, others=others)


def _naming_chain(series, kept):
    """The chain among kept, the charges a series holds, that names it; None when they form none.

    A full chain comes before a possible one of two charges, then a chain of
    the series' own merchant before any other, then the longest.
    """
    chains, _skipped = detect_recurring_series_with_skips(kept)
    return min(
        chains,
        key=lambda chain: (
            chain.status == RecurringSeries.Status.POSSIBLE,
            chain.merchant_key != series.merchant_key,
            *_chain_order(chain),
        ),
        default=None,
    )


def _take_cadence(series, cadence):
    """Give a series the cadence of its charges, unless it is confirmed: the only way charges set one.

    A confirmed bill's cadence changes only by a member's answer, whichever way the
    bill gets or loses a charge (owner decision 2026-12-26, #1070). The page asks, or
    says that the charges do not fit (finance/recurring_cadence.py).
    """
    if series.status != RecurringSeries.Status.CONFIRMED:
        series.cadence = cadence


def _take_identity(series, kept):
    """Take a series' merchant and name anew from kept, the charges it holds.

    Its chain names it (_naming_chain); without one, the most common merchant
    does, on a tie the one with the earliest charge. The name comes from the
    same charges as the merchant. A full chain also gives a suggestion its
    cadence (_take_cadence); two charges are too few to change it. A name the
    member typed (name_typed) is their own and stays.
    """
    chain = _naming_chain(series, kept)
    if chain is None:
        series.merchant_key = Counter(merchant_key(row.description) for row in kept).most_common(1)[0][0]
        rows = _merchant_rows(series, kept)
    else:
        series.merchant_key = chain.merchant_key
        if chain.status != RecurringSeries.Status.POSSIBLE:
            _take_cadence(series, chain.cadence)
        rows = [row for row in kept if row.pk in chain.transaction_ids]
    if not series.name_typed:
        series.display_name = _display_name(rows)


def _merchant_rows(series, rows):
    return [row for row in rows if merchant_key(row.description) == series.merchant_key]


def _keep_carried_identity(series, kept):
    """Keep what kept charges still carry of a series' merchant and name, and take the rest from them.

    The merchant stays while a kept charge carries it. The name stays while
    one carries it too (a typed name always does), and is otherwise taken
    from the kept charges of that merchant. With the merchant gone, both are
    taken anew. Charges that each have their own reference number share a
    merchant but not a name, so the name alone never decides the merchant.
    """
    same_merchant = _merchant_rows(series, kept)
    if not same_merchant:
        if kept:
            _take_identity(series, kept)
    elif not series.name_typed and all(_display_name([row]) != series.display_name for row in kept):
        series.display_name = _display_name(same_merchant)


def _own_charges(owner):
    """The owner's own charges: those on accounts they own, can see and keep.

    A co-owned household account passes to another member when its owner
    leaves, so its charges are not counted as the owner's own.
    """
    accounts = visible_rows(Account, owner).filter(owner=owner).exclude(share_mode=Account.ShareMode.CO_OWNED)
    return Transaction.objects.filter(account__in=accounts).values("pk")


def _others_charges(owner, transaction_ids):
    """Whether any of transaction_ids is not owner's own charge."""
    ids = set(transaction_ids)
    return len(ids) > Transaction.objects.filter(pk__in=ids).filter(pk__in=_own_charges(owner)).count()


def series_with_others_charges(series_ids, transaction_ids):
    """The ids among series_ids of series holding one of transaction_ids that is not their owner's own.

    Callers pass the charges a series is about to lose, and judge it before
    the members go: once they are gone, nothing records whose charges a
    series was built from.
    """
    by_owner = defaultdict(list)
    for pk, owner_id in RecurringSeries.objects.filter(pk__in=list(series_ids)).values_list("pk", "person_id"):
        by_owner[owner_id].append(pk)
    found = set()
    for owner_id, ids in by_owner.items():
        found.update(
            RecurringSeriesMember.objects.filter(series_id__in=ids, transaction_id__in=list(transaction_ids))
            .exclude(Exists(_own_charges(Person.objects.get(pk=owner_id)).filter(pk=OuterRef("transaction_id"))))
            .values_list("series_id", flat=True)
        )
    return found


def revalidate_series_after_member_removal(principal, series_ids, *, others_ids=()):
    """Settle series after some members were removed. Caller holds locks.

    others_ids names series a caller judged with series_with_others_charges
    before it removed their members: one left with no charge is then removed,
    not kept inactive. One of any status but confirmed takes its name and
    merchant anew from the charges it keeps, whoever owned the lost ones.

    A series can be another member's. Its removal leaves the notices a refresh
    of theirs would leave (#1049): principal is told only about a household
    planned item they can see, as every member of that household is (#1057).
    """
    require_person(principal)
    ids = sorted({pk for pk in series_ids if pk is not None})
    if not ids:
        return
    locked = list(RecurringSeries.objects.select_for_update(of=("self",)).filter(pk__in=ids).order_by("pk"))
    follow_replaced_charges(locked)
    by_owner = defaultdict(list)
    for series in locked:
        by_owner[series.person].append(series)
    # Read before anything is removed: removing a bill clears the planned items' link.
    replaced = [(owner, _replaced_by_planned_items(owner, owned)) for owner, owned in by_owner.items()]
    for series in locked:
        settle_series(
            series,
            others=series.pk in others_ids,
            anew=series.status != RecurringSeries.Status.CONFIRMED,
        )
    for owner, items in replaced:
        _note_lost_replacements(owner, items)


# How often one refresh detects before it leaves the bills to the next one.
_DETECTION_ATTEMPTS = 3


class _ChargesChanged(Exception):
    """The charges, or the stored result, are no longer the ones this detection started from."""


class RefreshUnfinished(Exception):
    """The charges kept changing, so a refresh stored nothing."""


def refresh_recurring_series(principal, *, only_if_changed=False, today=None, must_finish=False):
    """Detect recurring series and bring the stored ones in line.

    Detection runs before the household lock is taken, except that a chain with
    dismissed charges next to a skipped period is cut and its parts re-detected
    under the lock, since which charges are dismissed is read there.
    With only_if_changed, a call is cheap when none of the charges detection
    reads changed since the last run (the page view, the daily pass, a sync and
    an answer that changes no charge use this).
    today sets the date review alerts are judged on (default: local today).

    If the charges change while detection runs, or another refresh stores its
    result first, this result is dropped and detection runs again, so a slow
    refresh never undoes a newer one (#958). After
    _DETECTION_ATTEMPTS the stored series and their signature stay as they
    are, with no alert from them: the signature does not match the charges, so
    the next page view or daily pass refreshes. That is logged, or with
    must_finish raised as RefreshUnfinished: the daily pass counts it as this
    member's failure.
    """
    person = require_person(principal)
    for attempt in range(_DETECTION_ATTEMPTS):
        stored = _stored_signature(person)
        if only_if_changed and _inputs_signature(person) == stored:
            return _raise_review_alerts(person, today=today)
        candidates = candidate_transactions(person)
        # Of the charges read, not of a second query, which could see others.
        signature = _signature_of(candidates)
        detected, skipped = detect_recurring_series_with_skips(candidates)
        try:
            return _write_detected(person, candidates, detected, skipped, signature, stored, today=today)
        except _ChargesChanged:
            continue
        except IntegrityError as exc:
            # Another refresh stored the same new series first, which only the locks of
            # lock_ledger_writer prevent. The next attempt finds it; any other cause comes back.
            if attempt == _DETECTION_ATTEMPTS - 1:
                raise
            # The error's text can hold stored values. Production logs only errors.
            logger.error("Recurring refresh for member %s detects again (%s).", person.pk, type(exc).__name__)
    if must_finish:
        raise RefreshUnfinished
    logger.error("Recurring refresh for member %s stopped: the charges kept changing.", person.pk)
    return visible_rows(RecurringSeries, person)


def _stored_signature(person):
    return Person.objects.values_list("recurring_inputs_signature", flat=True).get(pk=person.pk)


@transaction.atomic
def _write_detected(person, candidates, detected, skipped, signature, stored, *, today=None):
    lock_ledger_writer(person)
    if _inputs_signature(person) != signature:
        # Raised, not returned: rolling back to the savepoint frees the locks above, also inside a
        # caller's transaction (the daily pass), so detection does not run again under them.
        raise _ChargesChanged
    existing = list(RecurringSeries.objects.select_for_update(of=("self",)).filter(person=person).order_by("pk"))
    # Read before anything is removed: removing a bill clears the planned items' link.
    replaced = _replaced_by_planned_items(person, existing)
    dismissed_fingerprints = {
        series.fingerprint for series in existing if series.status == RecurringSeries.Status.DISMISSED
    }
    confirmed = [series for series in existing if series.status == RecurringSeries.Status.CONFIRMED]
    open_rows = [
        series
        for series in existing
        if series.status in (RecurringSeries.Status.POSSIBLE, RecurringSeries.Status.SUGGESTED)
    ]
    kept_ids = {series.pk for series in existing if series.status == RecurringSeries.Status.DISMISSED}
    open_by_fingerprint = {series.fingerprint: series for series in open_rows}
    rows_by_pk = {row.pk: row for row in candidates}
    detected, own_chains, refused = _split_after_an_answer(person, confirmed, detected, skipped, rows_by_pk)
    detected = _untangle_detected(detected, _confirmed_charges(person), rows_by_pk)
    # The parts of a cut chain are shorter than it was, so sort again.
    detected = _cut_at_dismissed_gaps(detected, _dismissed_holders(person), rows_by_pk)
    detected = sorted(with_the_ones_left(detected, set(refused), rows_by_pk) + [*own_chains], key=_chain_order)
    detected = _keep_side_by_side_apart(confirmed, open_rows, detected, dismissed_fingerprints, rows_by_pk)
    unmatched = _apply_overlapping_detections(
        confirmed,
        open_rows,
        detected,
        own_chains=own_chains,
        refused=refused,
        dismissed_fingerprints=dismissed_fingerprints,
        kept_ids=kept_ids,
    )
    for item in unmatched:
        _upsert_detected(
            person,
            item,
            dismissed_fingerprints=dismissed_fingerprints,
            confirmed=_not_refusing(confirmed, item, refused),
            open_rows=open_rows,
            open_by_fingerprint=open_by_fingerprint,
            kept_ids=kept_ids,
        )
    _drop_stale_open_rows(open_rows, kept_ids)
    _reconcile_unmatched_confirmed(confirmed, kept_ids)
    _note_lost_replacements(person, replaced)
    # A member with no household and no SimpleFIN connection has nothing lock_ledger_writer could
    # lock, so a newer refresh can finish after the check above. It changed the stored signature.
    if not Person.objects.filter(pk=person.pk, recurring_inputs_signature=stored).update(
        recurring_inputs_signature=signature, recurring_skipped_merchants=skipped
    ):
        raise _ChargesChanged
    return _raise_review_alerts(person, today=today)


@transaction.atomic
def _raise_review_alerts(person, *, today=None):
    visible = RecurringSeries.objects.visible_to(person).prefetch_related("members__transaction__account")
    from .recurring_review import raise_recurring_review_alerts

    raise_recurring_review_alerts(person, list(visible), today=today or timezone.localdate())
    return visible


def _visible_series(principal, series_id):
    person = require_person(principal)
    series = RecurringSeries.objects.visible_to(person).filter(pk=series_id).first()
    if series is None:
        raise PermissionDenied(DENIED)
    return person, series


_OPEN_STATUSES = (RecurringSeries.Status.POSSIBLE, RecurringSeries.Status.SUGGESTED)


def _set_open_series_status(principal, series_id, status):
    # Take the household lock first, then check visibility and status on the
    # locked row: a concurrent refresh may delete or change the suggestion
    # while this request waits, and that must be a denial, not an error.
    # A sync moves the charges of dismissed suggestions, so a dismissal waits
    # for one: a later one would name a charge that was already replaced (#1047).
    person = require_person(principal)
    lock_ledger_writer(person)
    _visible_series(person, series_id)
    series = RecurringSeries.objects.select_for_update(of=("self",)).filter(pk=series_id).first()
    if series is None or series.status not in _OPEN_STATUSES:
        raise PermissionDenied(DENIED)
    follow_replaced_charges([series])
    series.status = status
    fields = ["status", "updated_at"]
    if status == RecurringSeries.Status.CONFIRMED:
        if series.confirmed_at is None:
            series.confirmed_at = timezone.now()
            fields.append("confirmed_at")
        fields.extend(_give_default_kind(series))
    series.save(update_fields=fields)
    if status == RecurringSeries.Status.CONFIRMED:
        _give_chosen_cadence(person, series)
    _record_series(person, AuditEvent.Action.RECURRING_CONFIRMED if status == RecurringSeries.Status.CONFIRMED
                   else AuditEvent.Action.RECURRING_DISMISSED, series)
    return series


def _give_default_kind(series):
    """Set a newly confirmed series' default kind from its charges (#859); returns the fields to save.

    This runs only where a series becomes confirmed, never in a refresh, so
    the stored kind does not move when a charge is recategorized later.
    """
    series.kind, series.kind_set_at = default_kind(series), None
    return ("kind", "kind_set_at")


def _give_chosen_cadence(person, series):
    """Give a newly confirmed copy of a household bill the cadence last chosen for it (#1070).

    Without it, the household's total could go back to the old cadence when
    another member confirms their own suggestion of the bill after a yes.
    Another member's no is not taken over: this one is asked about every
    charge since the choice, or about all of them when nobody chose.
    """
    chosen = [
        copy for copy in cadence_copies(person, series) if copy.pk != series.pk and copy.cadence_chosen_on is not None
    ]
    if chosen:
        latest = max(chosen, key=lambda copy: (copy.cadence_chosen_on, copy.pk))
        if series.cadence != latest.cadence:
            keep_charges(series)
        series.cadence = latest.cadence
        series.cadence_answered_on = series.cadence_chosen_on = latest.cadence_chosen_on
        # What that choice was about, and not what the other member said no to since.
        until = latest.cadence_chosen_on.isoformat()
        series.cadence_declined = {
            cadence: said | {"beside": [on for on in said["beside"] if on < until]}
            for cadence, said in stored_answers(latest).items()
            if min([*said["beside"], said["since"] or until]) < until
        }
        misfit = latest.cadence_misfit_from
        series.cadence_misfit_from = misfit if misfit is not None and misfit < latest.cadence_chosen_on else None
        keep_seen_dates(series)
        series.save(update_fields=("cadence", "cadence_answered_on", "cadence_chosen_on", *REMEMBERED, "updated_at"))


def keep_seen_dates(series):
    """Keep of a bill's answer only dates of charges that its owner sees now, and that can still be beside it (#1070).

    The data export shows these dates, so a date of another member's private charge would tell its owner
    about it. A charge that the bill holds by now is not beside it any more, so the list never outgrows the charges.
    """
    rows = [
        row
        for row in candidate_queryset(series.person).filter(currency=series.currency).order_by()
        if merchant_key(row.description) == series.merchant_key
        and _in_confirmed_amount_band(series.typical_amount_minor, row.amount_minor)
    ]
    held = _charge_ids(series)
    seen = {row.transaction_date for row in rows}
    seen.update(candidate_queryset(series.person).filter(pk__in=held).values_list("transaction_date", flat=True))
    free = sorted((row for row in rows if row.pk not in held), key=charge_order)

    def first_from(on):
        return min((day for day in seen if on is not None and day >= on), default=None)

    def last_until(on):
        return max((day for day in seen if on is not None and day <= on), default=None)

    kept = {}
    gone = gone_from(series.person, series, set().union(*dates_beside(series).values()), rows)
    for cadence, said in stored_answers(series).items():
        out, _missing = refused_among(cadence, [date.fromisoformat(on) for on in said["beside"]], free, gone=gone)
        since = first_from(said["since"] and date.fromisoformat(said["since"]))
        if since or out:
            kept[cadence] = declined(since, [row.transaction_date for row in out], own_dates_stay=said["own_dates_stay"])
    if series.cadence_declined is not None:
        series.cadence_declined = kept
    series.cadence_misfit_from = first_from(series.cadence_misfit_from)
    series.cadence_answered_on = last_until(series.cadence_answered_on)
    series.cadence_chosen_on = last_until(series.cadence_chosen_on)


def forget_unseen_dates(people):
    """After an account left these members' sight, take the dates of its charges off their answers (#1070)."""
    for series in RecurringSeries.objects.select_for_update(of=("self",)).filter(
        person__in=people, status=RecurringSeries.Status.CONFIRMED
    ).exclude(cadence_answered_on=None, cadence_declined=None).select_related("person").order_by("pk"):
        keep_seen_dates(series)
        series.save(update_fields=("cadence_answered_on", "cadence_chosen_on", *REMEMBERED, "updated_at"))


def keep_charges(series):
    """Count a bill's charges as added by hand, because a member chose a cadence for them (#1070, #1100).

    A refresh takes detected charges out that do not come at the bill's
    cadence, and the whole bill ends when a sync replaces them all.
    """
    RecurringSeriesMember.objects.filter(series=series).update(source=RecurringSeriesMember.Source.MANUAL)


def chains_in(series, rows):
    """The chains that detection finds in `rows`, charges of the bill's merchant."""
    found = []
    _detect_for_merchant(series.merchant_key, rows, found)
    return found


def suggested_chains(series, rows):
    """The suggestions that charges put beside a bill make, each charge in one of them when there is one."""
    by_pk = {row.pk: row for row in rows}
    return with_the_ones_left(chains_in(series, rows), set(by_pk), by_pk)


def suggest_charges(series, rows):
    """Make the chains in `rows`, which no active series holds, suggestions beside this member's bill."""
    for item in suggested_chains(series, rows):
        if not _fingerprint_taken(series.person, item.fingerprint, exclude_pk=None):
            _create_series(series.person, item)


def _record_series(person, action, series, **metadata):
    record(person, action, AuditEvent.TargetType.RECURRING, series.pk,
           audience=personal_audience(person), metadata=metadata)


@transaction.atomic
def confirm_recurring_series(principal, series_id):
    return _set_open_series_status(principal, series_id, RecurringSeries.Status.CONFIRMED)


@transaction.atomic
def dismiss_recurring_series(principal, series_id):
    return _set_open_series_status(principal, series_id, RecurringSeries.Status.DISMISSED)


def confirmed_totals(series_queryset):
    """Monthly and annual totals; the monthly one is the annual total / 12, so the two always agree."""
    annual = 0
    for series in series_queryset:
        if series.status != RecurringSeries.Status.CONFIRMED or not series.is_active:
            continue
        if series.cancelled_at is not None:
            continue
        annual += series.annual_minor
    return monthly_from_annual_minor(annual), annual


def _is_grouping_series(series):
    return series.is_active and series.status != RecurringSeries.Status.DISMISSED and series.cancelled_at is None


def _lock_visible_series_rows(person, series_ids):
    unique_ids = []
    for pk in series_ids:
        if pk not in unique_ids:
            unique_ids.append(pk)
    for pk in unique_ids:
        if RecurringSeries.objects.visible_to(person).filter(pk=pk).first() is None:
            raise PermissionDenied(DENIED)
    locked = {
        row.pk: row
        for row in RecurringSeries.objects.select_for_update(of=("self",)).filter(pk__in=unique_ids).order_by("pk")
    }
    if len(locked) != len(unique_ids):
        raise PermissionDenied(DENIED)
    visible = set(RecurringSeries.objects.visible_to(person).filter(pk__in=unique_ids).values_list("pk", flat=True))
    if visible != set(unique_ids):
        raise PermissionDenied(DENIED)
    rows = [locked[pk] for pk in unique_ids]
    for series in rows:
        if series.person_id != person.pk:
            raise PermissionDenied(DENIED)
    follow_replaced_charges(rows)
    return rows


def list_addable_transactions(principal, series, query=""):
    person = require_person(principal)
    claimed = _active_member_transaction_ids(person)
    needle = query.casefold().strip()
    rows = []
    for txn in grouping_candidate_transactions(person):
        if txn.pk in claimed:
            continue
        if needle and needle not in txn.description.casefold():
            continue
        rows.append(txn)
    rows.sort(
        key=lambda txn: (
            merchant_key(txn.description) != series.merchant_key,
            txn.transaction_date,
            txn.pk,
        )
    )
    return rows


def _carry_price_acknowledgements(source, target):
    """Move every member's price dismissal on `source` to `target`, which survives a merge.

    Deleting the source would otherwise cascade away other members' dismissals
    and the unchanged charge would flag and alert again. A member with a
    dismissal on both keeps the later one.
    """
    kept = {
        row.person_id: row
        for row in RecurringPriceAcknowledgement.objects.select_for_update().filter(series=target)
    }
    for row in RecurringPriceAcknowledgement.objects.select_for_update().filter(series=source):
        existing = kept.get(row.person_id)
        if existing is not None:
            if existing.updated_at >= row.updated_at:
                continue
            existing.delete()
        # update() leaves updated_at alone, so the carried dismissal keeps its time.
        RecurringPriceAcknowledgement.objects.filter(pk=row.pk).update(series=target)


def _hand_over(source, target):
    """Give target, which survives a merge, source's confirmation, kind, note and price dismissals."""
    if source.status == RecurringSeries.Status.CONFIRMED or target.status == RecurringSeries.Status.CONFIRMED:
        became_confirmed = target.status != RecurringSeries.Status.CONFIRMED
        target.status = RecurringSeries.Status.CONFIRMED
        fields = ["status", "updated_at"]
        if became_confirmed and target.confirmed_at is None:
            target.confirmed_at = timezone.now()
            fields.append("confirmed_at")
        if source.status == RecurringSeries.Status.CONFIRMED and source.kind_set_at and (
            became_confirmed or target.kind_set_at is None
        ):
            # A member's choice on the confirmed series merged in survives the merge.
            target.kind, target.kind_set_at = source.kind, source.kind_set_at
            fields.extend(("kind", "kind_set_at"))
        elif became_confirmed:
            # Newly confirmed with no choice to keep: the default, from the merged charges.
            fields.extend(_give_default_kind(target))
        if not became_confirmed:
            fields.extend(_hand_over_declined(source, target))
        elif source.cadence_answered_on is not None:
            # So does this member's answer about the cadence, a no as well: it was for the source's charges,
            # and the merge must not switch what they kept. A target confirmed before keeps its own (#1070).
            target.cadence, target.cadence_answered_on = source.cadence, source.cadence_answered_on
            target.cadence_chosen_on = source.cadence_chosen_on
            target.cadence_declined, target.cadence_misfit_from = source.cadence_declined, source.cadence_misfit_from
            fields.extend(("cadence", "cadence_answered_on", "cadence_chosen_on", *REMEMBERED))
            keep_charges(target)
        target.save(update_fields=fields)
    if not target.note and source.note:
        # The surviving series keeps its own note; one without takes the merged series' note.
        # It goes to the charges it went to on the series it was saved on.
        target.note, target.note_updated_at = source.note, source.note_updated_at
        target.note_household = source.note_household
        target.save(update_fields=("note", "note_updated_at", "note_household", "updated_at"))
    _carry_price_acknowledgements(source, target)


def _hand_over_declined(source, target):
    """Let target, confirmed before, remember what the member said no to for the charges it takes over from source.

    Returns the fields to save.
    """
    said_no = {cadence: said for cadence, said in stored_answers(source).items() if cadence != target.cadence}
    if source.cadence_answered_on is None or not said_no:
        return ()
    own = stored_answers(target)
    target.cadence_declined = own | {
        cadence: {
            "since": min((on for on in (said["since"], own.get(cadence, said)["since"]) if on), default=None),
            "beside": sorted(said["beside"] + (own[cadence]["beside"] if cadence in own else [])),
            "own_dates_stay": own.get(cadence, said)["own_dates_stay"],
        }
        for cadence, said in said_no.items()
    }
    target.cadence_answered_on = max(source.cadence_answered_on, target.cadence_answered_on or date.min)
    if source.cadence == target.cadence and source.cadence_misfit_from is not None:
        target.cadence_misfit_from = min(source.cadence_misfit_from, target.cadence_misfit_from or date.max)
    return ("cadence_answered_on", *REMEMBERED)


@transaction.atomic
def merge_recurring_series(principal, source_id, target_id):
    person = require_person(principal)
    lock_ledger_writer(person)
    if source_id == target_id:
        raise PermissionDenied(DENIED)
    source, target = _lock_visible_series_rows(person, (source_id, target_id))
    if not _is_grouping_series(source) or not _is_grouping_series(target):
        raise PermissionDenied(DENIED)
    had_ids = _charge_ids(source) | _charge_ids(target)
    # Only charges that count are merged.
    source_kept, _others = drop_uncounted(source)
    _kept, others = drop_uncounted(target)
    source_txn_ids = [row.pk for row in source_kept]
    existing_ids = set(target.members.values_list("transaction_id", flat=True))
    joined = [pk for pk in source_txn_ids if pk not in existing_ids]
    RecurringSeriesMember.objects.bulk_create(
        RecurringSeriesMember(
            series=target,
            transaction_id=pk,
            source=RecurringSeriesMember.Source.MANUAL,
        )
        for pk in joined
    )
    RecurringSeriesMember.objects.filter(series=target, transaction_id__in=source_txn_ids).update(
        source=RecurringSeriesMember.Source.MANUAL
    )
    if source_kept:
        # What a series says comes from its charges: one with none left hands nothing on.
        _hand_over(source, target)
    source_pk = source.pk
    source.delete()
    _record_series(person, AuditEvent.Action.RECURRING_MERGED, target, source_id=source_pk, surviving_id=target.pk)
    settled = settle_series(target, others=others, extra_reasons=(MANUAL_REASON,))
    if settled is not None:
        # After settling, so the note names the series as it is now.
        note_joined_charges(person, target, joined, had_ids=had_ids)
    return settled


@transaction.atomic
def remove_recurring_member(principal, series_id, transaction_id):
    person = require_person(principal)
    lock_ledger_writer(person)
    (series,) = _lock_visible_series_rows(person, (series_id,))
    if not _is_grouping_series(series):
        raise PermissionDenied(DENIED)
    member = (
        RecurringSeriesMember.objects.select_for_update()
        .filter(series=series, transaction_id=transaction_id)
        .first()
    )
    if member is None:
        raise PermissionDenied(DENIED)
    if Transaction.objects.visible_to(person).filter(pk=transaction_id).first() is None:
        raise PermissionDenied(DENIED)
    RecurringExclusion.objects.get_or_create(person=person, transaction_id=transaction_id)
    others = series_with_others_charges([series.pk], [transaction_id])
    member.delete()
    _record_series(person, AuditEvent.Action.RECURRING_REMOVED, series, transaction_id=transaction_id)
    return settle_series(series, others=bool(others), extra_reasons=(MANUAL_REASON,))


def planned_items_replacing(principal, series_id):
    """Names of the planned items the member can see that stand in for one of their series."""
    person = require_person(principal)
    if not visible_rows(RecurringSeries, person).filter(pk=series_id).exists():
        return []
    return list(
        visible_rows(PlannedItem, person).filter(replaces_series_id=series_id).order_by("name", "pk")
        .values_list("name", flat=True)
    )


def _replaced_by_planned_items(person, series_list):
    """(planned item id, its household id or None, series id) for the items that stand in for person's series_list.

    Of the private items, person's own only: a notice about another member's
    would reveal the bill. A household item counts whether or not person still
    belongs to its household, since the others there are told too (#1057).
    """
    return list(
        PlannedItem.objects.filter(replaces_series__in=series_list)
        .filter(Q(scope=PlannedItem.Scope.PRIVATE, owner=person) | Q(scope=PlannedItem.Scope.HOUSEHOLD))
        .order_by("pk")
        .values_list("pk", "household_id", "replaces_series_id")
    )


def _note_lost_replacements(person, replaced):
    """Keep a notice for each planned item in replaced whose series, a bill of person's, was removed.

    A private item's is for person, a household item's for every current member
    of its household (#1057). A refresh can run with no page open (the daily
    pass, after a sync), and another member can delete the account a bill was
    built on (#1049), so a notice waits for its member's next visit
    (take_lost_replacements), which judges again what they may see.
    """
    if not replaced:
        return
    left = set(
        RecurringSeries.objects.filter(pk__in={series_id for _item_id, _household_id, series_id in replaced})
        .values_list("pk", flat=True)
    )
    lost = [(item_id, household_id) for item_id, household_id, series_id in replaced if series_id not in left]
    household_ids = {household_id for _item_id, household_id in lost if household_id is not None}
    members = defaultdict(list)
    if household_ids:
        for household_id, person_id in (
            Membership.objects.filter(household_id__in=household_ids, ended_at__isnull=True)
            .order_by("pk").values_list("household_id", "person_id")
        ):
            members[household_id].append(person_id)
    notices = []
    for item_id, household_id in lost:
        private = household_id is None
        notices += [
            LostReplacementNotice(person_id=person_id, planned_item_id=item_id, own_private_item=private)
            for person_id in ([person.pk] if private else members[household_id])
        ]
    # A notice still waiting from an earlier loss takes this loss's answer: the item may have changed hands between.
    LostReplacementNotice.objects.bulk_create(
        notices,
        update_conflicts=True,
        unique_fields=("person", "planned_item"),
        update_fields=("own_private_item",),
    )


@transaction.atomic
def take_lost_replacements(principal):
    """(name, whether the bill was theirs) of the planned items that lost their bill
    to a refresh or a deleted account, each given once.

    An item the member can no longer see, or that replaces a bill again, is
    dropped without being named. The bill was the member's own when the item was
    their private one as the bill went, whatever they changed since. A household
    item may have replaced another member's bill, also if it is private now (#1057).
    """
    person = require_person(principal)
    # Locked, so that two pages opened at once do not both name an item, and by
    # planned item, the order _note_lost_replacements writes them in.
    waiting = dict(
        LostReplacementNotice.objects.select_for_update().filter(person=person).order_by("planned_item_id")
        .values_list("planned_item_id", "own_private_item")
    )
    if not waiting:
        return []
    items = visible_rows(PlannedItem, person).filter(pk__in=waiting, replaces_series__isnull=True)
    lost = [(name, waiting[pk]) for pk, name in items.order_by("name", "pk").values_list("pk", "name")]
    LostReplacementNotice.objects.filter(person=person, planned_item__in=waiting).delete()
    return lost


@transaction.atomic
def add_recurring_members(principal, series_id, transaction_ids):
    person = require_person(principal)
    lock_ledger_writer(person)
    (series,) = _lock_visible_series_rows(person, (series_id,))
    if not _is_grouping_series(series):
        raise PermissionDenied(DENIED)
    requested = []
    for pk in transaction_ids:
        if pk not in requested:
            requested.append(pk)
    if not requested:
        raise PermissionDenied(DENIED)
    eligible = {txn.pk for txn in grouping_candidate_transactions(person)}
    claimed = _active_member_transaction_ids(person, exclude_series_id=series.pk)
    had_ids = _charge_ids(series)
    _kept, others = drop_uncounted(series)
    already = set(series.members.values_list("transaction_id", flat=True))
    for pk in requested:
        if pk not in eligible or pk in claimed:
            raise PermissionDenied(DENIED)
    RecurringExclusion.objects.filter(person=person, transaction_id__in=requested).delete()
    RecurringSeriesMember.objects.bulk_create(
        RecurringSeriesMember(
            series=series,
            transaction_id=pk,
            source=RecurringSeriesMember.Source.MANUAL,
        )
        for pk in requested
        if pk not in already
    )
    added = [pk for pk in requested if pk not in already]
    if added:
        _record_series(person, AuditEvent.Action.RECURRING_ADDED, series, row_count=len(added))
    settle_series(series, others=others, extra_reasons=(MANUAL_REASON,))
    # After settling, so the note names the series as it is now.
    note_joined_charges(person, series, added, had_ids=had_ids)
    return series


def _own_confirmed_series(person, series_id, *, lock=False):
    """The member's own confirmed series: only its owner sets or applies its note."""
    query = RecurringSeries.objects.visible_to(person).filter(  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for every RecurringSeries.objects.visible_to in the baseline
        pk=series_id, status=RecurringSeries.Status.CONFIRMED,
    )
    series = query.first()
    if series is None:
        raise PermissionDenied(DENIED)
    if lock:
        series = RecurringSeries.objects.select_for_update(of=("self",)).filter(pk=series.pk).first()
        if series is None or series.status != RecurringSeries.Status.CONFIRMED:
            raise PermissionDenied(DENIED)
    return series


def note_version(series):
    """Identifies the note a preview showed; a refresh that only recomputes the series leaves it alone."""
    return series.note_updated_at.isoformat() if series.note_updated_at else ""


@transaction.atomic
def set_recurring_series_note(principal, series_id, note):
    """Set, edit or clear a confirmed series' note. Existing charges keep their notes (#684).

    Saving the same text again counts as setting it when that changes which
    charges it goes to (note_household).
    """
    person = require_person(principal)
    line = validate_note_line(note)
    lock_actor_household(person)
    series = _own_confirmed_series(person, series_id, lock=True)
    household = _bill_household(series) if line else None
    if (series.note, series.note_household) != (line, household):
        series.note, series.note_household = line, household
        series.note_updated_at = timezone.now()
        series.save(update_fields=("note", "note_updated_at", "note_household", "updated_at"))
        record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.RECURRING, series.pk,
               audience=personal_audience(person), fields=("note",))
    return series


def _series_charges(person, series):
    return list(
        Transaction.objects.visible_to(person)  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for every Transaction.objects.visible_to in the baseline
        .filter(recurring_memberships__series=series, status=Transaction.Status.ACTIVE)
        .select_related("account")
        .order_by("-transaction_date", "-pk")
    )


def _charges_needing_note(series, rows):
    """(the charges the series' note would be added to, how many more would need it but are left out)."""
    needing = rows_needing_line(rows, series.note)
    left_out = _without_note(series, needing)
    return [txn for txn in needing if txn.pk not in left_out], len(left_out)


def recurring_note_preview(principal, series_id):
    """(series, the series' current charges its note would be added to); none without a note."""
    series, rows, _left_out, _save_again = recurring_note_page(principal, series_id)
    return series, rows


def recurring_note_page(principal, series_id):
    """`recurring_note_preview` plus the number of charges left out (see `_without_note`) and `save_again`.

    save_again: every charge is joint now, but the note was not saved for the
    household, so joint charges get it only once it is saved again.

    Refreshes the member's series first: until then a bill can hold a charge a
    sync has replaced, and the preview would leave out its replacement (#958).
    """
    person = require_person(principal)
    _own_confirmed_series(person, series_id)  # No refresh for a series that is not theirs.
    refresh_recurring_series(person, only_if_changed=True)
    series = _own_confirmed_series(person, series_id)
    if not series.note:
        return series, [], 0, False
    rows, left_out = _charges_needing_note(series, _series_charges(person, series))
    save_again = not _note_saved_for_household(series) and _bill_household(series) is not None
    return series, rows, left_out, save_again


@transaction.atomic
def apply_recurring_note_to_existing(principal, series_id, *, previewed_version, expected_token):
    """Add the series' note to the previewed existing charges, once the member confirms.

    previewed_version is note_version(series) and expected_token the preview_token
    from the preview page; if the note or the previewed rows moved, nothing is written. Returns (changed rows, undo record).
    """
    person = require_person(principal)
    lock_ledger_writer(person)
    series = _own_confirmed_series(person, series_id, lock=True)
    if note_version(series) != previewed_version:
        raise ValidationError("This note changed since its preview. Check the preview and apply again.")
    if not series.note:
        raise ValidationError(NO_NOTE_TO_ADD)
    ids = [txn.pk for txn in _series_charges(person, series)]
    locked = list(
        Transaction.objects.select_for_update(of=("self",))
        .filter(pk__in=ids, status=Transaction.Status.ACTIVE)
        .order_by("pk")
    )
    targets, _left_out = _charges_needing_note(series, locked)
    return apply_line_to_existing(person, targets, series.note, recurring_source(series), expected_token)


class ManualSeriesError(ValueError):
    """A correctable problem with the member's own input (not an access denial)."""


def list_manual_series_candidates(principal, query="", page=1):
    """One capped page of charges a member may hand-group into a new series."""
    person = require_person(principal)
    claimed = _active_member_transaction_ids(person)
    rows = _grouping_queryset(person).exclude(pk__in=claimed)
    needle = query.strip()
    if needle:
        rows = rows.filter(description__icontains=needle)
    page = max(page, 1)
    start = (page - 1) * MANUAL_PICKER_PAGE_SIZE
    window = list(
        rows.select_related("account").order_by("-transaction_date", "-pk")[start : start + MANUAL_PICKER_PAGE_SIZE + 1]
    )
    return window[:MANUAL_PICKER_PAGE_SIZE], len(window) > MANUAL_PICKER_PAGE_SIZE


def _validated_manual_selection(person, name, cadence, transaction_ids):
    name = (name or "").strip()
    max_length = RecurringSeries._meta.get_field("display_name").max_length
    if not name or len(name) > max_length:
        raise ManualSeriesError(f"Enter a name of 1 to {max_length} characters.")
    if cadence not in CADENCE_DAYS:
        raise ManualSeriesError("Choose a cadence.")
    requested = list(dict.fromkeys(transaction_ids))
    if len(requested) < MIN_MANUAL_SERIES_CHARGES:
        raise ManualSeriesError(f"Select at least {MIN_MANUAL_SERIES_CHARGES} charges.")
    eligible = {
        txn.pk: txn
        for txn in _grouping_queryset(person).filter(pk__in=requested).select_related("account")
    }
    claimed = _active_member_transaction_ids(person)
    if any(pk not in eligible or pk in claimed for pk in requested):
        raise PermissionDenied(DENIED)
    ordered = sorted((eligible[pk] for pk in requested), key=lambda row: (row.transaction_date, row.pk))
    if len({row.currency for row in ordered}) != 1:
        raise ManualSeriesError("Selected charges must share one currency.")
    same = RecurringSeries.objects.filter(person=person, fingerprint=_fingerprint(requested)).first()
    if same is not None:
        dismissed = same.status == RecurringSeries.Status.DISMISSED
        raise ManualSeriesError(
            f"{'You dismissed a' if dismissed else 'A'} series with exactly these charges"
            f"{'' if dismissed else ' already exists'}, so it cannot be created again. Add a charge or leave one out."
        )
    return name, requested, ordered


def preview_manual_series(principal, name, cadence, transaction_ids):
    person = require_person(principal)
    name, requested, ordered = _validated_manual_selection(person, name, cadence, transaction_ids)
    return {
        "name": name,
        "cadence": cadence,
        "transactions": ordered,
        "transaction_ids": requested,
        "typical_amount_minor": typical_amount_minor_from(ordered),
        "currency": ordered[0].currency,
        "notes": irregular_history_notes(ordered, cadence),
    }


@transaction.atomic
def create_manual_series(principal, name, cadence, transaction_ids):
    person = require_person(principal)
    lock_ledger_writer(person)
    name, requested, ordered = _validated_manual_selection(person, name, cadence, transaction_ids)
    descriptions = Counter(merchant_key(row.description) for row in ordered)
    showed, misfit_from = charges_show([row.transaction_date for row in ordered], cadence)
    series = RecurringSeries.objects.create(
        person=person,
        merchant_key=descriptions.most_common(1)[0][0],
        display_name=name,
        cadence=cadence,
        typical_amount_minor=typical_amount_minor_from(ordered),
        currency=ordered[0].currency,
        status=RecurringSeries.Status.CONFIRMED,
        confirmed_at=timezone.now(),
        confidence=RecurringSeries.Confidence.LOW,
        reasons=[MANUAL_CREATED_REASON],
        fingerprint=_fingerprint(requested),
        name_typed=True,
        cadence_declined={other: declined(since) for other, since in showed.items()},
        cadence_misfit_from=misfit_from,
    )
    RecurringExclusion.objects.filter(person=person, transaction_id__in=requested).delete()
    RecurringSeriesMember.objects.bulk_create(
        RecurringSeriesMember(series=series, transaction_id=pk, source=RecurringSeriesMember.Source.MANUAL)
        for pk in requested
    )
    _record_series(person, AuditEvent.Action.RECURRING_ADDED, series, row_count=len(requested))
    series.save(update_fields=_give_default_kind(series))
    return settle_series(series)


def _charge_ids(series):
    return {member.transaction_id for member in series.members.all()}


def _household_only(series):
    """True when every charge sits in a household account; a private history never links bills."""
    return all(member.transaction.account.scope == Account.Scope.HOUSEHOLD for member in series.members.all())


@dataclass
class HouseholdBill:
    """One household bill: the copies linked by shared charges, and what the household's charges say now.

    `charges` are the bill's eligible charges, oldest first: every copy's
    stored ones plus later household charges that continue the schedule, so the
    state does not wait for each member's series to refresh.
    """

    copies: list
    latest: dict
    charges: list

    @property
    def last_on(self):
        return self.charges[-1].transaction_date if self.charges else None

    def copies_in_state(self, *, cancelled):
        """Active copies with an eligible charge, cancelled or not."""
        return [
            series
            for series in self.copies
            if series.is_active and (series.cancelled_at is not None) == cancelled and series.pk in self.latest
        ]

    def copy_in_state(self, *, cancelled):
        copies = self.copies_in_state(cancelled=cancelled)
        return choose_copy(copies, self.latest) if copies else None

    @property
    def current(self):
        """The copy the projection uses: the latest eligible charge holds the current price."""
        return self.copy_in_state(cancelled=False)

    @property
    def anchor(self):
        """The copy whose cadence and amount continue the history, cancelled or not."""
        return self.current or self.copy_in_state(cancelled=True)


def resolve_household_bills(copies, eligible):
    """Group confirmed household series into bills, judged by the charges in `eligible`.

    `eligible` is a queryset of the charges that count (see
    `eligible_bill_charges`). The page, cancel and the projection all group
    with `group_bills` and rank with `choose_copy`; this adds each bill's
    current history on top. Nothing is written.
    """
    by_pk = {series.pk: series for series in copies}
    stored = stored_charge_ids(by_pk)
    rows = {txn.pk: txn for txn in charges_in(eligible, by_pk).select_related("account")}
    bills = []
    for group in group_bills(stored):
        members = [by_pk[pk] for pk in group]
        latest, charges = {}, {}
        for series in members:
            live = [rows[pk] for pk in stored[series.pk] if pk in rows]
            if live:
                latest[series.pk] = max(txn.transaction_date for txn in live).toordinal()
            charges.update((txn.pk, txn) for txn in live)
        ordered = sorted(charges.values(), key=lambda txn: (txn.transaction_date, txn.pk))
        bills.append(HouseholdBill(copies=members, latest=latest, charges=ordered))
    _continue_from_household_charges(bills, eligible)
    return bills


def _held_by_a_household_bill():
    """Memberships of current household members' confirmed active series built wholly from household charges.

    A series with a private charge, or a charge from another household, never
    reaches a household bill, and a former member's series no longer counts, so
    what they hold is still free to continue one.
    """
    private_member = RecurringSeriesMember.objects.filter(series_id=OuterRef("series_id")).exclude(
        transaction__account__scope=Account.Scope.HOUSEHOLD,
        transaction__account__household_id=OuterRef("transaction__account__household_id"),
    )
    current_member = Membership.objects.filter(
        person_id=OuterRef("series__person_id"),
        household_id=OuterRef("transaction__account__household_id"),
        ended_at__isnull=True,
    )
    return (
        RecurringSeriesMember.objects.filter(
            transaction_id=OuterRef("pk"),
            series__status=RecurringSeries.Status.CONFIRMED,
            series__is_active=True,
        )
        .filter(Exists(current_member))
        .exclude(Exists(private_member))
    )


def _continue_from_household_charges(bills, eligible):
    """Add household charges the stored copies have not caught up to.

    A charge continues a bill when it has the copy's merchant, sits in the
    amount band and lands inside the cadence tolerance of the next expected
    date. A charge another confirmed series holds, or one a copy's owner
    removed from their series, never continues a bill.
    """
    anchored = [bill for bill in bills if bill.charges and bill.anchor is not None]
    if not anchored:
        return
    later = (
        eligible.filter(
            amount_minor__lt=0,
            account__scope=Account.Scope.HOUSEHOLD,
            transaction_date__gt=min(bill.last_on for bill in anchored),
        )
        .exclude(Exists(_held_by_a_household_bill()))
        .select_related("account")
        .order_by("transaction_date", "pk")
    )
    later = list(later)
    # Each bill honors only its own owners' removals, not other bills' owners'.
    removed = defaultdict(set)
    for transaction_id, person_id in RecurringExclusion.objects.filter(
        transaction_id__in=[txn.pk for txn in later]
    ).values_list("transaction_id", "person_id"):
        removed[transaction_id].add(person_id)
    by_merchant = defaultdict(list)
    for txn in later:
        by_merchant[merchant_key(txn.description)].append(txn)
    taken = set()
    # A payment fitting two bills goes to the same one whatever order the
    # caller listed them in: a bill still projecting first, then the lowest id.
    for bill in sorted(anchored, key=lambda bill: (bill.current is None, min(series.pk for series in bill.copies))):
        anchor = bill.anchor
        owners = {series.person_id for series in bill.copies}
        tolerance = cadence_tolerance_days(anchor.cadence)
        last = bill.last_on
        for txn in by_merchant.get(anchor.merchant_key, ()):
            if txn.pk in taken or txn.transaction_date <= last or removed[txn.pk] & owners:
                continue
            if not _in_confirmed_amount_band(anchor.typical_amount_minor, txn.amount_minor):
                continue
            expected = next_charge_date([charge.transaction_date for charge in bill.charges], anchor.cadence)
            if expected is None:
                break
            gap = (txn.transaction_date - expected).days
            if gap > tolerance:
                break
            if gap < -tolerance:
                continue
            bill.charges.append(txn)
            taken.add(txn.pk)
            last = txn.transaction_date


@dataclass
class HouseholdReview:
    """What the Recurring page adds from the household: other members' rows and the bills behind the totals."""

    shared_rows: list
    bills: list
    _bill_kinds: dict | None = None

    def kind_of(self, series):
        """The kind `series` shows and counts as: its bill's one kind, or its own when it stands alone (#859)."""
        if self._bill_kinds is None:
            self._bill_kinds = {}
            for bill in self.bills:
                kind = bill_kind(bill.copies)
                self._bill_kinds.update((copy.pk, kind) for copy in bill.copies)
        return self._bill_kinds.get(series.pk, series.kind)


def household_bills(principal, own_series, *, confine=None):
    """Every household bill the viewer can see, grouped over their own and other members' confirmed copies.

    The Recurring page and the daily review alerts both start from these.
    Active and cancelled copies group together, so a cancelled copy still
    links the active copies it shares charges with. `confine`, given a
    queryset of series, keeps those a report may show: a bill stays, whole, when
    one of its copies is kept, so it shows and counts as on the Recurring page,
    and a bill with no copy kept is dropped.
    """
    shared = list(
        RecurringSeries.objects.shared_with(principal, linkers=True)
        .prefetch_related("members__transaction__account")
        .order_by("display_name", "pk")
    )
    candidates = [series for series in [*own_series, *shared] if series.status == RecurringSeries.Status.CONFIRMED]
    household = household_only_ids(RecurringSeries.objects.filter(pk__in=[series.pk for series in candidates]))
    copies = [series for series in candidates if series.pk in household]
    bills = resolve_household_bills(copies, eligible_bill_charges(principal))
    if confine is None:
        return bills
    allowed_ids = set(
        confine(RecurringSeries.objects.filter(pk__in=[series.pk for series in copies])).values_list("pk", flat=True)
    )
    return [bill for bill in bills if any(series.pk in allowed_ids for series in bill.copies)]


def household_review(principal, own_series, *, confine=None):
    """Household bills for the Recurring page, grouped like the plan and the cancel action.

    A household bill another member confirmed shows once. The viewer's own
    copies stay as their own rows, and the bill counts once in the totals (see
    `confirmed_totals_once_per_bill`). Active and cancelled copies dedupe
    separately. Each shared row is marked `shared_by_other`: the viewer may
    cancel or resume it, but grouping edits stay with its owner. Its dates and
    price state come from the bill's current household charges, not its stored
    members. `confine` keeps the copies a report may show (see `household_bills`).
    """
    own_ids = {series.pk for series in own_series}
    bills = household_bills(principal, own_series, confine=confine)
    rows = []
    for bill in bills:
        for cancelled in (False, True):
            in_state = bill.copies_in_state(cancelled=cancelled)
            if not in_state or any(series.pk in own_ids for series in in_state):
                continue
            chosen = choose_copy(in_state, bill.latest)
            chosen.shared_by_other = True
            chosen.bill_charges = bill.charges
            rows.append(chosen)
    rows.sort(key=lambda series: (series.display_name, series.pk))
    return HouseholdReview(shared_rows=rows, bills=bills)


def counted_once_per_bill(confirmed, review):
    """The confirmed series that count, with each household bill counted once, at the price the plan uses.

    A member may confirm several copies of one bill, and each shows as its own
    row; the bill still costs one amount, so only the copy holding the current
    price counts. A series with a private charge never links, so it counts alone.
    """
    bill_of = {series.pk: bill for bill in review.bills for series in bill.copies}
    counted, seen = [], set()
    for series in confirmed:
        bill = bill_of.get(series.pk)
        if bill is None:
            counted.append(series)
        elif id(bill) not in seen:
            seen.add(id(bill))
            counted.append(bill.current or series)
    return counted


def confirmed_totals_once_per_bill(confirmed, review):
    """Monthly and annual totals with each household bill counted once (see `counted_once_per_bill`)."""
    return confirmed_totals(counted_once_per_bill(confirmed, review))


@dataclass(frozen=True)
class KindTotals:
    """Confirmed totals split by kind, in minor units; the two kinds add up to the overall totals."""

    monthly_minor: int
    annual_minor: int
    subscription_monthly_minor: int
    subscription_annual_minor: int
    bill_monthly_minor: int
    bill_annual_minor: int


def kind_totals_once_per_bill(confirmed, review):
    """Subscription and bill totals over the series `confirmed_totals_once_per_bill` counts (#859).

    Each household bill counts once, under its one kind (`HouseholdReview.kind_of`).
    The subscription monthly figure is its annual total / 12 rounded half-even,
    as the overall one is; the bill monthly figure is the overall monthly total
    less that, so the two always add up to it, and may sit a cent off the
    bills' own annual total / 12.
    """
    counted = [
        series
        for series in counted_once_per_bill(confirmed, review)
        if series.status == RecurringSeries.Status.CONFIRMED and series.is_active and series.cancelled_at is None
    ]
    monthly, annual = confirmed_totals(counted)
    subscription_annual = sum(
        series.annual_minor for series in counted if review.kind_of(series) == RecurringSeries.Kind.SUBSCRIPTION
    )
    subscription_monthly = monthly_from_annual_minor(subscription_annual)
    return KindTotals(
        monthly_minor=monthly,
        annual_minor=annual,
        subscription_monthly_minor=subscription_monthly,
        subscription_annual_minor=subscription_annual,
        bill_monthly_minor=monthly - subscription_monthly,
        bill_annual_minor=annual - subscription_annual,
    )


def _bill_candidates(person, series):
    """The confirmed series the person may act on that could link into `series`'s bill, itself included.

    Like the projection, only series built wholly from household charges
    link into one bill; a series with a private charge acts alone.
    """
    return [
        copy
        for copy in RecurringSeries.objects.actionable_by(person, linkers=True)
        .filter(status=RecurringSeries.Status.CONFIRMED)
        .prefetch_related("members__transaction__account")
        .order_by("pk")
        if copy.pk == series.pk or _household_only(copy)
    ]


def bill_copies(person, series):
    """The series the person may act on that belong to the same bill as `series`, itself included."""
    candidates = _bill_candidates(person, series)
    if not _household_only(next(copy for copy in candidates if copy.pk == series.pk)):
        return [series]
    by_pk = {copy.pk: copy for copy in candidates}
    for bill in group_bills({copy.pk: _charge_ids(copy) for copy in candidates}):
        if series.pk in bill:
            return [by_pk[pk] for pk in bill]
    return [series]


def cadence_copies(person, series):
    """The copies of the bill that share one cadence, `series` included (#1070).

    When someone has two of the linked bills, another member's bill covers
    both, so a cadence for one of them says nothing about the rest: `series`
    is then alone. `recurring_cadence` makes no offer for such a bill.
    """
    copies = bill_copies(person, series)
    return copies if len({copy.person_id for copy in copies}) == len(copies) else [series]


def _current_bill_charges(person, series):
    """The bill's current household charges, oldest first, or None when `series` stands alone."""
    candidates = _bill_candidates(person, series)
    if not _household_only(next(copy for copy in candidates if copy.pk == series.pk)):
        return None
    for bill in resolve_household_bills(candidates, eligible_bill_charges(person)):
        if any(copy.pk == series.pk for copy in bill.copies):
            return bill.charges
    return None


def _set_bill_cancelled(person, series, *, cancelled_at, action):
    """Cancel or resume every copy of the bill whose state differs, returning the row for `series`.

    Members may each have confirmed their own copy of one household bill, so
    changing only one copy would leave another still projecting it, or still
    cancelled after a resume.
    """
    wanted = {
        copy.pk
        for copy in bill_copies(person, series)
        if copy.is_active and (copy.cancelled_at is None) == (cancelled_at is not None)
    }
    wanted.add(series.pk)
    result = series
    for copy in RecurringSeries.objects.select_for_update(of=("self",)).filter(pk__in=wanted).order_by("pk"):
        copy.cancelled_at = cancelled_at
        copy.save(update_fields=("cancelled_at", "updated_at"))
        _record_series(person, action, copy)
        if copy.pk == series.pk:
            result = copy
    return result


def lock_confirmed_series(principal, series_id, *, own_only=False):
    # Cancel, resume and price acknowledgement are household actions, so a
    # series another member confirmed from household charges qualifies too.
    # `own_only` keeps actions that write per-person state with the owner.
    person = require_person(principal)
    lock_ledger_writer(person)
    candidates = RecurringSeries.objects.visible_to(person) if own_only else RecurringSeries.objects.actionable_by(person)
    if not candidates.filter(pk=series_id).exists():
        raise PermissionDenied(DENIED)
    series = RecurringSeries.objects.select_for_update(of=("self",)).filter(pk=series_id).first()
    if series is None or series.status != RecurringSeries.Status.CONFIRMED or not series.is_active:
        raise PermissionDenied(DENIED)
    follow_replaced_charges([series])
    return person, series


@transaction.atomic
def cancel_recurring_series(principal, series_id):
    person, series = lock_confirmed_series(principal, series_id)
    if series.cancelled_at is not None:
        return series
    return _set_bill_cancelled(person, series, cancelled_at=timezone.now(), action=AuditEvent.Action.RECURRING_CANCELED)


@transaction.atomic
def undo_cancel_recurring_series(principal, series_id):
    person, series = lock_confirmed_series(principal, series_id)
    if series.cancelled_at is None:
        return series
    return _set_bill_cancelled(person, series, cancelled_at=None, action=AuditEvent.Action.RECURRING_RESUMED)


@transaction.atomic
def confirm_resume_recurring_series(principal, series_id):
    return undo_cancel_recurring_series(principal, series_id)


@transaction.atomic
def keep_cancelled_recurring_series(principal, series_id):
    person, series = lock_confirmed_series(principal, series_id, own_only=True)
    if series.cancelled_at is None:
        raise PermissionDenied(DENIED)
    cutoff = timezone.localdate(series.cancelled_at)
    later_ids = list(
        RecurringSeriesMember.objects.filter(series=series, transaction__transaction_date__gt=cutoff).values_list(
            "transaction_id", flat=True
        )
    )
    if not later_ids:
        return series
    for pk in later_ids:
        RecurringExclusion.objects.get_or_create(person=person, transaction_id=pk)
    others = series_with_others_charges([series.pk], later_ids)
    RecurringSeriesMember.objects.filter(series=series, transaction_id__in=later_ids).delete()
    _record_series(person, AuditEvent.Action.RECURRING_REMOVED, series, row_count=len(later_ids))
    return settle_series(series, others=bool(others), extra_reasons=(MANUAL_REASON,))


@transaction.atomic
def dismiss_price_change(principal, series_id):
    person, series = lock_confirmed_series(principal, series_id)
    flagged = None
    if series.person_id != person.pk:
        # A household bill another member confirmed shows its price state from
        # the bill's current household charges, so acknowledge that charge.
        charges = _current_bill_charges(person, series)
        if charges:
            flagged = charges[-1]
    if flagged is None:
        latest = (
            RecurringSeriesMember.objects.filter(series=series)
            .select_related("transaction")
            .order_by("-transaction__transaction_date", "-transaction_id")
            .first()
        )
        if latest is None:
            raise PermissionDenied(DENIED)
        flagged = latest.transaction
    # The dismissal is this member's alone, and covers every copy of the bill
    # they may act on, so the flag stays down whichever copy shows the bill (#523).
    for copy in bill_copies(person, series):
        RecurringPriceAcknowledgement.objects.update_or_create(
            person=person, series=copy, defaults={"amount_minor": flagged.amount_minor, "transaction": flagged}
        )
    _record_series(person, AuditEvent.Action.RECURRING_PRICE_ACKNOWLEDGED, series)
    return series


@transaction.atomic
def set_recurring_series_kind(principal, series_id, kind):
    """Mark a confirmed series a subscription or a bill, as a member's choice (#859).

    A household bill has one kind, so the choice is written to every copy of
    the bill, whichever copy it was made through; any member who may act on the
    bill may make it. A series with a private charge is its owner's alone.
    """
    if kind not in RecurringSeries.Kind.values:
        raise PermissionDenied(DENIED)
    person, series = lock_confirmed_series(principal, series_id)
    wanted = {copy.pk for copy in bill_copies(person, series)} | {series.pk}
    chosen_at = timezone.now()
    result = series
    for copy in RecurringSeries.objects.select_for_update(of=("self",)).filter(pk__in=wanted).order_by("pk"):
        # Every copy takes this choice's time, so the copies agree on the latest
        # choice even if they later stop being one bill.
        changed = copy.kind != kind or copy.kind_set_at is None
        copy.kind, copy.kind_set_at = kind, chosen_at
        copy.save(update_fields=("kind", "kind_set_at", "updated_at"))
        if changed:
            record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.RECURRING, copy.pk,
                   audience=personal_audience(person), fields=("kind",))
        if copy.pk == series.pk:
            result = copy
    return result
