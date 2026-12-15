"""Chat facts: today's date in the context, cut lists that say so, and refused bad input (#955)."""

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from finance.ai_services import connect_harness
from finance.ai.lookup_tools import balance_history
from finance.ai_tools import (
    MAX_TOOL_ROWS,
    WITHHELD_CATEGORIES_NAME,
    cash_flow_totals,
    list_accounts,
    list_budgets,
    list_planned_items,
    list_transactions,
    net_worth_series,
    projected_cash_flow_tool,
    recurring_series,
    search_transactions,
    spending_by_category,
)
from finance.budget_services import save_budget
from finance.category_services import add_category, ensure_household_categories
from finance.chat_charts import make_chart
from finance.chat_services import _harness_context
from finance.models import Budget, Category, Membership, Person, PlannedItem, RecurringSeries
from finance.policy_services import accept_policy, current_policy
from tests.chat_helpers import ask
from tests.test_chat import PASSWORD, TOKEN, add_txn, checking, harness as harness_fixture, make_member  # noqa: F401

pytestmark = pytest.mark.django_db

NEW_YORK = ZoneInfo("America/New_York")
# 03:00 UTC on 1 March is still 28 February in New York: the local date must win.
LATE_EVENING = datetime(2026, 3, 1, 3, 0, tzinfo=UTC)
MARCH = {"date_from": "2026-03-01", "date_to": "2026-03-31"}


def _context_text(blocks):
    return "\n".join(f"{block['title']}:\n{block['content']}" for block in blocks)


# (a) The model is told the member's local date and this month's range.


def test_chat_context_gives_the_local_date_and_month_range(harness):
    state, url = harness
    _user, person, _household = make_member("alpha")
    connect_harness(person, base_url=url, token=TOKEN)

    with timezone.override(NEW_YORK), patch("django.utils.timezone.now", return_value=LATE_EVENING):
        conversation = ask(person, "How much did I spend last month?")
        blob = _context_text(state.session_creates[-1]["context"])
        assert "2026-02-28" in blob
        assert "2026-02-01" in blob
        assert "2026-03-01" not in blob

        # A follow-up turn in the same session gets the date again.
        ask(person, "And the month before?", conversation_id=conversation.pk)
    assert any("2026-02-28" in _context_text(blocks) for blocks in state.session_contexts)


def test_the_fixed_instructions_stay_first_and_identical_across_dates():
    first = _harness_context({})
    with patch("django.utils.timezone.now", return_value=LATE_EVENING + timedelta(days=40)):
        later = _harness_context({})
    assert first[0] == later[0]
    assert first[0]["title"] == "How to answer"
    assert first[1] != later[1]
    assert "Today" in first[1]["title"]


# (b) A search with more matches than the limit says so and gives totals.


def _many_rows(count=60):
    _user, person, household = make_member("alpha")
    shared = checking(person, household, "Synthetic Shared")
    total = 0
    for index in range(count):
        amount = -(1000 + index)
        total += amount
        add_txn(shared, person, date(2026, 3, 1) + timedelta(days=index % 28), amount, f"Synthetic coffee {index}")
    return person, shared, total


def test_search_beyond_the_limit_returns_match_count_totals_and_truncated():
    person, _shared, total = _many_rows()

    payload = json.loads(search_transactions(person, {**MARCH, "q": "coffee", "limit": 10}).text)

    assert len(payload["rows"]) == 10
    assert payload["match_count"] == 60
    assert payload["truncated"] is True
    assert payload["date_from"] == "2026-03-01" and payload["date_to"] == "2026-03-31"
    assert payload["matched_rows_sum_minor_by_currency"] == {"USD": total}
    assert "not" in payload["matched_rows_sum_note"] and "spending" in payload["matched_rows_sum_note"]


def test_list_transactions_beyond_the_limit_says_so():
    person, _shared, total = _many_rows()

    payload = json.loads(list_transactions(person, {"limit": 5}).text)

    assert len(payload["rows"]) == 5
    assert payload["match_count"] == 60
    assert payload["truncated"] is True
    assert payload["matched_rows_sum_minor_by_currency"] == {"USD": total}


