"""Every kind of change by another member, between an edit's read and its save, against every kind of edit.

The expected record follows the rule in docs/requirements.md ("An edit starts from
the record as stored") and is worked out here from plain values, without the services.
The combinations are complete, so there is nothing random. Synthetic data only.
"""

from datetime import date
from types import SimpleNamespace

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from finance.budget_services import save_budget
from finance.models import (
    Account,
    Budget,
    BudgetAmount,
    Category,
    FundEntry,
    PlannedItem,
    RecurringSeries,
    SavingsGoal,
)
from finance.planning_services import save_planned_item
from finance.savings_goal_services import save_savings_goal
from tests.test_sinking_funds import make_account, make_household, make_item, make_person

pytestmark = pytest.mark.django_db

REFUSED = "refused"


def _compare(cases):
    """Run each (label, change, edit, expected) from the same start; return the cases that differ, and tallies."""
    wrong, saved, refused = [], 0, 0
    for label, run in cases:
        point = transaction.savepoint()
        expected, got = run()
        transaction.savepoint_rollback(point)
        if got != expected:
            wrong.append((label, expected, got))
        saved += expected != REFUSED
        refused += expected == REFUSED
    return wrong, saved, refused


def _groups_over_stored(shown, stored, sent, groups):
    """The rule itself: a group that was sent as it was read stays as stored, any other is taken as sent."""
    result = dict(stored)
    for group in groups:
        if any(sent[name] != shown[name] for name in group):
            result |= {name: sent[name] for name in group}
    return result


# -- goals --

GOAL_FIELDS = ("name", "target_amount_minor", "target_date", "priority", "time_sensitive", "depends_on_id", "scope",
               "manual_amount_minor", "manual_amount_date", "share_of_account", "linked_account_id",
               "funds_planned_item_id")
GOAL_GROUPS = [(name,) for name in GOAL_FIELDS[:7]] + [GOAL_FIELDS[7:9], GOAL_FIELDS[9:]]
FUND = GOAL_FIELDS[9:]
NEXT, ENDED = date(2090, 3, 15), date(2020, 6, 1)


@pytest.fixture
def planning():
    ann, ben = make_person("ann"), make_person("ben")
    household = make_household(ann, ben)
    for name in ("Synthetic Dining", "Synthetic Travel"):
        Category.objects.create(household=household, name=name, code="custom")
    shared = {"household": household}
    goal = SavingsGoal.objects.create(owner=ann, name="Synthetic Trip", target_amount_minor=50_000,
                                      target_date=date(2090, 4, 30), scope="household", household=household)
    others = [SavingsGoal.objects.create(owner=ben, name=name, target_amount_minor=1_000, scope="household",
                                         household=household) for name in ("Synthetic First", "Synthetic Second")]
    first, second = make_account(ben, **shared), make_account(ben, name="Synthetic Two", **shared)
    taker = SavingsGoal.objects.create(owner=ben, name="Synthetic Taker", target_amount_minor=1_000,
                                       scope="household", household=household, share_of_account=True,
                                       linked_account=second)
    items = [make_item(ben, name=name, amount=amount, start=NEXT, cadence="one_time", household=household)
             for name, amount in (("Synthetic Roof", 120_000), ("Synthetic Tax", 70_000))]
    return SimpleNamespace(ann=ann, ben=ben, household=household, goal=goal, first=first.pk, second=second.pk,
                           one=items[0].pk, two=items[1].pk, before=others[0].pk, after=others[1].pk, taker=taker.pk)


def _put(p, **values):
    SavingsGoal.objects.filter(pk=p.goal.pk).update(**values)


def _money(p, amount):
    FundEntry.objects.filter(goal=p.goal).delete()
    if amount:
        FundEntry.objects.create(goal=p.goal, kind="assign", reason="manual", amount_minor=amount,
                                 entry_date=date(2026, 1, 1))


def _fund(p, account, item=None, money=0):
    _put(p, share_of_account=True, linked_account_id=account, funds_planned_item_id=item,
         manual_amount_minor=None, manual_amount_date=None)
    _money(p, money)


def _no_fund(p):
    _money(p, 0)
    _put(p, share_of_account=False, funds_planned_item_id=None)


