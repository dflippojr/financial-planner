"""One made-up household: every page that projects its bills counts each one once, in every month (#1068, #1069).

Home, the bills calendar, the low-balance warning, the funding plan and chat's
what-if are read for both members, combined and household scope, and compared
with amounts worked out by hand. Synthetic data only.
"""

import json
from datetime import date

import pytest

from finance.ai.lookup_tools import cash_flow_what_if
from finance.bills_calendar import build_month, first_below_in_next_days, save_calendar_settings
from finance.cash_flow import format_minor
from finance.models import Account, PlannedItem, RecurringSeries, RecurringSeriesMember
from finance.months import add_months
from finance.planning_services import cash_flow_with_projection
from finance.policy_services import current_policy
from finance.savings_goal_plan import build_funding_plan, set_savings_buffer
from tests.test_bills_calendar import add_snapshot, make_series, make_transaction
from tests.test_chat import make_member

TODAY = date(2026, 10, 8)
MONTHS = [add_months(TODAY, offset) for offset in range(1, 7)]  # November 2026 to April 2027
Cadence = PlannedItem.Cadence

# Rent falls on the 12th; "New rent" replaces it from December 20th. The cleaner
# comes every other Monday, and from November 16th a dearer one does. Water is
# due on the 6th and has not posted. Pay arrives on the 1st.
RENT, NEW_RENT, CLEANER, NEW_CLEANER, WATER, PAY = 90_000, 95_000, 2_000, 2_500, 7_000, 300_000
EXPECTED = {
    MONTHS[0]: {("Pay", 1): PAY, ("Water", 6): -WATER, ("Rent", 12): -RENT, ("Cleaner", 2): -CLEANER,
                ("New cleaner", 16): -NEW_CLEANER, ("New cleaner", 30): -NEW_CLEANER},
    MONTHS[1]: {("Pay", 1): PAY, ("Water", 6): -WATER, ("New rent", 20): -NEW_RENT,
                ("New cleaner", 14): -NEW_CLEANER, ("New cleaner", 28): -NEW_CLEANER},
    MONTHS[2]: {("Pay", 1): PAY, ("Water", 6): -WATER, ("New rent", 20): -NEW_RENT,
                ("New cleaner", 11): -NEW_CLEANER, ("New cleaner", 25): -NEW_CLEANER},
    MONTHS[3]: {("Pay", 1): PAY, ("Water", 6): -WATER, ("New rent", 20): -NEW_RENT,
                ("New cleaner", 8): -NEW_CLEANER, ("New cleaner", 22): -NEW_CLEANER},
    MONTHS[4]: {("Pay", 1): PAY, ("Water", 6): -WATER, ("New rent", 20): -NEW_RENT,
                ("New cleaner", 8): -NEW_CLEANER, ("New cleaner", 22): -NEW_CLEANER},
    MONTHS[5]: {("Pay", 1): PAY, ("Water", 6): -WATER, ("New rent", 20): -NEW_RENT,
                ("New cleaner", 5): -NEW_CLEANER, ("New cleaner", 19): -NEW_CLEANER},
}
# What is left of October: water is late, so it counts today.
OCTOBER = {("Water", 8): -WATER, ("Rent", 12): -RENT, ("Cleaner", 19): -CLEANER}


