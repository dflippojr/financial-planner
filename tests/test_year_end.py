import csv
import io
from datetime import date
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from finance.cash_flow import cash_flow_report, spending_by_category_report
from finance.category_services import assign_category, ensure_household_categories
from finance.models import (
    Account,
    BalanceSnapshot,
    Household,
    ImportBatch,
    Membership,
    Person,
    RecurringSeries,
    RecurringSeriesMember,
    Tag,
    Transaction,
)
from finance.net_worth import net_worth_report
from finance.tag_services import archive_tag, set_transaction_note_and_tags
from finance.year_end import CSV_SECTIONS, csv_fieldnames, iter_csv_bytes, last_full_year, year_end_report
from tests.helpers import stamp_recent_auth
from tests.money_helpers import minor_from_decimal_string


PASSWORD = "Synthetic-passphrase-42!"
SECRET_ACCOUNT = "Owner Secret Vault"
TODAY = date(2026, 10, 4)


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_household(*people, name="Synthetic Household"):
    household = Household.objects.create(name=name)
    for person in people:
        Membership.objects.create(person=person, household=household)
    ensure_household_categories(household)
    return household


def make_account(
    owner,
    *,
    name="Synthetic Checking",
    account_type=Account.Type.CHECKING,
    scope=Account.Scope.PRIVATE,
    household=None,
):
    return Account.objects.create(
        name=name,
        account_type=account_type,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else "",
    )


def make_transaction(
    owner,
    account,
    *,
    transaction_date=date(2025, 3, 15),
    amount_minor=-1000,
    description="Synthetic row",
    fingerprint=None,
    range_start=None,
    range_end=None,
):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="b" * 64,
        date_range_start=range_start or date(2025, 1, 1),
        date_range_end=range_end or date(2025, 12, 31),
    )
    digest = fingerprint or (
        f"{account.pk}-{amount_minor}-{transaction_date}-{description}".encode().hex().ljust(64, "a")[:64]
    )
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        currency="USD",
        description=description,
        kind=Transaction.Kind.CASH_FLOW,
        source_row_number=1,
        fingerprint=digest,
        original_fields={"Synthetic Amount": str(amount_minor)},
    )


def signed_client(person):
    # Freshly confirmed, since a CSV download asks for a confirmation.
    client = Client()
    client.force_login(person.user)
    return stamp_recent_auth(client)


def read_csv(response):
    body = b"".join(response.streaming_content).decode("utf-8")
    return list(csv.DictReader(io.StringIO(body)))


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r", ""])
@pytest.mark.parametrize("section", CSV_SECTIONS)
def test_every_year_end_csv_escapes_text_and_preserves_signed_money(prefix, section):
    text = prefix + 'Synthetic, "雪"\ntext'
    money_fields = {"income", "spending", "net", "annual_cost", "assets", "liabilities"}
    row = {
        field: "-12.34" if field in money_fields else text
        for field in csv_fieldnames(section)
    }
    with patch("finance.year_end.csv_rows_for_section", return_value=iter([row])):
        payload = b"".join(iter_csv_bytes(None, section)).decode("utf-8")
    exported = list(csv.DictReader(io.StringIO(payload)))
    assert len(exported) == 1
    for field, value in exported[0].items():
        if field in money_fields:
            assert minor_from_decimal_string(value) == -1234
        else:
            assert value == ("'" if prefix else "") + text


