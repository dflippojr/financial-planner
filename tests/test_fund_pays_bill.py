"""A savings fund and the bill it pays are counted once: funding plan, Savings goals, calendar (#1090).

Synthetic data only.
"""

import json
from datetime import date, timedelta
from itertools import accumulate

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.ai.lookup_tools import savings_goals
from finance.bills_calendar import build_month, first_below_in_next_days, save_calendar_settings
from finance.cash_flow import format_minor
from finance.fund_draw_downs import apply_fund_draw_downs
from finance.fund_projection import SOURCE_SET_ASIDE
from finance.fund_services import assign_to_fund, monthly_set_asides, undo_draw_down
from finance.funds import assigned_minor
from finance.models import Account, Category, FundEntry, PlannedItem, SavingsGoal, Transaction
from finance.months import month_end
from finance.planning_services import cash_flow_with_projection, visible_savings_goal_dates
from finance.policy_services import current_policy
from finance.savings_goal_plan import build_funding_plan, plan_account_ids, set_savings_buffer
from finance.savings_goal_services import goal_progress, set_savings_goal_archived, set_savings_goal_completed
from tests.test_chat import make_member
from tests.test_sinking_funds import (
    add_balance,
    link_item,
    make_account,
    make_fund,
    make_item,
    make_transaction,
    signed_in,
)

TODAY = date(2026, 11, 5)
DECEMBER, JANUARY, FEBRUARY = date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)
BILL, PAY = 120_000, 130_000
Cadence = PlannedItem.Cadence


@pytest.fixture
def set_today(monkeypatch):
    def pin(day):
        monkeypatch.setattr("django.utils.timezone.localdate", lambda *args, **kwargs: day)

    pin(TODAY)
    return pin


class Home:
    """Two members; the fund, its bill and the accounts are the household's, or the owner's own."""

    def __init__(self, shared):
        _user, self.owner, household = make_member("owner")
        _user, self.member, _household = make_member("member", household=household, policy=current_policy())
        set_savings_buffer(self.owner, 0)
        self.household = household if shared else None
        self.people = [self.owner, self.member] if shared else [self.owner]
        self.savings = make_account(self.owner, household=self.household)
        self.checking = self.account("Synthetic Checking")
        add_balance(self.savings, 1_000_000, on=date(2026, 10, 1))
        add_balance(self.checking, 200_000, on=date(2026, 10, 1))

    def account(self, name):
        return make_account(self.owner, name=name, household=self.household, account_type=Account.Type.CHECKING)

    def item(self, *, name="Synthetic Car Insurance", amount=BILL, due=date(2026, 12, 10), cadence=Cadence.ONE_TIME):
        return make_item(self.owner, name=name, amount=amount, start=due, cadence=cadence, household=self.household)

    def fund(self, item, held, *, name="Synthetic Insurance", linked_on=date(2026, 9, 1), target=None):
        fund = make_fund(self.owner, self.savings, name=name, target=target or item.amount_minor,
                         household=self.household, priority=1)
        link_item(fund, item, linked_on=linked_on)
        if held:
            assign_to_fund(self.owner, fund, held, today=date(2026, 10, 5))
        return fund

    def pay(self):
        make_item(self.owner, name="Synthetic Pay", amount=PAY, start=DECEMBER, cadence=Cadence.MONTHLY,
                  household=self.household, kind=PlannedItem.Kind.INCOME)

    def trip(self):
        return SavingsGoal.objects.create(
            owner=self.owner, name="Synthetic Trip", target_amount_minor=PAY, priority=2, household=self.household,
            scope=SavingsGoal.Scope.HOUSEHOLD if self.household else SavingsGoal.Scope.PRIVATE,
        )

    def payment(self, on, amount=BILL, *, account=None, description="SYNTHETIC CAR INSURANCE"):
        return make_transaction(self.owner, account or self.checking, on=on, amount_minor=-amount,
                                description=description)


@pytest.fixture(params=["private", "household"])
def home(request, db, set_today):
    return Home(request.param == "household")


def _surplus(person, *, today=TODAY, scope="", horizon=3):
    plan = build_funding_plan(person, today=today, scope=scope, horizon=horizon)
    assert not plan.everyday_minor
    return [month.surplus_display for month in plan.months]


def _money(*amounts):
    return [format_minor(amount) for amount in amounts]


def _cash_flow(person, *, today=TODAY, scope="", horizon=3):
    return cash_flow_with_projection(
        person, date_from=date(2026, 6, 1), date_to=month_end(today), grouping="month", scope=scope, today=today,
        horizon=horizon,
    ).projected_periods


def _chat_month(person, goal):
    rows = json.loads(savings_goals(person, {}).text)["rows"]
    return next(row for row in rows if row["id"] == goal.pk)["projected_completion"]["funded_month"]


# -- 1: a full fund pays its bill in the funding plan --


def test_a_full_fund_pays_its_bill_and_the_next_goal_is_funded_on_time(home):
    home.pay()
    fund, trip = home.fund(home.item(), BILL), home.trip()

    for person in home.people:
        for scope in ("", fund.scope):
            assert _surplus(person, scope=scope) == _money(PAY, PAY, PAY)
            # The Cash flow page has the same net for every month.
            assert [month.net_minor for month in _cash_flow(person, scope=scope)] == [PAY, PAY, PAY]
            rows = {row.goal.pk: row for row in build_funding_plan(person, today=TODAY, scope=scope).rows}
            assert rows[fund.pk].already_funded and rows[trip.pk].funded_month == DECEMBER
        assert _chat_month(person, trip) == "2026-12"
        page = signed_in(person).get(reverse("savings-goal-plan")).content.decode()
        assert "1,300.00" in page and "from that fund" in page