def _item(pk, **values):
    PlannedItem.objects.filter(pk=pk).update(**values)


def _taken(p, item):
    SavingsGoal.objects.filter(pk=p.goal.pk, funds_planned_item_id=item).update(funds_planned_item_id=None)
    SavingsGoal.objects.filter(pk=p.taker).update(funds_planned_item_id=item)


MANUAL = {"manual_amount_minor": 9_000, "manual_amount_date": date(2026, 1, 1)}
PRIVATE = {"scope": "private", "household": None}

GOALS_AS_READ = {
    "plain": lambda p: _no_fund(p),
    "plain with an account": lambda p: _put(p, linked_account_id=p.first, **MANUAL),
    "fund": lambda p: _fund(p, p.first),
    "fund with money": lambda p: _fund(p, p.first, money=40_000),
    "fund for an item": lambda p: _fund(p, p.first, p.one),
    "fund for an item, with money": lambda p: _fund(p, p.first, p.one, 40_000),
    "fund for an item, without a date": lambda p: (_fund(p, p.first, p.one), _put(p, target_date=None)),
    "fund for a hidden item": lambda p: (_fund(p, p.first, p.one), _item(p.one, **PRIVATE)),
}

GOAL_CHANGES = {
    "nothing": lambda p: None,
    "made a fund": lambda p: _fund(p, p.second),
    "made a fund with money": lambda p: _fund(p, p.second, money=40_000),
    "made a fund for an item, with money": lambda p: _fund(p, p.second, p.two, 40_000),
    "fund ended": _no_fund,
    "account removed": lambda p: (_no_fund(p), _put(p, linked_account_id=None)),
    "item removed": lambda p: _put(p, funds_planned_item_id=None),
    "first item disabled": lambda p: _item(p.one, enabled=False),
    "first item private": lambda p: _item(p.one, **PRIVATE),
    "second item private": lambda p: _item(p.two, **PRIVATE),
    "first item income": lambda p: _item(p.one, kind="income"),
    "first item ended": lambda p: _item(p.one, start_date=ENDED),
    "second item ended": lambda p: _item(p.two, start_date=ENDED),
    "first item changed": lambda p: _item(p.one, amount_minor=130_000, start_date=date(2090, 5, 1)),
    "first item taken": lambda p: _taken(p, p.one),
    "second item taken": lambda p: _taken(p, p.two),
    "first account private": lambda p: Account.objects.filter(pk=p.first).update(**PRIVATE, share_mode=""),
    "second account private": lambda p: Account.objects.filter(pk=p.second).update(**PRIVATE, share_mode=""),
    "amount and date": lambda p: _put(p, target_amount_minor=60_000, target_date=date(2090, 8, 1)),
    "date cleared": lambda p: _put(p, target_date=None),
    "manual amount": lambda p: SavingsGoal.objects.filter(pk=p.goal.pk, share_of_account=False).update(
        manual_amount_minor=9_500, manual_amount_date=date(2026, 2, 2)),
    "name, rank and order": lambda p: _put(p, name="Synthetic Other", priority=7, time_sensitive=True,
                                           depends_on_id=p.after),
    "complete": lambda p: _put(p, completed_at=timezone.now()),
    "archived": lambda p: _put(p, status="archived", archived_at=timezone.now()),
}