@pytest.mark.django_db
def test_year_end_totals_match_cash_flow_and_spending_pages():
    owner = make_person("owner")
    household = make_household(owner)
    account = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    income_cat = household.categories.get(name="Income")
    spend = make_transaction(owner, account, amount_minor=-4321, description="Synthetic groceries")
    payday = make_transaction(
        owner,
        account,
        amount_minor=120000,
        description="Synthetic paycheck",
        transaction_date=date(2025, 6, 1),
    )
    assign_category(owner, spend.pk, groceries.pk)
    assign_category(owner, payday.pk, income_cat.pk)

    date_from, date_to = date(2025, 1, 1), date(2025, 12, 31)
    cash_flow = cash_flow_report(owner, date_from=date_from, date_to=date_to, grouping="month", today=TODAY)
    spending = spending_by_category_report(owner, date_from=date_from, date_to=date_to)
    report = year_end_report(owner, year=2025, today=TODAY)

    assert report.cash_flow.summary.income_minor == cash_flow.summary.income_minor == 120000
    assert report.cash_flow.summary.spending_minor == cash_flow.summary.spending_minor == 4321
    assert report.cash_flow.summary.net_minor == cash_flow.summary.net_minor
    assert [period.income_minor for period in report.cash_flow.periods] == [
        period.income_minor for period in cash_flow.periods
    ]
    assert report.spending.total_spending_minor == spending.total_spending_minor == 4321
    by_name = {row.name: row.spending_minor for row in report.spending.rows}
    expected = {row.name: row.spending_minor for row in spending.rows}
    assert by_name == expected
    income_by_name = {row.name: row.income_minor for row in report.income.rows}
    assert income_by_name["Income"] == 120000
    assert report.accounts[0].spending_minor == 4321
    assert report.accounts[0].income_minor == 120000


@pytest.mark.django_db
@patch("finance.year_end_views.timezone.localdate", return_value=TODAY)
@patch("finance.year_end.timezone.localdate", return_value=TODAY)
def test_year_end_defaults_to_last_full_year(_report_today, _view_today):
    owner = make_person("owner")
    make_household(owner)
    make_account(owner)
    client = signed_client(owner)
    page = client.get(reverse("year-end"))
    assert last_full_year(TODAY) == 2025
    assert page.context["report"].year == 2025
    assert "Year-end" in client.get(reverse("home")).content.decode()


@pytest.mark.django_db
def test_year_end_lists_missing_import_months():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    make_transaction(
        owner,
        account,
        transaction_date=date(2025, 1, 10),
        range_start=date(2025, 1, 1),
        range_end=date(2025, 1, 31),
    )
    report = year_end_report(owner, year=2025, today=TODAY)
    labels = [period.label for period in report.missing_months]
    assert "January 2025" not in labels
    assert "February 2025" in labels
    assert "December 2025" in labels


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", ["=", ""])
def test_year_end_csv_amounts_round_trip_and_streams(prefix):
    owner = make_person("owner")
    household = make_household(owner)
    account = make_account(owner, name=prefix + "Synthetic account")
    groceries = household.categories.get(name="Groceries")
    groceries.name = prefix + "Synthetic category"
    groceries.save()
    spend = make_transaction(owner, account, amount_minor=-4321, description="Synthetic groceries")
    assign_category(owner, spend.pk, groceries.pk)
    # The export also protects stored/imported names that forms would strip.
    tag = Tag.objects.create(household=household, name=prefix + "Synthetic tag")
    set_transaction_note_and_tags(owner, spend.pk, note="", tag_ids=[tag.pk])
    RecurringSeries.objects.create(
        person=owner,
        merchant_key="synthetic stream",
        display_name=prefix + "Synthetic Stream",
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=-1599,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint="e" * 64,
    )
    BalanceSnapshot.objects.create(
        account=account,
        snapshot_date=date(2024, 12, 31),
        amount_minor=50000,
        currency="USD",
        source=BalanceSnapshot.Source.MANUAL,
    )
    BalanceSnapshot.objects.create(
        account=account,
        snapshot_date=date(2025, 12, 31),
        amount_minor=45679,
        currency="USD",
        source=BalanceSnapshot.Source.MANUAL,
    )

    client = signed_client(owner)
    spending_csv = client.post(reverse("year-end-csv", args=["spending"]), {"year": "2025"})
    assert spending_csv.streaming
    assert spending_csv["Content-Type"].startswith("text/csv")
    assert 'filename="year-end-2025-spending.csv"' in spending_csv["Content-Disposition"]
    escape = "'" if prefix else ""
    grocery_row = next(row for row in read_csv(spending_csv) if row["category"] == escape + groceries.name)
    assert grocery_row["currency"] == "USD"
    assert minor_from_decimal_string(grocery_row["spending"]) == 4321

    cash_rows = read_csv(client.post(reverse("year-end-csv", args=["cash-flow"]), {"year": "2025"}))
    march = next(row for row in cash_rows if row["month"] == "2025-03")
    assert minor_from_decimal_string(march["spending"]) == 4321
    assert minor_from_decimal_string(march["income"]) == 0
    assert minor_from_decimal_string(march["net"]) == -4321

    account_rows = read_csv(client.post(reverse("year-end-csv", args=["accounts"]), {"year": "2025"}))
    assert account_rows[0]["account"] == escape + account.name
    assert minor_from_decimal_string(account_rows[0]["net"]) == -4321

    tag_rows = read_csv(client.post(reverse("year-end-csv", args=["tags"]), {"year": "2025"}))
    assert minor_from_decimal_string(tag_rows[0]["spending"]) == 4321
    assert tag_rows[0]["tag"] == escape + tag.name

    recurring_rows = read_csv(client.post(reverse("year-end-csv", args=["recurring"]), {"year": "2025"}))
    assert minor_from_decimal_string(recurring_rows[0]["annual_cost"]) == 19188
    assert recurring_rows[0]["name"] == escape + prefix + "Synthetic Stream"

    worth = read_csv(client.post(reverse("year-end-csv", args=["net-worth"]), {"year": "2025"}))
    by_point = {row["point"]: row for row in worth}
    assert minor_from_decimal_string(by_point["start"]["net"]) == 50000
    assert minor_from_decimal_string(by_point["end"]["net"]) == 45679
    start_nw = net_worth_report(
        owner, date_from=date(2024, 12, 1), date_to=date(2024, 12, 31), today=date(2024, 12, 31)
    )
    end_nw = net_worth_report(
        owner, date_from=date(2025, 12, 1), date_to=date(2025, 12, 31), today=date(2025, 12, 31)
    )
    assert start_nw.periods[-1].net_minor == 50000
    assert end_nw.periods[-1].net_minor == 45679

    unknown = client.post(reverse("year-end-csv", args=["not-a-section"]), {"year": "2025"})
    assert unknown.status_code == 404


