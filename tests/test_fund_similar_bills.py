"""Funds for bills that look alike, and payments wrongly marked as half of a transfer (#1111).

One rule: after marks are set and taken away again, the funds stand as if those
marks had never been, as far as the room in the account allows. The last test
goes through every order of steps and compares each end without marks with the
same steps without the marks. What it can't hold for, a third payment, has its
own tests. All data is synthetic.
"""

import os
import time
from collections import Counter
from datetime import date

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from finance import fund_draw_downs
from finance.fund_draw_downs import apply_fund_draw_downs
from finance.fund_services import (
    account_position,
    assign_to_fund,
    evaluate_fund_alerts,
    free_payment,
    fund_history,
    release_from_fund,
    undo_draw_down,
)
from finance.funds import assigned_minor, fund_due_date, held_up_draw_downs
from finance.models import Account, Alert, AuditEvent, FundEntry, Transaction, TransferPair
from tests.test_sinking_funds import (
    add_balance,
    link_item,
    make_account,
    make_fund,
    make_household,
    make_item,
    make_person,
    make_transaction,
    signed_in,
)

# All three bills are still shown when unpaid.
TODAY = date(2026, 12, 16)
# (amount, day in December) of each bill, and of the payments A, B and C.
TWO_BILLS = ((120_000, 10), (115_000, 12))
THREE_BILLS = (*TWO_BILLS, (110_000, 14))
TWO = ((120_000, 10), (118_000, 11))
# A leaves 50.00 in the fund that B emptied, so it needs room to have its date back.
NEEDS_ROOM = ((115_000, 10), (119_000, 10))
THREE = (*TWO, (116_000, 12))
# B fits the first two bills only, C the last two.
CHAIN = ((120_000, 10), (143_000, 11), (113_000, 12))


class Bills:
    """A fund for each bill, private (p) or the household's (h), and payments that post when told.

    `hidden` puts the other half of every transfer into the owner's private
    account, so the household's funds do not see the mark.
    """

    def __init__(self, bills, payments, *, scopes="ppp", backwards=False, hidden=False, name="owner"):
        self.owner = make_person(name)
        self.household = make_household(self.owner)
        shared = {"p": None, "h": self.household}
        checking = make_account(self.owner, name="Synthetic Checking", household=self.household,
                                account_type=Account.Type.CHECKING)
        other = make_account(self.owner, name="Synthetic Second", household=None if hidden else self.household)
        self.accounts, self.trips, self.funds = {}, {}, {}
        for scope in sorted(set(scopes[:len(bills)])):
            account = self.accounts[scope] = make_account(self.owner, household=shared[scope])
            add_balance(account, 500_000, on=date(2026, 11, 5))
            self.trips[scope] = make_fund(self.owner, account, name="Synthetic Trip", target=900_000,
                                          household=shared[scope])
        for number, (amount, day) in sorted(enumerate(bills, 1), reverse=backwards):
            scope, due = scopes[number - 1], date(2026, 12, day)
            fund = make_fund(self.owner, self.accounts[scope], name=f"Synthetic Car {number}", target=amount,
                             target_date=due, household=shared[scope])
            item = make_item(self.owner, amount=amount, start=due, household=shared[scope])
            link_item(fund, item, linked_on=date(2026, 11, 1))
            assign_to_fund(self.owner, fund, amount, today=date(2026, 11, 5))
            self.funds[number] = fund
        self.bills, self.payments, self.pairs = bills, {}, {}
        for name, (amount, day) in zip("ABC", payments, strict=False):
            on = date(2026, 12, day)
            self.payments[name] = make_transaction(self.owner, checking, on=on, amount_minor=-amount,
                                                   description="SYNTHETIC CAR INSURANCE CO")
            half = make_transaction(self.owner, other, on=on, amount_minor=amount, description="SYNTHETIC MONEY IN")
            self.pairs[name] = TransferPair.objects.create(
                leg_a=self.payments[name], leg_b=half, kind="transfer", confidence="high", reasons=[], status="undone")
        self.names = {txn.pk: name for name, txn in self.payments.items()}
        self.posted, self.marks = "", {}
        self._write()

    def _write(self):
        for name, txn in self.payments.items():
            posted = name in self.posted
            Transaction.objects.filter(pk=txn.pk).update(
                status="active" if posted else "archived", archived_at=None if posted else timezone.now())
            TransferPair.objects.filter(pk=self.pairs[name].pk).update(status=self.marks.get(name, "undone"))

    # -- steps, each with the daily pass after it --

    def take(self, *steps):
        """'+A' A posts, 'mA' a member marks it, 'aA' the app does, 'uA' the mark goes, 'hA' its draw-down is
        undone by hand, 'take' and 'give' all the room; False when the app refuses or there is nothing to do."""
        for step in steps:
            what, name = step[0], step[1:]
            if what == "+":
                self.posted += name
                self._write()
            elif what in "ma" and step != "take":
                self.marks = self.marks | {name: "confirmed" if what == "m" else "auto_marked"}
                self._write()
            elif what == "u":
                self.marks = {other: mark for other, mark in self.marks.items() if other != name}
                self._write()
            elif what == "h":
                try:
                    undo_draw_down(self.owner, self.live(name))
                except ValidationError:
                    return False
            else:
                self._room(take=step == "take")
            self.daily_pass()
        return True

    def _room(self, *, take):
        for scope, trip in self.trips.items():
            amount = account_position(self.accounts[scope], today=TODAY).unassigned_minor if take else assigned_minor(trip)
            if amount > 0:
                (assign_to_fund if take else release_from_fund)(self.owner, trip, amount, today=TODAY)

    def daily_pass(self):
        apply_fund_draw_downs(today=TODAY)

    # -- what there is now --

    def live(self, name):
        return FundEntry.objects.filter(transaction=self.payments[name], undone_at=None).first()

    def bill(self, number):
        """(who pays it, what its fund holds, whether it counts as paid)"""
        fund = self.funds[number]
        entry = FundEntry.objects.filter(goal=fund, kind="draw_down", undone_at=None).first()
        return (self.names[entry.transaction_id] if entry else None, assigned_minor(fund),
                fund_due_date(fund, TODAY).year == 2027)

    @property
    def now(self):
        return [self.bill(number) for number in self.funds_in_order]

    @property
    def funds_in_order(self):
        return sorted(self.funds)

    def page(self, number):
        response = signed_in(self.owner).get(reverse("savings-goal-fund", args=[self.funds[number].pk]))
        return response.content.decode()


