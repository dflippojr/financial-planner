"""Cross-view consistency: every view of the same money must agree (#534).

Several pages compute the same money a second time: net worth, the spending
table and its donut, cash flow and the monthly review, the recurring totals,
the projection, the bills calendar and savings goal progress. Each bug in this
class (#443, #510, #507, #508, #522, #509, #571) was wrong but internally
consistent, so a view-level example passed. These properties tie each view
out against another view of the same data and against the generated synthetic
ledger, never against a copy of the code under test. A law that an open bug still breaks is
xfail(strict=True) with that bug's number and its shrunk counterexample.
"""

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from hypothesis import example, given
from hypothesis import strategies as st

from finance.bills_calendar import build_month, calendar_inputs_and_ended
from finance.budget_services import budget_coverage, save_budget
from finance.bulk_edit_services import ACTION_MARK_UNTRACKED, apply_bulk_edit
from finance.cash_flow import (
    cash_flow_report,
    format_minor,
    selected_accounts,
    spending_by_category_key_by_window,
    spending_by_category_report,
    spending_chart_data,
)
from finance.category_services import assign_category
from finance.ledger_counting import income_and_spending_totals
from finance.refund_links import link_refund
from finance.transfer_pairing import confirm_transfer_pair
from finance.csv_import.services import undo_import_batch
from finance.lifecycle_services import archive_account
from finance.models import (
    Account,
    BalanceSnapshot,
    Budget,
    Category,
    CategoryRule,
    PlannedItem,
    RecurringSeries,
    SavingsGoal,
    Transaction,
    TransferPair,
)
from finance.monthly_review import review_for_viewer
from finance.months import add_months, month_end
from finance.net_worth import net_worth_report
from finance.rule_services import apply_rule, save_category_rule
from finance.planning_services import (
    cash_flow_with_projection,
    projected_months_for,
    projection_inputs_and_ended,
    save_planned_item,
)
from finance.savings_goal_plan import build_funding_plan
from finance.savings_goal_services import goal_progress
from finance.untracked_transfers import mark_untracked_transfer
from finance.snapshot_services import record_manual_snapshot
from finance.year_end import year_end_report
from tests.page_payload import json_script_payload
from tests.test_recurring_review import add_member, make_series
from tests.test_savings_goal_plan import make_confirmed_series

from . import harness as ledger
from .strategies import CAPITAL_ONE, EARLIEST, HUNTINGTON, LATEST, MAX_MINOR, Row, amounts, shifted

pytestmark = [pytest.mark.property, pytest.mark.django_db]

HOUSEHOLD = Account.Scope.HOUSEHOLD
PRIVATE = Account.Scope.PRIVATE
# The reports below run with an explicit "today" after every generated actual.
TODAY = date(2026, 10, 15)
# Four closed months of activity keep each example's reports small.
FIRST_MONTH = date(2026, 6, 1)
LAST_DAY = date(2026, 9, 30)
recent_days = st.dates(FIRST_MONTH, LAST_DAY)


def _months(first=FIRST_MONTH, last=LAST_DAY):
    start = first
    while start <= last:
        yield start, month_end(start)
        start = add_months(start, 1)


def _distinct_sizes(draw, count, *, avoid=()):
    """`count` distinct absolute amounts, none in `avoid`, so no two rows can pair as a transfer."""
    return draw(st.lists(st.integers(1, MAX_MINOR).filter(lambda size: size not in avoid),
                         min_size=count, max_size=count, unique=True))


def _signed(draw, size):
    return size if draw(st.booleans()) else -size


def _row(index, day, amount_minor, label="ROW"):
    return Row(day, amount_minor, f"SYN {label} N{index}", "", f"SYN-{index:05d}")


def _rows_by_description(accounts):
    return dict(ledger.active_rows(accounts).values_list("description", "pk"))


def _period_sums(rows, first, last):
    return ledger.expected_totals([row.amount_minor for row in rows if first <= row.day <= last])


# 1. Net worth: the latest snapshot on or before the date, for every active visible account.

NET_WORTH_TYPES = (
    Account.Type.CHECKING, Account.Type.SAVINGS, Account.Type.INVESTMENT,
    Account.Type.REAL_ESTATE, Account.Type.CREDIT_CARD, Account.Type.LOAN,
)
# docs/requirements.md "Net worth v1" and "Physical assets and loans": credit cards
# and loans are liabilities, and a manual row for one records the amount owed.
LIABILITIES = (Account.Type.CREDIT_CARD, Account.Type.LOAN)


@dataclass(frozen=True)
class Holding:
    owner: str
    shared: bool
    account_type: str
    snapshots: tuple
    archived_on: date | None

    def visible_to(self, viewer):
        return self.shared or self.owner == viewer

    def contribution(self, as_of):
        """What this account adds to net worth on `as_of`, from the generated snapshots."""
        if self.archived_on is not None and as_of >= self.archived_on:
            return 0
        known = [amount for day, amount in self.snapshots if day <= as_of]
        if not known:
            return 0
        return -known[-1] if self.account_type in LIABILITIES else known[-1]


@st.composite
def net_worth_cases(draw):
    holdings = []
    for _ in range(draw(st.integers(1, 5))):
        snapshots = draw(st.dictionaries(st.dates(EARLIEST, LATEST), amounts, max_size=4))
        holdings.append(Holding(
            owner=draw(st.sampled_from(("viewer", "other"))),
            shared=draw(st.booleans()),
            account_type=draw(st.sampled_from(NET_WORTH_TYPES)),
            snapshots=tuple(sorted(snapshots.items())),
            archived_on=draw(st.none() | st.dates(EARLIEST, LATEST)),
        ))
    return tuple(holdings), draw(st.dates(EARLIEST, LATEST))


def _archive_on(person, account, day):
    archive_account(person, account.pk)
    # The service stamps "now"; move it to noon on the generated day, as a past archive would read.
    Account.objects.filter(pk=account.pk).update(
        archived_at=timezone.make_aware(datetime(day.year, day.month, day.day, 12))
    )


@given(net_worth_cases())
def test_net_worth_is_the_latest_snapshot_of_every_active_visible_account(case):
    holdings, as_of = case
    with ledger.isolated():
        people = {"viewer": ledger.make_member("viewer"), "other": ledger.make_member("other")}
        household = ledger.make_household(*people.values())
        for index, holding in enumerate(holdings):
            owner = people[holding.owner]
            account = ledger.make_account(owner, holding.account_type, name=f"Synthetic Holding {index}",
                                          household=household if holding.shared else None)
            for day, amount in holding.snapshots:
                record_manual_snapshot(owner, account.pk, snapshot_date=day, amount_minor=amount)
            if holding.archived_on is not None:
                _archive_on(owner, account, holding.archived_on)

        report = net_worth_report(people["viewer"], date_from=EARLIEST, date_to=as_of, today=TODAY)
        mine = [h for h in holdings if h.visible_to("viewer")]
        assert [period.net_minor for period in report.periods] == [
            sum(h.contribution(period.end) for h in mine) for period in report.periods
        ]
        assert report.periods[-1].end == as_of
        assert report.summary.net_minor == sum(h.contribution(as_of) for h in mine)

        shared = [h for h in holdings if h.shared]
        for person in people.values():
            household_report = net_worth_report(person, date_from=EARLIEST, date_to=as_of, scope=HOUSEHOLD, today=TODAY)
            assert [period.net_minor for period in household_report.periods] == [
                sum(h.contribution(period.end) for h in shared) for period in household_report.periods
            ]


# 2. Category shares: each in [0, 100]%, summing to 100%, and the same as the donut's.

REPORT_MONTH = (date(2026, 8, 1), date(2026, 8, 31))


@dataclass(frozen=True)
class CategoryCase:
    purchases: tuple  # (size, category index or None for Uncategorized, in the report month)
    earlier: tuple  # (size, category index): July purchases, outside the report month
    refunds: tuple  # (size, index into purchases + earlier)
    income: tuple  # unlinked deposits, which are never spending


