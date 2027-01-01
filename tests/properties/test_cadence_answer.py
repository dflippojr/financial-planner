"""A member's "Keep" holds whatever they do next, until they answer anew (#1070).

Hypothesis draws a bill whose charges change their cadence, the answer that keeps it, one to three
acts of the member on the bill, the suggestion or the charges, and later charges: the others go on,
both go on, or the old cadence comes back. It all runs twice, with a refresh after each charge and
act and with one at the end of each stage. No refused charge may be in the bill, and none of the
bill's own may leave it. What the member did themselves (a charge added to the bill, a merge) is left
out of the rule for these charges. After a merge the bill has charges at both cadences, and which of
them are its own is not checked any more. All charges are synthetic.
"""

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from finance.csv_import.services import undo_import_batch
from finance.models import RecurringSeries, RecurringSeriesMember, Transaction
from finance.months import add_months
from finance.recurring_cadence import cadence_offers, set_recurring_cadence
from finance.recurring_services import (
    MIN_MANUAL_SERIES_CHARGES,
    add_recurring_members,
    confirm_recurring_series,
    create_manual_series,
    dismiss_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
)
from finance.transaction_services import correct_transaction
from tests.test_categorization import make_account, make_household, make_person, make_transaction

from . import harness as ledger

pytestmark = [pytest.mark.property, pytest.mark.django_db]

DAYS = {"weekly": 7, "biweekly": 14}
MONTHS = {"monthly": 1, "quarterly": 3, "annual": 12}
CHANGES = (
    ("monthly", "weekly"), ("monthly", "biweekly"), ("weekly", "biweekly"), ("weekly", "monthly"),
    ("biweekly", "monthly"), ("monthly", "quarterly"), ("biweekly", "weekly"), ("quarterly", "monthly"),
)
# There the charges on the bill's own dates stay in it.
OWN_DATES_STAY = {("biweekly", "weekly"), ("quarterly", "monthly")}
ACTS = (
    "nothing", "dismiss", "confirm", "remove", "import again", "import all again", "change an amount", "change a day",
    "add by hand", "merge", "split", "a late import", "undo an import",
)
# After these the suggestion can have too few charges or gaps.
THINNER = ("remove", "change an amount", "add by hand", "split", "undo an import")
# Where the later charges come among the acts; without it, after them.
THEN = "the later charges"
# The refused charge nearest to one of the bill's own later ones: faults are where the two meet.
NEAREST = -1
LATER = ("the others go on", "both go on", "the old one comes back")
PRICE = 12_000


def dates_at(cadence, start, count, day=1):
    """`count` dates from `start` on; every one, three or twelve months on this day of the month."""
    if cadence in DAYS:
        return [start + timedelta(days=DAYS[cadence] * index) for index in range(count)]
    return [add_months(start, MONTHS[cadence] * index).replace(day=day) for index in range(count)]


@st.composite
def stories(draw):
    change = draw(st.sampled_from(CHANGES), label="change of cadence")
    start = date(2010, 1, 1) + timedelta(days=draw(st.integers(0, 58), label="first day"))
    old, new = draw(st.integers(3, 6), label="charges before"), draw(st.integers(5, 9), label="charges after")
    pick = st.sampled_from((NEAREST, NEAREST, NEAREST, NEAREST, *range(4)))
    act = st.sampled_from((*ACTS, "dismiss", "remove", "change an amount", "undo an import", "a late import"))  # Some twice.
    acts = draw(st.lists(st.tuples(act, pick), min_size=1, max_size=3), label="acts")
    acts.insert(draw(st.integers(0, len(acts)), label="acts before the later charges"), (THEN, 0))
    later, count = draw(st.sampled_from(LATER), label="later"), draw(st.integers(1, 5), label="count")
    return change, start, old, new, tuple(acts), later, count, draw(st.integers(1, 28), label="day of the month")