@pytest.mark.parametrize("held", [0, 60_000, BILL - 1])
def test_a_fund_that_is_not_full_pays_with_what_it_holds_and_the_rest_leaves_once(home, held):
    """600.00 in the fund for a 1,200.00 bill: the plan takes 600.00 in total, not 1,800.00."""
    home.pay()
    fund, trip = home.fund(home.item(), held), home.trip()

    for person in home.people:
        for scope in ("", fund.scope):
            assert _surplus(person, scope=scope) == _money(PAY - (BILL - held), PAY, PAY)
            assert [month.net_minor for month in _cash_flow(person, scope=scope)] == [PAY - (BILL - held), PAY, PAY]
        rows = {row.goal.pk: row for row in build_funding_plan(person, today=TODAY).rows}
        # The rest of the bill is found in its own month, so the fund is on time.
        assert (rows[fund.pk].funded_month, rows[fund.pk].check) == (DECEMBER, "on_time")
        assert rows[fund.pk].remaining_minor == BILL - held
        assert rows[trip.pk].funded_month == JANUARY and _chat_month(person, trip) == "2027-01"


def _taken(person, *, today=TODAY, pay=PAY, horizon=6):
    """What the fund and its bill take in total by the end of each month: (funding plan, Cash flow page)."""
    plan = build_funding_plan(person, today=today, horizon=horizon)
    assert not plan.everyday_minor
    by_plan = [pay - month.surplus_minor + month.goals_minor for month in plan.months]
    by_cash_flow = [pay - month.net_minor for month in _cash_flow(person, today=today, horizon=horizon)]
    return list(accumulate(by_plan)), list(accumulate(by_cash_flow))


@pytest.mark.parametrize("held", [0, 60_000, BILL])
@pytest.mark.parametrize("due", [date(2026, 12, 10), date(2027, 2, 10)])
def test_the_plan_and_cash_flow_take_the_same_for_a_bill_by_the_month_it_is_due(home, held, due):
    home.pay()
    home.fund(home.item(due=due), held)

    for person in home.people:
        plan, cash_flow = _taken(person)
        bill_month = (due.year - 2026) * 12 + due.month - 12
        # Until then the plan fills the fund at once, and the Cash flow page a part each month.
        assert plan[bill_month:] == cash_flow[bill_month:] == [BILL - held] * (6 - bill_month)
        assert all(ours >= theirs for ours, theirs in zip(plan, cash_flow, strict=True))


@pytest.mark.parametrize("held", [0, 4_000, 10_000, 25_000])
@pytest.mark.parametrize("cadence", [Cadence.MONTHLY, Cadence.WEEKLY])
def test_the_plan_and_cash_flow_take_the_same_every_month_for_a_repeating_bill(home, held, cadence):
    home.pay()
    home.fund(home.item(amount=10_000, due=date(2026, 11, 10), cadence=cadence), held)

    for person in home.people:
        plan, cash_flow = _taken(person)
        assert plan == cash_flow


def test_a_fund_that_is_still_being_filled_in_its_bills_month(home):
    make_item(home.owner, name="Synthetic Pay", amount=50_000, start=DECEMBER, cadence=Cadence.MONTHLY,
              household=home.household, kind=PlannedItem.Kind.INCOME)
    fund, trip = home.fund(home.item(due=date(2027, 2, 10)), 10_000), home.trip()

    # 500.00 goes into the fund in December and in January. February's bill still needs 100.00.
    plan = build_funding_plan(home.owner, today=TODAY, horizon=6)
    assert [month.surplus_display for month in plan.months] == _money(50_000, 50_000, 40_000, 50_000, 50_000, 50_000)
    rows = {row.goal.pk: row for row in plan.rows}
    assert (rows[fund.pk].funded_month, rows[fund.pk].check) == (FEBRUARY, "on_time")
    assert rows[trip.pk].funded_month == date(2027, 4, 1)
    trip.delete()
    ours, theirs = _taken(home.owner, pay=50_000)
    assert ours[2:] == theirs[2:] == [BILL - 10_000] * 4


def test_a_goal_ranked_first_gets_the_surplus_until_the_bill_is_due(home):
    home.pay()
    fund, trip = home.fund(home.item(due=JANUARY), 60_000), home.trip()
    SavingsGoal.objects.filter(pk=fund.pk).update(priority=3)
    SavingsGoal.objects.filter(pk=trip.pk).update(target_amount_minor=2 * PAY)

    plan = build_funding_plan(home.owner, today=TODAY, horizon=3)
    # The bill has to be paid in January, so it comes before the trip then.
    assert [month.surplus_display for month in plan.months] == _money(PAY, PAY - 60_000, PAY)
    assert {row.goal.pk: row.funded_month for row in plan.rows} == {trip.pk: FEBRUARY, fund.pk: JANUARY}


@pytest.mark.parametrize("cadence, funded", [(Cadence.ONE_TIME, None), (Cadence.ANNUAL, date(2027, 3, 1))])
def test_a_bill_the_surplus_cannot_pay_leaves_its_fund_late(home, cadence, funded):
    make_item(home.owner, name="Synthetic Pay", amount=50_000, start=DECEMBER, cadence=Cadence.MONTHLY,
              household=home.household, kind=PlannedItem.Kind.INCOME)
    fund = home.fund(home.item(cadence=cadence), 0)
    SavingsGoal.objects.filter(pk=fund.pk).update(time_sensitive=True)

    plan = build_funding_plan(home.owner, today=TODAY, horizon=6)
    assert plan.months[0].surplus_display == format_minor(50_000 - BILL)
    (row,) = plan.rows
    # A one-time bill is over then, and nothing more is saved for it. A yearly one is saved for again.
    assert (row.funded_month, row.check, row.flagged) == (funded, "late", True)
    assert sum(month.goals_minor for month in plan.months) == (0 if funded is None else BILL)


def test_a_one_time_bill_due_this_month_takes_nothing_from_later_months(home):
    home.pay()
    home.fund(home.item(due=date(2026, 11, 10)), 60_000)

    plan, cash_flow = _taken(home.owner)
    assert plan == cash_flow == [0] * 6


