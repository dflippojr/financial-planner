"""Every order of marks, undos and room on two payments of one bill, with a daily pass after each step (#1111).

A fund of 1,200.00 recorded payment A for its bill, then payment B posts. The
steps: mark either as half of a transfer, as the app or as a member, unmark it,
undo the draw-down by hand, let another fund take all the room, give it back.
What must hold after a pass is worked out here from those facts alone.

Orders that lead to the same stored rows go on the same way, so each state is
looked at once and the orders are counted as the ways through the states. The
suite takes the orders that start with the steps below; for all of them, and
for a run without merging, set FUND_ORDERS, for example
FUND_ORDERS=6 python -m pytest tests/test_fund_transfer_orders.py -s
FUND_ORDERS_MERGED=0 FUND_ORDERS=4 python -m pytest tests/test_fund_transfer_orders.py -s
Synthetic data only.
"""

import os
import time
from collections import namedtuple
from functools import cache

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction

from finance import fund_draw_downs
from finance.fund_services import account_position, assign_to_fund, release_from_fund, undo_draw_down
from finance.funds import assigned_minor
from finance.models import FundEntry, TransferPair
from tests.test_fund_transfer_back import BILL, DUE, NEXT_DUE, TODAY, Paid
from tests.test_sinking_funds import make_fund, make_transaction

DEPTH = int(os.environ.get("FUND_ORDERS", "0"))
MERGED = os.environ.get("FUND_ORDERS_MERGED", "1") == "1"
MARKED = ("auto_marked", "confirmed")
# A's and B's amounts: the same, B less, B more, and more than the fund holds.
AMOUNTS = [(120_000, 120_000), (120_000, 115_000), (115_000, 120_000), (120_000, 130_000), (130_000, 110_000)]

# An entry as it is stored: which payment, counted, by whom undone, amount.
_Entry = namedtuple("_Entry", "payment live by_app by_hand amount")
_State = namedtuple("_State", "marks entries rests trip passed")