@st.composite
def category_cases(draw, *, with_refunds):
    category = st.none() | st.integers(0, 3)
    purchase_count = draw(st.integers(1, 6))
    earlier_count = draw(st.integers(0, 2)) if with_refunds else 0
    refund_count = draw(st.integers(0, 3)) if with_refunds else 0
    income_count = draw(st.integers(0, 2))
    sizes = _distinct_sizes(draw, purchase_count + earlier_count + refund_count + income_count)
    purchases = tuple((size, draw(category)) for size in sizes[:purchase_count])
    sizes = sizes[purchase_count:]
    earlier = tuple((size, draw(st.integers(0, 3))) for size in sizes[:earlier_count])
    sizes = sizes[earlier_count:]
    originals = st.integers(0, purchase_count + earlier_count - 1)
    refunds = tuple((size, draw(originals)) for size in sizes[:refund_count])
    return CategoryCase(purchases, earlier, refunds, tuple(sizes[refund_count:]))


def _percent(display):
    return None if display == "—" else Decimal(display.rstrip("%"))


@contextmanager
def _category_ledger(case):
    """The case's ledger on one household checking account; yields viewer, household, categories, expected."""
    august = date(2026, 8, 12)
    rows = [_row(i, august, -size, "PURCHASE") for i, (size, _category) in enumerate(case.purchases)]
    rows += [_row(len(rows) + i, date(2026, 7, 12), -size, "EARLIER") for i, (size, _c) in enumerate(case.earlier)]
    refund_rows = [_row(len(rows) + i, august, size, "REFUND") for i, (size, _o) in enumerate(case.refunds)]
    income_rows = [_row(len(rows) + len(refund_rows) + i, august, size, "PAY") for i, size in enumerate(case.income)]
    with ledger.isolated():
        viewer = ledger.make_member("viewer")
        household = ledger.make_household(viewer)
        account = ledger.make_account(viewer, Account.Type.CHECKING, household=household)
        ledger.import_rows(viewer, account, HUNTINGTON, rows + refund_rows + income_rows)
        categories = list(
            Category.objects.filter(household=household, code=Category.Code.CUSTOM).exclude(name="Income").order_by("pk")[:4]
        )
        pks = _rows_by_description([account])
        originals = [*case.purchases, *case.earlier]
        for row, (_size, category) in zip(rows, originals, strict=True):
            if category is not None:
                assign_category(viewer, pks[row.payee], categories[category].pk)
        for row, (_size, original) in zip(refund_rows, case.refunds, strict=True):
            link_refund(viewer, pks[row.payee], pks[rows[original].payee])

        # Spending per category, from the generated rows: August purchases, less
        # every August refund in the category of the purchase it refunds.
        expected = Counter()
        for size, category in case.purchases:
            expected[category] += size
        for size, original in case.refunds:
            expected[originals[original][1]] -= size
        yield viewer, household, categories, expected


def _check_category_shares(case):
    with _category_ledger(case) as (viewer, _household, categories, expected):
        report = spending_by_category_report(viewer, date_from=REPORT_MONTH[0], date_to=REPORT_MONTH[1])
        names = {None: "Uncategorized", **{i: category.name for i, category in enumerate(categories)}}
        assert {row.name: row.spending_minor for row in report.rows if row.spending_minor} == {
            names[key]: amount for key, amount in expected.items() if amount
        }
        assert report.total_spending_minor == sum(expected.values())

        chart = spending_chart_data(report)
        positive = [row for row in report.rows if row.spending_minor > 0]
        assert [(row["name"], row["spending_minor"]) for row in chart["chart_rows"]] == [
            (row.name, row.spending_minor) for row in positive
        ]
        donut = {row["name"]: row["share_display"] for row in chart["chart_rows"]}
        for row in report.rows:
            share = _percent(row.percent_display)
            if row.spending_minor > 0:
                assert share is not None and 0 <= share <= 100, row
                assert row.percent_display == donut[row.name]
            else:
                # A net-refund or empty category has no share of spending (#510, owner choice (a)).
                assert share is None or share == 0, row
        if positive:
            total = sum(_percent(row.percent_display) for row in positive)
            # Each share is rounded to 0.1%, so the sum may be off by 0.05% per row.
            assert abs(total - 100) <= Decimal("0.05") * len(positive)


@given(category_cases(with_refunds=False))
def test_category_shares_are_percentages_of_spending_that_match_the_donut(case):
    _check_category_shares(case)


@given(category_cases(with_refunds=True))
# Hypothesis's shrunk counterexample: a 0.03 August refund of a 0.02 July
# purchase leaves its category at -0.03 and net spending at -0.02, so the
# 0.01 Uncategorized purchase shows "-50.0%" in the table.
@example(CategoryCase(purchases=((1, None),), earlier=((2, 0),), refunds=((3, 1),), income=()))
def test_category_shares_stay_within_0_and_100_percent_when_refunds_exceed_spending(case):
    _check_category_shares(case)


@given(
    category_cases(with_refunds=True),
    st.sets(st.none() | st.integers(0, 3)),
    st.sets(st.none() | st.integers(0, 3)),
    st.booleans(),
)
def test_budget_coverage_splits_the_spending_total_by_category_budget(case, private, shared, overall):
    """Budgets coverage (#725): the total is the Spending report's, and the gap is
    exactly the generated spending of categories with no category budget; an
    overall budget changes nothing. Every account here is household, so a
    household budget covers its category as fully as a private one."""
    with _category_ledger(case) as (viewer, household, categories, expected):
        uncategorized = Category.objects.get(household=household, code=Category.Code.UNCATEGORIZED)
        for indexes, scope in ((private, Budget.Scope.PRIVATE), (shared, Budget.Scope.HOUSEHOLD)):
            for index in indexes:
                save_budget(viewer.user, {
                    "scope": scope,
                    "category": uncategorized if index is None else categories[index],
                    "amount_minor": 10_000,
                    "effective_month": date(2026, 8, 1),
                    "rollover_enabled": False,
                })
        if overall:
            save_budget(viewer.user, {
                "scope": Budget.Scope.PRIVATE, "category": None, "amount_minor": 1,
                "effective_month": date(2026, 8, 1), "rollover_enabled": False,
            })
        # Index None is the Uncategorized category's budget, not the overall total.
        budgeted = private | shared
        names = {None: "Uncategorized", **{i: category.name for i, category in enumerate(categories)}}
        for scope in ("", HOUSEHOLD, PRIVATE):
            report = spending_by_category_report(
                viewer, date_from=REPORT_MONTH[0], date_to=REPORT_MONTH[1], scope=scope
            )
            coverage = budget_coverage(viewer.user, date(2026, 8, 1), scope=scope)
            assert coverage.total_spending_minor == report.total_spending_minor
            if scope == PRIVATE:
                assert coverage.total_spending_minor == coverage.budgeted_minor == coverage.gap_minor == 0
                continue
            gap = {names[key]: amount for key, amount in expected.items() if key not in budgeted and amount}
            assert {row.name: row.spending_minor for row in coverage.gap_rows} == gap
            assert coverage.gap_minor == sum(gap.values())
            assert coverage.budgeted_minor == sum(
                amount for key, amount in expected.items() if key in budgeted
            )


# 3. Cash flow: per month and scope, net is income minus spending, and every view agrees.

# Viewer's household checking, viewer's private checking, the other member's
# private checking (never visible to the viewer), and the other member's household card.
CASH_ACCOUNTS = {
    "joint": ("viewer", True, HUNTINGTON),
    "mine": ("viewer", False, HUNTINGTON),
    "theirs": ("other", False, HUNTINGTON),
    "card": ("other", True, CAPITAL_ONE),
}
SCOPE_ACCOUNTS = {"": ("joint", "mine", "card"), HOUSEHOLD: ("joint", "card"), PRIVATE: ("mine",)}


@dataclass(frozen=True)
class CashFlowCase:
    rows: tuple  # (account key, Row)
    files: tuple  # (account key, rows) in import order
    review_month: date