@pytest.mark.parametrize("change", ["archived", "completed", "another bill", "unlinked"])
def test_a_fund_that_does_not_pay_this_bill_leaves_it_in_the_surplus(home, change):
    home.pay()
    item = home.item()
    fund = home.fund(item, BILL)
    if change == "archived":
        set_savings_goal_archived(home.owner, fund, True)
    elif change == "completed":
        set_savings_goal_completed(home.owner, fund, True)
    elif change == "another bill":
        link_item(fund, home.item(name="Synthetic Tuition", due=date(2028, 5, 1)))
    else:
        link_item(fund, None, linked_on=None)

    for person in home.people:
        assert _surplus(person) == _money(PAY - BILL, PAY, PAY)


def test_a_fund_whose_account_the_other_member_cannot_see_pays_nothing_for_anyone(db, set_today):
    home = Home(shared=True)
    home.pay()
    home.fund(home.item(), BILL)
    # Now the owner's own account, so the household's fund no longer matches it.
    Account.objects.filter(pk=home.savings.pk).update(scope=Account.Scope.PRIVATE, household=None, share_mode="")

    for person in home.people:
        for scope in ("", "household"):
            assert _surplus(person, scope=scope) == _money(PAY - BILL, PAY, PAY)


def test_a_fund_pays_no_more_than_it_holds(home):
    home.pay()
    home.fund(home.item(amount=10_000, due=date(2026, 11, 10), cadence=Cadence.MONTHLY), 25_000)

    # 100.00 goes to November's bill, which is still to come, 100.00 to December's and 50.00 to January's.
    assert _surplus(home.owner) == _money(PAY, PAY - 5_000, PAY - 10_000)


def test_a_weekly_bill_leaves_the_surplus_as_far_as_the_fund_cannot_pay(home):
    home.pay()
    home.fund(home.item(amount=10_000, due=DECEMBER, cadence=Cadence.WEEKLY), 35_000, target=40_000)

    # Five Tuesdays in December: the fund pays 350.00 of 500.00.
    assert _surplus(home.owner) == _money(PAY - 15_000, PAY - 4 * 10_000, PAY - 4 * 10_000)


def test_each_of_two_funds_pays_its_own_bill_on_the_same_day(home):
    home.pay()
    home.fund(home.item(amount=20_000), 20_000)
    home.fund(home.item(name="Synthetic Tuition", amount=30_000), 12_000, name="Synthetic School")

    assert _surplus(home.owner) == _money(PAY - 18_000, PAY, PAY)
    for person in home.people:
        plan, cash_flow = _taken(person)
        assert plan == cash_flow == [18_000] * 6


@pytest.mark.parametrize("closing", ["open", "archived"])
def test_a_bill_that_a_fund_paid_early_is_not_taken_from_the_surplus(home, set_today, closing):
    today = date(2026, 11, 30)
    set_today(today)
    home.pay()
    item = home.item(due=date(2026, 12, 2))
    fund = home.fund(item, BILL)
    payment = home.payment(date(2026, 11, 29))
    assert len(apply_fund_draw_downs(today=today)) == 1
    if closing == "archived":
        set_savings_goal_archived(home.owner, fund, True)

    for person in home.people:
        assert _surplus(person, today=today)[0] == format_minor(PAY)
        assert _cash_flow(person, today=today)[0].net_minor == PAY
    # The plan's amounts depend on the fund's account and on the payment's.
    plan = build_funding_plan(home.owner, today=today)
    assert {fund.linked_account_id, payment.account_id} <= plan_account_ids(home.owner, plan)


def test_a_late_payment_that_is_still_to_come_uses_the_fund_first(home, set_today):
    today = date(2026, 11, 12)
    set_today(today)
    home.pay()
    home.fund(home.item(amount=20_000, due=date(2026, 11, 10), cadence=Cadence.MONTHLY), 20_000)

    assert _surplus(home.owner, today=today) == _money(PAY - 20_000, PAY - 20_000, PAY - 20_000)
    home.payment(today, 20_000)
    apply_fund_draw_downs(today=today)
    assert _surplus(home.owner, today=today) == _money(PAY - 20_000, PAY - 20_000, PAY - 20_000)


def test_a_yearly_bill_leaves_the_surplus_once_in_two_years(home):
    home.pay()
    home.fund(home.item(cadence=Cadence.ANNUAL), BILL)

    surplus = _surplus(home.owner, horizon=24)
    # December 2026 is paid from the fund, December 2027 is not.
    assert surplus == _money(*[PAY] * 12, PAY - BILL, *[PAY] * 11)
    paid = [getattr(row, "paid_from_fund_minor", 0) for row in _cash_flow(home.owner)[0].contributions
            if row.source != SOURCE_SET_ASIDE]
    assert sum(paid) == BILL


# -- 2: a payment from before the link settles that due date --


LINKED = date(2026, 11, 5)


@pytest.mark.parametrize("cadence, due", [
    (Cadence.ANNUAL, date(2027, 11, 3)), (Cadence.QUARTERLY, date(2027, 2, 3)), (Cadence.MONTHLY, date(2026, 12, 3)),
    (Cadence.WEEKLY, date(2026, 11, 10)), (Cadence.ONE_TIME, None),
])
def test_a_payment_from_before_the_link_settles_its_due_date(home, cadence, due):
    home.payment(date(2026, 11, 3))
    fund = home.fund(home.item(due=date(2026, 11, 3), cadence=cadence), 0, linked_on=LINKED)

    for person in home.people:
        progress = goal_progress(person, fund, today=TODAY)
        assert (progress.due_date, progress.finished) == (due, due is None)
        assert [row.target_date for row in visible_savings_goal_dates(person, today=TODAY)] == ([due] if due else [])
        (row,) = json.loads(savings_goals(person, {}).text)["rows"]
        assert row["target_date"] == (due.isoformat() if due else None)
        assert [row.due_date for row in build_funding_plan(person, today=TODAY).rows] == ([due] if due else [])
    if cadence == Cadence.ANNUAL:
        (row,) = monthly_set_asides(home.owner, today=TODAY).rows
        assert row.suggested_minor == 10_000
    # Nothing is stored and no money moves: the payment was not made from the fund.
    assert apply_fund_draw_downs(today=TODAY) == [] and not FundEntry.objects.exists()


