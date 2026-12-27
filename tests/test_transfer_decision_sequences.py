"""Every sequence of steps on rows that two or three transfer pairs want, against a plain model of the rule (#1067).

The rule is in docs/requirements.md, "Which transfer pair holds a row". `Rule` below is written from it, not from the
code: a member's decision stands, the latest confirmation holds the row, a pair the app marked holds what confirmed
pairs leave, the one it marked first before the others, and a click on the Transfers page brings nothing back. When
the app finds and marks a pair by itself is not in the model; it takes that over as it happens.

The steps are a typo in each row and its correction, a narrower match window and back, a refresh, and Confirm,
Not a transfer, Undo and Restore on each pair, each by every member who can take it. Clicks go through the Transfers
page's own view. From the start the test takes every possible step, then every step from each result, and so on. Results that
are the same in everything the rule and the code can tell apart are continued once, so a walk that ends covers every
sequence of any length. HYPOTHESIS_PROFILE=deep goes further, in about ten minutes. All rows are synthetic.

The long walks are divided, so that the test workers can share them (#1110): see `PARTS`.
"""

import os
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import date
from itertools import permutations

import pytest
from django.db import transaction
from django.http import Http404
from django.test import RequestFactory

from finance.category_views import transfer_review
from finance.ledger_counting import income_and_spending_totals
from finance.models import Account, Transaction, TransactionCorrectionHistory, TransferPair
from finance.transfer_pairing import (
    UNPAIRED_REASONS,
    refresh_transfer_pairs,
    set_transfer_window_days,
    transfer_matching_key,
)
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

AUTO, CONFIRMED = TransferPair.Status.AUTO_MARKED, TransferPair.Status.CONFIRMED
SUGGESTED, DISMISSED, UNDONE = TransferPair.Status.SUGGESTED, TransferPair.Status.DISMISSED, TransferPair.Status.UNDONE
AMOUNT = 50000
# A typo of its own for each row, so two mistyped rows never match each other.
TYPO = {"a": 10, "b": 11, "x": 12, "y": 13}
OWNER, MEMBER = "owner", "member"
PAGE = ("confirm", "dismiss", "undo", "restore")
WINDOW = ("narrow", "widen")
EITHER_MEMBER = "a shared row edited by either member"  # left out: only the owner edits it


@dataclass
class Rule:
    """What members decided and the app marked, and which pairs hold their rows because of it."""

    pairs: tuple
    decided: dict = field(default_factory=dict)  # pair -> number of its confirmation, "undo" or "dismiss"
    mistyped: set = field(default_factory=set)
    narrow: bool = False
    holding: set = field(default_factory=set)
    by_app: list = field(default_factory=list)  # pairs the app marked, the first one leading
    held_for_app: set = field(default_factory=set)

    def copy(self):
        return Rule(self.pairs, dict(self.decided), set(self.mistyped), self.narrow, set(self.holding),
                    list(self.by_app), set(self.held_for_app))

    def freed(self):
        """Rows of a pair a member undid: the app marks nothing there (#635)."""
        return {name for pair, decision in self.decided.items() if decision == "undo" for name in pair}

    def confirmations(self):
        """Confirmed pairs, the latest first."""
        return sorted((p for p, d in self.decided.items() if isinstance(d, int)), key=lambda p: -self.decided[p])

    def kept(self):
        """Pairs a member confirmed or undid. Undo and Restore change one into the other, so no pair ever leaves."""
        return {pair for pair, decision in self.decided.items() if decision != "dismiss"}

    def settle(self):
        taken = set()
        self.holding = set()
        for pair in self.confirmations():
            if not set(pair) & (self.mistyped | taken):
                self.holding.add(pair)
                taken |= set(pair)
        self.held_for_app = set()
        for pair in self.by_app:
            if not self.narrow and not set(pair) & (self.mistyped | taken | self.freed()):
                self.held_for_app.add(pair)
                taken |= set(pair)

    def learn(self, stored):
        """Take over what the rule leaves to the app: which pairs it newly marked, or now only suggests."""
        self.by_app = [p for p in self.by_app if p in stored and stored[p].status in (AUTO, UNDONE)]
        new = [p for p, pair in stored.items() if pair.status == AUTO and p not in self.by_app]
        self.by_app += sorted(new, key=lambda p: (stored[p].created_at, stored[p].pk))
        self.held_for_app |= set(new)

    def decide(self, pair):
        """A member decided about this pair, so it is not the app's any more."""
        self.by_app = [p for p in self.by_app if p != pair]
        self.held_for_app.discard(pair)

    def confirm(self, pair):
        self.decided[pair] = 1 + max([d for d in self.decided.values() if isinstance(d, int)], default=0)
        self.holding.add(pair)

    def key(self):
        order = self.confirmations()
        return (tuple(order), tuple(sorted((p, d) for p, d in self.decided.items() if not isinstance(d, int))),
                tuple(sorted(self.mistyped)), self.narrow, tuple(sorted(self.holding)),
                tuple(self.by_app), tuple(sorted(self.held_for_app)))


