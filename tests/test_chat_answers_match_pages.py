"""Chat answers that used to differ from the pages (#1073): date ranges, rollover carry, shared bills, budget charts."""

import json
from datetime import date
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance import simplefin_services
from finance.ai.tools import (
    cash_flow_totals,
    list_budgets,
    net_worth_series,
    recurring_series,
    search_transactions,
    spending_by_category,
)
from finance.alert_services import refresh_all_recurring_series
from finance.budget_services import month_budget_cards, save_budget
from finance.cash_flow import default_date_range, spending_by_category_report
from finance.category_services import add_category, ensure_household_categories
from finance.chat.charts import MAX_CATEGORIES, OTHER_NAME, make_chart
from finance.models import Budget, Category, Membership, Person, RecurringSeries, RecurringSeriesMember
from finance.policy_services import accept_policy, current_policy
from finance.recurring_services import confirm_recurring_series, refresh_recurring_series
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row, simplefin_payload
from tests.test_chat import PASSWORD, add_txn, checking, make_member

pytestmark = pytest.mark.django_db

MARCH = date(2026, 3, 1)
BUDGET_CHART = {"kind": "budget_vs_actual", "report": "budgets", "date_from": "2026-03-01"}


def _page(person, name, query=None):
    client = Client()
    client.force_login(person.user)
    response = client.get(reverse(name), query or {})
    assert response.status_code == 200
    return response


def _budget(person, category, amount_minor, *, scope=Budget.Scope.PRIVATE, month=MARCH, rollover=False):
    return save_budget(person, {"scope": scope, "category": category, "amount_minor": amount_minor,
                                "effective_month": month, "rollover_enabled": rollover})


# Find 12: a range that ends before it starts is refused, not answered with zeros.


RANGE_TOOLS = (cash_flow_totals, spending_by_category, search_transactions, net_worth_series)


@pytest.mark.parametrize("tool", RANGE_TOOLS, ids=lambda tool: tool.__name__)
def test_an_end_date_before_the_default_start_is_refused_and_names_that_start(tool):
    _user, person, household = make_member("alpha")
    add_txn(checking(person, household, "Synthetic Shared"), person, date(2023, 5, 4), -2500, "Synthetic groceries")

    result = tool(person, {"date_to": "2023-12-31"})

    assert result.ok is False
    assert "date_from must be on or before date_to" in result.text
    # The model sent no start, so the answer says which one was assumed and what to send.
    assert default_date_range(timezone.localdate())[0].isoformat() in result.text
    assert "Send both" in result.text
    assert tool(person, {"date_from": "2023-01-01", "date_to": "2023-12-31"}).ok is True


@pytest.mark.parametrize("tool", RANGE_TOOLS, ids=lambda tool: tool.__name__)
def test_a_reversed_range_is_refused(tool):
    _user, person, _household = make_member("alpha")

    result = tool(person, {"date_from": "2026-03-31", "date_to": "2026-03-01"})

    assert (result.ok, result.text) == (False, "date_from must be on or before date_to.")


@pytest.mark.parametrize("tool", (cash_flow_totals, search_transactions), ids=lambda tool: tool.__name__)
def test_all_dates_with_only_an_end_date_still_answers(tool):
    _user, person, household = make_member("alpha")
    add_txn(checking(person, household, "Synthetic Shared"), person, date(2023, 5, 4), -2500, "Synthetic groceries")

    result = tool(person, {"date_to": "2023-12-31", "all_dates": True})

    assert result.ok is True
    assert "2500" in result.text


# Find 13: a budget with rollover states what was carried in, as the Budgets page does.


def _rollover_world(spent_in_february):
    _user, person, household = make_member("alpha")
    ensure_household_categories(household)
    groceries = Category.objects.get(household=household, name="Groceries")
    private = checking(person, household, "Synthetic Private", private=True)
    add_txn(private, person, date(2026, 2, 4), -spent_in_february, "Synthetic groceries", groceries)
    add_txn(private, person, date(2026, 3, 4), -60000, "Synthetic groceries", groceries)
    _budget(person, groceries, 50000, month=date(2026, 2, 1), rollover=True)
    return person, household, groceries