@pytest.fixture
def home(db, monkeypatch):
    monkeypatch.setattr("django.utils.timezone.localdate", lambda *args, **kwargs: TODAY)
    _user, owner, household = make_member("owner")
    _user, member, _household = make_member("member", household=household, policy=current_policy())
    joint = Account.objects.create(
        name="Synthetic Joint", account_type=Account.Type.CHECKING, owner=owner, scope=Account.Scope.HOUSEHOLD,
        household=household, share_mode=Account.ShareMode.CO_OWNED,
    )
    add_snapshot(joint, date(2026, 10, 7), 160_000)
    set_savings_buffer(owner, 0)

    def bill(name, cadence, amount, days):
        """A bill that both members confirmed, each with their own copy of the same charges."""
        copies = [make_series(who, name=name, cadence=cadence, typical_minor=-amount) for who in (owner, member)]
        for day in days:
            charge = make_transaction(owner, joint, transaction_date=day, amount_minor=-amount, description=name)
            for copy in copies:
                RecurringSeriesMember.objects.create(series=copy, transaction=charge)
        return copies

    def plan(name, amount, start, *, cadence=Cadence.MONTHLY, kind=PlannedItem.Kind.EXPENSE, replaces=None):
        PlannedItem.objects.create(
            owner=owner, household=household, scope=PlannedItem.Scope.HOUSEHOLD, name=name, kind=kind,
            amount_minor=amount, start_date=start, cadence=cadence, replaces_series=replaces,
        )

    rent, _copy = bill("Rent", RecurringSeries.Cadence.MONTHLY, RENT, [date(2026, m, 12) for m in (7, 8, 9)])
    _copy, cleaner = bill("Cleaner", RecurringSeries.Cadence.BIWEEKLY, CLEANER,
                          [date(2026, 9, 7), date(2026, 9, 21), date(2026, 10, 5)])
    plan("Pay", PAY, date(2026, 11, 1), kind=PlannedItem.Kind.INCOME)
    plan("Water", WATER, date(2026, 7, 6))
    plan("New rent", NEW_RENT, date(2026, 12, 20), replaces=rent)
    plan("New cleaner", NEW_CLEANER, date(2026, 11, 16), cadence=Cadence.BIWEEKLY, replaces=cleaner)
    return {"owner": owner, "member": member}, joint


@pytest.mark.parametrize("who", ["owner", "member"])
@pytest.mark.parametrize("scope", ["", "household"])
def test_every_page_counts_each_bill_once_in_every_month(home, who, scope):
    people, joint = home
    person = people[who]
    nets = {month: sum(items.values()) for month, items in EXPECTED.items()}

    report = cash_flow_with_projection(
        person, date_from=date(2026, 7, 1), date_to=TODAY, grouping="month", scope=scope, today=TODAY, horizon=6,
    )
    for month in report.projected_periods:
        by_name = {}
        for (name, _day), amount in EXPECTED[month.start].items():
            by_name[name] = by_name.get(name, 0) + abs(amount)
        assert {row.name: row.amount_minor for row in month.contributions} == by_name, month.start
    assert {month.start: month.net_minor for month in report.projected_periods} == nets

    plan = build_funding_plan(person, today=TODAY, scope=scope, horizon=6)
    assert not plan.everyday_minor  # Every past charge belongs to a bill that the projection counts.
    assert {month.start: month.surplus_display for month in plan.months} == {
        month: format_minor(net) for month, net in nets.items()
    }

    chat = json.loads(cash_flow_what_if(person, {"horizon": 6, "scope": scope}).text)
    assert [month["baseline_net_minor"] for month in chat["months"]] == list(nets.values())

    # The calendar's days and its running balance, from today to the end of the last month.
    balance = 160_000
    for month, items in {TODAY.replace(day=1): OCTOBER, **EXPECTED}.items():
        calendar = build_month(
            person, year=month.year, month=month.month, today=TODAY, scope=scope, account_ids=[joint.pk]
        )
        listed = [((item.name, day.date.day), item.amount_minor) for day in calendar.days for item in day.items
                  if item.expected]
        assert len(listed) == len(items) and dict(listed) == items, month
        balance += sum(items.values())
        assert calendar.days[-1].balance_minor == balance, month


@pytest.mark.parametrize("who", ["owner", "member"])
def test_the_low_balance_warning_reads_the_same_bills(home, who):
    people, joint = home
    person = people[who]

    def warned(threshold_minor):
        save_calendar_settings(person, account_ids=[joint.pk], threshold_minor=threshold_minor)
        return first_below_in_next_days(person, today=TODAY)

    # 1,600.00, less water that is late today, less rent on the 12th.
    assert warned(160_000) == TODAY
    assert warned(153_000) == date(2026, 10, 12)
    assert warned(63_000) is None