def test_the_fund_keeps_its_money_when_an_earlier_payment_settles_the_date(home):
    home.payment(date(2026, 11, 3))
    fund = home.fund(home.item(due=date(2026, 11, 3), cadence=Cadence.ANNUAL), 50_000, linked_on=LINKED)
    # A second charge after the link is not this due date's payment again.
    home.payment(date(2026, 11, 6), 100_000)

    assert apply_fund_draw_downs(today=date(2026, 11, 7)) == []
    assert assigned_minor(fund) == 50_000


def test_a_payment_another_fund_recorded_for_the_bill_keeps_its_due_date_paid(home):
    """The first fund paid the bill early. The second one doesn't pay it again from another bill's charge."""
    item = home.item(name="Synthetic Insurance", amount=11_000, due=date(2026, 11, 6), cadence=Cadence.MONTHLY)
    first = home.fund(item, 11_000)
    home.payment(date(2026, 11, 4), 11_000, description="SYNTHETIC INSURANCE HOME")
    assert len(apply_fund_draw_downs(today=date(2026, 11, 4))) == 1
    link_item(first, None, linked_on=None)
    second = home.fund(item, 11_000, name="Synthetic Second Fund", linked_on=LINKED)

    home.payment(date(2026, 11, 6), 10_000, description="SYNTHETIC INSURANCE AUTO")
    assert apply_fund_draw_downs(today=date(2026, 11, 7)) == []
    assert assigned_minor(second) == 11_000


def test_a_more_exact_name_keeps_another_bills_charge_away(home):
    item = home.item(name="Synthetic Insurance", amount=11_000, due=date(2026, 11, 6), cadence=Cadence.MONTHLY)
    home.payment(date(2026, 11, 4), 10_000, description="SYNTHETIC INSURANCE AUTO")
    fund = home.fund(item, 11_000, linked_on=LINKED)
    assert goal_progress(home.owner, fund, today=TODAY).due_date == date(2026, 12, 6)

    PlannedItem.objects.filter(pk=item.pk).update(name="Synthetic Insurance Home")
    fund.refresh_from_db()
    assert goal_progress(home.owner, fund, today=TODAY).due_date == date(2026, 11, 6)


# The bill is 110.00, due on November 6, and the fund is linked on November 5.
@pytest.mark.parametrize("before, after, draws", [
    ((date(2026, 11, 4), 10_000), (date(2026, 11, 6), 11_000), True),
    # As many days from the due date: the nearer amount decides, and then the earlier payment.
    ((date(2026, 11, 4), 10_000), (date(2026, 11, 8), 11_000), True),
    ((date(2026, 11, 4), 11_000), (date(2026, 11, 8), 10_000), False),
    ((date(2026, 11, 4), 11_000), (date(2026, 11, 8), 11_000), False),
    ((date(2026, 11, 4), 10_000), (date(2026, 11, 9), 11_000), False),
])
def test_the_payment_that_fits_the_due_date_best_counts_before_or_after_the_link(home, before, after, draws):
    """Two bills of one merchant: a charge for the other one, from before the link, does not replace the real payment."""
    due = date(2026, 11, 6)
    home.payment(*before, description="SYNTHETIC INSURANCE AUTO")
    item = home.item(name="Synthetic Insurance", amount=11_000, due=due, cadence=Cadence.MONTHLY)
    fund = home.fund(item, 11_000, linked_on=LINKED)
    assert apply_fund_draw_downs(today=TODAY) == []

    home.payment(*after, description="SYNTHETIC INSURANCE HOME")
    entries = [entry for day in (6, 7, 8, 9, 10) for entry in apply_fund_draw_downs(today=date(2026, 11, day))]
    assert [(entry.occurrence_date, entry.amount_minor) for entry in entries] == ([(due, -11_000)] if draws else [])
    assert assigned_minor(fund) == (0 if draws else 11_000)
    # Paid once either way: every page goes on to December.
    for person in home.people:
        assert goal_progress(person, fund, today=date(2026, 11, 7)).due_date == date(2026, 12, 6)
        calendar = build_month(person, year=2026, month=11, today=due, account_ids=[home.checking.pk])
        assert not [item for row in calendar.days for item in row.items if item.expected]


@pytest.mark.parametrize("paid_on, account", [(date(2026, 10, 30), "checking"), (date(2026, 11, 4), "other")])
def test_an_early_or_late_payment_from_any_account_the_fund_reads_settles_it(home, paid_on, account):
    home.payment(paid_on, 100_000, account=home.account("Synthetic Other") if account == "other" else None)
    fund = home.fund(home.item(due=date(2026, 11, 3), cadence=Cadence.ANNUAL), 0, linked_on=LINKED)

    assert goal_progress(home.owner, fund, today=TODAY).due_date == date(2027, 11, 3)


@pytest.mark.parametrize("change", ["amount", "date", "name", "income", "archived", "last year"])
def test_a_payment_that_a_linked_fund_would_not_take_settles_nothing(home, change):
    on = {"date": date(2026, 10, 28), "last year": date(2025, 11, 3)}.get(change, date(2026, 11, 3))
    row = home.payment(on, {"amount": 80_000, "income": -BILL}.get(change, BILL),
                       description="SYNTHETIC GROCER" if change == "name" else "SYNTHETIC CAR INSURANCE")
    if change == "archived":
        Transaction.objects.filter(pk=row.pk).update(status=Transaction.Status.ARCHIVED, archived_at=timezone.now())
    fund = home.fund(home.item(due=date(2025, 11, 3), cadence=Cadence.ANNUAL), 0, linked_on=LINKED)

    assert goal_progress(home.owner, fund, today=TODAY).due_date == date(2026, 11, 3)