# -- what the search can't hold for: a third payment --


def _chain():
    """A paid bill 1 and was wrongly marked; B took bill 1, C took bill 2; then the mark goes."""
    world = Bills(THREE_BILLS, CHAIN)
    world.take("+A", "mA", "+B", "+C", "uA")
    return world


def test_with_a_third_payment_one_bill_can_stay_unpaid(db):
    """Present behaviour, written down in docs/requirements.md: without the mark, B pays bill 2 and C bill 3."""
    never = Bills(THREE_BILLS, CHAIN, name="never")
    never.take("+A", "+B", "+C")
    assert never.now == [("A", 0, True), ("B", 0, True), ("C", 0, True)]
    FundEntry.objects.all().delete()
    world = _chain()
    assert world.now == [("A", 0, True), ("C", 2_000, True), (None, 110_000, False)]
    world.daily_pass()
    assert world.now == [("A", 0, True), ("C", 2_000, True), (None, 110_000, False)]


def test_by_hand_every_bill_gets_its_payment(db):
    """The way out: undo the wrong payment, let the next pass pay its bill, then free it for the other one."""
    world = _chain()
    wrong = world.live("C")
    client = signed_in(world.owner)

    def press(name):
        return client.post(reverse(name, args=[world.funds[2].pk, wrong.pk]), follow=True).content.decode()

    # Not before another payment has the date: C would take bill 2 again.
    press("savings-goal-fund-undo")
    assert "Use for another bill" not in world.page(2)
    assert "first another payment has to pay this due date" in press("savings-goal-fund-free-payment")
    world.daily_pass()
    # An undo keeps the payment from every bill, so bill 3 waits for the member's word.
    assert world.now == [("A", 0, True), ("B", 0, True), (None, 110_000, False)]
    assert "Use for another bill" in world.page(2)
    assert "That payment can pay another bill" in press("savings-goal-fund-free-payment")
    for _pass in range(2):
        world.daily_pass()
        assert world.now == [("A", 0, True), ("B", 0, True), ("C", 0, True)]
    assert "Use for another bill" not in world.page(2)
    event = AuditEvent.objects.get(metadata__operation="fund_payment_freed")
    assert (event.actor, event.metadata["transaction_id"]) == (world.owner, world.payments["C"].pk)