@pytest.mark.parametrize(("spent_in_february", "carry"), [(30000, 20000), (65000, -15000)])
def test_list_budgets_states_the_carry_the_budgets_page_shows(spent_in_february, carry):
    person, _household, _groceries = _rollover_world(spent_in_february)

    result = list_budgets(person, {"month": "2026-03"})

    (row,) = json.loads(result.text)["rows"]
    (card,) = _page(person, "budgets", {"month": "2026-03"}).context["cards"]
    assert row["carried_in_minor"] == card.carry_minor == carry
    assert row["carried_in_display"] == card.carry_display
    assert row["available_minor"] == card.available_minor == 50000 + carry
    assert row["rollover_enabled"] is True
    assert row["amount_minor"] + row["carried_in_minor"] - row["spent_minor"] == row["remaining_minor"]
    assert row["remaining_minor"] == card.remaining_minor
    assert ("Groceries carried in", carry) in [(item["label"], item["amount_minor"]) for item in result.figures]


@pytest.mark.parametrize(("spent_in_february", "carry"), [(30000, 20000), (65000, -15000)])
def test_the_budget_chart_shows_the_carry(spent_in_february, carry):
    person, _household, _groceries = _rollover_world(spent_in_february)

    result = make_chart(person, BUDGET_CHART)

    series = {item["name"]: item["values"] for item in result.charts[0]["series"]}
    assert series == {"Budget": [50000], "Spent": [60000], "Carried in": [carry]}
    assert "Carried in" in result.text


def test_a_budget_without_a_carry_adds_no_carry_bar_or_figure():
    _user, person, household = make_member("alpha")
    ensure_household_categories(household)
    _budget(person, Category.objects.get(household=household, name="Groceries"), 50000)

    result = list_budgets(person, {"month": "2026-03"})

    (row,) = json.loads(result.text)["rows"]
    assert (row["rollover_enabled"], row["carried_in_minor"], row["available_minor"]) == (False, 0, 50000)
    assert [item["label"] for item in result.figures] == ["Groceries spent"]
    assert [item["name"] for item in make_chart(person, BUDGET_CHART).charts[0]["series"]] == ["Budget", "Spent"]


def test_the_carry_never_counts_a_partners_private_spending():
    person, household, groceries = _rollover_world(30000)
    _user, partner, _ = make_member("beta", household=household, policy=current_policy())
    hidden = checking(partner, household, "Synthetic Partner Private", private=True)
    add_txn(hidden, partner, date(2026, 2, 9), -7777, "Synthetic partner secret", groceries)

    result = list_budgets(person, {"month": "2026-03"})
    chart = make_chart(person, BUDGET_CHART)

    (row,) = json.loads(result.text)["rows"]
    assert row["carried_in_minor"] == 20000
    assert chart.charts[0]["series"][2]["values"] == [20000]
    for answer in (result, chart):
        assert "7777" not in answer.text and "77.77" not in answer.text
        assert hidden.pk not in answer.account_ids


# Find 14: chat lists the recurring bills the Recurring page lists.


def _partners(*, consent=True):
    _user, person, household = make_member("alpha")
    if consent:
        _other, partner, _ = make_member("beta", household=household, policy=current_policy())
    else:
        user = get_user_model().objects.create_user(username="beta", password=PASSWORD)
        partner = Person.objects.create(user=user, display_name="Beta Example")
        Membership.objects.create(person=partner, household=household)
    return person, partner, household


def _charges(account, person, name, amount_minor=-6000):
    return [add_txn(account, person, date(2026, month, 12), amount_minor, name) for month in (9, 10, 11, 12)]


def _series(owner, name, charges, *, cancelled=False):
    series = RecurringSeries.objects.create(
        person=owner, merchant_key=name.lower(), display_name=name, cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=charges[0].amount_minor, status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH, reasons=["synthetic"],
        fingerprint=f"{RecurringSeries.objects.count() + 1:064d}",
        cancelled_at=timezone.now() if cancelled else None,
    )
    for charge in charges:
        RecurringSeriesMember.objects.create(series=series, transaction=charge)
    return series


def _listed(person):
    result = recurring_series(person, {})
    return result, sorted(row["id"] for row in json.loads(result.text)["rows"])


def _on_the_page(person):
    return sorted(series.pk for series in _page(person, "recurring-review").context["confirmed"])


