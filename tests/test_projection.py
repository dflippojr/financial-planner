from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from finance.cash_flow import cash_flow_chart_data, cash_flow_report
from finance.models import (
    Account,
    Household,
    ImportBatch,
    Membership,
    Person,
    PlannedItem,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
)
from finance.planning_services import cash_flow_with_projection, projected_months_for
from finance.projection import (
    KIND_EXPENSE,
    KIND_INCOME,
    SOURCE_PLANNED,
    occurrence_dates,
    project_cash_flow,
)
from tests.page_payload import json_script_payload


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


def make_account(owner, *, name="Synthetic Checking", scope=Account.Scope.PRIVATE, household=None, share_mode=None):
    if share_mode is None:
        share_mode = Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else ""
    return Account.objects.create(
        name=name,
        account_type=Account.Type.CHECKING,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=share_mode,
    )


def make_transaction(owner, account, *, transaction_date=date(2026, 9, 10), amount_minor=-2500, fingerprint=None):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        date_range_start=date(transaction_date.year, transaction_date.month, 1),
        date_range_end=date(transaction_date.year, transaction_date.month, 28),
        source_file_sha256="a" * 64,
    )
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        currency="USD",
        description="Synthetic recurring charge",
        source_row_number=1,
        fingerprint=fingerprint or "b" * 64,
        original_fields={"Date": transaction_date.isoformat()},
    )


def planned_row(**overrides):
    row = dict(
        name="Synthetic rent",
        kind=KIND_EXPENSE,
        amount_minor=10000,
        currency="USD",
        start=date(2026, 11, 15),
        end=None,
        cadence="monthly",
        source=SOURCE_PLANNED,
        source_id=1,
    )
    row.update(overrides)
    return SimpleNamespace(**row)


def test_monthly_one_time_weekly_and_end_dates_are_hand_checked():
    today = date(2026, 10, 1)
    monthly = planned_row()
    one_time = planned_row(
        name="Synthetic bonus",
        kind=KIND_INCOME,
        amount_minor=50000,
        start=date(2026, 11, 20),
        cadence="one_time",
        source_id=2,
    )
    weekly = planned_row(
        name="Synthetic groceries",
        amount_minor=1000,
        start=date(2026, 11, 1),
        cadence="weekly",
        source_id=3,
    )
    ending = planned_row(
        name="Synthetic lease",
        amount_minor=20000,
        start=date(2026, 11, 1),
        end=date(2026, 12, 15),
        cadence="monthly",
        source_id=4,
    )
    rows = project_cash_flow((monthly, one_time, weekly, ending), today=today, horizon=3)

    # Nov 2026: rent 100.00 on the 15th; bonus 500.00 on the 20th; weekly 10.00 on
    # 1, 8, 15, 22, 29 (five Sundays); lease 200.00 on the 1st.
    assert rows[0].label == "November 2026"
    assert rows[0].income_minor == 50000
    assert rows[0].spending_minor == 10000 + 5000 + 20000
    assert rows[0].net_minor == 50000 - 35000
    # Dec 2026: rent on the 15th, weekly 10.00 on 6, 13, 20, 27 (four), lease on the 1st.
    assert rows[1].label == "December 2026"
    assert rows[1].income_minor == 0
    assert rows[1].spending_minor == 10000 + 4000 + 20000
    # Jan 2027: rent only; weekly continues (3, 10, 17, 24, 31 = five); lease ended.
    assert rows[2].label == "January 2027"
    assert rows[2].spending_minor == 10000 + 5000
    assert all(item.projected for item in rows)


def test_month_boundary_clamps_january_31_and_skips_ended_days():
    rows = project_cash_flow(
        (planned_row(start=date(2026, 1, 31), amount_minor=100, cadence="monthly"),),
        today=date(2025, 12, 15),
        horizon=3,
    )
    assert [item.label for item in rows] == ["January 2026", "February 2026", "March 2026"]
    assert [item.spending_minor for item in rows] == [100, 100, 100]
    assert [item.contributions[0].occurrence_count for item in rows] == [1, 1, 1]