@pytest.mark.django_db
def test_year_one_does_not_overflow():
    owner = make_person("owner")
    make_household(owner)
    client = signed_client(owner)

    page = client.get(reverse("year-end"), {"year": "1"})
    download = client.post(reverse("year-end-csv", args=["net-worth"]), {"year": "1"})

    assert page.status_code == 200
    assert download.status_code == 200


@pytest.mark.django_db
def test_household_scope_leaves_out_private_recurring_series():
    owner = make_person("owner")
    household = make_household(owner)
    private = make_account(owner, name="Owner Private")
    shared = make_account(owner, name="Shared Checking", scope=Account.Scope.HOUSEHOLD, household=household)
    rows = [
        ("SYN-PRIVATE-STREAM", private, "c"),
        ("SYN-SHARED-POWER", shared, "d"),
    ]
    for name, account, mark in rows:
        txn = make_transaction(owner, account, description=name)
        series = RecurringSeries.objects.create(
            person=owner,
            merchant_key=name.lower(),
            display_name=name,
            cadence=RecurringSeries.Cadence.MONTHLY,
            typical_amount_minor=-1500,
            status=RecurringSeries.Status.CONFIRMED,
            confidence=RecurringSeries.Confidence.HIGH,
            reasons=["synthetic"],
            fingerprint=mark * 64,
        )
        RecurringSeriesMember.objects.create(series=series, transaction=txn)

    household_report = year_end_report(owner, year=2025, scope="household", today=TODAY)
    everything = year_end_report(owner, year=2025, scope="", today=TODAY)

    assert [row.name for row in household_report.recurring.rows] == ["SYN-SHARED-POWER"]
    assert sorted(row.name for row in everything.recurring.rows) == ["SYN-PRIVATE-STREAM", "SYN-SHARED-POWER"]