def test_a_shared_bill_only_the_partner_confirmed_is_listed_as_on_the_page():
    person, partner, household = _partners()
    shared = checking(partner, household, "Synthetic Shared")
    own_account = checking(person, household, "Synthetic Alpha Private", private=True)
    bill = _series(partner, "Synthetic Internet", _charges(shared, partner, "Synthetic Internet"))
    own = _series(person, "Synthetic Gym", _charges(own_account, person, "Synthetic Gym", -3000))

    assert _on_the_page(person) == sorted([bill.pk, own.pk])
    result, ids = _listed(person)

    assert ids == sorted([bill.pk, own.pk])
    assert json.loads(result.text)["match_count"] == 2
    assert ("Synthetic Internet", -6000) in [(item["label"], item["amount_minor"]) for item in result.figures]
    assert set(result.account_ids) == {shared.pk, own_account.pk}


def test_a_bill_both_members_confirmed_is_listed_once_as_the_members_own_row():
    person, partner, household = _partners()
    charges = _charges(checking(partner, household, "Synthetic Shared"), partner, "Synthetic Internet")
    _series(partner, "Synthetic Internet", charges)
    own = _series(person, "Synthetic Internet", charges)

    assert _listed(person)[1] == _on_the_page(person) == [own.pk]


def test_a_bill_the_member_cancelled_but_the_partner_keeps_matches_the_page():
    person, partner, household = _partners()
    charges = _charges(checking(partner, household, "Synthetic Shared"), partner, "Synthetic Internet")
    kept = _series(partner, "Synthetic Internet", charges)
    _series(person, "Synthetic Internet", charges, cancelled=True)

    assert _listed(person)[1] == _on_the_page(person) == [kept.pk]


def test_a_partners_private_or_mixed_bill_never_reaches_chat():
    person, partner, household = _partners()
    shared = checking(partner, household, "Synthetic Shared")
    hidden = checking(partner, household, "Synthetic Partner Private", private=True)
    _series(partner, "Synthetic Partner Secret", _charges(hidden, partner, "Synthetic Partner Secret", -7777))
    mixed = _charges(shared, partner, "Synthetic Mixed Secret", -8888)
    mixed += [add_txn(hidden, partner, date(2026, 8, 12), -8888, "Synthetic Mixed Secret")]
    _series(partner, "Synthetic Mixed Secret", mixed)

    result, ids = _listed(person)

    assert ids == _on_the_page(person) == []
    assert "Secret" not in result.text and "7777" not in result.text and "8888" not in result.text
    assert result.account_ids == () and result.figures == ()


def test_no_shared_bill_reaches_chat_before_every_member_accepted_the_policy():
    person, partner, household = _partners(consent=False)
    shared = checking(partner, household, "Synthetic Shared")
    bill = _series(partner, "Synthetic Internet", _charges(shared, partner, "Synthetic Internet"))

    result, ids = _listed(person)
    assert ids == [] and "Internet" not in result.text
    assert result.account_ids == () and result.figures == ()

    accept_policy(partner, current_policy())
    assert _listed(person)[1] == [bill.pk]


@pytest.mark.parametrize("scheduled", [False, True], ids=["manual sync", "scheduled sync and daily pass"])
def test_a_bill_with_a_new_price_is_current_in_chat_before_anyone_opens_the_page(scheduled):
    """Chat reads the stored series and never refreshes them, so a sync has to leave them current (#958)."""
    person, partner, household = _partners()
    card = ledger.make_account(person, "credit_card", household=household)
    connection = ledger.link_simplefin(person, card, date(2026, 7, 1))

    def charge(month, amount_minor):
        return Row(date(2026, month, 5), amount_minor, "SYN GYM", "", "")

    ledger.import_rows(person, card, APPLE_CARD, [charge(month, -4000) for month in (7, 8, 9, 10)])
    refresh_recurring_series(person)
    confirm_recurring_series(person, RecurringSeries.objects.get(person=person).pk)
    payload = simplefin_payload([(f"m{month}", charge(month, -9000)) for month in (11, 12)])

    with patch.object(simplefin_services, "fetch_accounts", return_value=payload):
        simplefin_services.sync_connection(person, connection.pk, ignore_rate_limit=True, scheduled=scheduled)
    if scheduled:
        refresh_all_recurring_series()
    # The partner confirmed nothing: theirs is the shared row (#1073). Both ask before either opens a page.
    members = (person, partner)
    listed = [json.loads(recurring_series(member, {}).text)["rows"] for member in members]

    for member, rows in zip(members, listed, strict=True):
        (shown,) = _page(member, "recurring-review").context["confirmed"]
        assert [(row["id"], row["typical_amount_minor"]) for row in rows] == [(shown.pk, -9000)]
        assert shown.typical_amount_minor == -9000