GOAL_EDITS = {
    "nothing": lambda p, s: {},
    "name": lambda p, s: {"name": "Synthetic Trip 2"},
    "target": lambda p, s: {"target_amount_minor": 55_000},
    "blank target": lambda p, s: {"target_amount_minor": None},
    "date": lambda p, s: {"target_date": date(2090, 9, 9)},
    "blank date": lambda p, s: {"target_date": None},
    "rank": lambda p, s: {"priority": 3, "time_sensitive": True},
    "order": lambda p, s: {"depends_on_id": p.before},
    "scope": lambda p, s: {"scope": "private"},
    "manual amount": lambda p, s: {"manual_amount_minor": 8_000, "manual_amount_date": date(2026, 3, 3)},
    "no manual amount": lambda p, s: {"manual_amount_minor": None, "manual_amount_date": None},
    "account": lambda p, s: {"linked_account_id": p.second},
    "no account": lambda p, s: {"linked_account_id": None},
    "share off": lambda p, s: {"share_of_account": False, "funds_planned_item_id": None},
    "share on": lambda p, s: {"share_of_account": True, "linked_account_id": p.second, "manual_amount_minor": None,
                              "manual_amount_date": None},
    "share on, blank target and date": lambda p, s: {
        "share_of_account": True, "linked_account_id": p.second, "funds_planned_item_id": p.two,
        "manual_amount_minor": None, "manual_amount_date": None, "target_amount_minor": None, "target_date": None},
    "item": lambda p, s: {"funds_planned_item_id": p.two},
    "item, blank target and date": lambda p, s: {"funds_planned_item_id": p.two, "target_amount_minor": None,
                                                 "target_date": None},
    "no item": lambda p, s: {"funds_planned_item_id": None},
    "no item, blank date": lambda p, s: {"funds_planned_item_id": None, "target_date": None},
}


def _goal_values(p):
    return SavingsGoal.objects.filter(pk=p.goal.pk).values(*GOAL_FIELDS, "status", "completed_at", "household_id").get()


def _form_takes(sent):
    """Whether the edit form accepts these values by themselves, whatever is stored."""
    share, item = sent["share_of_account"], sent["funds_planned_item_id"]
    return not (
        (sent["target_amount_minor"] is None and not (share and item))
        or (share and (sent["manual_amount_minor"] is not None or sent["linked_account_id"] is None))
        or (item and not share)
    )


def _expected_goal(p, shown, stored, sent):
    """The saved goal by the documented rule, or REFUSED."""
    accounts = {row["pk"]: row for row in Account.objects.values("pk", "scope")}
    items = {row["pk"]: row for row in PlannedItem.objects.values("pk", "scope", "kind", "amount_minor", "start_date")}
    money = sum(FundEntry.objects.filter(goal=p.goal).values_list("amount_minor", flat=True))
    taken = set(SavingsGoal.objects.exclude(pk=p.goal.pk).values_list("funds_planned_item_id", flat=True))
    expects_item = sent["funds_planned_item_id"] is not None
    # A blank link to a record that the editor cannot see is no choice: it stays as stored.
    unseen = [name for name, rows in (("linked_account_id", accounts), ("funds_planned_item_id", items))
              if sent[name] is None and shown[name] is not None and rows[shown[name]]["scope"] == "private"]
    if sent["scope"] != shown["scope"]:
        unseen = [name for name in unseen if name != "funds_planned_item_id"]
    sent = sent | {name: shown[name] for name in unseen}
    result = _groups_over_stored(shown, stored, sent, GOAL_GROUPS)
    result |= {name: stored[name] for name in unseen}

    links_changed = any(sent[name] != shown[name] for name in FUND[1:])
    if sent["share_of_account"] == shown["share_of_account"] != stored["share_of_account"] and links_changed:
        return REFUSED

    account, item = result["linked_account_id"], result["funds_planned_item_id"]
    kept = stored["linked_account_id"]
    if account is None and kept is not None and accounts[kept]["scope"] == "private":
        # An account the editor cannot see is not theirs to remove.
        account = result["linked_account_id"] = kept
    if account not in (None, kept) and accounts[account]["scope"] == "private":
        return REFUSED
    if money and (not result["share_of_account"] or account != kept or result["scope"] != stored["scope"]):
        return REFUSED
    if result["scope"] == "private" and result["depends_on_id"] is not None:
        return REFUSED

    def usable(pk):
        return pk is not None and items[pk]["scope"] == result["scope"] and items[pk]["kind"] == "expense"

    if result["share_of_account"]:
        if account is None or accounts[account]["scope"] != result["scope"] or result["scope"] == "private":
            return REFUSED
        typed = tuple(sent[name] for name in GOAL_FIELDS[7:9])
        if typed != tuple(shown[name] for name in GOAL_FIELDS[7:9]) and typed[0] is not None:
            return REFUSED
        result["manual_amount_minor"] = result["manual_amount_date"] = None
        if item != stored["funds_planned_item_id"] and item is not None and (not usable(item) or item in taken):
            return REFUSED
    else:
        item = result["funds_planned_item_id"] = None

    source = items[item] if usable(item) else None
    if result["target_amount_minor"] is None:
        if source is None:
            return REFUSED
        result["target_amount_minor"] = source["amount_minor"]
    if result["target_date"] is None and sent["target_date"] is None:
        if source is not None:
            result["target_date"] = source["start_date"] if source["start_date"] != ENDED else None
        elif expects_item and shown["target_date"] is not None:
            return REFUSED
    result["household_id"] = p.household.pk if result["scope"] == "household" else None
    return result