def test_a_search_inside_the_limit_is_not_truncated():
    person, _shared, total = _many_rows(3)

    payload = json.loads(search_transactions(person, {**MARCH, "q": "coffee"}).text)

    assert payload["match_count"] == 3
    assert payload["truncated"] is False
    assert payload["matched_rows_sum_minor_by_currency"] == {"USD": total}


# Counts and totals never reach rows the rows themselves could not.


def test_counts_and_totals_leave_out_other_private_rows_and_rows_withheld_before_consent():
    _user, alpha, household = make_member("alpha")
    beta_user = get_user_model().objects.create_user(username="beta", password=PASSWORD)
    beta = Person.objects.create(user=beta_user, display_name="Beta Example")
    Membership.objects.create(person=beta, household=household)
    shared = checking(alpha, household, "Synthetic Shared")
    alpha_private = checking(alpha, household, "Synthetic Alpha Private", private=True)
    beta_private = checking(beta, household, "Synthetic Beta Private", private=True)
    add_txn(shared, alpha, date(2026, 3, 3), -7000, "Synthetic coffee shared")
    add_txn(alpha_private, alpha, date(2026, 3, 4), -1100, "Synthetic coffee alpha")
    add_txn(beta_private, beta, date(2026, 3, 5), -90000, "Synthetic coffee beta")

    for result in (search_transactions(alpha, {**MARCH, "q": "coffee"}), list_transactions(alpha, {})):
        payload = json.loads(result.text)
        assert payload["match_count"] == 1
        assert payload["matched_rows_sum_minor_by_currency"] == {"USD": -1100}

    accept_policy(beta, current_policy())

    for result in (search_transactions(alpha, {**MARCH, "q": "coffee"}), list_transactions(alpha, {})):
        payload = json.loads(result.text)
        assert payload["match_count"] == 2
        assert payload["matched_rows_sum_minor_by_currency"] == {"USD": -8100}


# (c) cash_flow_totals over more than 50 periods keeps the newest and flags the cut.


def test_cash_flow_totals_over_many_weeks_keeps_the_newest_period_and_says_it_was_cut():
    _user, person, household = make_member("alpha")
    shared = checking(person, household, "Synthetic Shared")
    add_txn(shared, person, date(2025, 1, 6), -500, "Synthetic first week")
    add_txn(shared, person, date(2026, 3, 30), -700, "Synthetic last week")

    payload = json.loads(cash_flow_totals(
        person, {"date_from": "2025-01-01", "date_to": "2026-03-31", "grouping": "week"},
    ).text)

    assert len(payload["periods"]) == MAX_TOOL_ROWS
    assert payload["truncated"] is True
    assert payload["period_count"] > MAX_TOOL_ROWS
    assert payload["periods"][-1]["spending_minor"] == 700


# (d) An impossible date is refused, naming the field.


@pytest.mark.parametrize("tool", [cash_flow_totals, spending_by_category, search_transactions])
def test_an_impossible_date_is_refused_naming_the_field(tool):
    _user, person, _household = make_member("alpha")

    result = tool(person, {"date_from": "2026-09-01", "date_to": "2026-09-31"})

    assert result.ok is False
    assert "date_to" in result.text
    assert "date_from" not in result.text


def test_net_worth_and_balance_history_refuse_an_impossible_date_too():
    _user, person, household = make_member("alpha")
    shared = checking(person, household, "Synthetic Shared")

    for result in (
        net_worth_series(person, {"date_from": "2026-02-30"}),
        balance_history(person, {"account_id": shared.pk, "date_from": "2026-02-30"}),
    ):
        assert result.ok is False
        assert result.text == "date_from must be a date like 2026-01-31."


# The other list tools say how many rows matched and whether the list was cut.