@pytest.mark.django_db
def test_an_archived_tag_stays_in_the_report_and_csv_of_the_year_it_was_used():
    owner = make_person("owner")
    household = make_household(owner)
    account = make_account(owner)
    trip = Tag.objects.create(household=household, name="Synthetic trip")
    unused = Tag.objects.create(household=household, name="Synthetic unused")
    spend = make_transaction(owner, account, amount_minor=-120000, description="Synthetic hotel")
    set_transaction_note_and_tags(owner, spend.pk, note="", tag_ids=[trip.pk])
    archive_tag(owner, trip.pk)
    archive_tag(owner, unused.pk)

    report = year_end_report(owner, year=2025, today=TODAY)
    client = signed_client(owner)
    rows = read_csv(client.post(reverse("year-end-csv", args=["tags"]), {"year": "2025"}))

    assert [(row.name, row.spending_minor) for row in report.tags] == [("Synthetic trip", 120000)]
    assert [(row["tag"], minor_from_decimal_string(row["spending"])) for row in rows] == [("Synthetic trip", 120000)]
    # Only the year it was used in lists it, and no transaction form offers it.
    assert year_end_report(owner, year=2024, today=TODAY).tags == []
    edit_page = client.get(reverse("transaction-edit", args=[spend.pk]))
    assert list(edit_page.context["note_form"].fields["tags"].queryset) == []


def _current_year_books():
    """One account imported January to September 2026, with a balance in September."""
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    make_transaction(
        owner,
        account,
        transaction_date=date(2026, 3, 15),
        amount_minor=-4321,
        range_start=date(2026, 1, 1),
        range_end=date(2026, 9, 30),
    )
    BalanceSnapshot.objects.create(
        account=account,
        snapshot_date=date(2026, 9, 30),
        amount_minor=45679,
        currency="USD",
        source=BalanceSnapshot.Source.MANUAL,
    )
    return owner, account


@pytest.mark.django_db
def test_the_current_year_leaves_out_months_that_have_not_come():
    owner, account = _current_year_books()
    # A row some bank dated ahead sits in a month that has not come, so no section counts it.
    make_transaction(
        owner,
        account,
        transaction_date=date(2026, 11, 20),
        amount_minor=-700,
        description="Synthetic dated ahead",
        range_start=date(2026, 1, 1),
        range_end=date(2026, 9, 30),
    )

    report = year_end_report(owner, year=2026, today=TODAY)

    labels = [period.label for period in report.cash_flow.periods]
    assert labels[0] == "January 2026"
    assert labels[-2:] == ["September 2026", "October 2026 (partial)"]
    assert [period.label for period in report.missing_months] == ["October 2026 (partial)"]
    assert report.cash_flow.summary.spending_minor == 4321
    assert report.spending.total_spending_minor == 4321
    assert [row.spending_minor for row in report.accounts] == [4321]


@pytest.mark.django_db
def test_net_worth_of_the_current_year_is_not_called_end_of_year():
    owner, _account = _current_year_books()
    client = signed_client(owner)
    with (
        patch("finance.year_end_views.timezone.localdate", return_value=TODAY),
        patch("finance.year_end.timezone.localdate", return_value=TODAY),
    ):
        current = client.get(reverse("year-end"), {"year": "2026"}).content.decode()
        past = client.get(reverse("year-end"), {"year": "2025"}).content.decode()
        rows = read_csv(client.post(reverse("year-end-csv", args=["net-worth"]), {"year": "2026"}))

    assert "End of year" not in current
    assert "Today (2026-10-04)" in current
    assert "End of year (2025-12-31)" in past
    today_row = rows[-1]
    assert (today_row["point"], today_row["as_of"]) == ("today", "2026-10-04")
    assert minor_from_decimal_string(today_row["net"]) == 45679
    page = net_worth_report(owner, date_from=date(2026, 1, 1), date_to=TODAY, today=TODAY)
    assert page.periods[-1].net_minor == 45679


@pytest.mark.django_db
def test_the_last_day_of_the_year_is_its_end():
    owner, _account = _current_year_books()
    report = year_end_report(owner, year=2026, today=date(2026, 12, 31))
    assert len(report.cash_flow.periods) == 12
    assert report.net_worth.end_as_of == date(2026, 12, 31)
    assert not report.net_worth.end_is_today


@pytest.mark.django_db
def test_a_year_that_has_not_come_has_no_months_and_no_net_worth():
    owner, _account = _current_year_books()
    report = year_end_report(owner, year=2027, today=TODAY)
    assert report.cash_flow.periods == []
    assert report.missing_months == []
    assert report.net_worth.start is None
    assert report.net_worth.end is None
    assert signed_client(owner).get(reverse("year-end"), {"year": "9998"}).status_code == 200