@st.composite
def cash_flow_cases(draw):
    count = draw(st.integers(1, 10))
    sizes = _distinct_sizes(draw, count)
    rows = tuple(
        (draw(st.sampled_from(tuple(CASH_ACCOUNTS))), _row(i, draw(recent_days), _signed(draw, size)))
        for i, size in enumerate(sizes)
    )
    files = []
    for key in CASH_ACCOUNTS:
        mine = [row for where, row in rows if where == key]
        # A statement may arrive as two overlapping files.
        cut = draw(st.integers(0, len(mine)))
        overlap = draw(st.integers(0, cut))
        files += [(key, tuple(part)) for part in (mine[:cut], mine[overlap:]) if part]
    order = draw(st.permutations(files))
    month = draw(st.sampled_from([start for start, _end in _months()]))
    return CashFlowCase(rows, tuple(order), month)


def _cash_world(case_files):
    people = {"viewer": ledger.make_member("viewer"), "other": ledger.make_member("other")}
    household = ledger.make_household(*people.values())
    accounts = {
        key: ledger.make_account(people[owner], shape.account_type, name=f"Synthetic {key.title()}",
                                 household=household if shared else None)
        for key, (owner, shared, shape) in CASH_ACCOUNTS.items()
    }
    for key, rows in case_files:
        owner, _shared, shape = CASH_ACCOUNTS[key]
        ledger.import_rows(people[owner], accounts[key], shape, list(rows))
    return people, accounts


def _month_totals(person, scope, first, last):
    accounts = selected_accounts(person, scope=scope, cash_flow_only=True)
    totals = income_and_spending_totals(person, date_from=first, date_to=last, accounts=accounts)
    return ledger.Totals(totals.income_minor, totals.spending_minor, totals.net_minor)


def _report_by_month(person, scope):
    report = cash_flow_report(person, date_from=FIRST_MONTH, date_to=LAST_DAY, scope=scope, today=TODAY)
    return {period.start: ledger.Totals(period.income_minor, period.spending_minor, period.net_minor)
            for period in report.periods}


def _review_totals(review):
    return ledger.Totals(review.facts["income_minor"], review.facts["spending_minor"], review.facts["net_minor"])


@given(cash_flow_cases())
def test_cash_flow_months_agree_with_totals_the_review_and_the_ledger_in_every_scope(case):
    with ledger.isolated():
        people, _accounts = _cash_world(case.files)
        viewer = people["viewer"]
        for scope, keys in SCOPE_ACCOUNTS.items():
            by_month = _report_by_month(viewer, scope)
            scoped = [row for where, row in case.rows if where in keys]
            for first, last in _months():
                assert by_month[first].net == by_month[first].income - by_month[first].spending
                assert by_month[first] == _month_totals(viewer, scope, first, last) == _period_sums(scoped, first, last)
        assert _report_by_month(people["other"], HOUSEHOLD) == _report_by_month(viewer, HOUSEHOLD)

        review = review_for_viewer(viewer, case.review_month, today=TODAY)
        assert _review_totals(review) == _report_by_month(viewer, "")[case.review_month]
        for scope, keys in SCOPE_ACCOUNTS.items():
            _check_everyday_baseline(viewer, scope, [row for where, row in case.rows if where in keys])


