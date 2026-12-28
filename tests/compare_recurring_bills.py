"""Random households with and without the steps that keep a merchant's bills apart (#1104), run by hand. All data is synthetic.

Without the steps, detection's chains are stored as they are, as before #1104.
Each household has two members who confirmed every bill, then gets new charges;
then, one at a time, each member cancels each bill. The suite does not collect this
file. Ten seeds take about four minutes, all 240 about 25 as four parts at once:

    SEEDS=0-10 python -m pytest tests/compare_recurring_bills.py -s
    SEEDS=0-60 ..., SEEDS=60-120 ..., SEEDS=120-180 ..., SEEDS=180-240 ...

`-k different_prices`, `-k moves_or_goes_on`, `-k several_merchants` or `-k misses_a_charge` runs one group.

It prints, for each group, how many households have a cancel that reaches
another bill, a newest charge that no confirmed bill holds, or an earlier cancel
that holds another bill's newest charge: before, now, and the seeds that got
worse, with "also before" where the household had such a mistake with another
bill. It also checks after every refresh that no bill took two chains that ran
side by side; now that must be 0, and the run fails otherwise. `SHOW=1` prints
the stored bills of every household that differs.
"""

import os
import random
from contextlib import nullcontext
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import transaction

from finance import recurring_services
from finance.models import RecurringSeries, Transaction
from finance.recurring_services import cancel_recurring_series, confirm_recurring_series, refresh_recurring_series
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row
from tests.recurring_chains import chains_taken_side_by_side

SEEDS = range(*map(int, os.environ.get("SEEDS", "0-240").split("-")))


RULE = "a bill took two chains that ran side by side"


class Undo(Exception):
    """Takes back what a household or an answer stored."""