class Ledger:
    """The rows in the database. `rows` maps a name to (whose account, amount sign, day in January)."""

    def __init__(self, rows, pairs, *, wording):
        self.people = {OWNER: make_person("owner"), MEMBER: make_person("member")}
        self.household = make_household(*self.people.values())
        self.pairs, self.rows, self.sees = pairs, {}, {OWNER: set(), MEMBER: set()}
        for name, (whose, sign, day) in rows.items():
            joint = whose == "joint"
            holder = OWNER if joint else whose
            account = make_account(
                self.people[holder], name=f"Synthetic {name}",
                **({"scope": Account.Scope.HOUSEHOLD, "household": self.household,
                    "share_mode": Account.ShareMode.CO_OWNED} if joint else {}),
            )
            for person in (OWNER, MEMBER) if joint else (whose,):
                self.sees[person].add(name)
            self.rows[name] = make_transaction(
                self.people[holder], account, transaction_date=date(2026, 1, day), amount_minor=sign * AMOUNT,
                description=f"Synthetic online transfer {name}" if wording is True or name == wording else f"SYN MOVE {name}",
            )
        self.names = {row.pk: name for name, row in self.rows.items()}
        self.amounts = {name: row.amount_minor for name, row in self.rows.items()}
        self.request = RequestFactory()
        refresh_transfer_pairs(self.people[OWNER])
        refresh_transfer_pairs(self.people[MEMBER])

    def stored(self):
        """name pair -> stored pair; a pair the app has not found, or has forgotten, is missing."""
        found = {}
        for pair in TransferPair.objects.all():
            legs = {self.names[pair.leg_a_id], self.names[pair.leg_b_id]}
            found[next(p for p in self.pairs if set(p) == legs)] = pair
        return found

    def save(self):
        return (list(TransferPair.objects.values()), dict(Transaction.objects.values_list("pk", "amount_minor")),
                list(TransactionCorrectionHistory.objects.values()),
                type(self.household).objects.get().transfer_match_window_days)

    def load(self, saved):
        pairs, amounts, history, days = saved
        TransferPair.objects.all().delete()
        # bulk_create would stamp `updated_at` with now; the update puts the saved time back.
        TransferPair.objects.bulk_create([TransferPair(**values) for values in pairs])
        for values in pairs:
            TransferPair.objects.filter(pk=values["id"]).update(
                updated_at=values["updated_at"], created_at=values["created_at"])
        for pk, amount in amounts.items():
            Transaction.objects.filter(pk=pk).exclude(amount_minor=amount).update(amount_minor=amount)
        TransactionCorrectionHistory.objects.all().delete()
        TransactionCorrectionHistory.objects.bulk_create([TransactionCorrectionHistory(**row) for row in history])
        type(self.household).objects.update(transfer_match_window_days=days)

    def key(self):
        """All that decides what the app does next, besides `Rule.key`.

        Of a waiting pair the status it had. The order of the stored times of the confirmed ones, and that of the pairs
        the app marked and suggested, by the time it found or marked them.
        A pair that gave way is found again as if it were new, so it counts as one the app has not found.
        """
        kept, found, decided = [], [], []
        for pair, stored in sorted(self.stored().items()):
            waits_as = next((status for status, reason in UNPAIRED_REASONS.items() if reason in stored.reasons), None)
            if stored.status != UNDONE or stored.undone_at or waits_as:
                kept.append((pair, stored.status, waits_as if stored.status == UNDONE else None))
            if stored.status in (AUTO, SUGGESTED) or (stored.status == UNDONE and waits_as in (AUTO, SUGGESTED)):
                found.append((stored.created_at, stored.pk, pair))
            if CONFIRMED in (stored.status, waits_as) and getattr(stored, "decided_at", None):
                decided.append((stored.decided_at, pair))
        return (tuple(kept), tuple(pair for *_when, pair in sorted(found)),
                tuple(pair for _time, pair in sorted(decided)))

    def steps(self, rule, leave_out=()):
        """Every step some member can take now: (what, on which row or pair, who)."""
        for step in self._steps(rule):
            what, on, person = step
            if what in leave_out or (EITHER_MEMBER in leave_out and what in ("mistype", "correct")
                                     and person == MEMBER and on in self.sees[OWNER]):
                continue
            yield step

    def _steps(self, rule):
        stored = self.stored()
        for person in (OWNER, MEMBER):
            for name in sorted(self.sees[person]):
                yield "correct" if name in rule.mistyped else "mistype", name, person
            yield "widen" if rule.narrow else "narrow", None, person
            yield "refresh", None, person
            for pair in self.pairs:
                if pair not in stored or not set(pair) <= self.sees[person]:
                    continue
                status = stored[pair].status
                if status == SUGGESTED:
                    yield "confirm", pair, person
                    yield "dismiss", pair, person
                elif status in (AUTO, CONFIRMED):
                    yield "undo", pair, person
                elif status == UNDONE and stored[pair].undone_at is not None:
                    yield "restore", pair, person

    def take(self, step, rule):
        """Do the step on the page, and in the rule."""
        what, on, person = step
        if what in ("mistype", "correct"):
            wrong = what == "mistype"
            (rule.mistyped.add if wrong else rule.mistyped.discard)(on)
            amount = self.amounts[on] * (TYPO[on] if wrong else 1)
            row = self.rows[on]
            # What the edit page does for pairing (transaction_views.transaction_edit), without the rest of the page.
            row.refresh_from_db(fields=["amount_minor"])
            before = transfer_matching_key(row)
            Transaction.objects.filter(pk=row.pk).update(amount_minor=amount)
            refresh_transfer_pairs(self.people[person], transaction_ids=[row.pk], previous_keys=[before])
            rule.settle()
        elif what in ("narrow", "widen"):
            rule.narrow = what == "narrow"
            set_transfer_window_days(self.people[person], 0 if rule.narrow else 5)
            rule.settle()
        elif what == "refresh":
            refresh_transfer_pairs(self.people[person])
            rule.settle()
        else:
            self._click(what, on, person, rule)

    def _click(self, what, on, person, rule):
        stored = self.stored()
        allowed = what != "restore" or not (
            rule.narrow or set(on) & rule.mistyped
            or any(p != on and set(p) & set(on) and pair.is_active_exclusion for p, pair in stored.items())
        )
        try:
            request = self.request.post("/", {"action": what, "pair_id": stored[on].pk})
            request.user = self.people[person].user
            transfer_review(request)
            assert allowed, "Restore was not refused"
        except Http404:
            assert not allowed, f"{what} was refused"
            return
        rule.decide(on)
        if what in ("confirm", "restore"):
            rule.confirm(on)
        else:
            rule.decided[on] = what
            rule.holding.discard(on)

    def marked(self):
        return {p: pair.status for p, pair in self.stored().items() if pair.is_active_exclusion}

    def totals(self):
        """Income and spending as each member sees them."""
        return [(shown.income_minor, shown.spending_minor)
                for shown in map(income_and_spending_totals, self.people.values())]