# Find 24: a budget chart never adds up budgets that count the same spending.


def _many_budgets(count=MAX_CATEGORIES + 3):
    _user, person, household = make_member("alpha")
    ensure_household_categories(household)
    shared = checking(person, household, "Synthetic Shared")
    categories = []
    for index in range(count):
        # Named to sort before "Overall spending" on the Budgets page.
        category = add_category(person, f"Bucket {index:02d}")
        add_txn(shared, person, date(2026, 3, 14), -(1000 + index), f"Synthetic bucket row {index}", category)
        categories.append(category)
    return person, categories


def _budget_bars(person):
    result = make_chart(person, BUDGET_CHART)
    assert result.ok, result.text
    chart = result.charts[0]
    budget, spent = (item["values"] for item in chart["series"][:2])
    return result, chart, dict(zip(chart["labels"], zip(budget, spent, strict=True), strict=True))


def _spending_in_march(person):
    return spending_by_category_report(person, date_from=MARCH, date_to=date(2026, 3, 31)).total_spending_minor


def test_other_never_adds_an_overall_budget_to_category_budgets():
    person, categories = _many_budgets()
    for category in categories:
        _budget(person, category, 2000)
    _budget(person, None, 100000)
    total = _spending_in_march(person)

    _result, chart, bars = _budget_bars(person)

    assert len(chart["labels"]) == MAX_CATEGORIES and chart["labels"][-1] == OTHER_NAME
    # The overall budget is a bar of its own; the other bars split the same spending once.
    assert bars.pop("Overall spending") == (100000, total)
    assert sum(spent for _budgeted, spent in bars.values()) == total
    assert sum(budgeted for budgeted, _spent in bars.values()) == 2000 * len(categories)


def test_other_counts_a_category_budgeted_in_both_scopes_once():
    person, categories = _many_budgets()
    for category in categories:
        _budget(person, category, 2000)
        _budget(person, category, 500, scope=Budget.Scope.HOUSEHOLD)

    result, chart, bars = _budget_bars(person)

    assert len(chart["labels"]) == MAX_CATEGORIES
    assert sum(spent for _budgeted, spent in bars.values()) == _spending_in_march(person)
    # The private budget already counts household accounts, so it is the one that stays, as on Home.
    assert sum(budgeted for budgeted, _spent in bars.values()) == 2000 * len(categories)
    # The household budgets are left out, and both the member and the model are told.
    assert "one budget per category" in chart["title"]
    assert f"{len(categories)} household budgets" in json.loads(result.text)["note"]


def test_other_carries_the_rollover_of_the_budgets_it_sums():
    person, categories = _many_budgets()
    for category in categories:
        _budget(person, category, 2000, month=date(2026, 2, 1), rollover=True)

    _result, chart, _bars = _budget_bars(person)

    budget, spent, carried = (item["values"] for item in chart["series"])
    cards = month_budget_cards(person, MARCH)
    assert carried[-1] == 2000 * (len(categories) - MAX_CATEGORIES + 1)
    assert sum(budget) + sum(carried) - sum(spent) == sum(card.remaining_minor for card in cards)


def test_a_chart_of_twelve_budgets_still_draws_every_one():
    person, categories = _many_budgets(MAX_CATEGORIES - 2)
    for category in categories:
        _budget(person, category, 2000)
    _budget(person, categories[0], 500, scope=Budget.Scope.HOUSEHOLD)
    _budget(person, None, 100000)

    result = make_chart(person, BUDGET_CHART)

    assert result.charts[0]["labels"] == [card.name for card in month_budget_cards(person, MARCH)]
    assert len(result.charts[0]["labels"]) == MAX_CATEGORIES
    assert "note" not in json.loads(result.text)