def row(month, day, cents, name="SYN GYM"):
    """A charge in the month with this number, counted from January 2025."""
    return Row(date(2025 + month // 12, month % 12 + 1, day), -cents, name, "", "")


def different_prices(draw):
    """Two or three bills of one merchant: some stop, some rise, and one sync replaces all or some of the charges."""
    count = draw.choice([2, 2, 3])
    prices = draw.sample([40, 55, 90, 150, 210], count)
    held = draw.randint(3, 6)
    bills, before, after = [], [], []
    for price in prices:
        start = draw.choice([0, 0, 0, 1, 2]) if held > 4 else 0
        new = draw.choice([0, 0, 1, 2, 3, 5])
        day = draw.choice([5, 5, 5, 5, 19])
        rise = draw.choice([None] * 7 + [1.1, 1.5]) or 1
        turn = draw.randint(start + 2, held + 1)
        bill = [row(m, day, round(price * 100 * (rise if m >= turn else 1))) for m in range(start, held + new)]
        bills.append(bill)
        before += bill[: held - start]
        after += bill[held - start :]
    cut = date(2025, held - draw.choice([held, held, 2, 1]) + 1, 1)
    feed = [item for item in before if item.day >= cut] + after
    draw.shuffle(feed)
    return SimpleNamespace(
        bills=bills, before=before, steps=[feed], cut=cut, cancel=None, fresh=draw.random() < 0.6, owner_too=False, kind=""
    )


def moves_or_goes_on(draw):
    """One bill moves to exactly the price of another that just ended, or a cancelled one goes on."""
    kind = draw.choice(["moves", "moves", "moves", "goes on, the other stops", "goes on, the other runs"])
    ended, other, third = draw.sample([40, 60, 90, 150, 210], 3)
    has_third = draw.random() < 0.3
    end = draw.randint(3, 7)
    starts = draw.randint(0, end - 2), draw.randint(0, end - 2)
    first = end + 1 + draw.choice([0, 0, 0, 1])
    new = range(first, first + draw.choice([1, 2, 2, 3, 4]))
    days = 5, draw.choice([5, 5, 5, 5, 7, 19]), draw.choice([5, 19])
    synced = draw.choice(["import", "sync"]) == "sync"
    together = draw.random() < 0.6
    cancel = "before" if kind != "moves" else draw.choice(["no", "before", "before", "late"])
    old = [
        [row(m, days[0], 100 * ended) for m in range(starts[0], end + 1)],
        [row(m, days[1], 100 * other) for m in range(starts[1], first if kind == "moves" else end + 1)],
        [row(m, days[2], 100 * third) for m in range(end + 1)] if has_third else [],
    ]
    later = [
        [] if kind == "moves" else [row(m, days[0], 100 * ended) for m in new],
        [row(m, days[1], 100 * ended) for m in new] if kind == "moves" else [],
        [row(m, days[2], 100 * third) for m in new] if has_third else [],
    ]
    if kind == "goes on, the other runs":
        later[1] = [row(m, days[1], 100 * other) for m in new]
    cut = date(2025, 1, 1) if draw.random() < 0.7 else date(2025, end, 1)
    fresh = draw.random() < 0.7
    before = sum(old, [])
    steps = [[bill[index] for bill in later if bill] for index in range(len(new))]
    if together:
        steps = [sum(steps, [])]
    if synced:  # A feed holds the earlier rows too.
        kept = [item for item in before if item.day >= cut]
        steps = [kept + sum(steps[: index + 1], []) for index in range(len(steps))]
    month = {"no": None, "before": end, "late": first}[cancel]
    return SimpleNamespace(
        bills=[was + new_ones for was, new_ones in zip(old, later, strict=True) if was],
        before=before,
        steps=steps,
        cut=cut if synced else None,
        cancel=month if month is None else datetime(2025, month + 1, 20, tzinfo=UTC),
        fresh=fresh,
        owner_too=True,
        kind=f"{kind}, cancelled: {cancel}",
    )


def several_merchants(draw):
    """Bills of up to three merchants, whose names the sync spells in its own way."""
    names = {name: draw.choice(["alike", "code", "other"]) for name in ("GYM", "POOL", "CABLE")}
    held, new = draw.randint(3, 5), draw.choice([0, 1, 2, 4])
    bills, before, feed = [], [], []
    for _bill in range(draw.choice([2, 2, 3])):
        name, cents, day = draw.choice(["GYM", "GYM", "POOL", "CABLE"]), draw.choice([4000, 5500, 9000]), draw.choice([5, 6, 19])
        file_rows = [row(m, day, cents, f"SYN {name}") for m in range(held)]
        spelled = {"alike": f"SYN {name}", "code": f"SYN {name} X{draw.randint(10, 99)}7Q", "other": f"{name} HOLDINGS LLC"}
        synced = [row(m, day, cents, spelled[names[name]]) for m in range(held + new)]
        bills.append(synced)
        before += file_rows
        feed += synced
    draw.shuffle(feed)
    return SimpleNamespace(
        bills=bills, before=before, steps=[feed], cut=date(2025, 1, 1), cancel=None, fresh=draw.random() < 0.6,
        owner_too=False, kind="",
    )  # fmt: skip


def misses_a_charge(draw):
    """Two or three bills of one merchant: most miss a charge, many change their price, and most arrive month by month."""
    prices = draw.sample([10, 23, 40, 57, 90, 149, 210, 330], draw.choice([2, 2, 3]))
    held, taken = draw.randint(3, 6), {100 * price for price in prices}
    bills, before, later = [], [], []
    for price in prices:
        start = draw.choice([0, 0, 1, 2]) if held > 4 else 0
        end = held + draw.randint(0, 5)
        day = draw.choice([5, 5, 5, 5, 5, 5, 5, 5, 2, 15])
        cents = 100 * price
        changed = round(cents * draw.choice([1, 1, 1, 1.1, 1.4, 1.7, 0.6, 0.8]))
        while changed != cents and changed in taken:
            changed += 7
        taken.add(changed)
        turn = draw.randint(start + 1, held + 2)
        missed = draw.randint(start + 1, end - 1) if draw.random() < 0.7 else None
        months = [month for month in range(start, end) if month != missed]
        charges = {month: row(month, day, changed if month >= turn else cents) for month in months}
        bills.append(list(charges.values()))
        before += [item for month, item in charges.items() if month < held]
        later += [(month, item) for month, item in charges.items() if month >= held]
    steps = [[item for month, item in later if month == now] for now in range(held, held + 5)]
    steps = [step for step in steps if step]
    if draw.random() < 0.2:
        steps = [sum(steps, [])]
    synced = draw.random() < 0.2
    if synced:  # A feed holds the earlier rows too.
        steps = [before + sum(steps[: index + 1], []) for index in range(len(steps))]
    return SimpleNamespace(
        bills=bills, before=before, steps=steps, cut=date(2025, 1, 1) if synced else None, cancel=None,
        fresh=draw.random() < 0.7, owner_too=True, kind="",
    )  # fmt: skip


def outcome(plan):
    """What the household's bills are at the end, and what each cancel by each member reaches."""
    bill_of = {(item.day, item.amount_minor): index for index, bill in enumerate(plan.bills) for item in bill}
    if len(bill_of) < sum(map(len, plan.bills)):
        return None  # Two equal charges on one day: nobody can say whose they are.
    count = len(plan.bills)
    members = owner, partner = ledger.make_member(), ledger.make_member("partner")
    card = ledger.make_account(owner, "credit_card", household=ledger.make_household(owner, partner))
    connection = ledger.link_simplefin(owner, card, plan.cut) if plan.cut else None

    def holder(member, bill):
        """The member's stored bill that holds the newest charge of this one."""
        rows = Transaction.objects.filter(status=Transaction.Status.ACTIVE).order_by("transaction_date")
        newest = [item for item in rows if bill_of[item.transaction_date, item.amount_minor] == bill][-1]
        return RecurringSeries.objects.filter(person=member, is_active=True, members__transaction=newest).first()

    def state():
        def word(series):
            if series is None or series.status != RecurringSeries.Status.CONFIRMED:
                return "open"
            return "cancelled" if series.cancelled_at else "runs"

        return [[word(holder(member, bill)) for bill in range(count)] for member in members]

    ledger.import_rows(owner, card, APPLE_CARD, plan.before)
    for member in members:
        refresh_recurring_series(member)
        for series in RecurringSeries.objects.filter(person=member, status=RecurringSeries.Status.SUGGESTED):
            confirm_recurring_series(member, series.pk)
    had = state()
    first = holder(owner, 0)
    if plan.cancel and first and first.status == RecurringSeries.Status.CONFIRMED:
        with patch("django.utils.timezone.now", return_value=plan.cancel):
            cancel_recurring_series(owner, first.pk)
    for step in plan.steps:
        if connection:
            ledger.sync(owner, connection, [(f"s{index}", item) for index, item in enumerate(step)])
        else:
            ledger.import_rows(owner, card, APPLE_CARD, step)
        if plan.owner_too:
            refresh_recurring_series(owner)
        if plan.fresh:
            refresh_recurring_series(partner)

    reached = set()
    for bill in range(count):
        for who, member in enumerate(members):
            try:
                with transaction.atomic():
                    refresh_recurring_series(member)
                    series, was = holder(member, bill), state()
                    if series and series.status == RecurringSeries.Status.CONFIRMED and not series.cancelled_at:
                        cancel_recurring_series(member, series.pk)
                        for other in members:
                            refresh_recurring_series(other)
                        reached |= {
                            (bill, who, whose, index)
                            for whose, states in enumerate(state())
                            for index, word in enumerate(states)
                            if index != bill and word == "cancelled" != was[whose][index]
                        }
                    raise Undo
            except Undo:
                pass
    for member in members:
        refresh_recurring_series(member)
    places = [(whose, index, word) for whose, states in enumerate(state()) for index, word in enumerate(states)]
    stored = RecurringSeries.objects.filter(person=owner, is_active=True).order_by("pk")
    return {
        "a cancel reaches another bill": reached,
        "a newest charge is in no confirmed bill": {
            (whose, index) for whose, index, word in places if word == "open" and had[whose][index] == "runs"
        },
        "an earlier cancel holds another bill": {
            (whose, index) for whose, index, word in places if plan.cancel and index and word == "cancelled"
        },
        "stored": [
            (series.status, bool(series.cancelled_at), [
                f"{day:%m-%d} {minor / -100:.2f}"
                for day, minor in series.members.order_by("transaction__transaction_date").values_list(
                    "transaction__transaction_date", "transaction__amount_minor"
                )
            ])
            for series in stored
        ],
    }  # fmt: skip


def both(group, seed):
    """The household's outcome without the steps and with them."""
    without = {
        "_untangle_detected": lambda detected, _held, _rows: detected,
        "_keep_side_by_side_apart": lambda _confirmed, _open, detected, _dismissed, _rows: detected,
    }
    results = []
    for steps in (without, {}):
        try:
            with (
                transaction.atomic(),
                patch.multiple(recurring_services, **steps) if steps else nullcontext(),
                chains_taken_side_by_side() as wrong,
            ):
                result = outcome(group(random.Random(seed)))
                results.append(result and {**result, RULE: len(wrong)})
                raise Undo
        except Undo:
            pass
    return results


@pytest.mark.django_db
@pytest.mark.parametrize(
    "group", [different_prices, moves_or_goes_on, several_merchants, misses_a_charge], ids=lambda group: group.__name__
)
def test_compare(group):
    found = {seed: both(group, seed) for seed in SEEDS}
    found = {seed: pair for seed, pair in found.items() if pair[0] is not None}
    differ = sum({**old, RULE: 0} != {**new, RULE: 0} for old, new in found.values())
    print(f"\n{group.__name__}: {len(found)} households, {differ} differ")
    for name in ("a cancel reaches another bill", "a newest charge is in no confirmed bill", "an earlier cancel holds another bill"):
        old, new = (sum(bool(pair[version][name]) for pair in found.values()) for version in (0, 1))
        print(f"  {name}: before {old}, now {new}")
        for seed, pair in found.items():
            if pair[1][name] - pair[0][name]:
                also = " (also before)" if pair[0][name] else ""
                print(f"    worse: seed {seed}{also} {group(random.Random(seed)).kind}")
    broken_before, broken_now = (sum(bool(pair[version][RULE]) for pair in found.values()) for version in (0, 1))
    print(f"  {RULE}: before {broken_before}, now {broken_now} {[seed for seed, pair in found.items() if pair[1][RULE]] or ''}")
    if os.environ.get("SHOW"):
        for seed, (old, new) in found.items():
            if {**old, RULE: 0} != {**new, RULE: 0}:
                print(f"  seed {seed} {group(random.Random(seed)).kind}", *(f"    before {bill}" for bill in old["stored"]), *(f"    now {bill}" for bill in new["stored"]), sep="\n")
    assert not broken_now