class Story:
    """One run of a story, and what the member decided themselves in it."""

    def __init__(self, each, day):
        self.each, self.month_day = each, day
        self.person = make_person("owner")
        make_household(self.person)
        self.account = make_account(self.person)
        self.bill, self.refused, self.chosen, self.gone = None, set(), set(), set()
        self.asked_until, self.own, self.merged = None, set(), False

    def refresh(self):
        refresh_recurring_series(self.person)

    def charge(self, on):
        return make_transaction(
            self.person, self.account, transaction_date=on, amount_minor=-PRICE, description="Synthetic Gym"
        ).pk

    def arrive(self, dates):
        added = []
        for on in dates:
            added.append(self.charge(on))
            if self.each:
                self.refresh()
        self.refresh()
        return added

    def holders(self):
        """{charge: the ids of the active series that hold it, a dismissed one left out}."""
        held = {}
        rows = RecurringSeriesMember.objects.filter(series__person=self.person, series__is_active=True)
        for pk, series_id in rows.exclude(series__status="dismissed").values_list("transaction_id", "series_id"):
            held.setdefault(pk, []).append(series_id)
        return held

    def suggestion_with(self, pk):
        """The suggestion that holds this charge, or None."""
        return self.other_with(pk).filter(status__in=("possible", "suggested")).first()

    def other_with(self, pk):
        """The series beside the bill that holds this charge, a dismissed one left out."""
        rows = RecurringSeries.objects.filter(person=self.person, is_active=True, members__transaction=pk)
        return rows.exclude(pk=self.bill.pk).exclude(status="dismissed")

    def day(self, pk):
        return Transaction.objects.get(pk=pk).transaction_date

    def import_again(self, charges):
        for pk in charges:
            on = self.day(pk)
            undo_import_batch(self.person, self.account.pk, Transaction.objects.get(pk=pk).import_batch_id)
            if self.each:
                self.refresh()
            again = self.charge(on)
            for known in (self.refused, self.chosen):
                if pk in known:
                    known.add(again)

    def do(self, act, pick):
        """One act of the member, on the same charge in both refresh orders. One that nothing is there for does nothing."""
        live = Transaction.objects.filter(status=Transaction.Status.ACTIVE)
        refused = sorted(live.filter(pk__in=self.refused - self.chosen - self.gone).values_list("pk", flat=True))
        every = sorted(live.filter(account=self.account).values_list("pk", flat=True))
        one = refused[pick % len(refused)] if refused else None
        own = [self.day(pk) for pk in self.own if one and self.day(pk) > self.day(refused[0])]
        if pick == NEAREST and own:
            one = min(refused, key=lambda pk: (min(abs(self.day(pk) - on) for on in own), pk))
        suggestion = one and self.suggestion_with(one)
        if act == "import again":
            self.import_again([one if one and pick == NEAREST else every[pick % len(every)]])
        elif act == "import all again":
            self.import_again(every)
        elif act == "a late import":
            # The bill's own next charge, which came while the others were asked about.
            last = max(self.day(pk) for pk in every if pk not in self.refused)
            on = dates_at(self.bill.cadence, last, 2, self.month_day)[1]
            if on <= self.asked_until:
                self.charge(on)
        elif one is None:
            return
        elif act == "undo an import":
            undo_import_batch(self.person, self.account.pk, Transaction.objects.get(pk=one).import_batch_id)
        elif act == "change an amount":
            row = Transaction.objects.get(pk=one)
            changed = {"transaction_date": row.transaction_date, "description": row.description, "amount": Decimal(-3 * PRICE) / 100}
            correct_transaction(self.person, row, changed)
            self.gone.add(one)
        elif act == "change a day":
            Transaction.objects.filter(pk=one).update(transaction_date=self.day(one) + timedelta(days=-1 if pick % 2 else 1))
        elif act in ("remove", "add by hand"):
            for series in self.other_with(one):
                remove_recurring_member(self.person, series.pk, one)
            if act == "remove":
                self.gone.add(one)
            else:
                self.chosen.add(one)
                add_recurring_members(self.person, self.bill.pk, [one])
        elif suggestion is None:
            return
        elif act == "dismiss":
            dismiss_recurring_series(self.person, suggestion.pk)
        elif act == "confirm":
            confirm_recurring_series(self.person, suggestion.pk)
        elif act == "merge":
            self.chosen |= set(suggestion.members.values_list("transaction_id", flat=True))
            self.merged = True
            merge_recurring_series(self.person, suggestion.pk, self.bill.pk)
        elif act == "split":
            out = [pk for pk in refused[1::2] if self.suggestion_with(pk)]
            if len(out) >= MIN_MANUAL_SERIES_CHARGES:
                for pk in out:
                    remove_recurring_member(self.person, self.suggestion_with(pk).pk, pk)
                create_manual_series(self.person, "Synthetic Other", "monthly", out)

    def check(self, when, may_be_alone):
        held = self.holders()
        assert not [pk for pk, series in held.items() if len(series) > 1], f"{when}: a charge is in two series"
        live = set(Transaction.objects.filter(status=Transaction.Status.ACTIVE).values_list("pk", flat=True))
        refused = (self.refused & live) - self.chosen - self.gone
        # Two alike charges a day apart or less can change places, as when one's day was corrected to the other's.
        places = [self.day(pk) for pk in held if pk in live - self.refused and self.bill.pk not in held[pk]]
        back = sorted(
            str(self.day(pk))
            for pk in refused
            if self.bill.pk in held.get(pk, ()) and not any(abs((self.day(pk) - on).days) <= 1 for on in places)
        )
        assert not back, f"{when}: in the bill though the member said no: {back}"
        there = [self.day(pk) for pk in refused if self.bill.pk in held.get(pk, ())]
        out = sorted(
            str(self.day(pk))
            for pk in self.own & live
            if self.bill.pk not in held.get(pk, ()) and not any(abs((self.day(pk) - on).days) <= 1 for on in there)
        )
        assert self.merged or not out, f"{when}: the bill's own charges left it: {out}"
        self.own = {pk for pk, series in held.items() if self.bill.pk in series} - refused
        dismissed = set(
            RecurringSeriesMember.objects.filter(series__person=self.person, series__status="dismissed").values_list("transaction_id", flat=True)
        )
        lost = sorted(str(self.day(pk)) for pk in refused - dismissed if pk not in held)
        assert may_be_alone or not lost, f"{when}: in no series because of the answer: {lost}"

    def places(self):
        held = self.holders()
        rows = Transaction.objects.filter(account=self.account, status=Transaction.Status.ACTIVE)
        return Counter(
            (on, "bill" if self.bill.pk in held.get(pk, ()) else "beside" if pk in held else "none")
            for pk, on in rows.values_list("pk", "transaction_date")
        )