def test_monthly_occurrences_keep_original_day_after_short_months():
    start = date(2026, 1, 31)
    assert occurrence_dates(start, None, "monthly", date(2026, 1, 1), date(2026, 4, 30)) == [
        date(2026, 1, 31),
        date(2026, 2, 28),
        date(2026, 3, 31),
        date(2026, 4, 30),
    ]
    rows = project_cash_flow(
        (planned_row(start=start, end=date(2026, 3, 30), amount_minor=100, cadence="monthly"),),
        today=date(2025, 12, 15),
        horizon=3,
    )
    assert [item.spending_minor for item in rows] == [100, 100, 0]


@pytest.mark.parametrize("cadence", ["weekly", "biweekly", "monthly", "quarterly", "annual"])
def test_occurrences_stop_after_the_last_representable_date(cadence):
    assert occurrence_dates(date.max, None, cadence, date.max, date.max) == [date.max]


@pytest.mark.parametrize("cadence", ["weekly", "biweekly", "monthly", "quarterly", "annual"])
def test_occurrence_window_after_the_last_representable_occurrence_is_empty(cadence):
    assert occurrence_dates(date(9999, 12, 28), None, cadence, date.max, date.max) == []


def test_calendar_limit_keeps_real_occurrences_without_inventing_one_on_the_last_day():
    assert occurrence_dates(date(9999, 10, 30), None, "monthly", date(9999, 10, 1), date.max) == [
        date(9999, 10, 30), date(9999, 11, 30), date(9999, 12, 30),
    ]
    assert occurrence_dates(date(9999, 12, 20), None, "weekly", date(9999, 12, 1), date.max) == [
        date(9999, 12, 20), date(9999, 12, 27),
    ]


def test_old_weekly_item_still_projects_inside_the_window():
    start = date(1940, 1, 1)
    assert occurrence_dates(start, None, "weekly", date(2026, 11, 1), date(2026, 11, 30)) == [
        date(2026, 11, 2),
        date(2026, 11, 9),
        date(2026, 11, 16),
        date(2026, 11, 23),
        date(2026, 11, 30),
    ]
    rows = project_cash_flow(
        (planned_row(start=start, amount_minor=1000, cadence="weekly"),),
        today=date(2026, 10, 1),
        horizon=3,
    )
    assert rows[0].label == "November 2026"
    assert rows[0].spending_minor == 5000
    assert rows[0].contributions[0].occurrence_count == 5


def test_annual_item_hits_two_novembers_across_24_months():
    rows = project_cash_flow(
        (planned_row(start=date(2026, 11, 1), amount_minor=120000, cadence="annual"),),
        today=date(2026, 10, 1),
        horizon=24,
    )
    spending = [item.spending_minor for item in rows]
    assert len(spending) == 24
    assert rows[0].label == "November 2026"
    assert rows[12].label == "November 2027"
    assert rows[23].label == "October 2028"
    assert spending[0] == 120000
    assert spending[12] == 120000
    assert spending[23] == 0
    assert sum(spending) == 240000


def test_quarterly_and_biweekly_counts_are_hand_checked():
    rows = project_cash_flow(
        (
            planned_row(start=date(2026, 11, 1), amount_minor=30000, cadence="quarterly"),
            planned_row(
                name="Synthetic payday",
                kind=KIND_INCOME,
                amount_minor=10000,
                start=date(2026, 11, 6),
                cadence="biweekly",
                source_id=2,
            ),
        ),
        today=date(2026, 10, 1),
        horizon=6,
    )
    # Quarterly on Nov 1, Feb 1. Biweekly income from Nov 6: Nov 6 and 20 (2);
    # Dec 4 and 18 (2); Jan 1, 15, 29 (3); Feb 12, 26 (2); Mar 12, 26 (2); Apr 9, 23 (2).
    assert [item.spending_minor for item in rows] == [30000, 0, 0, 30000, 0, 0]
    assert [item.income_minor for item in rows] == [20000, 20000, 30000, 20000, 20000, 20000]