def _check(ledger, rule, step, marked_before):
    stored = ledger.stored()
    marked = {p: pair.status for p, pair in stored.items() if pair.is_active_exclusion}
    assert {p for p, status in marked.items() if status == CONFIRMED} == rule.holding, "other pairs are confirmed"
    known = {p for p, status in marked.items() if status == AUTO and p in rule.by_app}
    assert known == rule.held_for_app, "other pairs of the app are marked"
    rule.learn(stored)
    rows = [name for pair in marked for name in pair]
    assert len(rows) == len(set(rows)), "a row is in two marked pairs"
    freed = rule.freed()
    for pair, decision in rule.decided.items():
        if decision == "undo":
            assert stored[pair].status == UNDONE and stored[pair].undone_at, "an Undo did not stand"
        elif decision == "dismiss":
            assert stored[pair].status == DISMISSED, "Not a transfer did not stand"
        elif pair not in rule.holding:
            assert stored[pair].status == UNDONE and not stored[pair].undone_at, "a confirmed pair does not wait"
    assert not [p for p, status in marked.items() if status == AUTO and set(p) & freed], "marked on a freed row"
    if step[0] in PAGE:
        assert set(marked) <= set(marked_before) | {step[1]}, "a click made another pair appear"


def _walk(ledger, starts=((),), *, leave_out=(), longest=None, kept=None, with_totals=False):
    """Every sequence of steps, shortest first: (first sequence to each state, what the state marks, results by step).

    `starts` are sequences to take first. With `longest`, sequences of more steps after the start are left out.
    With `kept`, a step that confirms or undoes another pair than those is taken and checked, but not continued.
    """
    fresh, rule = ledger.save(), Rule(ledger.pairs)
    rule.learn(ledger.stored())
    paths, length, marked, totals, results, failures = {}, {}, {}, {}, {}, []
    queue = deque()

    def reach(after, path, steps):
        state = (ledger.key(), after.key())
        if state not in paths:
            paths[state], length[state], marked[state] = path, steps, ledger.marked()
            if with_totals:
                totals[state] = ledger.totals()
            queue.append((state, ledger.save(), after))
        return state

    for start in starts:
        ledger.load(fresh)
        after = rule.copy()
        for step in start:
            before = ledger.marked()
            ledger.take(step, after)
            _check(ledger, after, step, before)
        reach(after, tuple(start), 0)
    while queue and len(failures) < 10:
        state, saved, rule = queue.popleft()
        if length[state] == longest or kept is not None and rule.kept() != kept:
            continue
        ledger.load(saved)
        for step in list(ledger.steps(rule, leave_out)):
            after = rule.copy()
            try:
                with transaction.atomic():
                    ledger.take(step, after)
                    _check(ledger, after, step, marked[state])
                    results[state, step] = reach(after, (*paths[state], step), length[state] + 1)
                    transaction.set_rollback(True)  # the next step starts from the same state
            except AssertionError as exc:
                failures.append(f"{str(exc).splitlines()[0]}: {(*paths[state], step)}")
    assert not failures, "\n".join(failures)
    return paths, marked, totals, results, [state for state in paths if not length[state]]