def tell(story, each):
    """Run a story and check it after every stage. Returns where each charge is, or None when the page asks nothing."""
    (was, now), start, old, new, acts, later, count, *rest = story
    (day,) = rest or (1,)
    run = Story(each, day)
    before = dates_at(was, start, old, day)
    after = dates_at(now, before[-1], new + count + 1, day)[1:]
    for on in before:
        run.charge(on)
    run.refresh()
    suggestion = RecurringSeries.objects.filter(person=run.person).first()
    if suggestion is None:
        return None
    run.bill = confirm_recurring_series(run.person, suggestion.pk)
    run.arrive(after[:new])
    offer = cadence_offers(run.person, [run.bill]).get(run.bill.pk)
    if offer is None:
        return None
    set_recurring_cadence(run.person, run.bill.pk, was, offered=offer.key)
    run.refused = {pk for pk, series in run.holders().items() if run.bill.pk not in series}
    run.asked_until = after[new - 1]
    run.refresh()
    run.check("after the answer", may_be_alone=False)
    own = [on for on in dates_at(was, before[-1], 60, day) if on > after[new - 1]]
    others = [] if later == "the old one comes back" else after[new:]
    if later == "the others go on":
        own = []
    elif others:
        own = [on for on in own if on <= others[-1]]
    came = []
    # Detection needs three charges for a series, so once some are taken away the rest can be too few.
    thinner = False
    for act, pick in acts if (THEN, 0) in acts else (*acts, (THEN, 0)):
        if act == THEN:
            came = run.arrive(sorted([*others, *own[:count]]))
        else:
            run.do(act, pick)
            thinner = thinner or act in THINNER
        run.refresh()
        run.check(f"after {act}", may_be_alone=thinner)
    if later == "the others go on" and (was, now) not in OWN_DATES_STAY and not run.chosen:
        held = run.holders()
        pulled = sorted(str(run.day(pk)) for pk in came if run.bill.pk in held.get(pk, ()))
        assert not pulled, f"the others go on, but in the bill: {pulled}"
    return run.places()


def check_story(story):
    results = []
    for each in (True, False):
        with ledger.isolated():
            results.append(tell(story, each))
    if story[5] == "the others go on":  # Where charges at the old cadence come back, they can differ until #1136.
        acts = {act for act, _ in story[4]}
        if "dismiss" in acts and acts & set(THINNER):
            # What detection makes of a dismissed suggestion with gaps depends on the order without any answer too.
            results = [kept and {place: n for place, n in kept.items() if place[1] == "bill"} for kept in results]
        assert results[0] == results[1], "the two refresh orders differ"


# A story refreshes up to fifty times, so fewer of them than of the other properties. In CI the 25 drawn ones
# find by themselves the fault of a refused cadence whose later charges go into the bill. The others so far are
# rarer: in CI the fixed examples carry this test for them, and a deep run finds them only with some seeds.
@settings(max_examples=max(25, settings().max_examples // 5))
@given(stories())
@example((("monthly", "weekly"), date(2010, 1, 5), 4, 8, (("dismiss", 0),), "the others go on", 5))
@example((("monthly", "weekly"), date(2010, 1, 1), 3, 5, (("dismiss", 0), ("change an amount", 0), ("change an amount", 2)), "the others go on", 2))
@example((("weekly", "monthly"), date(2026, 1, 5), 4, 5, ((THEN, 0), ("remove", NEAREST)), "the old one comes back", 4, 26))
@example((("monthly", "weekly"), date(2010, 1, 1), 3, 5, (("a late import", -1), (THEN, 0), ("change a day", -1)), "the others go on", 1))
@example((("monthly", "weekly"), date(2010, 1, 1), 3, 5, (("a late import", -1), (THEN, 0), ("add by hand", -1)), "the others go on", 1))
@example((("weekly", "biweekly"), date(2010, 1, 1), 3, 6, (("confirm", 0),), "both go on", 5))
def test_a_keep_holds_whatever_the_member_does_next(story):
    check_story(story)