def test_only_a_payment_that_a_member_undid_can_be_freed(db):
    world = _chain()
    for name in "AC":
        with pytest.raises(ValidationError):
            free_payment(world.owner, world.live(name))
    with pytest.raises(PermissionDenied):
        free_payment(make_person("stranger"), world.live("C"))


def test_an_undone_import_is_not_a_payment_to_free(db):
    """Its draw-down ends when a new copy pays the date. No member undid it, and there is no payment left."""
    world = Bills(TWO_BILLS[:1], ((120_000, 10), (120_000, 10)))
    world.take("+A")
    old = world.live("A")
    world.posted = ""
    world.take("+B")
    old.refresh_from_db()
    assert world.now == [("B", 0, True)] and old.undone_at is not None
    assert "Use for another bill" not in world.page(1)
    with pytest.raises(ValidationError):
        free_payment(world.owner, old)


# -- no room --


def test_a_payment_without_room_for_its_date_says_so_and_why(db):
    """A leaves 50.00 that B's draw-down took: without room for them B keeps the date, and the member sees it."""
    world = Bills(TWO_BILLS, NEEDS_ROOM)
    world.take("+A", "mA", "+B", "take")
    assert world.now == [("B", 1_000, True), (None, 115_000, False)]
    world.take("uA")
    assert world.now == [("B", 1_000, True), (None, 115_000, False)]
    (row,) = [row for row in fund_history(world.owner, world.funds[1]) if row.held_up]
    assert row.refusal.startswith("Undoing would put 40.00 USD back, more than Synthetic Cash Plus's unassigned balance")
    page = world.page(1)
    assert "The payment of 2026-12-10 counts again, but a later payment still has its due date" in page
    assert "It tries again every day." in page
    for _day in range(2):
        evaluate_fund_alerts(today=TODAY)
    (alert,) = Alert.objects.filter(dedupe_key__startswith="fund-date-back:")
    assert alert.title.endswith("the account has no room to give it its due date back")

    world.take("give")
    assert world.now == [("A", 5_000, True), ("B", 0, True)]
    assert not [row for row in fund_history(world.owner, world.funds[1]) if row.held_up or row.waiting]
    assert "counts again, but" not in world.page(1)


# -- every order --

DEPTH = int(os.environ.get("FUND_ORDERS", "0"))
# name: (bills, payments, what Bills is told besides)
WORLDS = {
    "two": (TWO_BILLS, TWO, {}),
    "two, other fund first": (TWO_BILLS, TWO, {"backwards": True}),
    "needs room": (TWO_BILLS, NEEDS_ROOM, {}),
    "needs room, other fund first": (TWO_BILLS, NEEDS_ROOM, {"backwards": True}),
    "household and private": (TWO_BILLS, TWO, {"scopes": "hp"}),
    "private and household": (TWO_BILLS, TWO, {"scopes": "ph"}),
    "household and private, hidden": (TWO_BILLS, TWO, {"scopes": "hp", "hidden": True}),
    "private and household, hidden": (TWO_BILLS, TWO, {"scopes": "ph", "hidden": True}),
    "private and household, needs room": (TWO_BILLS, NEEDS_ROOM, {"scopes": "ph"}),
    "three": (TWO_BILLS, THREE, {}),
    "three, other fund first": (TWO_BILLS, THREE, {"backwards": True}),
    "three, household and private": (TWO_BILLS, THREE, {"scopes": "hp"}),
    "three, private and household": (TWO_BILLS, THREE, {"scopes": "ph"}),
    "three bills": (THREE_BILLS, CHAIN, {}),
    "three bills, other fund first": (THREE_BILLS, CHAIN, {"backwards": True}),
}


