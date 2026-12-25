import csv
import io
import json
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from finance.ai.tools import search_transactions
from finance.cash_flow import (
    cash_flow_report,
    date_range_presets,
    default_date_range,
    spending_by_category_report,
    spending_chart_data,
)
from tests.page_payload import json_script_payload
from finance.category_services import assign_category
from finance.ledger_counting import income_and_spending_totals
from finance.refund_links import link_refund
from finance.splits import split_transaction
from finance.transfer_pairing import refresh_transfer_pairs
from finance.models import Account, Category, Household, ImportBatch, Membership, Person, Transaction

from tests.helpers import stamp_recent_auth


PASSWORD = "Synthetic-passphrase-42!"


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_household(*people, name="Synthetic Household"):
    from finance.category_services import ensure_household_categories

    household = Household.objects.create(name=name)
    for person in people:
        Membership.objects.create(person=person, household=household)
    ensure_household_categories(household)
    return household


def make_account(owner, *, name="Synthetic Checking", account_type=Account.Type.CHECKING, scope=Account.Scope.PRIVATE, household=None, share_mode=None):
    if share_mode is None:
        share_mode = Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else ""
    return Account.objects.create(
        name=name,
        account_type=account_type,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=share_mode,
    )


def make_transaction(
    owner,
    account,
    *,
    transaction_date=date(2026, 1, 15),
    amount_minor=-1000,
    description="Synthetic row",
    fingerprint=None,
    kind=Transaction.Kind.CASH_FLOW,
    range_start=None,
    range_end=None,
):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="b" * 64,
        date_range_start=range_start or date(2026, 1, 1),
        date_range_end=range_end or date(2026, 1, 31),
    )
    digest = fingerprint or (f"{account.pk}-{amount_minor}-{transaction_date}".encode().hex().ljust(64, "a")[:64])
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        description=description,
        kind=kind,
        source_row_number=2,
        fingerprint=digest,
        original_fields={"Synthetic Amount": str(amount_minor)},
    )


def test_date_range_presets_match_cash_flow_calendar():
    today = date(2026, 9, 15)
    presets = {item.key: item for item in date_range_presets(today)}

    assert default_date_range(today) == (date(2025, 9, 1), today)
    assert (presets["this-month"].date_from, presets["this-month"].date_to) == (date(2026, 9, 1), today)
    assert (presets["last-month"].date_from, presets["last-month"].date_to) == (date(2026, 8, 1), date(2026, 8, 31))
    assert (presets["last-3-months"].date_from, presets["last-3-months"].date_to) == (date(2026, 7, 1), today)
    assert (presets["last-12-months"].date_from, presets["last-12-months"].date_to) == (date(2025, 10, 1), today)
    assert (presets["year-to-date"].date_from, presets["year-to-date"].date_to) == (date(2026, 1, 1), today)


@pytest.mark.django_db
def test_category_rows_sum_to_cash_flow_spending_and_keep_helper_totals():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    dining = household.categories.get(name="Dining")
    grocery_tx = make_transaction(owner, checking, amount_minor=-5000, description="Synthetic groceries")
    dining_tx = make_transaction(
        owner,
        checking,
        amount_minor=-2500,
        description="Synthetic dining",
        fingerprint="c" * 64,
    )
    uncategorized_tx = make_transaction(
        owner,
        checking,
        amount_minor=-1500,
        description="Synthetic uncategorized",
        fingerprint="d" * 64,
    )
    assign_category(owner, grocery_tx.pk, groceries.pk)
    assign_category(owner, dining_tx.pk, dining.pk)
    date_from, date_to = date(2026, 1, 1), date(2026, 1, 31)
    expected = income_and_spending_totals(owner, date_from=date_from, date_to=date_to, by_category=True)
    cash_flow = cash_flow_report(owner, date_from=date_from, date_to=date_to, today=date(2026, 2, 1))
    report = spending_by_category_report(owner, date_from=date_from, date_to=date_to)

    by_name = {row.name: row for row in report.rows}
    assert [row.name for row in report.rows] == ["Groceries", "Dining", "Uncategorized"]
    assert by_name["Groceries"].spending_minor == expected.spending_by_category_id[groceries.pk]
    assert by_name["Dining"].spending_minor == expected.spending_by_category_id[dining.pk]
    assert by_name["Uncategorized"].spending_minor == expected.spending_by_category_id[None]
    assert sum(row.spending_minor for row in report.rows) == expected.spending_minor == cash_flow.periods[0].spending_minor
    assert by_name["Groceries"].percent_display == "55.6%"
    assert by_name["Dining"].percent_display == "27.8%"
    assert by_name["Uncategorized"].percent_display == "16.7%"
    assert uncategorized_tx.category_id is None