def test_last_months_payment_does_not_settle_this_months_date(home):
    home.payment(date(2026, 10, 3))
    fund = home.fund(home.item(due=date(2026, 9, 3), cadence=Cadence.MONTHLY), 0, linked_on=LINKED)

    assert goal_progress(home.owner, fund, today=TODAY).due_date == date(2026, 11, 3)


def test_a_household_fund_does_not_read_a_private_payment(db, set_today):
    home = Home(shared=True)
    own = make_account(home.owner, name="Synthetic Own Checking", account_type=Account.Type.CHECKING)
    home.payment(date(2026, 11, 3), account=own)
    fund = home.fund(home.item(due=date(2026, 11, 3), cadence=Cadence.ANNUAL), 0, linked_on=LINKED)

    for person in home.people:
        assert goal_progress(person, fund, today=TODAY).due_date == date(2026, 11, 3)


def test_the_payment_an_earlier_fund_recorded_settles_the_date_for_the_next_fund(home):
    item = home.item(due=date(2026, 11, 3), cadence=Cadence.ANNUAL)
    first = home.fund(item, BILL)
    home.payment(date(2026, 11, 3))
    (entry,) = apply_fund_draw_downs(today=date(2026, 11, 4))
    link_item(first, None, linked_on=None)
    second = home.fund(item, 0, name="Synthetic Second", linked_on=LINKED)
    assert goal_progress(home.owner, second, today=TODAY).due_date == date(2027, 11, 3)

    # Undone means "not this payment".
    undo_draw_down(home.owner, entry)
    assert goal_progress(home.owner, second, today=TODAY).due_date == date(2026, 11, 3)


def test_a_bill_paid_early_before_the_link_is_not_projected_again(home, set_today):
    today = date(2026, 11, 30)
    set_today(today)
    home.pay()
    home.payment(date(2026, 11, 28))
    home.fund(home.item(due=date(2026, 12, 2)), 0, linked_on=today)

    for person in home.people:
        assert _surplus(person, today=today)[0] == format_minor(PAY)
        assert _cash_flow(person, today=today)[0].net_minor == PAY


# -- 3: a payment that a fund has recorded ends the calendar's late expense --


DUE = date(2026, 11, 3)


def _late(person, account, *, today=TODAY, scope=""):
    """The names the calendar expects today, today's balance, and whether the low-balance warning is open."""
    save_calendar_settings(person, account_ids=[account.pk], threshold_minor=100_000)
    calendar = build_month(person, year=2026, month=11, today=today, scope=scope, account_ids=[account.pk])
    day = next(row for row in calendar.days if row.date == today)
    names = [item.name for item in day.items]
    assert [entry.item.name for entry in calendar.upcoming if entry.date == today] == names
    return names, day.balance_minor, first_below_in_next_days(person, today=today) == today


STILL_LATE = (["Synthetic Car Insurance"], 200_000 - BILL, True)
SETTLED = ([], 200_000, False)


@pytest.mark.parametrize("paid_on, amount", [(DUE, BILL), (date(2026, 10, 30), BILL), (date(2026, 11, 4), 100_000)])
def test_a_payment_the_fund_recorded_ends_the_late_expense(home, paid_on, amount):
    fund = home.fund(home.item(due=DUE, cadence=Cadence.ANNUAL), BILL)
    payment = home.payment(paid_on, amount, account=home.account("Synthetic Other"))
    for person in home.people:
        assert _late(person, home.checking) == STILL_LATE

    (entry,) = apply_fund_draw_downs(today=TODAY)
    for person in home.people:
        assert goal_progress(person, fund, today=TODAY).due_date == date(2027, 11, 3)
        for scope in ("", fund.scope):
            assert _late(person, home.checking, scope=scope) == SETTLED

    # It comes back while its late days last, and not after them.
    if amount == BILL:
        undo_draw_down(home.owner, entry)
    else:
        Transaction.objects.filter(pk=payment.pk).update(status=Transaction.Status.ARCHIVED, archived_at=timezone.now())
    for person in home.people:
        assert _late(person, home.checking) == STILL_LATE
        assert _late(person, home.checking, today=DUE + timedelta(days=5)) == STILL_LATE
        assert _late(person, home.checking, today=DUE + timedelta(days=6)) == SETTLED


def test_an_undone_payment_does_not_end_the_expense_by_its_amount(home):
    home.fund(home.item(due=DUE), BILL)
    home.payment(DUE)
    (entry,) = apply_fund_draw_downs(today=TODAY)
    assert _late(home.owner, home.checking)[0] == []

    undo_draw_down(home.owner, entry)
    assert _late(home.owner, home.checking)[0] == ["Synthetic Car Insurance"]


@pytest.mark.parametrize("change", ["unlinked", "account deleted"])
def test_an_unlinked_payment_brings_the_expense_back(home, change):
    fund = home.fund(home.item(due=DUE), BILL)
    other = home.account("Synthetic Other")
    payment = home.payment(DUE, account=other)
    (entry,) = apply_fund_draw_downs(today=TODAY)
    assert _late(home.owner, home.checking) == SETTLED

    if change == "unlinked":
        link_item(fund, None, linked_on=None)
    else:
        payment.delete()
        entry.refresh_from_db()
        assert entry.transaction_id is None
    assert _late(home.owner, home.checking) == STILL_LATE


def test_a_late_expense_stays_for_a_member_who_cannot_see_the_payments_account(db, set_today):
    home = Home(shared=True)
    home.fund(home.item(due=DUE), BILL)
    other = home.account("Synthetic Other")
    home.payment(DUE, account=other)
    apply_fund_draw_downs(today=TODAY)
    Account.objects.filter(pk=other.pk).update(scope=Account.Scope.PRIVATE, household=None, share_mode="")

    assert _late(home.owner, home.checking) == SETTLED
    assert _late(home.member, home.checking) == STILL_LATE