def test_account_and_planned_item_lists_beyond_the_limit_say_they_were_cut():
    _user, person, household = make_member("alpha")
    for index in range(MAX_TOOL_ROWS + 2):
        checking(person, household, f"Synthetic Account {index:02d}")
        PlannedItem.objects.create(
            owner=person, scope=PlannedItem.Scope.HOUSEHOLD, household=household,
            name=f"Synthetic Plan {index:02d}", kind=PlannedItem.Kind.EXPENSE, amount_minor=1000 + index,
            start_date=date(2026, 11, 1), cadence=PlannedItem.Cadence.MONTHLY,
        )

    accounts = list_accounts(person, {}).text
    assert accounts.splitlines()[-1] == f"match_count={MAX_TOOL_ROWS + 2}; truncated=true"
    assert len(accounts.splitlines()) == MAX_TOOL_ROWS + 1
    planned = json.loads(list_planned_items(person, {}).text)
    assert (planned["match_count"], planned["truncated"], len(planned["rows"])) == (MAX_TOOL_ROWS + 2, True, MAX_TOOL_ROWS)
    projected = json.loads(projected_cash_flow_tool(person, {}).text)
    assert (projected["planned_item_count"], projected["planned_items_truncated"]) == (MAX_TOOL_ROWS + 2, True)
    assert projected["months_truncated"] is False


def test_short_lists_say_they_are_whole():
    _user, person, household = make_member("alpha")
    ensure_household_categories(household)
    shared = checking(person, household, "Synthetic Shared")
    add_txn(shared, person, date(2026, 3, 4), -2500, "Synthetic groceries",
            category=Category.objects.get(household=household, name="Groceries"))
    RecurringSeries.objects.create(
        person=person, merchant_key="synthetic gym", display_name="Synthetic Gym",
        cadence=RecurringSeries.Cadence.MONTHLY, typical_amount_minor=-3000,
        status=RecurringSeries.Status.CONFIRMED, confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"], fingerprint="b" * 64,
    )
    save_budget(person, {"scope": Budget.Scope.HOUSEHOLD,
                         "category": Category.objects.get(household=household, name="Groceries"),
                         "amount_minor": 40000, "effective_month": date(2026, 3, 1), "rollover_enabled": False})

    assert list_accounts(person, {}).text.splitlines()[-1] == "match_count=1; truncated=false"
    assert list_accounts(make_member("gamma", policy=current_policy())[1], {}).text == "(none)\nmatch_count=0; truncated=false"
    for payload in (
        json.loads(recurring_series(person, {}).text),
        json.loads(list_budgets(person, {"month": "2026-03"}).text),
    ):
        assert (payload["match_count"], payload["truncated"]) == (1, False)
    spending = json.loads(spending_by_category(person, MARCH).text)
    assert (spending["match_count"], spending["truncated"]) == (len(spending["rows"]), False)
    worth = json.loads(net_worth_series(person, {"date_from": "2026-01-01", "date_to": "2026-03-31"}).text)
    assert worth["truncated"] is False and worth["period_count"] == len(worth["periods"])


# (e) An unknown category is refused, the same way for a withheld one (#521).


def _household_without_consent():
    _user, alpha, household = make_member("alpha")
    beta_user = get_user_model().objects.create_user(username="beta", password=PASSWORD)
    beta = Person.objects.create(user=beta_user, display_name="Beta Example")
    Membership.objects.create(person=beta, household=household)
    ensure_household_categories(household)
    custom = add_category(alpha, "Synthetic Beta Counseling")
    private = checking(alpha, household, "Synthetic Alpha Private", private=True)
    add_txn(private, alpha, date(2026, 3, 4), -4200, "Synthetic private counseling", category=custom)
    return alpha, beta, custom


def test_spending_by_category_refuses_an_unknown_category():
    _user, person, _household = make_member("alpha")

    result = spending_by_category(person, {**MARCH, "category": "Synthetic Missing Name"})

    assert result.ok is False
    assert "category" in result.text