class Search:
    """Every order of steps in one world, and beside it the same steps without the marks."""

    def __init__(self, bills, payments, told, mark="m"):
        self.world = Bills(bills, payments, **told)
        self.mark = mark
        self.ends, self.examples, self.orders, self.states = Counter(), {}, 0, set()
        self.after, self.never = {}, {}

    def save(self):
        return self.world.posted, self.world.marks, list(FundEntry.objects.order_by("pk").values())

    def load(self, saved):
        self.world.posted, self.world.marks, rows = saved
        FundEntry.objects.all().delete()
        FundEntry.objects.bulk_create(FundEntry(**values) for values in rows)
        self.world._write()

    def key(self, saved):
        """What decides how it goes on. A line whose payment was let go is history only."""
        posted, marks, rows = saved
        numbers = {fund.pk: number for number, fund in self.world.funds.items()}
        numbers |= {trip.pk: scope for scope, trip in self.world.trips.items()}
        held = Counter()
        for row in rows:
            held[numbers[row["goal_id"]]] += 0 if row["undone_at"] else row["amount_minor"]
        return "".join(sorted(posted)), tuple(sorted(marks)), tuple(sorted(held.items(), key=str)), tuple(
            (numbers[row["goal_id"]], self.world.names[row["transaction_id"]], row["undone_at"] is None, row["by_app"],
             row["amount_minor"], str(row["occurrence_date"]))
            for row in rows if row["transaction_id"]
        ), self.rests(rows)

    def rests(self, rows):
        funds = {fund.pk: number for number, fund in self.world.funds.items()}
        return tuple(sorted((funds[row["goal_id"]], row["amount_minor"]) for row in rows
                            if row["kind"] == "release" and row["goal_id"] in funds))

    def trip_holds(self, rows):
        """What the other fund took of the room."""
        trips = {trip.pk for trip in self.world.trips.values()}
        return sum(row["amount_minor"] for row in rows if row["goal_id"] in trips)

    def steps(self, saved, never):
        posted, marks, rows = saved
        live = {self.world.names[row["transaction_id"]] for row in rows if row["transaction_id"] and not row["undone_at"]}
        # An undo by hand is a member's word on one payment, so both worlds have to take it.
        both = live & {self.world.names[row["transaction_id"]] for row in never[2]
                       if row["transaction_id"] and not row["undone_at"]}
        return [
            *(f"+{name}" for name in self.world.payments if name not in posted),
            *(f"u{name}" if name in marks else f"{self.mark}{name}" for name in sorted(posted)),
            *(f"h{name}" for name in sorted(both)),
            "give" if self.trip_holds(rows) else "take",
        ]

    def unmarked(self, never, step):
        """The same step without the marks: (where it leads, None when the app refuses it)."""
        if step[0] in "uma" and step not in ("take", "give"):
            return never
        key = self.key(never), step
        if key not in self.never:
            self.load(never)
            taken = self.world.take(step)
            self.settle()
            self.never[key] = self.save() if taken else None
        return self.never[key]

    def settle(self):
        """More passes until nothing changes, and how many. One fund's payment can make room for another's money."""
        for more in range(4):
            before = self.key(self.save())
            self.world.daily_pass()
            if self.key(self.save()) == before:
                return more
        raise AssertionError("the passes do not settle")

    def go(self, depth, begin=()):
        saved = never = self.save()
        during = ()
        for step in begin:
            never = self.unmarked(never, step)
            saved, during, _late = self.follow(saved, during, step)
        level = {(self.key(saved), self.key(never), during): (tuple(begin), 1, saved, never)}
        for _step in range(depth):
            reached = {}
            for key, (order, ways, saved, never) in level.items():
                if key not in self.after:
                    self.after[key] = list(self.look(saved, never, key[2], order))
                for new_key, step, new, new_never, kind, late in self.after[key]:
                    self.orders += ways
                    self.ends[kind] += ways
                    self.ends["took a second pass"] += ways * bool(late)
                    known = reached.get(new_key)
                    more = known[1] if known else 0
                    reached[new_key] = ((*order, step), ways + more, new, new_never)
            level = reached
            self.states |= set(level)

    def follow(self, saved, during, step):
        self.load(saved)
        if not self.world.take(step):
            return None
        self.sound()
        late = self.settle()
        self.sound()
        new = self.save()
        if new[1]:
            known = {row["id"] for row in saved[2]}
            during += tuple(self.world.names[row["transaction_id"]] for row in new[2] if row["transaction_id"]
                            and row["id"] not in known and self.world.names[row["transaction_id"]] not in during)
        return new, during, late

    def look(self, saved, never, during, order):
        for step in self.steps(saved, never):
            new_never = self.unmarked(never, step)
            followed = self.follow(saved, during, step)
            if new_never is None or followed is None:
                assert step[0] == "h", "only an undo by hand can be refused"
                self.ends["refused"] += 1
                continue
            new, now_during, late = followed
            if late:
                assert self.trip_holds(new[2]), f"Order {(*order, step)}: one pass is not enough"
                self.examples.setdefault("took a second pass", []).append(
                    ((*order, step), self.now(new), self.now(new_never)))
            kind = self.compare(new, new_never, now_during, (*order, step))
            yield (self.key(new), self.key(new_never), now_during), step, new, new_never, kind, late

    def now(self, saved):
        self.load(saved)
        return self.world.now

    def sound(self):
        """No fund below zero, no account short, a payment or a date never counted twice."""
        world = self.world
        live = FundEntry.objects.filter(kind="draw_down", undone_at=None)
        assert all(assigned_minor(fund) >= 0 for fund in world.funds.values())
        assert all(account_position(account, today=TODAY).shortfall_minor == 0 for account in world.accounts.values())
        assert len(live) == len({row.transaction_id for row in live}) == len({row.goal_id for row in live})

    def compare(self, saved, never, during, order):
        posted, marks, rows = saved
        if marks:
            return "a mark is set"
        room = "" if not (self.trip_holds(rows) or self.trip_holds(never[2])) else "no room: "
        # The marked world last: `cause` asks about it.
        expected, now = self.now(never), self.now(saved)
        if now == expected:
            return f"{room}same"
        cause = self.cause(posted, rows, during, now, expected, room)
        if cause is None:
            raise AssertionError(f"Order {order}: now {now}, without the marks {expected}")
        self.examples.setdefault(room + cause, []).append((order, now, expected))
        return room + cause

    def cause(self, posted, rows, during, now, expected, room):
        """Why this end may differ from the one without the marks; None when it may not."""
        if room and any(held_up_draw_downs(fund) for fund in self.world.funds.values()):
            return "a payment waits for its date"
        rests = dict.fromkeys(self.world.funds, 0)
        for number, amount in self.rests(rows):
            rests[number] += amount
        if any(rests.values()):
            # What had no room at a hand-over left the fund for good; everything else is the same.
            pays = {name: -txn.amount_minor for name, txn in self.world.payments.items()}
            pots = [self.world.bills[number - 1][0] + rests[number] for number in self.world.funds_in_order]
            left = [(payer, pot - min(pays[payer], pot) if payer else pot, paid)
                    for (payer, _held, paid), pot in zip(expected, pots, strict=True)]
            if now == left:
                return "a rest had no room"
        # Q and then P were recorded while a mark was set. Q gave its date back, but P holds the one Q would have had.
        changed = [(has[0], had[0]) for has, had in zip(now, expected, strict=True) if has != had]
        for holder, freed in changed:
            if (
                len(posted) == 3 and holder in during and freed in during
                and during.index(freed) < during.index(holder)
                and all({has, had} <= {holder, freed, None} for has, had in changed)
            ):
                return "a third payment"
        return None


@pytest.fixture
def loud(monkeypatch):
    """A pass logs a fund's failure and goes on; here it must not hide one."""
    def fail(message, *args):
        raise RuntimeError(message % args)
    monkeypatch.setattr(fund_draw_downs.logger, "error", fail)


@pytest.mark.django_db
@pytest.mark.parametrize("name", WORLDS if DEPTH else ["two, other fund first"])
def test_every_order_ends_as_without_the_marks(name, loud):
    """FUND_ORDERS=5 takes all worlds and every order of five steps, in minutes; the suite three steps after a mark."""
    began = time.monotonic()
    search = Search(*WORLDS[name], mark=os.environ.get("FUND_MARK", "m"))
    search.go(DEPTH or 3, begin=() if DEPTH else ("+A", "mA"))
    print(f"\nSEARCH {name}: {search.orders} orders, {len(search.states)} states, {time.monotonic() - began:.0f} s, "
          f"{dict(search.ends)}")
    for cause, examples in search.examples.items():
        for order, now, expected in examples:
            print(f"  END {cause}: {' '.join(order)} | now {now} | without the marks {expected}")
    assert search.ends["same"] > 10
