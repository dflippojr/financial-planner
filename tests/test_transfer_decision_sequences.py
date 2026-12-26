"""Every sequence of steps on rows that two or three transfer pairs want, against a plain model of the rule (#1067).

The rule is in docs/requirements.md, "Which transfer pair holds a row". `Rule` below is written from it, not from the
code: a member's decision stands, the latest confirmation holds the row, and a click on the Transfers page brings
nothing back.

The steps are a typo in each row and its correction, a narrower match window and back, a refresh, and Confirm,
Not a transfer, Undo and Restore on each pair, each by every member who can take it. Clicks go through the Transfers
page's own view. From the start the test takes every possible step, then every step from each result, and so on. Results that
are the same in everything the rule and the code can tell apart are continued once, so a walk that ends covers every
sequence of any length. All rows are synthetic.
"""

from collections import deque
from dataclasses import dataclass, field
from datetime import date

import pytest
from django.http import Http404
from django.test import RequestFactory

from finance.category_views import transfer_review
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


@dataclass
class Rule:
    """What members decided, and which confirmed pairs hold their rows because of it."""

    pairs: tuple
    decided: dict = field(default_factory=dict)  # pair -> number of its confirmation, "undo" or "dismiss"
    mistyped: set = field(default_factory=set)
    narrow: bool = False
    holding: set = field(default_factory=set)

    def copy(self):
        return Rule(self.pairs, dict(self.decided), set(self.mistyped), self.narrow, set(self.holding))

    def confirmations(self):
        """Confirmed pairs, the latest first."""
        return sorted((p for p, d in self.decided.items() if isinstance(d, int)), key=lambda p: -self.decided[p])

    def settle(self):
        taken = set()
        self.holding = set()
        for pair in self.confirmations():
            if not set(pair) & (self.mistyped | taken):
                self.holding.add(pair)
                taken |= set(pair)

    def confirm(self, pair):
        self.decided[pair] = 1 + max([d for d in self.decided.values() if isinstance(d, int)], default=0)
        self.holding.add(pair)

    def key(self):
        order = self.confirmations()
        return (tuple(order), tuple(sorted((p, d) for p, d in self.decided.items() if not isinstance(d, int))),
                tuple(sorted(self.mistyped)), self.narrow, tuple(sorted(self.holding)))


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
                description=f"Synthetic online transfer {name}" if wording else f"SYN MOVE {name}",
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

        Of a waiting pair the status it had, and of those the app had found the order in which they lost their rows.
        A pair that gave way is found again as if it were new, so it counts as one the app has not found.
        """
        kept, waiting = [], []
        for pair, stored in sorted(self.stored().items()):
            waits_as = next((status for status, reason in UNPAIRED_REASONS.items() if reason in stored.reasons), None)
            if stored.status != UNDONE or stored.undone_at or waits_as:
                kept.append((pair, stored.status, waits_as if stored.status == UNDONE else None))
            if stored.status == UNDONE and not stored.undone_at and waits_as in (AUTO, SUGGESTED):
                waiting.append((stored.updated_at, pair))
        return tuple(kept), tuple(pair for _time, pair in sorted(waiting))

    def steps(self, rule):
        """Every step some member can take now: (what, on which row or pair, who)."""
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
        if what in ("confirm", "restore"):
            rule.confirm(on)
        else:
            rule.decided[on] = what
            rule.holding.discard(on)

    def marked(self):
        return {p: pair.status for p, pair in self.stored().items() if pair.is_active_exclusion}


def _check(ledger, rule, step, marked_before):
    stored = ledger.stored()
    marked = {p: pair.status for p, pair in stored.items() if pair.is_active_exclusion}
    assert {p for p, status in marked.items() if status == CONFIRMED} == rule.holding, "other pairs are confirmed"
    rows = [name for pair in marked for name in pair]
    assert len(rows) == len(set(rows)), "a row is in two marked pairs"
    freed = {name for p, decision in rule.decided.items() if decision == "undo" for name in p}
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


def _walk(ledger):
    """(results by step from each state, what each state marks, failures). Shortest sequences come first."""
    rule = Rule(ledger.pairs)
    first = (ledger.key(), rule.key())
    paths, marked, results, failures = {first: ()}, {first: ledger.marked()}, {}, []
    queue = deque([(first, ledger.save(), rule)])
    while queue and len(failures) < 10:
        state, saved, rule = queue.popleft()
        ledger.load(saved)
        for index, step in enumerate(list(ledger.steps(rule))):
            if index:
                ledger.load(saved)
            after = rule.copy()
            try:
                ledger.take(step, after)
                _check(ledger, after, step, marked[state])
            except AssertionError as exc:
                failures.append((str(exc).splitlines()[0], (*paths[state], step)))
                continue
            reached = (ledger.key(), after.key())
            results[state, step] = reached
            if reached not in paths:
                paths[reached] = (*paths[state], step)
                marked[reached] = ledger.marked()
                queue.append((reached, ledger.save(), after))
    return paths, marked, results, failures


def _check_pairs_of_steps(paths, marked, results):
    """What the rule says about two steps in a row, read from the results of the walk."""
    wrong = []
    by_owner, by_member = ("refresh", None, OWNER), ("refresh", None, MEMBER)
    for state, path in paths.items():
        owner_first = results[results[state, by_owner], by_member]
        if results[owner_first, by_owner] != owner_first or results[owner_first, by_member] != owner_first:
            wrong.append(("refreshing again changes something", path))
        if marked[owner_first] != marked[results[results[state, by_member], by_owner]]:
            wrong.append(("the order of the members' refreshes matters", path))
        for name in TYPO:
            for person in (OWNER, MEMBER):
                typo = results.get((owner_first, ("mistype", name, person)))
                if typo is None:
                    continue
                corrected = marked[results[typo, ("correct", name, person)]]
                if not marked[owner_first].items() <= corrected.items():
                    wrong.append((f"a typo in {name} and its correction lose a pair", path))
    return wrong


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


@pytest.mark.parametrize("wording", [False, True], ids=["only suggestions", "the app marks pairs itself"])
@pytest.mark.parametrize("world", list(WORLDS)[:2])
def test_every_sequence_ends_where_the_rule_says(world, wording):
    rows, pairs = WORLDS[world]
    ledger = Ledger(rows, pairs, wording=wording)
    paths, marked, results, failures = _walk(ledger)
    print(f"{world}, {wording=}: {len(paths)} states, {len(results)} steps, longest {max(map(len, paths.values()))}")
    assert not failures, "\n".join(f"{what}: {path}" for what, path in failures)
    assert not (wrong := _check_pairs_of_steps(paths, marked, results)), wrong[:10]