def test_one_payment_ends_only_the_bill_whose_fund_recorded_it(home):
    """Two funds, two bills of the same amount on the same day: the payment is Tuition's, not Car Insurance's."""
    home.fund(home.item(amount=20_000, due=DUE), 20_000)
    home.fund(home.item(name="Synthetic Tuition", amount=20_000, due=DUE), 20_000, name="Synthetic School")
    home.payment(DUE, 20_000, description="SYNTHETIC TUITION")
    apply_fund_draw_downs(today=TODAY)

    names, balance, _warned = _late(home.owner, home.checking)
    assert (names, balance) == (["Synthetic Car Insurance"], 200_000 - 2 * 20_000)
    home.payment(date(2026, 11, 4), 20_000)
    apply_fund_draw_downs(today=TODAY)
    assert _late(home.owner, home.checking)[:2] == ([], 200_000 - 2 * 20_000)


def test_a_payment_a_private_fund_recorded_does_not_change_the_other_members_calendar(db, set_today):
    home = Home(shared=True)
    home.item(amount=20_000, due=DUE)
    own = make_account(home.owner, name="Synthetic Own Savings")
    add_balance(own, 50_000)
    fund = make_fund(home.owner, own, name="Synthetic Own Fund", target=20_000)
    link_item(fund, make_item(home.owner, amount=20_000, start=DUE), linked_on=date(2026, 9, 1))
    home.payment(DUE, 20_000)
    assert len(apply_fund_draw_downs(today=TODAY)) == 1

    # For the member, the amount decides as it did before: nothing tells them of the private fund.
    assert _late(home.member, home.checking)[0] == []


def test_a_payment_from_before_the_link_ends_the_late_expense_too(home):
    home.payment(DUE, 100_000, account=home.account("Synthetic Other"))
    home.fund(home.item(due=DUE, cadence=Cadence.ANNUAL), 0, linked_on=LINKED)

    for person in home.people:
        assert _late(person, home.checking) == SETTLED


@pytest.mark.parametrize("cadence", [Cadence.ONE_TIME, Cadence.WEEKLY, Cadence.MONTHLY])
def test_a_date_corrected_after_the_payment_does_not_bring_the_bill_back(home, cadence):
    item = home.item(due=DUE, cadence=cadence)
    home.fund(item, BILL)
    home.payment(DUE)
    assert len(apply_fund_draw_downs(today=TODAY)) == 1
    PlannedItem.objects.filter(pk=item.pk).update(start_date=DUE - timedelta(days=1))

    for person in home.people:
        assert _late(person, home.checking)[:2] == ([], 200_000 - BILL)


def test_a_payment_recorded_for_a_corrected_date_still_ends_no_other_bill(home):
    item = home.item(amount=20_000, due=DUE)
    home.fund(item, 20_000)
    home.item(name="Synthetic A Bill", amount=20_000, due=DUE)
    home.payment(DUE, 20_000)
    apply_fund_draw_downs(today=TODAY)
    PlannedItem.objects.filter(pk=item.pk).update(start_date=DUE - timedelta(days=1))
    assert _late(home.owner, home.checking)[0] == ["Synthetic A Bill"]

    # A second payment is the other bill's, whichever of the two is matched first.
    home.payment(date(2026, 11, 4), 20_000, description="SYNTHETIC A PAYMENT")
    assert _late(home.owner, home.checking)[0] == []


def test_a_corrected_bill_uses_its_own_payment_before_another_bills(home):
    item = home.item(amount=20_000, due=DUE)
    home.fund(item, 20_000)
    home.payment(date(2026, 11, 4), 20_000)
    apply_fund_draw_downs(today=TODAY)
    PlannedItem.objects.filter(pk=item.pk).update(start_date=DUE - timedelta(days=1))
    home.item(name="Synthetic Tuition", amount=20_000, due=DUE)
    home.payment(DUE, 20_000, description="SYNTHETIC TUITION")

    assert _late(home.owner, home.checking)[0] == []


def test_a_payment_recorded_for_a_date_the_bill_still_has_does_not_end_another_one(home):
    """A yearly bill paid five days early becomes a weekly one that started a week before: that week is unpaid."""
    item = home.item(amount=20_000, due=date(2026, 11, 10), cadence=Cadence.ANNUAL)
    home.fund(item, 20_000)
    home.payment(TODAY, 20_000)
    assert len(apply_fund_draw_downs(today=TODAY)) == 1
    PlannedItem.objects.filter(pk=item.pk).update(start_date=DUE, cadence=Cadence.WEEKLY)

    assert _late(home.owner, home.checking)[0] == ["Synthetic Car Insurance"]


# -- 5: a bill that is paid early leaves the calendar as soon as its fund knows --


SOON = date(2026, 11, 8)


def _expected(person, account, *, today=TODAY, scope=""):
    """The days the calendar expects a bill on, the month's last balance, and the day of the low-balance warning."""
    save_calendar_settings(person, account_ids=[account.pk], threshold_minor=100_000)
    calendar = build_month(person, year=2026, month=11, today=today, scope=scope, account_ids=[account.pk])
    days = [row.date for row in calendar.days for item in row.items if item.expected]
    assert [entry.date for entry in calendar.upcoming] == [day for day in days if day < today + timedelta(days=7)]
    return days, calendar.days[-1].balance_minor, first_below_in_next_days(person, today=today)


COMING = ([SOON], 200_000 - BILL, SOON)
GONE = ([], 200_000, None)