def _sequences(starts, results, steps):
    """How many sequences of up to that many steps the walk covers."""
    after = {}
    for (state, _step), reached in results.items():
        after.setdefault(state, []).append(reached)
    ends = Counter(starts)
    total = 0
    for _step in range(steps):
        reached = Counter()
        for state, count in ends.items():
            for result in after.get(state, ()):
                reached[result] += count
        ends = reached
        total += ends.total()
    return total


def _check_pairs_of_steps(paths, marked, totals, results, *, same=False):
    """What the rule says about steps in a row, read from the results of the walk.

    A typo and its correction lose no marked pair. With `same` they also add none, and no total differs. Elsewhere one
    more pair can be marked: two rows that were only suggested can become each other's only match meanwhile.
    """
    wrong = []

    def after(state, *steps):
        for step in steps:
            state = results.get((state, step))
        return state

    by_owner, by_member = ("refresh", None, OWNER), ("refresh", None, MEMBER)
    for state, path in paths.items():
        settled, other_order = after(state, by_owner, by_member), after(state, by_member, by_owner)
        if settled is None or other_order is None:
            continue  # at the end of the longest sequences
        if any(again not in (None, settled) for again in (after(settled, by_owner), after(settled, by_member))):
            wrong.append(f"refreshing again changes something: {path}")
        if marked[settled] != marked[other_order]:
            wrong.append(f"the order of the members' refreshes matters: {path}")
        for name in TYPO:
            for person in (OWNER, MEMBER):
                corrected = after(settled, ("mistype", name, person), ("correct", name, person))
                if corrected is not None and not marked[settled].items() <= marked[corrected].items():
                    wrong.append(f"a typo in {name} and its correction lose a pair: {path}")
                elif corrected is not None and same and (marked[settled], totals[settled]) != (
                    marked[corrected], totals[corrected]
                ):
                    wrong.append(f"a typo in {name} and its correction change the pairs or totals: {path}")
    assert not wrong, "\n".join(wrong[:10])