class Orders:
    """The fund and its two payments, the steps, and the state that decides how it goes on."""

    def __init__(self, first, second, *, lazy=False):
        self.world = Paid(payment=first)
        self.amounts = {"A": first, "B": second}
        self.lazy = lazy
        self.trip = make_fund(self.world.owner, self.world.savings, name="Synthetic Trip", target=500_000)
        later = make_transaction(self.world.owner, self.world.checking, on=TODAY, amount_minor=-second,
                                 description="SYNTHETIC CAR INSURANCE CO")
        self.payments = {"A": self.world.payment, "B": later}
        self.names = {txn.pk: name for name, txn in self.payments.items()}
        self.pairs = {}
        for name, txn in self.payments.items():
            half = make_transaction(self.world.owner, self.world.brokerage, on=TODAY, amount_minor=self.amounts[name],
                                    description="SYNTHETIC MONEY IN")
            self.pairs[name] = TransferPair.objects.create(
                leg_a=txn, leg_b=half, kind="transfer", confidence="high", reasons=[], status="undone")
        self.next = {}
        self.seen = {}
        self.passes = 0
        self.daily_pass()

    # -- the steps --

    def steps(self):
        """The steps that change something now. A lazy run may also take one without a pass after it."""
        state = self.state()
        found = []
        for name in self.payments:
            marked = dict(state.marks)[name] in MARKED
            found += [("unmark", name)] if marked else [("mark", name, status) for status in MARKED]
        if any(entry.live for entry in state.entries):
            found.append(("undo by hand",))
        if self.position().unassigned_minor > 0:
            found.append(("take the room",))
        if state.trip:
            found.append(("give room",))
        return [(*step, later) for step in found for later in ((False, True) if self.lazy else (False,))]

    def take(self, step):
        """Take one step, with the pass after it; False when the app refuses it."""
        *step, without_pass = step
        shortfall = self.position().shortfall_minor
        match step:
            case ["mark", name, status]:
                TransferPair.objects.filter(pk=self.pairs[name].pk).update(status=status)
            case ["unmark", name]:
                TransferPair.objects.filter(pk=self.pairs[name].pk).update(status="undone")
            case ["undo by hand"]:
                try:
                    undo_draw_down(self.world.owner, self.live())
                except ValidationError:
                    return False
            case ["take the room"]:
                assign_to_fund(self.world.owner, self.trip, self.position().unassigned_minor, today=TODAY)
            case ["give room"]:
                release_from_fund(self.world.owner, self.trip, assigned_minor(self.trip), today=TODAY)
        if not without_pass:
            self.daily_pass()
            self.check(shortfall)
        self.passed = not without_pass
        return True

    passed = True

    def daily_pass(self):
        self.passes += 1
        self.world.daily_pass()

    # -- what is stored --

    def position(self):
        return account_position(self.world.savings, today=TODAY)

    def live(self):
        return FundEntry.objects.filter(goal=self.world.fund, kind="draw_down", undone_at=None).first()

    def state(self):
        entries = FundEntry.objects.filter(goal=self.world.fund).order_by("pk")
        return _State(
            tuple((name, TransferPair.objects.get(pk=pair.pk).status) for name, pair in self.pairs.items()),
            tuple(_Entry(self.names[row.transaction_id], row.undone_at is None, row.by_app, row.undone_by_id is not None,
                         row.amount_minor) for row in entries if row.kind == "draw_down"),
            tuple(row.amount_minor for row in entries if row.kind == "release"),
            assigned_minor(self.trip),
            self.passed,
        )

    # -- what must hold after a pass --

    def check(self, shortfall_before):
        state, position = self.state(), self.position()
        held, due = self.world.held, self.world.due
        marked = {name for name, status in state.marks if status in MARKED}
        by_hand = {entry.payment for entry in state.entries if entry.by_hand}
        recorded = [entry.payment for entry in state.entries]
        paying = [name for name in recorded if name not in marked | by_hand]
        # 1. Paid exactly when a payment that counts was recorded for the date and not undone by hand; and once.
        assert due == (NEXT_DUE if paying else DUE), "the due date"
        assert set(self.payments) - marked <= set(recorded) or paying, "a payment that counts was not recorded"
        assert sum(entry.live for entry in state.entries) <= 1
        # 2. Never below zero, never more than the account has, and no pass takes from a shortfall's account.
        assert 0 <= held <= max(position.balance_minor, 0), "what the fund holds"
        assert position.shortfall_minor <= shortfall_before == 0, "the shortfall"
        # The fund's money: its 1,200.00, less what had no room, less what the payment took of it.
        pot = BILL + sum(state.rests)
        live = next((entry for entry in state.entries if entry.live), None)
        assert held == pot + (live.amount if live else 0), "the fund's money"
        # 3. A second pass changes nothing.
        self.daily_pass()
        assert (self.state(), self.world.held, self.world.due) == (state, held, due), "a second pass"
        # 4. No mark and room again: as if nothing had been marked. Then A pays, and B only when A was undone by hand.
        if not marked and not state.trip:
            payer = next((name for name in ("A", "B") if name not in by_hand), None)
            assert held == pot - (min(self.amounts[payer], pot) if payer else 0), "the amount without marks"

    # -- all orders --

    def walk(self, depth, order=()):
        state = self.state()
        if depth == 0 or (MERGED and self.seen.get(state, 0) >= depth):
            return
        self.seen[state] = depth
        ways = self.next[state] = {}
        for step in self.steps():
            with transaction.atomic():
                try:
                    taken = self.take(step)
                except AssertionError as exc:
                    raise AssertionError(f"{exc}\nAmounts {self.amounts}, order: {[*order, step]}") from exc
                if taken:
                    ways[step] = self.state()
                    self.walk(depth - 1, (*order, step))
                transaction.set_rollback(True)
            self.passed = state.passed

    def count(self, state, depth):
        """How many orders of exactly `depth` steps lead on from a state."""
        @cache
        def ways(state, depth):
            return 1 if depth == 0 else sum(ways(after, depth - 1) for after in self.next.get(state, {}).values())
        return ways(state, depth)


@pytest.fixture
def loud(monkeypatch):
    """A pass logs a fund's failure and goes on; here it must not hide one."""
    def fail(message, *args):
        raise RuntimeError(message % args)
    monkeypatch.setattr(fund_draw_downs.logger, "error", fail)


@pytest.mark.django_db
@pytest.mark.parametrize("lazy", [False, True])
@pytest.mark.parametrize("amounts", AMOUNTS)
@pytest.mark.skipif(not DEPTH, reason="all orders take minutes; set FUND_ORDERS to the number of steps")
def test_every_order(amounts, lazy, loud):
    orders = Orders(*amounts, lazy=lazy)
    began, start = time.monotonic(), orders.state()
    orders.walk(DEPTH)
    total = sum(orders.count(start, depth) for depth in range(1, DEPTH + 1)) if MERGED else 0
    print(f"\nORDERS {amounts} lazy={lazy} merged={MERGED} up to {DEPTH} steps: {total} orders, "
          f"{len(orders.seen)} states, {orders.passes} passes, {time.monotonic() - began:.0f} s")