@pytest.mark.django_db
def test_actual_cash_flow_totals_do_not_change_when_planned_items_are_added():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    make_transaction(owner, account, transaction_date=date(2026, 9, 10), amount_minor=-1200, fingerprint="c" * 64)
    before = cash_flow_report(
        owner,
        date_from=date(2026, 8, 1),
        date_to=date(2026, 9, 30),
        today=date(2026, 10, 1),
    )
    PlannedItem.objects.create(
        owner=owner,
        name="Synthetic future rent",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=99999,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
    )
    after = cash_flow_report(
        owner,
        date_from=date(2026, 8, 1),
        date_to=date(2026, 9, 30),
        today=date(2026, 10, 1),
    )
    combined = cash_flow_with_projection(
        owner,
        date_from=date(2026, 8, 1),
        date_to=date(2026, 9, 30),
        grouping="month",
        today=date(2026, 10, 1),
        horizon=3,
    )

    assert before.summary.spending_minor == after.summary.spending_minor == 1200
    assert [item.spending_minor for item in before.periods] == [item.spending_minor for item in after.periods]
    assert combined.summary.spending_minor == 1200
    assert combined.projected_periods[0].spending_minor == 99999
    assert combined.projected_periods[0].label == "November 2026"


@pytest.mark.django_db
def test_confirmed_series_project_after_last_occurrence_unless_replaced():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    txn = make_transaction(owner, account, transaction_date=date(2026, 9, 10), amount_minor=-2500)
    series = RecurringSeries.objects.create(
        person=owner,
        merchant_key="synthetic streamer",
        display_name="Synthetic streamer",
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=-2500,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint="d" * 64,
    )
    RecurringSeriesMember.objects.create(series=series, transaction=txn)
    months = projected_months_for(owner, today=date(2026, 10, 1), horizon=3)
    assert [item.spending_minor for item in months] == [2500, 2500, 2500]
    PlannedItem.objects.create(
        owner=owner,
        name="Synthetic replacement",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=4000,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
        replaces_series=series,
    )
    replaced = projected_months_for(owner, today=date(2026, 10, 1), horizon=3)
    assert [item.spending_minor for item in replaced] == [4000, 4000, 4000]


@pytest.mark.django_db
def test_private_items_and_private_series_do_not_leak_to_household_member():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    owner_private = make_account(owner, name="Owner Private")
    member_private = make_account(member, name="Member Private")
    shared = make_account(owner, name="Shared", scope=Account.Scope.HOUSEHOLD, household=household)
    PlannedItem.objects.create(
        owner=owner,
        name="Secret planned",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=7777,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
    )
    PlannedItem.objects.create(
        owner=owner,
        household=household,
        scope=PlannedItem.Scope.HOUSEHOLD,
        name="Shared planned",
        kind=PlannedItem.Kind.INCOME,
        amount_minor=3000,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
    )
    owner_series = RecurringSeries.objects.create(
        person=owner,
        merchant_key="owner private bill",
        display_name="Owner private bill",
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=-1111,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint="e" * 64,
    )
    RecurringSeriesMember.objects.create(
        series=owner_series,
        transaction=make_transaction(owner, owner_private, amount_minor=-1111, fingerprint="f" * 64),
    )
    member_series = RecurringSeries.objects.create(
        person=member,
        merchant_key="member private bill",
        display_name="Member private bill",
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=-2222,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint="g" * 64,
    )
    RecurringSeriesMember.objects.create(
        series=member_series,
        transaction=make_transaction(member, member_private, amount_minor=-2222, fingerprint="h" * 64),
    )
    RecurringSeriesMember.objects.create(
        series=RecurringSeries.objects.create(
            person=owner,
            merchant_key="shared bill",
            display_name="Shared bill",
            cadence=RecurringSeries.Cadence.MONTHLY,
            typical_amount_minor=-500,
            status=RecurringSeries.Status.SUGGESTED,
            confidence=RecurringSeries.Confidence.HIGH,
            reasons=["synthetic"],
            fingerprint="i" * 64,
        ),
        transaction=make_transaction(
            owner,
            shared,
            transaction_date=date(2026, 9, 5),
            amount_minor=-500,
            fingerprint="j" * 64,
        ),
    )

    owner_months = projected_months_for(owner, today=date(2026, 10, 1), horizon=3)
    member_months = projected_months_for(member, today=date(2026, 10, 1), horizon=3)
    owner_names = {item.name for month in owner_months for item in month.contributions}
    member_names = {item.name for month in member_months for item in month.contributions}

    assert "Secret planned" in owner_names
    assert "Shared planned" in owner_names
    assert "Owner private bill" in owner_names
    assert "Member private bill" not in owner_names
    assert "Secret planned" not in member_names
    assert "Shared planned" in member_names
    assert "Owner private bill" not in member_names
    assert "Member private bill" in member_names
    assert "Shared bill" not in owner_names
    assert member_months[0].income_minor == 3000
    assert member_months[0].spending_minor == 2222