@pytest.mark.django_db
def test_transfers_are_excluded_and_net_refund_is_marked():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner, name="Synthetic Checking")
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    groceries = household.categories.get(name="Groceries")
    make_transaction(owner, checking, amount_minor=-4000, description="Synthetic transfer out")
    make_transaction(
        owner,
        savings,
        amount_minor=4000,
        description="Synthetic transfer in",
        fingerprint="e" * 64,
    )
    original = make_transaction(
        owner,
        checking,
        amount_minor=-1000,
        description="Synthetic store",
        fingerprint="f" * 64,
    )
    refund = make_transaction(
        owner,
        checking,
        amount_minor=1500,
        description="Synthetic store refund",
        fingerprint="g" * 64,
    )
    assign_category(owner, original.pk, groceries.pk)
    refresh_transfer_pairs(owner)
    link_refund(owner, refund.pk, original.pk)
    date_from, date_to = date(2026, 1, 1), date(2026, 1, 31)
    expected = income_and_spending_totals(owner, date_from=date_from, date_to=date_to)
    report = spending_by_category_report(owner, date_from=date_from, date_to=date_to)
    groceries_row = next(row for row in report.rows if row.name == "Groceries")

    assert expected.spending_minor == -500
    assert groceries_row.spending_minor == -500
    assert groceries_row.is_net_refund is True
    assert groceries_row.spending_display == "-5.00 USD"
    assert sum(row.spending_minor for row in report.rows) == expected.spending_minor
    assert all(row.name != "Transfer" for row in report.rows)


@pytest.mark.django_db
def test_uncategorized_is_listed_when_empty_and_drilldown_matches_filter():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    grocery_tx = make_transaction(owner, checking, amount_minor=-2200, description="Synthetic groceries")
    assign_category(owner, grocery_tx.pk, groceries.pk)
    date_from, date_to = date(2026, 1, 1), date(2026, 1, 31)
    report = spending_by_category_report(owner, date_from=date_from, date_to=date_to)
    uncategorized = next(row for row in report.rows if row.name == "Uncategorized")
    groceries_row = next(row for row in report.rows if row.name == "Groceries")
    client = Client()
    client.force_login(owner.user)
    listed = client.get(groceries_row.drilldown_url)
    uncategorized_listed = client.get(uncategorized.drilldown_url)
    parsed = parse_qs(urlparse(groceries_row.drilldown_url).query)

    assert uncategorized.spending_minor == 0
    assert parsed["category"] == [str(groceries.pk)]
    assert parsed["date_from"] == ["2026-01-01"]
    assert parsed["date_to"] == ["2026-01-31"]
    assert list(listed.context["transactions"]) == [grocery_tx]
    assert list(uncategorized_listed.context["transactions"]) == []