@pytest.mark.parametrize("undo", ["undone", "import undone", "unlinked", "account deleted"])
def test_a_bill_paid_early_leaves_the_calendar_at_once_and_comes_back(home, undo):
    fund = home.fund(home.item(due=SOON, cadence=Cadence.ANNUAL), BILL)
    payment = home.payment(date(2026, 11, 4), 110_000, account=home.account("Synthetic Other"))
    for person in home.people:
        assert _expected(person, home.checking) == COMING

    (entry,) = apply_fund_draw_downs(today=TODAY)
    for person in home.people:
        for scope in ("", fund.scope):
            assert _expected(person, home.checking, scope=scope) == GONE
        assert _expected(person, home.checking, today=SOON) == GONE
    # Also with no account chosen, when there is no balance to show.
    calendar = build_month(home.owner, year=2026, month=11, today=TODAY)
    assert not [item for row in calendar.days for item in row.items if item.expected]

    if undo == "undone":
        undo_draw_down(home.owner, entry)
    elif undo == "import undone":
        Transaction.objects.filter(pk=payment.pk).update(status=Transaction.Status.ARCHIVED, archived_at=timezone.now())
    elif undo == "unlinked":
        link_item(fund, None, linked_on=None)
    else:
        payment.delete()
    for person in home.people:
        assert _expected(person, home.checking) == COMING


def test_only_the_paid_date_of_a_repeating_bill_leaves_the_calendar(home):
    home.fund(home.item(amount=10_000, due=SOON, cadence=Cadence.WEEKLY), 10_000)
    home.payment(date(2026, 11, 5), 10_000, account=home.account("Synthetic Other"))
    assert len(apply_fund_draw_downs(today=TODAY)) == 1

    days = [date(2026, 11, 15), date(2026, 11, 22), date(2026, 11, 29)]
    assert _expected(home.owner, home.checking)[:2] == (days, 200_000 - 3 * 10_000)


def test_a_bill_paid_early_stays_for_a_member_who_cannot_see_the_payments_account(db, set_today):
    home = Home(shared=True)
    home.fund(home.item(due=SOON), BILL)
    other = home.account("Synthetic Other")
    home.payment(date(2026, 11, 4), account=other)
    apply_fund_draw_downs(today=TODAY)
    Account.objects.filter(pk=other.pk).update(scope=Account.Scope.PRIVATE, household=None, share_mode="")

    assert _expected(home.owner, home.checking) == GONE
    assert _expected(home.member, home.checking) == COMING


def test_a_bill_paid_early_before_the_link_leaves_the_calendar(home):
    home.payment(date(2026, 11, 4), account=home.account("Synthetic Other"))
    home.fund(home.item(due=SOON), 0, linked_on=LINKED)

    for person in home.people:
        assert _expected(person, home.checking) == GONE


def test_a_bill_due_today_that_is_paid_from_the_chosen_account_counts_once(home):
    home.fund(home.item(due=TODAY), BILL)
    home.payment(TODAY)
    assert _expected(home.owner, home.checking)[1] == 200_000 - 2 * BILL
    apply_fund_draw_downs(today=TODAY)
    assert _expected(home.owner, home.checking)[:2] == ([], 200_000 - BILL)


# -- one payment settles one date of one bill, whichever fund or page asks --


CAR_DUE, HOUSE_DUE = date(2026, 11, 3), date(2026, 11, 6)


def _two_bills(home, linked_on, *, house_first=False):
    """Two 1,200.00 bills of one category, due three days apart, each with an empty fund: {name: fund}."""
    category = Category.objects.create(
        household=home.owner.memberships.get().household, name="Synthetic Insurance Costs")
    bills = [("Synthetic Car Insurance", CAR_DUE), ("Synthetic Home Insurance", HOUSE_DUE)]
    funds = {}
    for name, due in reversed(bills) if house_first else bills:
        item = home.item(name=name, due=due, cadence=Cadence.ANNUAL)
        item.category = category
        item.save()
        funds[name] = home.fund(item, 0, name=f"{name} Fund", linked_on=linked_on)
    return funds, category


def _views(home, person, *, today=TODAY):
    """What each page says of the two bills: the calendar, Savings goals, the alert, the plan, Cash flow."""
    days, balance, alert = _expected(person, home.checking, today=today)
    goals = {
        goal.name: goal_progress(person, goal, today=today).due_date
        for goal in SavingsGoal.objects.visible_to(person).filter(share_of_account=True)
    }
    return days, balance, alert, goals, _surplus(person, today=today), [
        month.net_minor for month in _cash_flow(person, today=today)]


@pytest.mark.parametrize("house_first", [False, True])
@pytest.mark.parametrize("linked_on", [date(2026, 9, 1), LINKED])
def test_one_payment_settles_one_bill_whichever_fund_is_asked_first(home, linked_on, house_first):
    payment = home.payment(CAR_DUE, account=home.account("Synthetic Other"), description="SYNTHETIC PREMIUM")
    funds, category = _two_bills(home, linked_on, house_first=house_first)
    Transaction.objects.filter(pk=payment.pk).update(category=category)

    for _refresh in range(2):
        apply_fund_draw_downs(today=TODAY)
        for person in home.people:
            days, _balance, alert, goals, *_plan = _views(home, person)
            assert (days, alert) == ([HOUSE_DUE], HOUSE_DUE)
            assert goals == {funds["Synthetic Car Insurance"].name: date(2027, 11, 3),
                             funds["Synthetic Home Insurance"].name: HOUSE_DUE}


@pytest.mark.parametrize("house_first", [False, True])
def test_two_payments_from_before_the_link_settle_both_bills(home, house_first):
    """Both are nearer to the first due date. The one that fits it best takes it, and the other pays the second bill."""
    ids = [home.payment(day, description="SYNTHETIC PREMIUM").pk for day in (CAR_DUE, date(2026, 11, 4))]
    _funds, category = _two_bills(home, LINKED, house_first=house_first)
    Transaction.objects.filter(pk__in=ids).update(category=category)

    for person in home.people:
        assert _views(home, person)[0] == []