@pytest.mark.django_db
@patch("finance.dashboard_views.timezone.localdate", return_value=date(2026, 10, 1))
def test_home_chart_payload_matches_projected_table(_localdate):
    owner = make_person("owner")
    make_household(owner)
    PlannedItem.objects.create(
        owner=owner,
        name="Synthetic rent",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=10000,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
    )
    client = Client()
    client.force_login(owner.user)
    page = client.get(
        reverse("home"),
        {"date_from": "2026-09-01", "date_to": "2026-10-01", "grouping": "month", "horizon": "6"},
    )
    html = page.content.decode()
    payload = json_script_payload(html, "cash-flow-chart-data")

    projected = [row for row in payload["periods"] if row["projected"]]
    assert [row["label"] for row in projected] == [
        "November 2026",
        "December 2026",
        "January 2027",
        "February 2027",
        "March 2027",
        "April 2027",
    ]
    assert [row["spending_minor"] for row in projected] == [10000] * 6
    assert payload["summary"]["spending_minor"] == 0
    assert "Projected" in html
    assert "Projection horizon" in html
    assert "Synthetic rent" in html
    assert len(projected) == 6


@pytest.mark.django_db
def test_planned_items_page_add_edit_disable_and_hides_private_items():
    owner = make_person("owner")
    member = make_person("member")
    make_household(owner, member)
    owner_client = Client()
    owner_client.force_login(owner.user)
    member_client = Client()
    member_client.force_login(member.user)

    add = owner_client.post(
        reverse("planned-items"),
        {
            "name": "Synthetic gym",
            "kind": PlannedItem.Kind.EXPENSE,
            "amount": "12.00",
            "start_date": "2026-11-01",
            "cadence": PlannedItem.Cadence.MONTHLY,
            "scope": PlannedItem.Scope.PRIVATE,
        },
    )
    assert add.status_code == 302
    item = PlannedItem.objects.get()
    assert item.amount_minor == 1200
    assert item.owner == owner

    hidden = member_client.get(reverse("planned-items"))
    assert "Synthetic gym" not in hidden.content.decode()
    assert member_client.get(reverse("planned-item-edit", args=[item.pk])).status_code == 404

    edit = owner_client.post(
        reverse("planned-item-edit", args=[item.pk]),
        {
            "name": "Synthetic gym plus",
            "kind": PlannedItem.Kind.EXPENSE,
            "amount": "15.00",
            "start_date": "2026-11-01",
            "cadence": PlannedItem.Cadence.MONTHLY,
            "scope": PlannedItem.Scope.HOUSEHOLD,
        },
    )
    assert edit.status_code == 302
    item.refresh_from_db()
    assert item.name == "Synthetic gym plus"
    assert item.scope == PlannedItem.Scope.HOUSEHOLD
    assert "Synthetic gym plus" in member_client.get(reverse("planned-items")).content.decode()

    disable = owner_client.post(reverse("planned-item-disable", args=[item.pk]))
    assert disable.status_code == 302
    item.refresh_from_db()
    assert item.enabled is False
    months = projected_months_for(owner, today=date(2026, 10, 1), horizon=3)
    assert all(month.spending_minor == 0 for month in months)