def _check_everyday_baseline(person, scope, rows):
    """The funding plan's everyday baseline is the ledger's spending over the months it names (#962).

    With no planned item or confirmed series nothing is already counted, so the
    baseline is the scope's average spending over its months, the newest of the
    last three complete months, and each projected month's surplus is minus it.
    """
    plan = build_funding_plan(person, today=TODAY, scope=scope, horizon=3)
    complete = [start for start, _end in _months(date(2026, 7, 1))]
    assert plan.everyday_months == complete[len(complete) - len(plan.everyday_months):]
    if not plan.everyday_months:
        assert plan.everyday_minor is None
        return
    spending = sum(_period_sums(rows, start, month_end(start)).spending for start in plan.everyday_months)
    assert plan.everyday_minor == max(0, spending // len(plan.everyday_months))
    assert [month.surplus_display for month in plan.months] == [format_minor(-plan.everyday_minor)] * 3


@st.composite
def late_import_cases(draw):
    """A review stored before a statement for its month arrives."""
    case = draw(cash_flow_cases())
    late = _row(len(case.rows), draw(st.dates(case.review_month, month_end(case.review_month))),
                _signed(draw, draw(st.integers(1, MAX_MINOR).filter(
                    lambda size: size not in {abs(row.amount_minor) for _key, row in case.rows}))), "LATE")
    key = draw(st.sampled_from(SCOPE_ACCOUNTS[""]))
    return replace(case, rows=case.rows + ((key, late),), files=case.files + ((key, (late,)),))


def _first_review(case):
    """Everything except the final file is imported before the review is stored."""
    return case.files[:-1], case.files[-1:]


# Owner decision (b) on #509: the stored review stays as it was, but the page says
# "Generated <date>" and "New transactions since this review" when newer rows
# exist for the month. Either the totals agree or the page says why they don't.
@given(late_import_cases())
# Hypothesis's shrunk counterexample: a June review stored with 0.02 of
# spending, then a late 0.01 June charge: the page still says 0.02, cash flow 0.03.
@example(CashFlowCase(
    rows=(("joint", _row(0, date(2026, 6, 1), -2)), ("joint", _row(1, date(2026, 6, 1), -1, "LATE"))),
    files=(("joint", (_row(0, date(2026, 6, 1), -2),)), ("joint", (_row(1, date(2026, 6, 1), -1, "LATE"),))),
    review_month=date(2026, 6, 1),
))
def test_a_stored_review_never_silently_disagrees_with_cash_flow_after_a_late_import(case):
    before, after = _first_review(case)
    with ledger.isolated():
        people, accounts = _cash_world(before)
        viewer = people["viewer"]
        review_for_viewer(viewer, case.review_month, today=TODAY)
        for key, rows in after:
            owner, _shared, shape = CASH_ACCOUNTS[key]
            ledger.import_rows(people[owner], accounts[key], shape, list(rows))

        client = Client()
        client.force_login(viewer.user)
        page = client.get(reverse("monthly-review") + f"?month={case.review_month.isoformat()[:7]}")
        assert page.status_code == 200
        shown = _review_totals(page.context["review"])
        stale_hint = "new transactions since this review" in page.content.decode().lower()
        assert shown == _report_by_month(viewer, "")[case.review_month] or stale_hint


# A change to a row in another month can move the review month's rows in or out
# of income and spending: marking a July purchase as an untracked transfer (edit
# page, bulk edit or rule) or undoing its import drops the link of its August
# refund, which becomes neutral for transfers or income for archives (#620). The same law as for a late
# import holds for every such change (#675): the page matches cash flow or says it may not.
STALE_HINT = "may not match cash flow until you regenerate it"
OTHER_MONTH_CHANGES = ("mark", "bulk", "rule", "undo")


@dataclass(frozen=True)
class OtherMonthCase:
    purchases: tuple  # July purchase sizes on the joint account, imported as one file
    refunds: tuple  # (size, index into purchases): August refunds linked to July purchases
    income: tuple  # unlinked August deposits
    change: str  # one of OTHER_MONTH_CHANGES
    targets: tuple  # indexes into purchases that the change marks (every purchase for "undo")
    actor: str  # who makes the change: either member sees the joint account


@st.composite
def other_month_cases(draw):
    purchase_count = draw(st.integers(1, 3))
    refund_count = draw(st.integers(0, 3))
    income_count = draw(st.integers(0, 2))
    sizes = _distinct_sizes(draw, purchase_count + refund_count + income_count)
    purchases = tuple(sizes[:purchase_count])
    refunds = tuple((size, draw(st.integers(0, purchase_count - 1)))
                    for size in sizes[purchase_count:purchase_count + refund_count])
    change = draw(st.sampled_from(OTHER_MONTH_CHANGES))
    targets = tuple(range(purchase_count)) if change == "undo" else tuple(sorted(draw(
        st.sets(st.integers(0, purchase_count - 1), min_size=1, max_size=1 if change == "rule" else purchase_count))))
    return OtherMonthCase(purchases, refunds, tuple(sizes[purchase_count + refund_count:]), change, targets,
                          draw(st.sampled_from(("viewer", "other"))))


def _change_another_month(case, actor, account, july_batch, pks, purchase_rows):
    target_ids = [pks[purchase_rows[index].payee] for index in case.targets]
    if case.change == "mark":
        for transaction_id in target_ids:
            mark_untracked_transfer(actor, transaction_id)
    elif case.change == "bulk":
        apply_bulk_edit(actor, matching=Transaction.objects.none(), transaction_ids=target_ids,
                        action=ACTION_MARK_UNTRACKED)
    elif case.change == "rule":
        rule = save_category_rule(
            actor, owner_kind="personal", description_contains=purchase_rows[case.targets[0]].payee,
            account_id=None, min_amount_minor=None, max_amount_minor=None, category_id=None, priority=0,
            action=CategoryRule.Action.UNTRACKED_TRANSFER,
        )
        apply_rule(actor, rule.pk)
    else:
        undo_import_batch(actor.user, account.pk, july_batch.pk)


@given(other_month_cases())
# The #675 report: a 50.00 July purchase with a 20.00 August refund, marked untracked.
@example(OtherMonthCase(purchases=(5_000,), refunds=((2_000, 0),), income=(), change="mark", targets=(0,),
                        actor="viewer"))
def test_a_stored_review_never_silently_disagrees_with_cash_flow_after_a_change_to_another_month(case):
    july, august = date(2026, 7, 20), date(2026, 8, 5)
    purchase_rows = [_row(i, july, -size, "PURCHASE") for i, size in enumerate(case.purchases)]
    refund_rows = [_row(len(purchase_rows) + i, august, size, "REFUND") for i, (size, _o) in enumerate(case.refunds)]
    income_rows = [_row(len(purchase_rows) + len(refund_rows) + i, august, size, "PAY")
                   for i, size in enumerate(case.income)]
    with ledger.isolated():
        people = {"viewer": ledger.make_member("viewer"), "other": ledger.make_member("other")}
        household = ledger.make_household(*people.values())
        viewer = people["viewer"]
        account = ledger.make_account(viewer, Account.Type.CHECKING, household=household)
        july_batch = ledger.import_rows(viewer, account, HUNTINGTON, purchase_rows).batch
        ledger.import_rows(viewer, account, HUNTINGTON, refund_rows + income_rows)
        pks = _rows_by_description([account])
        for row, (_size, original) in zip(refund_rows, case.refunds, strict=True):
            link_refund(viewer, pks[row.payee], pks[purchase_rows[original].payee])
        review_month = date(2026, 8, 1)
        review_for_viewer(viewer, review_month, today=TODAY)

        _change_another_month(case, people[case.actor], account, july_batch, pks, purchase_rows)

        client = Client()
        client.force_login(viewer.user)
        page = client.get(reverse("monthly-review") + "?month=2026-08")
        assert page.status_code == 200
        shown = _review_totals(page.context["review"])
        stale_hint = STALE_HINT in page.content.decode().lower()
        assert shown == _report_by_month(viewer, "")[review_month] or stale_hint


# 4. Recurring: the monthly total is the annual total / 12, to the cent, on every view.

PER_YEAR = {
    RecurringSeries.Cadence.WEEKLY: 52,
    RecurringSeries.Cadence.BIWEEKLY: 26,
    RecurringSeries.Cadence.MONTHLY: 12,
    RecurringSeries.Cadence.QUARTERLY: 4,
    RecurringSeries.Cadence.ANNUAL: 1,
}


@dataclass(frozen=True)
class SeriesCase:
    cadence: str
    typical_minor: int
    status: str
    cancelled: bool
    shared: bool

    @property
    def counted(self):
        return self.status == RecurringSeries.Status.CONFIRMED and not self.cancelled


@st.composite
def recurring_cases(draw):
    count = draw(st.integers(1, 6))
    # Up to a hundred million dollars a charge: 52 a year stays far inside the minor-unit column.
    sizes = draw(st.lists(st.integers(1, 10**10), min_size=count, max_size=count, unique=True))
    return tuple(
        SeriesCase(
            cadence=draw(st.sampled_from(tuple(PER_YEAR))),
            typical_minor=-size,
            status=draw(st.sampled_from((RecurringSeries.Status.CONFIRMED,) * 3 + (
                RecurringSeries.Status.SUGGESTED, RecurringSeries.Status.DISMISSED))),
            cancelled=draw(st.booleans()),
            shared=draw(st.booleans()),
        )
        for size in sizes
    )


def _annual_over_twelve(annual_minor):
    """Annual / 12 to the cent, half to even, as the #507 decision states it."""
    return int((Decimal(annual_minor) / 12).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


@given(recurring_cases())
def test_recurring_monthly_total_is_the_annual_total_over_twelve_on_every_view(cases):
    with ledger.isolated():
        viewer = ledger.make_member("viewer")
        household = ledger.make_household(viewer)
        accounts = {
            False: ledger.make_account(viewer, Account.Type.CHECKING, name="Synthetic Private"),
            True: ledger.make_account(viewer, Account.Type.CHECKING, name="Synthetic Joint", household=household),
        }
        charges = [(case.shared, _row(i, date(2026, 9, 2), case.typical_minor, "BILL")) for i, case in enumerate(cases)]
        for shared, account in accounts.items():
            ledger.import_rows(viewer, account, HUNTINGTON, [row for where, row in charges if where == shared])
        pks = _rows_by_description(list(accounts.values()))
        for case, (_shared, row) in zip(cases, charges, strict=True):
            series = make_series(
                viewer, name=row.payee, cadence=case.cadence, typical_minor=case.typical_minor,
                cancelled_at=timezone.now() if case.cancelled else None,
            )
            RecurringSeries.objects.filter(pk=series.pk).update(status=case.status)
            add_member(series, ledger.active_rows(list(accounts.values())).get(pk=pks[row.payee]))

        annual = sum(abs(case.typical_minor) * PER_YEAR[case.cadence] for case in cases if case.counted)
        expected = (_annual_over_twelve(annual), annual)

        client = Client()
        client.force_login(viewer.user)
        page = client.get(reverse("recurring-review"))
        payload = json_script_payload(page.content.decode(), "recurring-chart-data")
        assert (page.context["monthly_minor"], page.context["annual_minor"]) == expected
        assert (payload["monthly_minor"], payload["annual_minor"]) == expected
        assert sum(item["annual_minor"] for item in payload["series"]) == annual
        year_end = year_end_report(viewer, year=2026, scope="", today=TODAY).recurring
        assert (year_end.monthly_minor, year_end.annual_minor) == expected



# Two members (#862): year-end counts each household bill once, as the Recurring page does.
# A household bill may be confirmed by the viewer, by the other member only, by both, or
# twice by the viewer; a private one only by the viewer. Every copy of a bill shares its
# charge, status and cancellation.

# Each copy also stores a kind (#859), subscription or bill, and whether a member chose it
# (a rank, later choices higher) or it is the default (no rank). A bill has one kind: the
# latest choice among its copies, or the oldest copy's default.

BILL_HOLDERS = (("viewer",), ("other",), ("viewer", "other"), ("viewer", "viewer"))
KINDS = (RecurringSeries.Kind.SUBSCRIPTION, RecurringSeries.Kind.BILL)
KIND_CHOICE_BASE = datetime(2026, 9, 1, tzinfo=UTC)


@st.composite
def household_bill_cases(draw):
    cases = draw(recurring_cases())
    bills = []
    for case in cases:
        holders = draw(st.sampled_from(BILL_HOLDERS)) if case.shared else ("viewer",)
        ranks = draw(st.permutations(range(len(holders))))
        kinds = tuple(
            (draw(st.sampled_from(KINDS)), rank if draw(st.booleans()) else None)
            for rank in ranks
        )
        bills.append((case, holders, kinds))
    return tuple(bills)


def _one_kind(kinds):
    """The bill's kind from its copies' (kind, choice rank), stated without the app's resolver."""
    chosen = [(rank, kind) for kind, rank in kinds if rank is not None]
    return max(chosen)[1] if chosen else kinds[0][0]


@given(household_bill_cases())
def test_year_end_recurring_totals_equal_the_recurring_page_with_each_household_bill_once(cases):
    with ledger.isolated():
        viewer = ledger.make_member("viewer")
        other = ledger.make_member("other")
        household = ledger.make_household(viewer, other)
        accounts = {
            False: ledger.make_account(viewer, Account.Type.CHECKING, name="Synthetic Private"),
            True: ledger.make_account(viewer, Account.Type.CHECKING, name="Synthetic Joint", household=household),
        }
        charges = [(case.shared, _row(i, date(2026, 9, 2), case.typical_minor, "BILL")) for i, (case, _, _) in enumerate(cases)]
        for shared, account in accounts.items():
            ledger.import_rows(viewer, account, HUNTINGTON, [row for where, row in charges if where == shared])
        pks = _rows_by_description(list(accounts.values()))
        people = {"viewer": viewer, "other": other}
        for (case, holders, kinds), (_shared, row) in zip(cases, charges, strict=True):
            charge = ledger.active_rows(list(accounts.values())).get(pk=pks[row.payee])
            for copy, (holder, (kind, rank)) in enumerate(zip(holders, kinds, strict=True)):
                series = make_series(
                    people[holder], name=row.payee, cadence=case.cadence, typical_minor=case.typical_minor,
                    fingerprint=f"{holder}-{copy}-{row.payee}", cancelled_at=timezone.now() if case.cancelled else None,
                )
                RecurringSeries.objects.filter(pk=series.pk).update(
                    status=case.status, kind=kind,
                    kind_set_at=None if rank is None else KIND_CHOICE_BASE + timedelta(hours=rank),
                )
                add_member(series, charge)

        def annual(shared=None, kind=None):
            return sum(
                abs(case.typical_minor) * PER_YEAR[case.cadence]
                for case, _, kinds in cases
                if case.counted and shared in (None, case.shared) and kind in (None, _one_kind(kinds))
            )

        def totals(report):
            return report.monthly_minor, report.annual_minor

        def expected(shared=None):
            return _annual_over_twelve(annual(shared)), annual(shared)

        # Year-end before the page: loading the page refreshes the viewer's series.
        assert totals(year_end_report(viewer, year=2026, scope="", today=TODAY).recurring) == expected()
        client = Client()
        client.force_login(viewer.user)
        page = client.get(reverse("recurring-review"))
        assert (page.context["monthly_minor"], page.context["annual_minor"]) == expected()
        # Subscriptions and bills (#859): each bill counts once under its one kind, and
        # the two kinds add up to the totals above, monthly and annual.
        subscriptions, bills = ((row["monthly_minor"], row["annual_minor"]) for row in page.context["kind_totals"])
        assert subscriptions == (
            _annual_over_twelve(annual(kind=RecurringSeries.Kind.SUBSCRIPTION)),
            annual(kind=RecurringSeries.Kind.SUBSCRIPTION),
        )
        assert bills[1] == annual(kind=RecurringSeries.Kind.BILL)
        assert (subscriptions[0] + bills[0], subscriptions[1] + bills[1]) == expected()
        # Every listed row shows its bill's one kind; a series is named after its charge, N<index>.
        for series in page.context["confirmed"]:
            assert series.bill_kind == _one_kind(cases[int(series.display_name.rsplit("N", 1)[-1])][2])
        after = year_end_report(viewer, year=2026, scope="", today=TODAY).recurring
        assert totals(after) == expected()
        # One row per counted bill: the rows, as the CSV exports them, add up to the total.
        assert sum(row.annual_minor for row in after.rows) == annual()
        assert totals(year_end_report(viewer, year=2026, scope="household", today=TODAY).recurring) == expected(True)
        assert totals(year_end_report(viewer, year=2026, scope="private", today=TODAY).recurring) == expected(False)


# 5. Projection: each planned occurrence counts once, and day 0 is the latest actual balance.

PLAN_CADENCES = (
    PlannedItem.Cadence.ONE_TIME, PlannedItem.Cadence.WEEKLY,
    PlannedItem.Cadence.BIWEEKLY, PlannedItem.Cadence.MONTHLY,
)
STEP_DAYS = {PlannedItem.Cadence.WEEKLY: 7, PlannedItem.Cadence.BIWEEKLY: 14}
# docs/requirements.md "Early income" (#508): a weekly, biweekly or monthly paycheck may
# post up to 3 days early and still be the expected one; a one-time item only on its day.
EARLY_DAYS = 3
# docs/requirements.md "Late planned expenses" (#1069): an unpaid one stays due as many days
# as a series of its cadence, and a one-time item five.
ONE_TIME_LATE_DAYS = 5


def _late(plan):
    """The plan's occurrence that is late on TODAY, or None: only an expense can be."""
    days = ONE_TIME_LATE_DAYS if plan.cadence == PlannedItem.Cadence.ONE_TIME else EARLY_DAYS
    due = plan.occurrences(TODAY - timedelta(days=days), TODAY - timedelta(days=1))
    return due[0] if due and plan.kind == PlannedItem.Kind.EXPENSE else None


@dataclass(frozen=True)
class Plan:
    kind: str
    amount_minor: int
    cadence: str
    start: date

    @property
    def signed(self):
        return self.amount_minor if self.kind == PlannedItem.Kind.INCOME else -self.amount_minor

    def occurrences(self, first, last):
        """Every date the plan falls on in [first, last], from the cadence definitions alone."""
        if self.cadence == PlannedItem.Cadence.ONE_TIME:
            return [self.start] if first <= self.start <= last else []
        dates, day, months = [], self.start, 0
        while day <= last:
            if day >= first:
                dates.append(day)
            if self.cadence in STEP_DAYS:
                day += timedelta(days=STEP_DAYS[self.cadence])
            else:
                months += 1
                day = add_months(self.start, months).replace(day=self.start.day)
        return dates


@dataclass(frozen=True)
class ProjectionCase:
    snapshot_day: date
    balance_minor: int
    actuals: tuple  # Rows on the checking account, none after today
    plans: tuple
    early: tuple  # (plan index, expected date) whose deposit already posted
    paid_late: tuple  # Indexes of late expense plans whose payment already posted


@st.composite
def projection_cases(draw):
    plan_count = draw(st.integers(1, 4))
    actual_count = draw(st.integers(0, 5))
    sizes = _distinct_sizes(draw, plan_count + actual_count)
    plans = []
    for size in sizes[:plan_count]:
        cadence = draw(st.sampled_from(PLAN_CADENCES))
        # A monthly plan keeps its day in every month only when the day exists in every month.
        start = draw(st.dates(TODAY - timedelta(days=45), TODAY + timedelta(days=45)).filter(
            lambda day, cadence=cadence: cadence != PlannedItem.Cadence.MONTHLY or day.day <= 28))
        plans.append(Plan(draw(st.sampled_from(PlannedItem.Kind.values)), size, cadence, start))
    snapshot_day = draw(st.dates(TODAY - timedelta(days=30), TODAY))
    actuals = [_row(i, draw(st.dates(snapshot_day - timedelta(days=10), TODAY)), _signed(draw, size), "ACTUAL")
               for i, size in enumerate(sizes[plan_count:])]
    early, paid_late = [], []
    for index, plan in enumerate(plans):
        if plan.kind != PlannedItem.Kind.INCOME:
            if (due := _late(plan)) and draw(st.booleans()):
                actuals.append(_row(len(actuals), draw(st.dates(due, TODAY)), plan.signed, "PAYMENT"))
                paid_late.append(index)
            continue
        tolerance = 0 if plan.cadence == PlannedItem.Cadence.ONE_TIME else EARLY_DAYS
        due = plan.occurrences(TODAY, TODAY + timedelta(days=tolerance))
        if due and draw(st.booleans()):
            posted = draw(st.dates(due[0] - timedelta(days=tolerance), min(due[0], TODAY)))
            actuals.append(_row(len(actuals), posted, plan.amount_minor, "PAYCHECK"))
            early.append((index, due[0]))
    return ProjectionCase(snapshot_day, draw(amounts), tuple(actuals), tuple(plans), tuple(early),
                          tuple(paid_late))


def _save_plan(person, index, plan, *, scope=PRIVATE, replaces=None, name=None):
    return save_planned_item(person, {
        "scope": scope, "name": name or f"Synthetic Plan N{index}", "kind": plan.kind,
        "amount_minor": plan.amount_minor, "start_date": plan.start, "end_date": None,
        "cadence": plan.cadence, "category": None, "replaces_series": replaces,
    })


@given(projection_cases())
def test_each_planned_occurrence_counts_once_and_day_zero_is_the_actual_balance(case):
    with ledger.isolated():
        viewer = ledger.make_member("viewer")
        ledger.make_household(viewer)
        checking = ledger.make_account(viewer, Account.Type.CHECKING)
        record_manual_snapshot(viewer, checking.pk, snapshot_date=case.snapshot_day, amount_minor=case.balance_minor)
        ledger.import_rows(viewer, checking, HUNTINGTON, list(case.actuals))
        saved = [_save_plan(viewer, index, plan) for index, plan in enumerate(case.plans)]

        # The snapshot already holds what posted on or before its day.
        actual = case.balance_minor + sum(row.amount_minor for row in case.actuals if row.day > case.snapshot_day)
        # An expense a few days late that has not posted counts today, beside the regular occurrences.
        late = {i for i, plan in enumerate(case.plans) if _late(plan) and i not in case.paid_late}
        overdue = sum(case.plans[i].signed for i in late)
        horizon = [add_months(TODAY.replace(day=1), offset) for offset in range(3)]
        for first in horizon[:2]:
            calendar = build_month(viewer, year=first.year, month=first.month, today=TODAY, account_ids=[checking.pk])
            assert calendar.start_balance_minor == actual
            for day in (row for row in calendar.days if row.date >= TODAY):
                expected = {saved[i].pk for i, plan in enumerate(case.plans) if plan.occurrences(day.date, day.date)
                            or (day.date == TODAY and i in late)}
                listed = Counter(item.source_id for item in day.items if item.source == "planned")
                assert listed == Counter(expected), day.date
                skipped = sum(case.plans[i].signed for i, due in case.early if due <= day.date)
                assert day.balance_minor == actual + overdue - skipped + sum(
                    len(plan.occurrences(TODAY, day.date)) * plan.signed for plan in case.plans
                ), day.date

        months = projected_months_for(viewer, today=TODAY, horizon=3)
        assert [month.start for month in months] == [add_months(first, 1) for first in horizon]
        for month in months:
            counts = {c.source_id: c.occurrence_count for c in month.contributions if c.source == "planned"}
            assert counts == {
                saved[i].pk: len(plan.occurrences(month.start, month.end))
                for i, plan in enumerate(case.plans) if plan.occurrences(month.start, month.end)
            }
            assert month.net_minor == sum(len(plan.occurrences(month.start, month.end)) * plan.signed
                                          for plan in case.plans)


@dataclass(frozen=True)
class Bill:
    amount_minor: int
    confirmed_by: tuple  # members who confirmed their own copy
    replaced_by: str | None  # the member whose household plan replaces their copy
    ended: bool = False  # last charged in February, so it may have ended by TODAY (#975)


@st.composite
def bill_cases(draw):
    count = draw(st.integers(1, 3))
    sizes = _distinct_sizes(draw, 2 * count)
    bills = []
    for size in sizes[:count]:
        confirmed = tuple(sorted(draw(st.sets(st.sampled_from(("owner", "member")), min_size=1))))
        bills.append(Bill(size, confirmed, draw(st.none() | st.sampled_from(confirmed)), draw(st.booleans())))
    # A plan takes over in any of the three projected months, before or after the bill's own day.
    plan_starts = tuple(date(2026, 11, 1) + timedelta(days=draw(st.integers(0, 91))) for _ in bills)
    plan_starts = tuple(start.replace(day=min(start.day, 28)) for start in plan_starts)
    return tuple(bills), tuple(sizes[count:]), plan_starts


@given(bill_cases())
def test_a_household_bill_counts_once_in_every_members_projection_and_calendar(case):
    bills, plan_sizes, plan_starts = case
    with ledger.isolated():
        people = {"owner": ledger.make_member("owner"), "member": ledger.make_member("member")}
        household = ledger.make_household(*people.values())
        joint = ledger.make_account(people["owner"], Account.Type.CHECKING, name="Synthetic Joint", household=household)
        copies, plans = [], {}
        for index, bill in enumerate(bills):
            name = f"Synthetic Bill N{index}"
            first = None
            mine = {}
            for who in bill.confirmed_by:
                first = make_confirmed_series(people[who], name, joint, amount_minor=bill.amount_minor,
                                              months=(1, 2) if bill.ended else (7, 8, 9), same_charges_as=first)
                mine[who] = first
            copies.append(mine)
            if bill.replaced_by is not None:
                plan = Plan(PlannedItem.Kind.EXPENSE, plan_sizes[index], PlannedItem.Cadence.MONTHLY,
                            plan_starts[index])
                plans[index] = _save_plan(people[bill.replaced_by], index, plan, scope=HOUSEHOLD,
                                          replaces=mine[bill.replaced_by], name=f"Synthetic Plan N{index}")

        def expected(viewer, scope, first_month, last_month=None):
            # A replaced bill is itself until the month its plan starts and the
            # plan from then on (#1068); any other bill counts once, and a
            # combined view holds only the viewer's own copies. A bill that may
            # have ended is left out and counted as such, once (#975).
            names = Counter()
            ended = 0
            for index, bill in enumerate(bills):
                plan_month = plan_starts[index].replace(day=1) if index in plans else None
                if plan_month and (last_month is None or plan_month <= last_month):
                    names[(f"Synthetic Plan N{index}", plan_sizes[index])] += 1
                if plan_month and plan_month <= first_month:
                    continue
                if scope == HOUSEHOLD or viewer in bill.confirmed_by:
                    if bill.ended:
                        ended += 1
                    else:
                        names[(f"Synthetic Bill N{index}", bill.amount_minor)] += 1
            return names, ended

        for viewer, person in people.items():
            for scope in ("", HOUSEHOLD):
                # The projection counts from next month, the calendar from today, before any plan starts.
                want, ended = expected(viewer, scope, date(2026, 11, 1))
                inputs, left_out = projection_inputs_and_ended(person, today=TODAY, scope=scope)
                assert Counter((item.name, item.amount_minor) for item in inputs) == want
                assert left_out == ended
                want, ended = expected(viewer, scope, date(2026, 10, 1))
                calendar, calendar_left_out = calendar_inputs_and_ended(person, scope=scope, today=TODAY)
                assert Counter((item.name, item.amount_minor) for item in calendar) == want
                assert calendar_left_out == ended
                for month in projected_months_for(person, today=TODAY, horizon=3, scope=scope):
                    want, _ended = expected(viewer, scope, month.start, month.start)
                    seen = Counter((c.name, c.amount_minor // c.occurrence_count) for c in month.contributions)
                    assert seen == want, month.start
                    assert all(c.occurrence_count == 1 for c in month.contributions)
                    listed = build_month(person, year=month.start.year, month=month.start.month, today=TODAY, scope=scope)
                    assert Counter((item.name, -item.amount_minor) for day in listed.days for item in day.items) == want


# 6. Scope: a private account never changes a household-scope total another member sees.

@dataclass(frozen=True)
class ScopeCase:
    joint: tuple  # Rows on the household checking
    private: tuple  # Rows on the owner's private checking, some mirroring a joint row as a transfer
    snapshots: tuple  # (household amount, private amount) on the last day
    plans: tuple  # (household plan, private plan)


@st.composite
def scope_cases(draw):
    count = draw(st.integers(1, 6))
    private_count = draw(st.integers(0, 4))
    sizes = _distinct_sizes(draw, count + private_count + 2)
    joint = [_row(i, draw(recent_days), _signed(draw, size), "JOINT") for i, size in enumerate(sizes[:count])]
    private = [_row(i, draw(recent_days), _signed(draw, size), "PRIVATE")
               for i, size in enumerate(sizes[count:count + private_count])]
    # A transfer between the household and the owner's own account: the private leg mirrors a joint row.
    for row in draw(st.lists(st.sampled_from(joint), unique=True, max_size=len(joint))):
        private.append(_row(len(private), shifted(row.day, draw(st.integers(0, 3))), -row.amount_minor, "MOVE"))
    plans = tuple(
        Plan(draw(st.sampled_from(PlannedItem.Kind.values)), size, PlannedItem.Cadence.MONTHLY, date(2026, 11, 3))
        for size in sizes[-2:]
    )
    return ScopeCase(tuple(joint), tuple(private), (draw(amounts), draw(amounts)), plans)


def _household_views(person):
    """Every household-scope number a member can see."""
    cash = cash_flow_report(person, date_from=FIRST_MONTH, date_to=LAST_DAY, scope=HOUSEHOLD, today=TODAY)
    spending = spending_by_category_report(person, date_from=FIRST_MONTH, date_to=LAST_DAY, scope=HOUSEHOLD)
    worth = net_worth_report(person, date_from=FIRST_MONTH, date_to=TODAY, scope=HOUSEHOLD, today=TODAY)
    projection = projected_months_for(person, today=TODAY, horizon=3, scope=HOUSEHOLD)
    plan = build_funding_plan(person, today=TODAY, scope=HOUSEHOLD, horizon=3)
    return {
        "funding_plan": (plan.everyday_minor, plan.everyday_months, [m.surplus_display for m in plan.months]),
        "cash_flow": [(p.start, p.income_minor, p.spending_minor) for p in cash.periods],
        "spending": sorted((row.name, row.spending_minor, row.percent_display) for row in spending.rows),
        "net_worth": [(p.end, p.net_minor) for p in worth.periods],
        "projection": [(m.start, m.income_minor, m.spending_minor) for m in projection],
    }


@given(scope_cases())
def test_private_activity_never_changes_a_household_total_another_member_sees(case):
    with ledger.isolated():
        owner, member = ledger.make_member("owner"), ledger.make_member("member")
        household = ledger.make_household(owner, member)
        joint = ledger.make_account(owner, Account.Type.CHECKING, name="Synthetic Joint", household=household)
        ledger.import_rows(owner, joint, HUNTINGTON, list(case.joint))
        record_manual_snapshot(owner, joint.pk, snapshot_date=LAST_DAY, amount_minor=case.snapshots[0])
        _save_plan(owner, 0, case.plans[0], scope=HOUSEHOLD)
        before = _household_views(member)
        assert _household_views(owner) == before

        own = ledger.make_account(owner, Account.Type.CHECKING, name="Synthetic Own")
        ledger.import_rows(owner, own, HUNTINGTON, list(case.private))
        for pair in TransferPair.objects.filter(status=TransferPair.Status.SUGGESTED):
            confirm_transfer_pair(owner, pair.pk)
        record_manual_snapshot(owner, own.pk, snapshot_date=LAST_DAY, amount_minor=case.snapshots[1])
        _save_plan(owner, 1, case.plans[1])

        assert _household_views(member) == before
        assert _household_views(owner) == before


# 7. Savings goals: a goal's current amount from a linked account is that account's net worth.

SIMPLEFIN = BalanceSnapshot.Source.SIMPLEFIN
MANUAL = BalanceSnapshot.Source.MANUAL
GOAL_TARGET = 100_000


@dataclass(frozen=True)
class GoalCase:
    shared: bool
    account_type: str
    snapshots: tuple  # ((day, source), amount_minor), several sources may share a day
    as_of: date

    def balance(self):
        """The balance on `as_of`: the latest day, SimpleFIN over manual, an amount owed negative.

        docs/data-model.md: a manual card or loan row stores the amount owed as
        positive, and a SimpleFIN row keeps the protocol sign (owed negative).
        """
        known = [(day, source == SIMPLEFIN, source, amount) for (day, source), amount in self.snapshots
                 if day <= self.as_of]
        if not known:
            return None
        _, _, source, amount = max(known, key=lambda item: item[:2])
        return -amount if self.account_type in LIABILITIES and source == MANUAL else amount


@st.composite
def goal_cases(draw):
    account_type = draw(st.sampled_from(Account.Type))
    sources = (MANUAL, SIMPLEFIN) if account_type in Account.SIMPLEFIN_TYPES else (MANUAL,)
    snapshots = draw(st.dictionaries(st.tuples(st.dates(EARLIEST, LATEST), st.sampled_from(sources)),
                                     amounts, min_size=1, max_size=4))
    return GoalCase(
        shared=draw(st.booleans()),
        account_type=account_type,
        snapshots=tuple(sorted(snapshots.items())),
        as_of=draw(st.dates(EARLIEST, LATEST)),
    )


@given(goal_cases())
@example(GoalCase(False, Account.Type.CREDIT_CARD, (((LATEST, MANUAL), 500_000),), LATEST))  # #571
def test_a_linked_goal_counts_what_net_worth_shows_for_its_account(case):
    with ledger.isolated():
        owner, member = ledger.make_member("owner"), ledger.make_member("member")
        household = ledger.make_household(owner, member)
        account = ledger.make_account(owner, case.account_type, name="Synthetic Goal Account",
                                      household=household if case.shared else None)
        for (day, source), amount in case.snapshots:
            BalanceSnapshot.objects.create(account=account, snapshot_date=day, amount_minor=amount, currency="USD",
                                           source=source)
        goal = SavingsGoal.objects.create(
            owner=owner, name="SYN goal", target_amount_minor=GOAL_TARGET, linked_account=account,
            scope=SavingsGoal.Scope.HOUSEHOLD if case.shared else SavingsGoal.Scope.PRIVATE,
            household=household if case.shared else None,
        )

        expected = case.balance()
        viewers = (owner, member) if case.shared else (owner,)
        for person in viewers:
            for household_only in (False, True) if case.shared else (False,):
                progress = goal_progress(person, goal, today=case.as_of, household_only=household_only)
                if expected is None:
                    assert progress.source == "none"
                    continue
                worth = net_worth_report(person, date_from=case.as_of, date_to=case.as_of, accounts=[account],
                                         today=TODAY)
                assert progress.current_amount_minor == expected == worth.summary.net_minor
                assert progress.reached is (expected >= GOAL_TARGET)


# 8. Untracked transfers (#642): a marked row leaves every view at once, for every viewer.

@st.composite
def untracked_cases(draw):
    case = draw(cash_flow_cases())
    marked = draw(st.frozensets(st.integers(0, len(case.rows) - 1)))
    return case, marked


@given(untracked_cases())
def test_rows_marked_as_untracked_transfers_leave_every_view_in_every_scope(data):
    case, marked = data
    with ledger.isolated():
        people, accounts = _cash_world(case.files)
        viewer = people["viewer"]
        pks = _rows_by_description(accounts.values())
        for index in sorted(marked):
            key, row = case.rows[index]
            mark_untracked_transfer(people[CASH_ACCOUNTS[key][0]], pks[row.payee])

        for scope, keys in SCOPE_ACCOUNTS.items():
            by_month = _report_by_month(viewer, scope)
            counted = [row for index, (where, row) in enumerate(case.rows) if where in keys and index not in marked]
            for first, last in _months():
                assert by_month[first] == _month_totals(viewer, scope, first, last) == _period_sums(counted, first, last)
            spending = spending_by_category_report(viewer, date_from=FIRST_MONTH, date_to=LAST_DAY, scope=scope)
            assert spending.total_spending_minor == _period_sums(counted, FIRST_MONTH, LAST_DAY).spending
            # The unusual-spending baseline reads months by key in one query (#884): its months add up to
            # the report's rows for the whole range, key by key.
            by_key = Counter()
            for month in spending_by_category_key_by_window(viewer, list(_months()), accounts=spending.accounts):
                by_key.update(month)
            assert dict(by_key) == {row.key: row.spending_minor for row in spending.rows}
        assert _report_by_month(people["other"], HOUSEHOLD) == _report_by_month(viewer, HOUSEHOLD)
        review = review_for_viewer(viewer, case.review_month, today=TODAY)
        assert _review_totals(review) == _report_by_month(viewer, "")[case.review_month]


# 9. Sinking funds (#670): the funds plus the unassigned rest are the account's net-worth balance.

FUND_TYPES = (Account.Type.CHECKING, Account.Type.SAVINGS)


@dataclass(frozen=True)
class FundCase:
    shared: bool
    account_type: str
    snapshots: tuple  # ((day, source), amount_minor)
    moves: tuple  # (fund index, signed amount): positive assigns, negative releases


@st.composite
def fund_cases(draw):
    snapshots = draw(st.dictionaries(st.tuples(st.dates(EARLIEST, LATEST), st.sampled_from((MANUAL, SIMPLEFIN))),
                                     st.integers(-50_000, 500_000), min_size=0, max_size=3))
    moves = draw(st.lists(st.tuples(st.integers(0, 2), st.integers(-200_000, 200_000).filter(bool)), max_size=8))
    return FundCase(
        shared=draw(st.booleans()),
        account_type=draw(st.sampled_from(FUND_TYPES)),
        snapshots=tuple(sorted(snapshots.items())),
        moves=tuple(moves),
    )


@given(fund_cases())
# An overdrawn account whose funds hold nothing has nothing to reduce, so no shortfall.
@example(FundCase(False, Account.Type.CHECKING, (((EARLIEST, MANUAL), -1),), ()))
@example(FundCase(False, Account.Type.SAVINGS, (((LATEST, MANUAL), 100),), ((0, 100), (1, 1), (0, -100), (1, 100))))
def test_funds_and_unassigned_add_up_to_the_net_worth_balance(case):
    from django.core.exceptions import ValidationError

    from finance.fund_services import account_position, assign_to_fund, release_from_fund

    with ledger.isolated():
        owner, member = ledger.make_member("owner"), ledger.make_member("member")
        household = ledger.make_household(owner, member)
        account = ledger.make_account(owner, case.account_type, name="Synthetic Fund Account",
                                      household=household if case.shared else None)
        for (day, source), amount in case.snapshots:
            BalanceSnapshot.objects.create(account=account, snapshot_date=day, amount_minor=amount, currency="USD",
                                           source=source)
        funds = [
            SavingsGoal.objects.create(
                owner=owner, name=f"SYN fund {index}", target_amount_minor=GOAL_TARGET, linked_account=account,
                share_of_account=True,
                scope=SavingsGoal.Scope.HOUSEHOLD if case.shared else SavingsGoal.Scope.PRIVATE,
                household=household if case.shared else None,
            )
            for index in range(3)
        ]
        expected = {fund.pk: 0 for fund in funds}
        actor = member if case.shared else owner
        for index, amount in case.moves:
            fund = funds[index]
            before = account_position(account, today=LATEST)
            try:
                if amount > 0:
                    assign_to_fund(actor, fund, amount, today=LATEST)
                else:
                    release_from_fund(actor, fund, -amount, today=LATEST)
            except ValidationError:
                # Refused only when it would assign beyond the balance or release more than the fund holds.
                if amount > 0:
                    assert before.balance_minor is None or amount > before.unassigned_minor
                else:
                    assert -amount > expected[fund.pk]
                continue
            expected[fund.pk] += amount

        position = account_position(account, today=LATEST)
        assert {row.goal.pk: row.assigned_minor for row in position.funds} == expected
        worth = net_worth_report(owner, date_from=LATEST, date_to=LATEST, accounts=[account], today=TODAY)
        balance = position.balance_minor or 0
        if position.balance_minor is not None:
            assert position.balance_minor == worth.summary.net_minor
        assert position.assigned_minor + position.unassigned_minor == balance
        # Assignment alone never takes the funds beyond the balance.
        assert position.shortfall_minor == 0
        for fund in funds:
            progress = goal_progress(owner, fund, today=LATEST)
            assert progress.current_amount_minor == expected[fund.pk] >= 0


# 10. A fund and its bill count once in the funding plan (#1090), as on the Cash flow page.


@st.composite
def fund_bill_cases(draw):
    cadence = draw(st.sampled_from(PLAN_CADENCES))
    start = draw(st.dates(TODAY - timedelta(days=45), TODAY + timedelta(days=75)).filter(
        lambda day: cadence != PlannedItem.Cadence.MONTHLY or day.day <= 28))
    amount = draw(st.integers(1, 50_000))
    held = draw(st.integers(0, 6 * amount) | st.integers(0, 6).map(lambda times: times * amount))
    target = draw(st.just(amount) | st.integers(1, 6 * amount))
    income = draw(st.just(10_000_000) | st.integers(1, 2 * amount))
    return Plan(PlannedItem.Kind.EXPENSE, amount, cadence, start), held, target, income, draw(st.booleans())


@given(fund_bill_cases())
def test_a_fund_and_its_bill_count_once_in_the_funding_plan(case):
    from finance.fund_services import assign_to_fund

    plan, held, target, income, shared = case
    with ledger.isolated():
        owner, member = ledger.make_member("owner"), ledger.make_member("member")
        household = ledger.make_household(owner, member)
        scope = HOUSEHOLD if shared else PRIVATE
        account = ledger.make_account(owner, Account.Type.SAVINGS, name="Synthetic Fund Account",
                                      household=household if shared else None)
        BalanceSnapshot.objects.create(account=account, snapshot_date=EARLIEST, amount_minor=held, currency="USD",
                                       source=MANUAL)
        item = _save_plan(owner, 0, plan, scope=scope)
        months = [add_months(TODAY.replace(day=1), offset) for offset in (1, 2, 3)]
        _save_plan(owner, 1, Plan(PlannedItem.Kind.INCOME, income, PlannedItem.Cadence.MONTHLY, months[0]), scope=scope)
        fund = SavingsGoal.objects.create(
            owner=owner, name="SYN fund", target_amount_minor=target, linked_account=account, scope=scope,
            share_of_account=True, household=household if shared else None, funds_planned_item=item,
            planned_item_linked_on=EARLIEST,
        )
        if held:
            assign_to_fund(owner, fund, held, today=TODAY)

        # This month's bills are still to be paid, from the fund first.
        this_month = len(plan.occurrences(TODAY.replace(day=1), month_end(TODAY)))
        start = max(held - this_month * plan.amount_minor, 0)
        for person in (owner, member) if shared else (owner,):
            for view in ("", scope):
                shown = build_funding_plan(person, today=TODAY, scope=view, horizon=3)
                report = cash_flow_with_projection(
                    person, date_from=EARLIEST, date_to=month_end(TODAY), grouping="month", scope=view, today=TODAY,
                    horizon=3,
                )
                bills = taken = cash_flow_taken = 0
                for first, month, projected in zip(months, shown.months, report.projected_periods, strict=True):
                    due = plan.occurrences(first, month_end(first))
                    bills += len(due) * plan.amount_minor
                    taken += income - month.surplus_minor + month.goals_minor
                    cash_flow_taken += income - projected.net_minor
                    # What was taken paid the bills. The rest is in the fund, never less than nothing or over its target.
                    assert 0 <= start + taken - bills <= max(start, target), first
                    if due and target == plan.amount_minor:
                        assert taken == cash_flow_taken or income <= 2 * plan.amount_minor, first