def test_a_withheld_category_and_a_missing_one_get_the_same_answer_from_every_tool():
    alpha, beta, custom = _household_without_consent()

    def answers(category):
        chart = {"kind": "over_time", "report": "category", **MARCH}
        return {
            "spending_by_category": spending_by_category(alpha, {**MARCH, "category": category}),
            "search_transactions": search_transactions(alpha, {**MARCH, "category": category}),
            "make_chart": make_chart(alpha, {**chart, "category": category}),
        }

    withheld = answers(custom.name)
    missing = answers("Synthetic Missing Name")
    for name in withheld:
        assert (withheld[name].ok, withheld[name].text) == (missing[name].ok, missing[name].text), name
        assert withheld[name].ok is False, name
    by_id = spending_by_category(alpha, {**MARCH, "category": str(custom.pk)})
    assert (by_id.ok, by_id.text) == (missing["spending_by_category"].ok, missing["spending_by_category"].text)

    accept_policy(beta, current_policy())

    result = spending_by_category(alpha, {**MARCH, "category": custom.name})
    assert result.ok is True
    assert [row["name"] for row in json.loads(result.text)["rows"]] == [custom.name]


def test_a_known_category_with_no_spending_in_the_range_is_not_refused():
    _user, person, household = make_member("alpha")
    ensure_household_categories(household)

    result = spending_by_category(person, {**MARCH, "category": "Groceries"})

    assert result.ok is True
    assert json.loads(result.text)["rows"] == []


def test_an_all_digit_category_name_matches_by_name_before_id():
    _user, person, household = make_member("alpha")
    ensure_household_categories(household)
    shared = checking(person, household, "Synthetic Shared")
    groceries = Category.objects.get(household=household, name="Groceries")
    # A category named with the other category's id: the name the member typed wins.
    digits = add_category(person, str(groceries.pk))
    add_txn(shared, person, date(2026, 3, 4), -2500, "Synthetic groceries", category=groceries)
    add_txn(shared, person, date(2026, 3, 5), -900, "Synthetic college fund", category=digits)

    by_name = json.loads(spending_by_category(person, {**MARCH, "category": str(groceries.pk)}).text)
    assert [(row["name"], row["spending_minor"]) for row in by_name["rows"]] == [(str(groceries.pk), 900)]

    # Digits that name no category still select by id.
    by_id = json.loads(spending_by_category(person, {**MARCH, "category": str(digits.pk)}).text)
    assert [row["name"] for row in by_id["rows"]] == [str(groceries.pk)]


def test_the_withheld_placeholder_is_an_unknown_category_once_nothing_is_withheld():
    # Alone in a household: nothing is ever withheld, so the placeholder names no row.
    _user, person, household = make_member("solo", policy=current_policy())
    ensure_household_categories(household)
    shared = checking(person, household, "Synthetic Shared")
    add_txn(shared, person, date(2026, 3, 4), -2500, "Synthetic groceries",
            category=Category.objects.get(household=household, name="Groceries"))

    placeholder = spending_by_category(person, {**MARCH, "category": WITHHELD_CATEGORIES_NAME})
    missing = spending_by_category(person, {**MARCH, "category": "Synthetic Missing Name"})

    assert (placeholder.ok, placeholder.text) == (missing.ok, missing.text)


def test_the_withheld_placeholder_selects_the_summed_row_only_while_it_exists():
    alpha, beta, _custom = _household_without_consent()

    before = spending_by_category(alpha, {**MARCH, "category": WITHHELD_CATEGORIES_NAME})
    assert before.ok is True
    assert [(row["name"], row["spending_minor"]) for row in json.loads(before.text)["rows"]] == [
        (WITHHELD_CATEGORIES_NAME, 4200)
    ]

    accept_policy(beta, current_policy())

    after = spending_by_category(alpha, {**MARCH, "category": WITHHELD_CATEGORIES_NAME})
    missing = spending_by_category(alpha, {**MARCH, "category": "Synthetic Missing Name"})
    assert (after.ok, after.text) == (missing.ok, missing.text)
    assert after.ok is False