def _save_goal(p, earlier, sent):
    objects = {"depends_on_id": ("depends_on", SavingsGoal), "linked_account_id": ("linked_account", Account),
               "funds_planned_item_id": ("funds_planned_item", PlannedItem)}
    payload = {}
    for name, value in sent.items():
        key, model = objects.get(name, (name, None))
        payload[key] = value if model is None or value is None else SimpleNamespace(pk=value)
    try:
        with transaction.atomic():
            save_savings_goal(p.ann, payload, goal=earlier)
    except (ValidationError, PermissionDenied):
        return False
    return True


@pytest.mark.parametrize("as_read", GOALS_AS_READ)
def test_goal_edit_beside_another_members_change(as_read, planning):
    p = planning
    GOALS_AS_READ[as_read](p)
    shown = _goal_values(p)
    form = {name: shown[name] for name in GOAL_FIELDS}
    if as_read == "fund for a hidden item":
        form["funds_planned_item_id"] = None

    def case(change, edit):
        def run():
            earlier = SavingsGoal.objects.get(pk=p.goal.pk)
            GOAL_CHANGES[change](p)
            stored = _goal_values(p)
            expected = _expected_goal(p, shown, stored, sent)
            money = sum(FundEntry.objects.filter(goal=p.goal).values_list("amount_minor", flat=True))
            saved = _save_goal(p, earlier, sent)
            got = _goal_values(p)
            assert money == sum(FundEntry.objects.filter(goal=p.goal).values_list("amount_minor", flat=True))
            if not saved:
                assert got == stored, (change, edit)
                got = REFUSED
            return expected, got

        sent = form | GOAL_EDITS[edit](p, shown)
        return run if _form_takes(sent) else None

    cases = [(f"{change} / {edit}", case(change, edit)) for change in GOAL_CHANGES for edit in GOAL_EDITS]
    wrong, saved, refused = _compare([(label, run) for label, run in cases if run is not None])
    print(f"goal, {as_read}: {saved} saved, {refused} refused, {len(wrong)} differ")
    assert not wrong, wrong[:5]
    assert saved and refused


# -- planned items --

ITEM_FIELDS = ("name", "kind", "amount_minor", "start_date", "end_date", "cadence", "category_id",
               "replaces_series_id", "scope")
ITEM_GROUPS = [("name",), ("kind",), ("amount_minor",), ("start_date", "end_date", "cadence"), ("category_id",),
               ("replaces_series_id",), ("scope",)]


def _bill(person, key):
    return RecurringSeries.objects.create(
        person=person, merchant_key=key, display_name=f"Synthetic {key}", cadence="monthly",
        typical_amount_minor=-4_321, confidence="high", status="confirmed", reasons=[],
        fingerprint=key.encode().hex().ljust(64, "a"),
    ).pk


