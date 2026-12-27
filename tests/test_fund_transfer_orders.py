"""Every order of marks, undos and room on two payments of one bill, with a daily pass after each step (#1111).

A fund of 1,200.00 recorded payment A for its bill, then payment B posts. The
steps: mark either as half of a transfer, as the app or as a member, unmark it,
undo the draw-down by hand, let another fund take all the room, give it back.
What must hold after a pass is worked out here from those facts alone.

Orders that lead to the same stored rows go on the same way, so each state is
looked at once, and an order is counted for each way that leads to it. The
suite takes every order of three more steps once A is marked. All orders of up
to six steps, for all amounts, take minutes:
FUND_ORDERS=6 python -m pytest tests/test_fund_transfer_orders.py -s
FUND_ORDERS_MERGED=0 looks at every order by itself. Synthetic data only.
"""

import os
import time
from collections import namedtuple

import pytest
from django.core.exceptions import ValidationError

from finance import fund_draw_downs
from finance.fund_services import account_position, assign_to_fund, release_from_fund, undo_draw_down
from finance.funds import assigned_minor
from finance.models import FundEntry, TransferPair
from tests.test_fund_transfer_back import BILL, DUE, NEXT_DUE, TODAY, Paid
from tests.test_sinking_funds import make_fund, make_transaction

# The number of steps for all orders; without it, the suite's part.
DEPTH = int(os.environ.get("FUND_ORDERS", "0"))
MERGED = os.environ.get("FUND_ORDERS_MERGED", "1") == "1"
MARKED = ("auto_marked", "confirmed")
# The app's mark and a member's are read by one rule, so the suite's part takes one of them.
MARKS = MARKED if DEPTH else MARKED[1:]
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
        self.passes = 0
        self.daily_pass()

    # -- the steps --

    def steps(self):
        """The steps that change something now. A lazy run may also take one without a pass after it."""
        state = self.state()
        found = []
        for name in self.payments:
            marked = dict(state.marks)[name] in MARKED
            found += [("unmark", name)] if marked else [("mark", name, status) for status in MARKS]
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
                         row.amount_minor) for row in entries if row.kind == "draw_down" and row.transaction_id),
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

    def rows(self):
        return (list(FundEntry.objects.order_by("pk").values()), list(TransferPair.objects.values_list("pk", "status")),
                self.passed)

    def put_rows(self, rows):
        """Go back to a state by its own stored rows."""
        entries, pairs, self.passed = rows
        FundEntry.objects.all().delete()
        FundEntry.objects.bulk_create(FundEntry(**values) for values in entries)
        for pk, status in pairs:
            TransferPair.objects.filter(pk=pk).update(status=status)

    def go(self, depth):
        """Take every step from every state, level by level, and count the orders that lead there."""
        level = [(self.state(), (), 1, self.rows())]
        self.orders = 0
        self.states = {level[0][0]}
        after = {}
        for _step in range(depth):
            reached = {}
            for state, order, ways, rows in level:
                if state not in after or not MERGED:
                    after[state] = self.follow(order, rows)
                for number, (new, step, new_rows) in enumerate(after[state]):
                    key = new if MERGED else (new, *order, step, number)
                    known = reached.get(key)
                    reached[key] = (new, (*order, step), ways + (known[2] if known else 0), new_rows)
                    self.orders += ways
            level = list(reached.values())
            self.states |= {state for state, *_rest in level}

    def follow(self, order, rows):
        self.put_rows(rows)
        found = []
        for step in self.steps():
            self.put_rows(rows)
            try:
                taken = self.take(step)
            except AssertionError as exc:
                raise AssertionError(f"{exc}\nAmounts {self.amounts}, order: {[*order, step]}") from exc
            if taken:
                found.append((self.state(), step, self.rows()))
        return found


@pytest.fixture
def loud(monkeypatch):
    """A pass logs a fund's failure and goes on; here it must not hide one."""
    def fail(message, *args):
        raise RuntimeError(message % args)
    monkeypatch.setattr(fund_draw_downs.logger, "error", fail)


@pytest.mark.django_db
@pytest.mark.parametrize(("amounts", "lazy"), [(amounts, lazy) for lazy in (False, True) for amounts in AMOUNTS]
                         if DEPTH else [((115_000, 120_000), False)])
def test_every_order(amounts, lazy, loud):
    """Lazy orders may also leave out the pass after a step, as when a member takes several steps in one day."""
    orders = Orders(*amounts, lazy=lazy)
    began = time.monotonic()
    if not DEPTH:
        orders.take(("mark", "A", "confirmed", False))
    orders.go(DEPTH or 3)
    assert orders.orders > 20
    print(f"\nORDERS {amounts} lazy={lazy} merged={MERGED} up to {DEPTH} steps: {orders.orders} orders, "
          f"{len(orders.states)} states, {orders.passes} passes, {time.monotonic() - began:.0f} s")