def _household_item_form(name, scope, **extra):
    return {
        "name": name,
        "kind": PlannedItem.Kind.EXPENSE,
        "amount": "40.00",
        "start_date": "2026-11-01",
        "cadence": PlannedItem.Cadence.MONTHLY,
        "scope": scope,
        **extra,
    }


@pytest.mark.django_db
def test_member_cannot_make_another_owners_household_item_private():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    item = PlannedItem.objects.create(
        owner=owner,
        scope=PlannedItem.Scope.HOUSEHOLD,
        household=household,
        name="Synthetic rent",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=4000,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
    )
    member_client = Client()
    member_client.force_login(member.user)

    member_client.post(
        reverse("planned-item-edit", args=[item.pk]),
        _household_item_form("Synthetic rent edited", PlannedItem.Scope.PRIVATE),
    )

    item.refresh_from_db()
    assert item.scope == PlannedItem.Scope.HOUSEHOLD
    assert item.name == "Synthetic rent"


@pytest.mark.django_db
def test_member_edit_keeps_the_owners_replaced_series():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    series = RecurringSeries.objects.create(
        person=owner,
        merchant_key="synthetic landlord",
        display_name="Synthetic landlord",
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=-4000,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint="e" * 64,
    )
    item = PlannedItem.objects.create(
        owner=owner,
        scope=PlannedItem.Scope.HOUSEHOLD,
        household=household,
        name="Synthetic rent",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=4000,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
        replaces_series=series,
    )
    member_client = Client()
    member_client.force_login(member.user)

    response = member_client.post(
        reverse("planned-item-edit", args=[item.pk]),
        _household_item_form("Synthetic rent edited", PlannedItem.Scope.HOUSEHOLD),
    )

    assert response.status_code == 302
    item.refresh_from_db()
    assert item.name == "Synthetic rent edited"
    assert item.replaces_series_id == series.pk


def _confirmed_series(person, account, name, amount_minor, fingerprint):
    series = RecurringSeries.objects.create(
        person=person,
        merchant_key=name.lower(),
        display_name=name,
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=amount_minor,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint=fingerprint * 64,
    )
    RecurringSeriesMember.objects.create(
        series=series,
        transaction=make_transaction(person, account, amount_minor=amount_minor, fingerprint=fingerprint.upper() * 64),
    )
    return series


@pytest.mark.django_db
def test_projection_follows_the_account_and_scope_filters():
    owner = make_person("owner")
    household = make_household(owner)
    private = make_account(owner, name="Owner Private")
    shared = make_account(owner, name="Shared", scope=Account.Scope.HOUSEHOLD, household=household)
    _confirmed_series(owner, private, "Private bill", -1111, "a")
    _confirmed_series(owner, shared, "Shared bill", -500, "b")
    PlannedItem.objects.create(
        owner=owner,
        name="Private plan",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=700,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
    )

    def names(**filters):
        months = projected_months_for(owner, today=date(2026, 10, 1), horizon=3, **filters)
        return {item.name for month in months for item in month.contributions}

    assert names(account=shared) == {"Shared bill"}
    assert names(scope=Account.Scope.HOUSEHOLD) == {"Shared bill"}
    assert names(scope=Account.Scope.PRIVATE) == {"Private bill", "Private plan"}
    assert names() == {"Private bill", "Shared bill", "Private plan"}


@pytest.mark.django_db
def test_editing_keeps_a_link_to_a_series_that_went_inactive():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = _confirmed_series(owner, account, "Synthetic landlord", -4000, "c")
    item = PlannedItem.objects.create(
        owner=owner,
        name="Synthetic rent",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=4000,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
        replaces_series=series,
    )
    RecurringSeries.objects.filter(pk=series.pk).update(is_active=False)
    client = Client()
    client.force_login(owner.user)

    form = client.get(reverse("planned-item-edit", args=[item.pk])).content.decode()
    assert "Synthetic landlord" in form
    client.post(
        reverse("planned-item-edit", args=[item.pk]),
        _household_item_form("Synthetic rent edited", PlannedItem.Scope.PRIVATE, replaces_series=str(series.pk)),
    )

    item.refresh_from_db()
    assert item.name == "Synthetic rent edited"
    assert item.replaces_series_id == series.pk