@pytest.mark.parametrize("hidden", [False, True], ids=["bill shown", "bill not shown"])
def test_planned_item_edit_beside_another_members_change(hidden, planning):
    p = planning
    dining, travel = p.household.categories.order_by("pk").values_list("pk", flat=True)[:2]
    mine, mine_too, theirs = _bill(p.ann, "gym"), _bill(p.ann, "phone"), _bill(p.ben, "water")
    PlannedItem.objects.filter(pk=p.one).update(
        owner=p.ann, end_date=date(2091, 1, 1), cadence="monthly", category_id=dining,
        replaces_series_id=theirs if hidden else mine)
    changes = {
        "nothing": {}, "name": {"name": "Synthetic Other"}, "kind": {"kind": "income"}, "amount": {"amount_minor": 5},
        "start": {"start_date": date(2090, 4, 4)}, "end": {"end_date": date(2091, 2, 2)}, "no end": {"end_date": None},
        "cadence": {"cadence": "annual"}, "category": {"category_id": travel}, "no category": {"category_id": None},
        "my bill": {"replaces_series_id": mine_too}, "their bill": {"replaces_series_id": theirs},
        "no bill": {"replaces_series_id": None}, "disabled": {"enabled": False},
    }
    edits = {key: value for key, value in changes.items() if key not in ("their bill", "disabled")} | {
        "amount and start": {"amount_minor": 6, "start_date": date(2090, 5, 5)}, "private": {"scope": "private"}}

    def values():
        return PlannedItem.objects.filter(pk=p.one).values(*ITEM_FIELDS, "enabled", "household_id").get()

    shown = values()
    form = {name: shown[name] for name in ITEM_FIELDS} | ({"replaces_series_id": None} if hidden else {})

    def case(change, edit):
        def run():
            earlier = PlannedItem.objects.get(pk=p.one)
            PlannedItem.objects.filter(pk=p.one).update(**changes[change])
            stored, sent = values(), form | edits[edit]
            # A bill of another member is not shown, so a blank there is no choice.
            choice = sent | ({"replaces_series_id": theirs} if hidden and sent["replaces_series_id"] is None else {})
            expected = _groups_over_stored(shown, stored, choice, ITEM_GROUPS)
            if expected["replaces_series_id"] is None and stored["replaces_series_id"] == theirs:
                expected["replaces_series_id"] = theirs
            expected["household_id"] = p.household.pk if expected["scope"] == "household" else None
            linked = {"category_id": Category, "replaces_series_id": RecurringSeries}
            payload = {name.removesuffix("_id"): linked[name].objects.get(pk=value) if name in linked and value
                       else value for name, value in sent.items()}
            save_planned_item(p.ann, payload, item=earlier)
            return expected, values()
        return run

    wrong, saved, _refused = _compare([(f"{c} / {e}", case(c, e)) for c in changes for e in edits])
    print(f"planned item, {'bill not shown' if hidden else 'bill shown'}: {saved} saved, {len(wrong)} differ")
    assert not wrong, wrong[:5]


# -- budget amounts --


def test_budget_edit_beside_another_members_change(planning):
    p = planning
    category = p.household.categories.first()
    months = [date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1)]
    data = {"scope": "household", "category": category}
    budget = save_budget(p.ann, data | {"amount_minor": 100, "effective_month": months[0]})

    def values():
        rows = dict(BudgetAmount.objects.filter(budget=budget).values_list("effective_month", "amount_minor"))
        return rows, Budget.objects.filter(pk=budget.pk).values("scope", "status", "rollover_enabled").get()

    def write(month, amount):
        BudgetAmount.objects.update_or_create(budget=budget, effective_month=month, defaults={"amount_minor": amount})

    changes = {
        "nothing": lambda: None, "first month": lambda: write(months[0], 200), "own month": lambda: write(months[1], 200),
        "later month": lambda: write(months[2], 200),
        "rollover": lambda: Budget.objects.filter(pk=budget.pk).update(
            rollover_enabled=True, rollover_started_month=months[0], rollover_enabled_at=timezone.now()),
        "archived": lambda: Budget.objects.filter(pk=budget.pk).update(status="archived", archived_at=timezone.now()),
    }

    def case(own, change, month, amount):
        def run():
            if own:
                write(months[1], 100)
            earlier = Budget.objects.prefetch_related("amounts").get(pk=budget.pk)
            changes[change]()
            amounts, rest = values()
            if amount != 100 or month not in amounts:  # every month reads 100 at first
                amounts = amounts | {month: amount}
            save_budget(p.ann, data | {"amount_minor": amount, "effective_month": month}, budget=earlier)
            return (amounts, rest), values()
        return run

    wrong, saved, _refused = _compare([
        (f"{own} / {change} / {month} / {amount}", case(own, change, month, amount))
        for own in (False, True) for change in changes for month in months for amount in (100, 300)
    ])
    print(f"budget amount: {saved} saved, {len(wrong)} differ")
    assert not wrong, wrong[:5]