# a is the row the money left, b the row where it arrived. x and y are rows of the same amount.
TWO_PAIRS = (("a", "b"), ("b", "y"))
THREE_PAIRS = (("a", "x"), ("a", "b"), ("b", "y"))
WORLDS = {
    # The owner sees both pairs, the member only the shared row.
    "one member sees all": ({"a": (OWNER, -1, 10), "b": ("joint", 1, 12), "y": (OWNER, -1, 11)}, TWO_PAIRS),
    # Each member sees one pair, and nothing of the other than the shared row.
    "each member sees one pair": ({"a": (OWNER, -1, 10), "b": ("joint", 1, 12), "y": (MEMBER, -1, 11)}, TWO_PAIRS),
    # Three pairs in a row; both members see the middle one.
    "three pairs": ({"a": ("joint", -1, 10), "b": ("joint", 1, 12), "x": (OWNER, 1, 11), "y": (MEMBER, -1, 13)},
                    THREE_PAIRS),
}


DEEP = os.environ.get("HYPOTHESIS_PROFILE") == "deep"
only_or_marks = pytest.mark.parametrize("wording", [False, True], ids=["only suggestions", "the app marks pairs itself"])


def _go(world, wording, starts=((),), *, same=False, size=None, **limits):
    rows, pairs = WORLDS[world]
    ledger = Ledger(rows, pairs, wording=wording)
    paths, marked, totals, results, first = _walk(ledger, starts, with_totals=same, **limits)
    _check_pairs_of_steps(paths, marked, totals, results, same=same)
    steps = limits.get("longest") or 10
    print(f"{world}, {wording=}, {limits}: {len(paths)} states, {len(results)} steps; "
          f"{_sequences(first, results, steps):,} sequences of up to {steps} steps")
    assert size in (None, (len(paths), len(results))), (
        f"{len(paths)} states and {len(results)} steps instead of {size}. If the rule changed, see `PARTS`")


# The walk over all sequences of any length, in four parts by the pairs that a member confirmed or undid. Such a pair stays
# one, so a sequence passes through the parts in one direction. Each part starts with a sequence that leads into it, and
# from there reaches every state in which another part ends. A part cannot see that itself, hence its number of states,
# with those where it leaves, and of steps. When a change of the rule changes a number, walk the whole once more with
# kept=None: its states and steps must be the ones of the four parts together. The deep profile always walks the whole.
CONFIRM_AB, UNDO_AB = ("confirm", ("a", "b"), OWNER), ("undo", ("a", "b"), OWNER)
A_WRONG, REFRESH = ("mistype", "a", OWNER), ("refresh", None, MEMBER)
SEES_ALL, SEES_ONE = list(WORLDS)[:2]
PARTS = {
    (SEES_ALL, False): (
        ((), (56, 250)),
        ((CONFIRM_AB,), (48, 259)),
        ((A_WRONG, ("confirm", ("b", "y"), OWNER)), (48, 259)),
        ((CONFIRM_AB, A_WRONG, ("confirm", ("b", "y"), OWNER)), (42, 254)),
    ),
    (SEES_ALL, True): (
        ((), (69, 311)),
        ((CONFIRM_AB,), (61, 331)),
        ((A_WRONG, ("undo", ("b", "y"), OWNER)), (61, 331)),
        ((CONFIRM_AB, A_WRONG, ("undo", ("b", "y"), OWNER)), (42, 254)),
    ),
    (SEES_ONE, False): (
        ((), (59, 265)),
        ((CONFIRM_AB,), (51, 276)),
        ((A_WRONG, REFRESH, ("confirm", ("b", "y"), MEMBER)), (51, 276)),
        ((CONFIRM_AB, A_WRONG, REFRESH, ("confirm", ("b", "y"), MEMBER)), (42, 254)),
    ),
    (SEES_ONE, True): (
        ((), (21, 85)),
        ((UNDO_AB,), (66, 355)),
        ((A_WRONG, REFRESH, ("undo", ("b", "y"), MEMBER)), (66, 355)),
        ((UNDO_AB, REFRESH, ("confirm", ("b", "y"), MEMBER)), (42, 254)),
    ),
}