@pytest.mark.django_db
def test_single_account_projection_keeps_a_series_whose_replacement_is_hidden():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = _confirmed_series(owner, account, "Synthetic gym", -10000, "d")
    PlannedItem.objects.create(
        owner=owner,
        name="Synthetic new gym",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=8000,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
        replaces_series=series,
    )

    months = projected_months_for(owner, today=date(2026, 10, 1), horizon=3, account=account)

    assert [month.spending_minor for month in months] == [10000, 10000, 10000]


@pytest.mark.django_db
def test_an_archived_accounts_series_stops_projecting():
    from django.utils import timezone

    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    _confirmed_series(owner, account, "Synthetic streamer", -1500, "f")
    Account.objects.filter(pk=account.pk).update(status=Account.Status.ARCHIVED, archived_at=timezone.now())

    months = projected_months_for(owner, today=date(2026, 10, 1), horizon=3)

    assert all(month.spending_minor == 0 for month in months)


@pytest.mark.django_db
def test_a_series_whose_charges_are_confirmed_transfers_stops_projecting():
    from finance.models import TransferPair

    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    savings = make_account(owner, name="Synthetic Savings")
    series = _confirmed_series(owner, checking, "Synthetic savings move", -5000, "g")
    out_leg = series.members.get().transaction
    in_leg = make_transaction(owner, savings, amount_minor=5000, fingerprint="G" * 63 + "h")
    TransferPair.objects.create(
        leg_a=out_leg,
        leg_b=in_leg,
        status=TransferPair.Status.CONFIRMED,
        kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.HIGH,
        reasons=["synthetic"],
    )

    months = projected_months_for(owner, today=date(2026, 10, 1), horizon=3)

    assert all(month.spending_minor == 0 for month in months)


@pytest.mark.django_db
def test_future_months_appear_only_as_projected_when_range_ends_after_today():
    today = date(2026, 10, 13)
    owner = make_person("owner")
    make_household(owner)
    make_account(owner)
    PlannedItem.objects.create(
        owner=owner,
        name="Synthetic pay",
        kind=PlannedItem.Kind.INCOME,
        amount_minor=100_000,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
    )

    report = cash_flow_with_projection(
        owner, date_from=date(2026, 1, 1), date_to=date(2026, 12, 31), grouping="month", today=today, horizon=3
    )
    rows = cash_flow_chart_data(report)["periods"]
    labels = [row["label"] for row in rows]

    assert len(labels) == len(set(labels)), labels
    assert labels[9] == "October 2026 (partial)"
    assert [row["projected"] for row in rows] == [False] * 10 + [True] * 3
    assert not any(period.missing_import for period in report.periods if period.start > today)
    assert report.periods[-1].end == date(2026, 10, 31)
    assert report.summary.previous_to == date(2025, 12, 31)


@pytest.mark.django_db
def test_range_wholly_in_the_future_has_no_actual_periods():
    today = date(2026, 10, 13)
    owner = make_person("owner")
    make_household(owner)
    make_account(owner)

    report = cash_flow_with_projection(
        owner, date_from=date(2026, 11, 1), date_to=date(2026, 12, 31), grouping="month", today=today, horizon=3
    )

    assert report.periods == []
    assert report.summary.net_minor == 0
    assert report.summary.previous_from is None
    assert [item.label for item in report.projected_periods][:2] == ["November 2026", "December 2026"]


@pytest.mark.django_db
def test_range_ending_today_is_unchanged_by_projection():
    today = date(2026, 10, 13)
    owner = make_person("owner")
    make_household(owner)
    make_account(owner)
    kwargs = dict(date_from=date(2026, 8, 1), date_to=today, grouping="month", today=today)

    plain = cash_flow_report(owner, **kwargs)
    combined = cash_flow_with_projection(owner, horizon=3, **kwargs)

    assert [(p.label, p.start, p.end, p.missing_import) for p in combined.periods] == [
        (p.label, p.start, p.end, p.missing_import) for p in plain.periods
    ]
    assert combined.summary.previous_from == plain.summary.previous_from
