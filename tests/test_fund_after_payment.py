"""Once a sinking fund's bill is paid, every page shows the next due date or none (#1072, finds 8 and 15).

Synthetic data only.
"""

import json
from datetime import date

import pytest
from django.urls import reverse

from finance.ai.lookup_tools import savings_goals
from finance.fund_draw_downs import apply_fund_draw_downs
from finance.fund_services import assign_to_fund, release_from_fund
from finance.models import Account, PlannedItem, SavingsGoal
from finance.monthly_review import review_for_viewer
from finance.planning_services import visible_savings_goal_dates
from finance.savings_goal_plan import build_funding_plan, set_savings_buffer
from finance.savings_goal_services import goal_progress
from tests.test_chat import make_member
from tests.test_sinking_funds import (
    add_balance,
    link_item,
    make_account,
    make_fund,
    make_item,
    make_person,
    make_transaction,
    signed_in,
)

PAID_ON = date(2026, 12, 10)
NEXT_DUE = date(2027, 12, 10)
TODAY = date(2026, 12, 12)


@pytest.fixture(params=[PlannedItem.Cadence.ANNUAL, PlannedItem.Cadence.ONE_TIME])
def paid(request, db, monkeypatch):
    """A full, time-sensitive fund whose 1,200.00 bill was paid two days ago, and a trip after it."""
    monkeypatch.setattr("django.utils.timezone.localdate", lambda *args, **kwargs: TODAY)
    _user, owner, _household = make_member("owner")
    set_savings_buffer(owner, 0)
    savings = make_account(owner)
    checking = make_account(owner, name="Synthetic Checking", account_type=Account.Type.CHECKING)
    add_balance(savings, 200_000)
    item = make_item(owner, amount=120_000, start=PAID_ON, cadence=request.param)
    fund = make_fund(owner, savings, target=120_000, target_date=PAID_ON, priority=1)
    SavingsGoal.objects.filter(pk=fund.pk).update(time_sensitive=True)
    fund.refresh_from_db()
    link_item(fund, item, linked_on=date(2026, 11, 1))
    assign_to_fund(owner, fund, 120_000, today=date(2026, 11, 5))
    make_item(owner, name="Synthetic pay", amount=60_000, start=date(2027, 1, 1), kind=PlannedItem.Kind.INCOME,
              cadence=PlannedItem.Cadence.MONTHLY)
    SavingsGoal.objects.create(owner=owner, name="Synthetic Trip", target_amount_minor=100_000, priority=2)
    make_transaction(owner, checking, on=PAID_ON, amount_minor=-120_000, description="SYNTHETIC CAR INSURANCE")
    assert len(apply_fund_draw_downs(today=TODAY)) == 1
    return owner, fund, item


def _due(item):
    return NEXT_DUE if item.cadence == PlannedItem.Cadence.ANNUAL else None


def test_the_funding_plan_uses_the_next_due_date_or_leaves_the_paid_fund_out(paid):
    owner, fund, item = paid
    plan = build_funding_plan(owner, today=TODAY)
    rows = {row.goal.name: row for row in plan.rows}

    assert plan.flagged == []
    if _due(item) is None:
        # Nothing is left to save for, so the trip gets the whole surplus: 600.00 in January and in February.
        assert list(rows) == ["Synthetic Trip"]
        assert rows["Synthetic Trip"].funded_month == date(2027, 2, 1)
    else:
        assert (rows[fund.name].due_date, rows[fund.name].check) == (NEXT_DUE, "on_time")
    page = signed_in(owner).get(reverse("savings-goal-plan")).content.decode()
    assert "2026-12-10" not in page and "Misses target" not in page
    assert ("2027-12-10" in page) == (_due(item) is not None)


def test_a_goal_that_waits_on_a_paid_one_time_fund_is_not_held_back(paid):
    owner, fund, item = paid
    SavingsGoal.objects.filter(name="Synthetic Trip").update(depends_on=fund)
    rows = {row.goal.name: row for row in build_funding_plan(owner, today=TODAY).rows}

    # The yearly fund fills first: 1,200.00 by February, then the trip by April.
    assert rows["Synthetic Trip"].funded_month == (date(2027, 2, 1) if _due(item) is None else date(2027, 4, 1))


def test_home_chat_and_the_goals_page_show_the_same_date(paid):
    owner, fund, item = paid
    due = _due(item)

    assert goal_progress(owner, fund, today=TODAY).due_date == due
    home = {row.name: row.target_date for row in visible_savings_goal_dates(owner, today=TODAY)}
    assert home == ({fund.name: due} if due else {})
    result = savings_goals(owner, {})
    row = next(row for row in json.loads(result.text)["rows"] if row["id"] == fund.pk)
    assert row["target_date"] == (due.isoformat() if due else None)
    assert ("projected_completion" in row) == (due is not None)
    assert "2026-12-10" not in result.text + "".join(figure["label"] for figure in result.figures)
    # The date is the planned item's, so the conversation is tied to that item.
    assert item.pk in result.planned_item_ids


def test_home_lists_goals_by_the_date_shown(paid):
    owner, fund, item = paid
    SavingsGoal.objects.create(
        owner=owner, name="Synthetic Sofa", target_amount_minor=50_000, target_date=date(2027, 6, 1)
    )
    # A stored date is only a stand-in for the item's: a fund without one is due when its item is.
    SavingsGoal.objects.filter(pk=fund.pk).update(target_date=None)

    names = [row.name for row in visible_savings_goal_dates(owner, today=TODAY)]
    assert names == (["Synthetic Sofa", fund.name] if _due(item) else ["Synthetic Sofa"])


def test_a_fund_without_a_planned_item_keeps_its_own_date(db):
    owner = make_person("owner")
    fund = make_fund(owner, make_account(owner), target_date=date(2027, 4, 30))

    assert [row.due_date for row in build_funding_plan(owner, today=TODAY).rows] == [fund.target_date]
    assert [row.target_date for row in visible_savings_goal_dates(owner, today=TODAY)] == [fund.target_date]


def test_a_months_review_shows_what_the_fund_held_when_the_month_ended(paid):
    owner, fund, _item = paid
    assign_to_fund(owner, fund, 30_000, today=TODAY)
    release_from_fund(owner, fund, 10_000, today=TODAY)

    def held(month):
        review = review_for_viewer(owner, month, today=date(2027, 1, 5), force=True)
        goal = next(goal for goal in review.facts["savings_goals"] if goal["name"] == fund.name)
        return goal["current_display"], goal["remaining_display"], goal["percent"]

    # Assigned on November 5th, paid out on December 10th, then 300.00 in and 100.00 out.
    assert held(date(2026, 10, 1)) == ("0.00 USD", "1,200.00 USD", 0)
    assert held(date(2026, 11, 1)) == ("1,200.00 USD", "0.00 USD", 100)
    assert held(date(2026, 12, 1)) == ("200.00 USD", "1,000.00 USD", 16)
    assert goal_progress(owner, fund, today=TODAY).current_amount_minor == 20_000