def test_a_payment_goes_to_the_second_bill_when_the_first_ones_link_comes_later(home):
    """The first link alone takes the payment. Linking the bill it fits better gives it back."""
    payment = home.payment(CAR_DUE, description="SYNTHETIC PREMIUM")
    funds, category = _two_bills(home, LINKED)
    Transaction.objects.filter(pk=payment.pk).update(category=category)
    car = funds["Synthetic Car Insurance"]
    item = car.funds_planned_item
    link_item(car, None, linked_on=None)
    assert goal_progress(home.owner, funds["Synthetic Home Insurance"], today=TODAY).due_date == date(2027, 11, 6)
    link_item(car, item, linked_on=LINKED)
    assert goal_progress(home.owner, funds["Synthetic Home Insurance"], today=TODAY).due_date == HOUSE_DUE
    assert _expected(home.owner, home.checking)[0] == [HOUSE_DUE]


@pytest.mark.parametrize("today, due, paid_on", [
    (date(2026, 11, 30), date(2026, 12, 2), date(2026, 11, 28)), (TODAY, DUE, date(2026, 11, 1)),
])
@pytest.mark.parametrize("linked_early", [True, False])
@pytest.mark.parametrize("close", [None, set_savings_goal_archived, set_savings_goal_completed])
def test_a_closed_fund_agrees_everywhere(home, set_today, close, linked_early, today, due, paid_on):
    set_today(today)
    home.pay()
    home.payment(paid_on, 119_000, account=home.account("Synthetic Other"))
    fund = home.fund(home.item(due=due), 0, linked_on=date(2026, 9, 1) if linked_early else today)
    apply_fund_draw_downs(today=today)
    if close:
        close(home.owner, fund, True)

    paid = linked_early or close is None
    for person in home.people:
        calendar = build_month(person, year=2026, month=12, today=today, account_ids=[home.checking.pk])
        listed = [item.name for row in calendar.days for item in row.items if item.expected]
        net = PAY if paid or due < DECEMBER else PAY - BILL
        assert ("Synthetic Car Insurance" in listed) == (net != PAY)
        assert _cash_flow(person, today=today)[0].net_minor == net
        assert _surplus(person, today=today)[0] == format_minor(net)
        if due < today:
            assert _late(person, home.checking)[0] == ([] if paid else ["Synthetic Car Insurance"])


@pytest.mark.parametrize("private_first", [False, True])
@pytest.mark.parametrize("private_linked_on", [date(2026, 9, 1), LINKED])
def test_a_private_fund_never_changes_what_the_household_sees(db, set_today, private_linked_on, private_first):
    """A member's own bill fits a payment on a household account better. Nobody can tell from the household's bill."""
    home = Home(shared=True)
    alone = Home.__new__(Home)
    alone.__dict__.update(home.__dict__, household=None, people=[home.owner])
    alone.savings = alone.account("Synthetic Own Checking")
    home.payment(CAR_DUE, description="SYNTHETIC INSURANCE")

    def household():
        return home.fund(home.item(name="Synthetic Insurance", due=HOUSE_DUE), 0, linked_on=LINKED)

    def private():
        item = alone.item(name="Synthetic Insurance", due=CAR_DUE)
        return alone.fund(item, 0, name="Synthetic Own Fund", linked_on=private_linked_on)

    if private_first:
        own = private()
        apply_fund_draw_downs(today=TODAY)
        shared = household()
    else:
        shared = household()
        before = _views(home, home.member)
        own = private()
        assert _views(home, home.member) == before
    seen = _views(home, home.member)
    apply_fund_draw_downs(today=TODAY)
    assert _views(home, home.member) == seen
    # The household's bill is paid for both members, with or without the private fund.
    for person in home.people:
        assert goal_progress(person, shared, today=TODAY).due_date is None
        assert HOUSE_DUE not in _expected(person, home.checking)[0]
    SavingsGoal.objects.filter(pk=own.pk).update(status=SavingsGoal.Status.ARCHIVED, archived_at=timezone.now())
    assert _views(home, home.member) == seen


def test_a_private_fund_leaves_a_payment_that_settles_a_household_bill(db, set_today):
    home = Home(shared=True)
    alone = Home.__new__(Home)
    alone.__dict__.update(home.__dict__, household=None, people=[home.owner])
    alone.savings = alone.account("Synthetic Own Checking")
    home.payment(CAR_DUE, description="SYNTHETIC INSURANCE")
    home.fund(home.item(name="Synthetic Insurance", due=HOUSE_DUE), 0, linked_on=LINKED)
    own = alone.fund(alone.item(name="Synthetic Insurance", due=CAR_DUE), 0, name="Synthetic Own Fund")

    assert apply_fund_draw_downs(today=TODAY) == []
    assert goal_progress(home.owner, own, today=TODAY).due_date == CAR_DUE


def test_two_members_private_funds_do_not_change_each_other(db, set_today):
    home = Home(shared=True)
    home.payment(CAR_DUE, description="SYNTHETIC INSURANCE")
    funds = []
    for person in home.people:
        account = make_account(person, name="Synthetic Own Checking", account_type=Account.Type.CHECKING)
        item = make_item(person, name="Synthetic Insurance", amount=BILL, start=CAR_DUE, cadence=Cadence.ONE_TIME)
        fund = make_fund(person, account, name="Synthetic Own Fund", target=BILL)
        link_item(fund, item, linked_on=LINKED)
        funds.append(fund)
        assert goal_progress(person, fund, today=TODAY).due_date is None
    # One fund linked before the payment records it. The other member's bill does not come back.
    SavingsGoal.objects.filter(pk=funds[0].pk).update(planned_item_linked_on=date(2026, 9, 1))
    assert len(apply_fund_draw_downs(today=TODAY)) == 1
    assert [goal_progress(goal.owner, goal, today=TODAY).due_date for goal in funds] == [None, None]
