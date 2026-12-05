"""The report paths that made the PostgreSQL jobs slow keep their reduced work (#884).

The amounts these paths return are checked by the report tests and the ledger
properties; these tests pin how much work they do, so a change that brings
back the doubled exclusion rule or the per-month reports fails here.
"""
from datetime import date
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from finance import monthly_review, unusual_spending
from finance.alert_services import settings_for
from finance.cash_flow import selected_accounts
from finance.ledger_counting import income_and_spending_totals
from finance.models import Account
from finance.monthly_review import compute_monthly_review_facts
from finance.unusual_spending import compute_unusual_flags
from tests.test_unusual_spending import SEP, make_account, make_household, make_person, make_transaction


def _world():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    private = make_account(owner)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    for account, amount in ((private, -4_000), (shared, -6_000), (shared, 9_000)):
        make_transaction(owner, account, transaction_date=date(2026, 9, 3), amount_minor=amount,
                         description=f"Synthetic row {account.pk} {amount}")
    return owner


def _totals_sql(person, accounts):
    with CaptureQueriesContext(connection) as queries:
        totals = income_and_spending_totals(person, accounts=accounts)
    return totals, queries.captured_queries[0]["sql"]


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["", Account.Scope.HOUSEHOLD, Account.Scope.PRIVATE])
def test_totals_for_account_objects_carry_one_form_of_the_exclusion_rule(scope):
    owner = _world()
    objects = selected_accounts(owner, scope=scope, cash_flow_only=True)
    from_objects, object_sql = _totals_sql(owner, objects)
    # Bare ids still decide the rule inside the query, with both forms in a CASE.
    from_ids, id_sql = _totals_sql(owner, [account.pk for account in objects])
    assert (from_objects.income_minor, from_objects.spending_minor) == (from_ids.income_minor, from_ids.spending_minor)
    assert object_sql.count("EXISTS") < id_sql.count("EXISTS")
    assert "CASE WHEN EXISTS" not in object_sql


@pytest.mark.django_db
def test_the_unusual_spending_baseline_is_not_one_report_per_month():
    owner = _world()
    with patch.object(unusual_spending, "spending_by_category_report",
                      wraps=unusual_spending.spending_by_category_report) as reports:
        compute_unusual_flags(owner, SEP)
    # The month itself; the six baseline months come from one batched read.
    assert reports.call_count == 1
    assert unusual_spending.BASELINE_MONTHS == 6


@pytest.mark.django_db
def test_the_review_computes_full_totals_only_for_its_own_month():
    owner = _world()
    settings_for(owner)
    with patch.object(monthly_review, "income_and_spending_by_window",
                      wraps=monthly_review.income_and_spending_by_window) as windows:
        facts = compute_monthly_review_facts(owner, SEP, today=date(2026, 10, 15))
    # The month, the prior month and the year-ago month come from one windowed query (#893).
    assert windows.call_count == 1
    assert len(windows.call_args.args[1]) == 3
    assert not hasattr(monthly_review, "income_and_spending_totals")
    totals = income_and_spending_totals(owner, date_from=date(2026, 9, 1), date_to=date(2026, 9, 30),
                                        accounts=selected_accounts(owner, scope="", cash_flow_only=True))
    assert (facts["income_minor"], facts["spending_minor"]) == (totals.income_minor, totals.spending_minor) == (
        9_000, 10_000)
    assert facts["prior"]["spending_minor"] == 0 and facts["year_ago"]["spending_minor"] == 0


@pytest.mark.django_db
def test_totals_run_the_category_sums_only_when_asked():
    owner = _world()
    accounts = selected_accounts(owner, scope="", cash_flow_only=True)
    with CaptureQueriesContext(connection) as plain:
        totals = income_and_spending_totals(owner, accounts=accounts)
    with CaptureQueriesContext(connection) as full:
        by_category = income_and_spending_totals(owner, accounts=accounts, by_category=True)
    # One aggregate; the category sums add a grouped query only on request, and no
    # split-parts query when the range holds no split row (#893).
    assert len(plain.captured_queries) == 1
    assert len(full.captured_queries) == 2
    assert (totals.income_minor, totals.spending_minor) == (by_category.income_minor, by_category.spending_minor)
    assert totals.spending_by_category_id is None


@pytest.mark.django_db
def test_cash_flow_reads_its_periods_and_the_previous_range_in_one_grouped_query():
    from finance import cash_flow
    from finance.ledger_counting import income_and_spending_by_window

    owner = _world()
    with patch.object(cash_flow, "income_and_spending_by_window",
                      wraps=cash_flow.income_and_spending_by_window) as windows:
        report = cash_flow.cash_flow_report(owner, date_from=date(2026, 10, 1), date_to=date(2026, 11, 30),
                                            today=date(2026, 12, 1))
    # The two months and the previous two-month range share one query (#893).
    assert windows.call_count == 1
    accounts = selected_accounts(owner, scope="", cash_flow_only=True)
    ((income, spending),) = income_and_spending_by_window(owner, [(date(2026, 8, 1), date(2026, 9, 30))],
                                                          accounts=accounts)
    assert (report.summary.previous_from, report.summary.previous_to) == (date(2026, 8, 1), date(2026, 9, 30))
    assert (report.summary.previous_income_minor, report.summary.previous_spending_minor) == (income, spending)
    assert (income, spending) == (9_000, 10_000)


@pytest.mark.django_db
def test_category_sums_read_the_parts_of_a_split_row_in_range():
    from finance.category_services import ensure_household_categories
    from finance.models import Category, Transaction
    from finance.splits import split_transaction

    owner = _world()
    household = owner.memberships.get().household
    ensure_household_categories(household)
    groceries, dining = (Category.objects.get(household=household, name=name) for name in ("Groceries", "Dining"))
    row = Transaction.objects.get(amount_minor=-6_000)
    split_transaction(owner, row.pk, [(groceries.pk, -2_500), (dining.pk, -3_500)])
    accounts = selected_accounts(owner, scope="", cash_flow_only=True)
    with CaptureQueriesContext(connection) as queries:
        totals = income_and_spending_totals(owner, accounts=accounts, by_category=True)
    # The grouped query sees the split row, so the parts query runs and the parts count, not the row.
    assert len(queries.captured_queries) == 3
    assert totals.spending_by_category_id[groceries.pk] == 2_500
    assert totals.spending_by_category_id[dining.pk] == 3_500
    assert totals.spending_minor == 10_000
    # Outside the split row's range, the parts query is skipped.
    with CaptureQueriesContext(connection) as queries:
        income_and_spending_totals(owner, accounts=accounts, by_category=True, date_from=date(2026, 10, 1))
    assert len(queries.captured_queries) == 2