@only_or_marks
@pytest.mark.parametrize("world", [SEES_ALL, SEES_ONE])
@pytest.mark.parametrize("part", [None] if DEEP else range(4), ids=lambda part: "whole" if part is None else f"part {part + 1}")
def test_every_sequence_of_any_length_ends_where_the_rule_says(world, wording, part):
    """All steps but the match window, and a shared row edited by the owner only; under the deep profile those too."""
    if part is None:
        _go(world, wording)
    else:
        start, size = PARTS[world, wording][part]
        kept = {on for what, on, _person in start if what in PAGE}
        _go(world, wording, [start], kept=kept, size=size, leave_out=(*WINDOW, EITHER_MEMBER))


@only_or_marks
@pytest.mark.parametrize("world", list(WORLDS)[:2])
def test_every_short_sequence_with_the_match_window_ends_where_the_rule_says(world, wording):
    """In one walk: divided by the first step, it would miss a typo and its correction that end at the limit."""
    _go(world, wording, longest=4)


def _decide(order):
    """Steps that confirm the three pairs one after the other, each while the others cannot hold, and correct all rows."""
    steps, wrong = [], set()
    for pair in order:
        for name in "abxy":
            if (name in pair) == (name in wrong):
                steps.append(("correct" if name in wrong else "mistype", name, MEMBER if name == "y" else OWNER))
                wrong ^= {name}
        person = MEMBER if "y" in pair else OWNER
        steps += [("refresh", None, person), ("confirm", pair, person)]
    return (*steps, *(("correct", name, MEMBER if name == "y" else OWNER) for name in sorted(wrong)))


@pytest.mark.parametrize("confirmed_first", [None] if DEEP else THREE_PAIRS, ids=lambda pair: "-".join(pair or ["whole"]))
@pytest.mark.parametrize("steps", ["typos", "typos, Undo and Restore"])
def test_every_sequence_after_three_decisions_ends_where_the_rule_says(steps, confirmed_first):
    """Three pairs want two rows. From each order in which they were confirmed: one walk for the two orders with the same first
    pair, under the deep profile one for all.

    Typos and corrections in all rows: every sequence of any length. With Undo and Restore, and what the app then
    suggests: up to three steps. Left out here and taken under the deep profile: more of those steps, the match window,
    and a shared row edited by the other member.
    """
    starts = [_decide(order) for order in permutations(THREE_PAIRS) if confirmed_first in (None, order[0])]
    if DEEP:
        _go("three pairs", False, starts, longest=None if steps == "typos" else 5,
            leave_out=PAGE if steps == "typos" else ())
    elif steps == "typos":
        _go("three pairs", False, starts, leave_out=(*PAGE, *WINDOW, EITHER_MEMBER))
    else:
        _go("three pairs", False, starts, leave_out=(*WINDOW, EITHER_MEMBER), longest=3)


@pytest.mark.parametrize("steps", ["typos and windows", "clicks too"])
def test_every_sequence_with_a_pair_of_the_app_beside_two_confirmed_ones(steps):
    """a-b was confirmed, then b-y, and the app marked a-x while b was mistyped. All four rows are in a pair.

    Typos, corrections and window changes: every sequence of any length, and a typo with its correction gives the same
    pairs and the same totals. With clicks: up to three steps, five under the deep profile.
    """
    both = [
        ("mistype", "x", OWNER), ("mistype", "y", MEMBER), ("refresh", None, OWNER), ("confirm", ("a", "b"), OWNER),
        ("mistype", "a", OWNER), ("correct", "y", MEMBER), ("refresh", None, MEMBER), ("confirm", ("b", "y"), MEMBER),
        ("mistype", "b", OWNER), ("correct", "a", OWNER), ("correct", "x", OWNER), ("correct", "b", OWNER),
    ]
    if steps == "typos and windows":
        _go("three pairs", "x", [both], same=True, leave_out=PAGE if DEEP else (*PAGE, EITHER_MEMBER))
    else:
        _go("three pairs", "x", [both], leave_out=() if DEEP else (*WINDOW, EITHER_MEMBER), longest=5 if DEEP else 3)