@pytest.mark.django_db
def test_member_does_not_see_private_account_in_spending_or_drilldown():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    shared = make_account(
        owner,
        name="Synthetic Shared",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    private = make_account(owner, name="SECRET PRIVATE LEDGER")
    groceries = household.categories.get(name="Groceries")
    shared_tx = make_transaction(owner, shared, amount_minor=-1100, description="Synthetic shared spend")
    private_tx = make_transaction(
        owner,
        private,
        amount_minor=-8800,
        fingerprint="i" * 64,
        description="Synthetic secret spend",
    )
    assign_category(owner, shared_tx.pk, groceries.pk)
    assign_category(owner, private_tx.pk, groceries.pk)
    report = spending_by_category_report(
        member,
        date_from=date(2026, 1, 1),
        date_to=date(2026, 1, 31),
        scope=Account.Scope.HOUSEHOLD,
    )
    groceries_row = next(row for row in report.rows if row.name == "Groceries")
    client = Client()
    client.force_login(member.user)
    page = client.get(
        reverse("spending-by-category"),
        {"date_from": "2026-01-01", "date_to": "2026-01-31", "scope": "household"},
    )
    listed = client.get(groceries_row.drilldown_url)

    assert groceries_row.spending_minor == 1100
    html = page.content.decode()
    payload = json_script_payload(html, "spending-chart-data")
    assert payload["total_spending_minor"] == 1100
    assert [(row["name"], row["spending_minor"]) for row in payload["rows"]] == [("Groceries", 1100), ("Uncategorized", 0)]
    assert "/static/vendor/chart.umd.min.js" in html
    assert "cdn." not in html.lower()
    assert list(listed.context["transactions"]) == [shared_tx]
    assert private_tx not in listed.context["transactions"]


@pytest.mark.django_db
@patch("finance.dashboard_views.timezone.localdate", return_value=date(2026, 9, 15))
@patch("finance.cash_flow.timezone.localdate", return_value=date(2026, 9, 15))
def test_spending_page_default_range_presets_and_nav(_cash_today, _view_today):
    owner = make_person("owner")
    make_household(owner)
    make_account(owner)
    client = Client()
    client.force_login(owner.user)

    response = client.get(reverse("spending-by-category"))
    content = response.content.decode()
    home = client.get(reverse("home"))

    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"]
    assert ">Spending by category</h1>" in content
    assert reverse("spending-by-category") in home.content.decode()
    assert "This month" in content
    assert "Last month" in content
    assert "Last 3 months" in content
    assert "Last 12 months" in content
    assert "Year to date" in content
    payload = json_script_payload(content, "spending-chart-data")
    assert payload["total_spending_minor"] == 0
    assert payload["chart_rows"] == []
    assert 'data-chart="spending"' in content
    assert "/static/vendor/chart.umd.min.js" in content
    assert "cdn." not in content.lower()
    assert response.context["filter_form"]["date_from"].value() == date(2025, 9, 1)
    assert response.context["filter_form"]["date_to"].value() == date(2026, 9, 15)
    assert "Uncategorized" in content


@pytest.mark.django_db
def test_spending_page_empty_state():
    owner = make_person("owner")
    make_household(owner)
    make_account(owner)
    client = Client()
    client.force_login(owner.user)
    response = client.get(
        reverse("spending-by-category"),
        {"date_from": "2026-01-01", "date_to": "2026-01-31"},
    )

    assert "No visible transactions yet." in response.content.decode()
    assert reverse("account-list") in response.content.decode()


@pytest.mark.django_db
def test_uncategorized_drilldown_lists_charges_whose_category_is_no_longer_visible():
    from finance.lifecycle_services import leave_household

    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    grocery_tx = make_transaction(owner, checking, amount_minor=-2200, description="Synthetic groceries")
    assign_category(owner, grocery_tx.pk, groceries.pk)
    leave_household(owner)

    report = spending_by_category_report(owner, date_from=date(2026, 1, 1), date_to=date(2026, 1, 31))
    uncategorized = next(row for row in report.rows if row.name == "Uncategorized")
    client = Client()
    client.force_login(owner.user)
    listed = client.get(uncategorized.drilldown_url)

    assert uncategorized.spending_minor == 2200
    assert list(listed.context["transactions"]) == [grocery_tx]


def _split_purchase(owner, account, parts):
    purchase = make_transaction(
        owner, account, amount_minor=sum(amount for _category, amount in parts),
        description=f"Synthetic warehouse {len(parts)} {parts[0][1]}",
    )
    split_transaction(
        owner, purchase.pk, tuple({"category_id": category.pk, "amount_minor": amount} for category, amount in parts)
    )
    return purchase


@pytest.mark.django_db
def test_uncategorized_drilldown_lists_a_split_purchase_with_an_uncategorized_part():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    uncategorized = household.categories.get(code=Category.Code.UNCATEGORIZED)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    purchase = _split_purchase(
        owner, checking, ((uncategorized, -2500), (uncategorized, -1500), (groceries, -6000))
    )
    _split_purchase(owner, checking, ((groceries, -700), (housing, -300)))
    period = {"date_from": "2026-01-01", "date_to": "2026-01-31"}

    report = spending_by_category_report(owner, date_from=date(2026, 1, 1), date_to=date(2026, 1, 31))
    row = next(row for row in report.rows if row.name == "Uncategorized")
    client = Client()
    client.force_login(owner.user)
    listed = client.get(row.drilldown_url)
    exported = stamp_recent_auth(client).post(
        reverse("transaction-export"), {**period, "category": "uncategorized"}
    )
    ids = [line["transaction_id"] for line in csv.DictReader(
        io.StringIO(b"".join(exported.streaming_content).decode("utf-8"))
    )]
    asked = json.loads(search_transactions(owner, {**period, "category": "uncategorized"}).text)

    assert row.spending_minor == 4000
    # Once, though two of its parts are Uncategorized; the other split purchase has none.
    assert list(listed.context["transactions"]) == [purchase]
    assert ids == [str(purchase.pk)]
    assert [item["id"] for item in asked["transactions"]] == [purchase.pk]


@pytest.mark.django_db
def test_uncategorized_drilldown_lists_a_split_part_whose_category_is_no_longer_visible():
    from finance.lifecycle_services import leave_household

    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    purchase = _split_purchase(owner, checking, ((groceries, -700), (housing, -300)))
    leave_household(owner)

    report = spending_by_category_report(owner, date_from=date(2026, 1, 1), date_to=date(2026, 1, 31))
    row = next(row for row in report.rows if row.name == "Uncategorized")
    client = Client()
    client.force_login(owner.user)

    assert row.spending_minor == 1000
    assert list(client.get(row.drilldown_url).context["transactions"]) == [purchase]


@pytest.mark.django_db
def test_donut_draws_only_positive_spending_and_explains_net_refunds():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    dining = household.categories.get(name="Dining")
    spend = make_transaction(owner, checking, amount_minor=-10000, description="Synthetic groceries")
    original = make_transaction(owner, checking, amount_minor=-1000, description="Synthetic dinner", fingerprint="h" * 64)
    refund = make_transaction(owner, checking, amount_minor=10000, description="Synthetic dinner refund", fingerprint="i" * 64)
    assign_category(owner, spend.pk, groceries.pk)
    assign_category(owner, original.pk, dining.pk)
    link_refund(owner, refund.pk, original.pk)
    report = spending_by_category_report(owner, date_from=date(2026, 1, 1), date_to=date(2026, 1, 31))

    payload = spending_chart_data(report)

    assert payload["has_net_refund"] is True
    assert [row["name"] for row in payload["chart_rows"]] == ["Groceries"]
    assert payload["chart_rows"][0]["spending_minor"] == 10000
    assert payload["chart_rows"][0]["share_display"] == "100.0%"
    assert any(row["is_net_refund"] for row in payload["rows"])
    client = Client()
    client.force_login(owner.user)
    page = client.get(reverse("spending-by-category"), {"date_from": "2026-01-01", "date_to": "2026-01-31"})
    assert b"Categories where refunds exceed spending are not drawn in the chart." in page.content


def _shares(report):
    return {row.name: row.percent_display for row in report.rows if row.spending_minor}


@pytest.mark.django_db
def test_shares_are_of_positive_spending_when_refunds_exceed_spending():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    dining = household.categories.get(name="Dining")
    spend = make_transaction(owner, checking, amount_minor=-10000, description="Synthetic groceries")
    original = make_transaction(owner, checking, amount_minor=-1000, description="Synthetic dinner", fingerprint="j" * 64)
    refund = make_transaction(owner, checking, amount_minor=31000, description="Synthetic dinner refund", fingerprint="k" * 64)
    assign_category(owner, spend.pk, groceries.pk)
    assign_category(owner, original.pk, dining.pk)
    link_refund(owner, refund.pk, original.pk)
    date_from, date_to = date(2026, 1, 1), date(2026, 1, 31)

    # Refunds exceed total spending: net spending is -200.00.
    report = spending_by_category_report(owner, date_from=date_from, date_to=date_to)
    assert report.total_spending_minor == -20000
    assert _shares(report) == {"Groceries": "100.0%", "Dining": "—"}

    # Refunds exceed one category only; the tile, table and donut agree.
    make_transaction(owner, checking, amount_minor=-25000, description="Synthetic unknown", fingerprint="l" * 64)
    report = spending_by_category_report(owner, date_from=date_from, date_to=date_to)
    assert report.total_spending_minor == 5000
    assert _shares(report) == {"Uncategorized": "71.4%", "Groceries": "28.6%", "Dining": "—"}
    payload = spending_chart_data(report)
    assert {row["name"]: row["share_display"] for row in payload["chart_rows"]} == {
        "Uncategorized": "71.4%", "Groceries": "28.6%",
    }
    client = Client()
    client.force_login(owner.user)
    page = client.get(reverse("spending-by-category"), {"date_from": "2026-01-01", "date_to": "2026-01-31"})
    assert "71.4% of spending has no category" in page.content.decode()
