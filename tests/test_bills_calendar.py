from datetime import date, timedelta
from hashlib import sha256
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance.alert_services import alerts_for, save_alert_settings, settings_for
from finance.bills_calendar import (
    build_month,
    calendar_inputs,
    evaluate_expected_balance_alert,
    expected_balances_by_day,
    first_below_in_next_days,
    save_calendar_settings,
)
from finance.category_services import ensure_household_categories
from finance.models import (
    Account,
    Alert,
    BalanceSnapshot,
    Household,
    ImportBatch,
    Membership,
    Person,
    PlannedItem,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
)
from finance.recurring_review import upcoming_charges
from finance.recurring_services import cancel_recurring_series


PASSWORD = "Synthetic-passphrase-42!"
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
    share_mode=None,
):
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
    transaction_date=date(2026, 9, 10),
    amount_minor=-2500,
    description="Synthetic recurring charge",
    fingerprint=None,
):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        date_range_start=date(transaction_date.year, transaction_date.month, 1),
        date_range_end=date(transaction_date.year, transaction_date.month, 28),
        source_file_sha256=sha256(f"{account.pk}-{transaction_date}-{amount_minor}-{description}".encode()).hexdigest(),
    )
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        currency="USD",
        description=description,
        source_row_number=1,
        fingerprint=fingerprint
        or sha256(f"txn-{account.pk}-{amount_minor}-{transaction_date}-{description}".encode()).hexdigest(),
        original_fields={"Date": transaction_date.isoformat()},
    )


def make_series(person, *, name, cadence, typical_minor=-2500):
    return RecurringSeries.objects.create(
        person=person,
        merchant_key=name.casefold(),
        display_name=name,
        cadence=cadence,
        typical_amount_minor=typical_minor,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint=sha256(f"{person.pk}-{name}-{cadence}".encode()).hexdigest(),
    )


def add_snapshot(account, snapshot_date, amount_minor):
    return BalanceSnapshot.objects.create(
        account=account,
        snapshot_date=snapshot_date,
        amount_minor=amount_minor,
        currency="USD",
        source=BalanceSnapshot.Source.MANUAL,
    )


def signed_in(person):
    client = Client()
    client.force_login(person.user)
    return client


def _alert_kwargs(**overrides):
    payload = dict(
        sync_enabled=True,
        recurring_price_enabled=True,
        recurring_missed_enabled=True,
        budget_enabled=True,
        large_transaction_enabled=True,
        monthly_review_enabled=True,
        monthly_review_ai_enabled=True,
        expected_balance_enabled=False,
        large_transaction_minor=None,
    )
    payload.update(overrides)
    return payload


@pytest.mark.django_db
def test_calendar_items_match_recurring_review_and_planned_items():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(owner, name="Synthetic Stream", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-2500)
    RecurringSeriesMember.objects.create(
        series=series,
        transaction=make_transaction(owner, account, transaction_date=date(2026, 9, 15), description="Synthetic Stream"),
    )
    PlannedItem.objects.create(
        owner=owner,
        name="Synthetic paycheck",
        kind=PlannedItem.Kind.INCOME,
        amount_minor=100000,
        start_date=date(2026, 10, 20),
        cadence=PlannedItem.Cadence.ONE_TIME,
    )
    upcoming = upcoming_charges([series], today=TODAY)
    assert upcoming[0].expected_on == date(2026, 10, 15)
    calendar = build_month(owner, year=2026, month=10, today=TODAY, account_ids=[account.pk])
    by_date = {row.date: row for row in calendar.days}
    names_15 = [item.name for item in by_date[date(2026, 10, 15)].items]
    names_20 = [item.name for item in by_date[date(2026, 10, 20)].items]
    assert "Synthetic Stream" in names_15
    assert "Synthetic paycheck" in names_20


@pytest.mark.django_db
def test_balance_math_adds_expected_items_from_latest_snapshots():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner, name="Synthetic Checking")
    other = make_account(owner, name="Synthetic Other")
    add_snapshot(checking, date(2026, 10, 1), 50_000)
    add_snapshot(other, date(2026, 10, 1), 80_000)
    series = make_series(owner, name="Synthetic rent", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-10_000)
    RecurringSeriesMember.objects.create(
        series=series,
        transaction=make_transaction(owner, checking, transaction_date=date(2026, 9, 10), description="Synthetic rent"),
    )
    other_series = make_series(
        owner, name="Synthetic other bill", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-5_000
    )
    RecurringSeriesMember.objects.create(
        series=other_series,
        transaction=make_transaction(
            owner, other, transaction_date=date(2026, 9, 10), description="Synthetic other bill"
        ),
    )
    PlannedItem.objects.create(
        owner=owner,
        name="Synthetic bonus",
        kind=PlannedItem.Kind.INCOME,
        amount_minor=20_000,
        start_date=date(2026, 10, 6),
        cadence=PlannedItem.Cadence.ONE_TIME,
    )
    calendar = build_month(
        owner,
        year=2026,
        month=10,
        today=TODAY,
        account_ids=[checking.pk],
        threshold_minor=45_000,
    )
    by_date = {row.date: row for row in calendar.days}
    assert by_date[date(2026, 10, 4)].balance_minor == 50_000
    assert by_date[date(2026, 10, 6)].balance_minor == 70_000
    assert by_date[date(2026, 10, 10)].balance_minor == 60_000
    assert by_date[date(2026, 10, 10)].below_threshold is False
    tight = expected_balances_by_day(
        calendar_inputs(owner, today=TODAY),
        start_balance=50_000,
        selected_ids={checking.pk},
        from_date=TODAY,
        through_date=date(2026, 10, 12),
    )
    assert tight[date(2026, 10, 4)] == 50_000
    assert tight[date(2026, 10, 10)] == 60_000


@pytest.mark.django_db
def test_past_days_show_actuals_instead_of_expected():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(owner, name="Synthetic Stream", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-2500)
    RecurringSeriesMember.objects.create(
        series=series,
        transaction=make_transaction(owner, account, transaction_date=date(2026, 9, 1), description="Synthetic Stream"),
    )
    actual = make_transaction(
        owner,
        account,
        transaction_date=date(2026, 10, 1),
        amount_minor=-2500,
        description="Synthetic posted stream",
    )
    calendar = build_month(owner, year=2026, month=10, today=TODAY, account_ids=[account.pk])
    by_date = {row.date: row for row in calendar.days}
    past_names = [item.name for item in by_date[date(2026, 10, 1)].items]
    assert "Synthetic posted stream" in past_names
    assert "Synthetic Stream" not in past_names
    assert any(item.url.endswith(f"/transactions/{actual.pk}/edit/") for item in by_date[date(2026, 10, 1)].items)


@pytest.mark.django_db
def test_cancelled_series_and_private_items_stay_out_of_scope():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    owner_account = make_account(owner)
    member_account = make_account(member, name="Member Checking")
    shared = make_account(owner, name="Shared Checking", scope=Account.Scope.HOUSEHOLD, household=household)
    owner_series = make_series(owner, name="Owner Stream", cadence=RecurringSeries.Cadence.MONTHLY)
    RecurringSeriesMember.objects.create(
        series=owner_series,
        transaction=make_transaction(owner, owner_account, transaction_date=date(2026, 9, 15), description="Owner Stream"),
    )
    cancel_recurring_series(owner, owner_series.pk)
    member_series = make_series(member, name="Member Secret", cadence=RecurringSeries.Cadence.MONTHLY)
    RecurringSeriesMember.objects.create(
        series=member_series,
        transaction=make_transaction(
            member, member_account, transaction_date=date(2026, 9, 15), description="Member Secret"
        ),
    )
    PlannedItem.objects.create(
        owner=member,
        name="Member private plan",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=1111,
        start_date=date(2026, 10, 12),
        cadence=PlannedItem.Cadence.ONE_TIME,
    )
    shared_series = make_series(owner, name="Shared Stream", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-3000)
    RecurringSeriesMember.objects.create(
        series=shared_series,
        transaction=make_transaction(owner, shared, transaction_date=date(2026, 9, 20), description="Shared Stream"),
    )
    owner_cal = build_month(owner, year=2026, month=10, today=TODAY, account_ids=[owner_account.pk, shared.pk])
    member_cal = build_month(member, year=2026, month=10, today=TODAY, account_ids=[member_account.pk, shared.pk])
    owner_names = [item.name for day in owner_cal.days for item in day.items]
    member_names = [item.name for day in member_cal.days for item in day.items]
    assert "Owner Stream" not in owner_names
    assert "Member Secret" not in owner_names
    assert "Member private plan" not in owner_names
    assert "Shared Stream" in owner_names
    assert "Member Secret" in member_names
    assert "Member private plan" in member_names
    assert "Owner Stream" not in member_names
    household_only = build_month(
        owner, year=2026, month=10, today=TODAY, scope="household", account_ids=[shared.pk]
    )
    household_names = [item.name for day in household_only.days for item in day.items]
    assert "Shared Stream" in household_names
    assert "Member Secret" not in household_names


@pytest.mark.django_db
@patch("finance.bills_calendar_views.timezone.localdate", return_value=TODAY)
def test_calendar_page_and_alert_setting(_localdate):
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    add_snapshot(checking, date(2026, 10, 1), 10_000)
    series = make_series(owner, name="Synthetic rent", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-8_000)
    RecurringSeriesMember.objects.create(
        series=series,
        transaction=make_transaction(owner, checking, transaction_date=date(2026, 9, 10), description="Synthetic rent"),
    )
    client = signed_in(owner)
    page = client.get(reverse("bills-calendar"))
    html = page.content.decode()
    assert page.status_code == 200
    assert "expected, not guaranteed" in html
    assert "Bills" in html
    save = client.post(
        reverse("bills-calendar"),
        {"accounts": [str(checking.pk)], "threshold_amount": "50.00", "year": "2026", "month": "10"},
    )
    assert save.status_code == 302
    saved = client.get(reverse("bills-calendar") + "?year=2026&month=10")
    assert b"Synthetic rent" in saved.content

    save_alert_settings(owner, **_alert_kwargs(expected_balance_enabled=True))
    assert first_below_in_next_days(owner, today=TODAY) == date(2026, 10, 10)
    created = evaluate_expected_balance_alert(owner, today=TODAY)
    assert created
    assert created[0].title == "Expected balance below threshold in the next 7 days"
    assert alerts_for(owner).filter(kind=Alert.Kind.EXPECTED_BALANCE).exists()

    settings_page = client.get(reverse("settings-alerts"))
    assert b"Expected balance below threshold in the next 7 days" in settings_page.content
    client.post(
        reverse("settings-alerts"),
        {
            "sync_enabled": "on",
            "expected_balance_enabled": "on",
        },
    )
    assert settings_for(owner).expected_balance_enabled is True


@pytest.mark.django_db
@patch("finance.bills_calendar_views.timezone.localdate", return_value=TODAY)
def test_calendar_page_lists_the_next_7_days_flags_low_days_and_only_visible_accounts(_localdate):
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    checking = make_account(owner)
    make_account(member, name="Member Secret Checking")
    make_account(member, name="Shared Savings", account_type=Account.Type.SAVINGS, scope=Account.Scope.HOUSEHOLD, household=household)
    add_snapshot(checking, date(2026, 10, 1), 10_000)
    series = make_series(owner, name="Synthetic rent", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-8_000)
    RecurringSeriesMember.objects.create(
        series=series,
        transaction=make_transaction(owner, checking, transaction_date=date(2026, 9, 10), description="Synthetic rent"),
    )
    save_calendar_settings(owner.user, account_ids=[checking.pk], threshold_minor=5_000)

    # A later month still lists what is due from today, not from the month shown.
    html = signed_in(owner).get(reverse("bills-calendar") + "?year=2026&month=12").content.decode()

    upcoming = html.split('id="bills-upcoming-heading"')[1].split('id="bills-settings-heading"')[0]
    assert "Synthetic rent" in upcoming
    assert "Sat, Oct 10" in upcoming
    assert "−$80.00" in upcoming
    assert "Below threshold" in upcoming
    assert "Oct 10: expected balance" in upcoming
    assert "+$20.00" in upcoming and "+$50.00" in upcoming
    settings = html.split('id="bills-settings-heading"')[1]
    assert "Synthetic Checking" in settings
    assert "Shared Savings" in settings


@pytest.mark.django_db
def test_expected_balance_alert_is_off_by_default():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    add_snapshot(checking, date(2026, 10, 1), 1_000)
    save_calendar_settings(owner, account_ids=[checking.pk], threshold_minor=5_000)
    prefs = settings_for(owner)
    assert prefs.expected_balance_enabled is False
    assert evaluate_expected_balance_alert(owner, today=TODAY) == []
    assert not Alert.objects.filter(kind=Alert.Kind.EXPECTED_BALANCE).exists()


@pytest.mark.django_db
def test_starting_balance_includes_transactions_after_the_latest_snapshot():
    from finance.bills_calendar import starting_balance_minor

    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    add_snapshot(checking, date(2026, 10, 1), 100_000)
    make_transaction(owner, checking, transaction_date=date(2026, 10, 2), amount_minor=-80_000, description="Synthetic rent")
    make_transaction(owner, checking, transaction_date=date(2026, 9, 30), amount_minor=-5_000, description="Synthetic before snapshot")
    make_transaction(owner, checking, transaction_date=date(2026, 10, 6), amount_minor=-1_000, description="Synthetic after today")
    make_transaction(owner, checking, transaction_date=date(2026, 10, 4), amount_minor=-7_000, description="Synthetic posted today")

    assert starting_balance_minor([checking], as_of=date(2026, 10, 4)) == 13_000


@pytest.mark.django_db
def test_today_skips_a_posted_series_charge_but_keeps_planned_items_and_counts_unplanned():
    from finance.bills_calendar import starting_balance_minor

    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    today = date(2026, 10, 4)
    add_snapshot(checking, date(2026, 10, 3), 100_000)
    series = make_series(owner, name="Synthetic gym", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-3_000)
    charge = make_transaction(owner, checking, transaction_date=today, amount_minor=-3_000, description="Synthetic gym")
    RecurringSeriesMember.objects.create(series=series, transaction=charge)
    PlannedItem.objects.create(
        owner=owner,
        scope=PlannedItem.Scope.PRIVATE,
        name="Synthetic rent",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=10_000,
        start_date=today,
        cadence=PlannedItem.Cadence.MONTHLY,
    )
    make_transaction(owner, checking, transaction_date=today, amount_minor=-10_000, description="Synthetic unrelated purchase")
    sources = [item for item in calendar_inputs(owner, today=TODAY) if item.source_id in {series.pk} or item.name == "Synthetic rent"]
    start = starting_balance_minor([checking], as_of=today)

    balances = expected_balances_by_day(
        sources, start_balance=start, selected_ids={checking.pk}, from_date=today, through_date=today
    )

    # 1,000.00 - 30.00 gym (posted, not re-applied) - 100.00 purchase - 100.00 planned rent still due.
    assert balances[today] == 77_000


@pytest.mark.django_db
def test_planned_income_posted_today_counts_once():
    from finance.bills_calendar import starting_balance_minor

    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    today = date(2026, 10, 4)
    add_snapshot(checking, date(2026, 10, 3), 0)
    PlannedItem.objects.create(
        owner=owner,
        scope=PlannedItem.Scope.PRIVATE,
        name="Synthetic paycheck",
        kind=PlannedItem.Kind.INCOME,
        amount_minor=100_000,
        start_date=today,
        cadence=PlannedItem.Cadence.MONTHLY,
    )
    make_transaction(owner, checking, transaction_date=today, amount_minor=100_000, description="Synthetic paycheck deposit")
    sources = [item for item in calendar_inputs(owner, today=TODAY) if item.name == "Synthetic paycheck"]
    start = starting_balance_minor([checking], as_of=today)

    balances = expected_balances_by_day(
        sources, start_balance=start, selected_ids={checking.pk}, from_date=today, through_date=today
    )

    assert balances[today] == 100_000


@pytest.mark.django_db
def test_an_account_without_a_balance_snapshot_gets_no_balance_or_alert():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner, name="Synthetic Unsnapshotted")
    make_transaction(owner, checking, transaction_date=date(2026, 9, 10), amount_minor=500_000, description="Synthetic deposit")
    save_calendar_settings(owner, account_ids=[checking.pk], threshold_minor=5_000)
    save_alert_settings(owner, **_alert_kwargs(expected_balance_enabled=True))

    calendar = build_month(owner, year=2026, month=10, today=TODAY, account_ids=[checking.pk], threshold_minor=5_000)

    assert calendar.start_balance_minor is None
    assert calendar.missing_balance_names == ["Synthetic Unsnapshotted"]
    assert first_below_in_next_days(owner, today=TODAY) is None


@pytest.mark.django_db
def test_an_archived_charge_does_not_move_a_series_to_another_account():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner, name="Synthetic A")
    other = make_account(owner, name="Synthetic B")
    series = make_series(owner, name="Synthetic gym", cadence=RecurringSeries.Cadence.MONTHLY)
    RecurringSeriesMember.objects.create(
        series=series,
        transaction=make_transaction(owner, checking, transaction_date=date(2026, 9, 1), description="Synthetic gym A"),
    )
    newer = make_transaction(owner, other, transaction_date=date(2026, 9, 20), description="Synthetic gym B")
    RecurringSeriesMember.objects.create(series=series, transaction=newer)
    Account.objects.filter(pk=other.pk).update(status=Account.Status.ARCHIVED, archived_at=timezone.now())


    add_snapshot(checking, date(2026, 10, 1), 100_000)
    bystander = make_account(owner, name="Synthetic C")
    add_snapshot(bystander, date(2026, 10, 1), 500_000)

    def due_day(account):
        calendar = build_month(owner, year=2026, month=11, today=TODAY, account_ids=[account.pk])
        return next(row for row in calendar.days if row.date == date(2026, 11, 1))

    # The newer charge sits on an archived account, so the bill stays on the account of its last live charge.
    on_checking = due_day(checking)
    assert [(item.name, item.account_id) for item in on_checking.items] == [("Synthetic gym", checking.pk)]
    # The late October charge is counted today, then the November one on its due day.
    assert on_checking.balance_minor == 100_000 - 2 * 2_500
    # An account the series never charged is not billed for it.
    assert due_day(bystander).balance_minor == 500_000


@pytest.mark.django_db
def test_a_far_future_month_does_not_forecast_day_by_day_from_today(monkeypatch):
    import finance.bills_calendar as bills

    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    add_snapshot(checking, date(2026, 10, 1), 10_000)
    seen = {}
    real = bills.expected_balances_by_day

    def spy(*args, **kwargs):
        seen["through"] = kwargs["through_date"]
        return real(*args, **kwargs)

    monkeypatch.setattr(bills, "expected_balances_by_day", spy)

    calendar = build_month(owner, year=9998, month=12, today=TODAY, account_ids=[checking.pk])

    assert seen["through"] <= TODAY + timedelta(days=bills.MAX_FORECAST_DAYS)
    assert calendar.beyond_forecast is True
    assert all(day.balance_display is None for day in calendar.days if not getattr(day, "blank", False))


def _late_rent_setup(*, extra_rent_on=None):
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    add_snapshot(checking, date(2026, 10, 12), 100_000)
    series = make_series(owner, name="Synthetic Rent", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-90_000)
    for month in (7, 8, 9):
        RecurringSeriesMember.objects.create(
            series=series,
            transaction=make_transaction(
                owner, checking, transaction_date=date(2026, month, 12), amount_minor=-90_000,
                description="Synthetic Rent",
            ),
        )
    if extra_rent_on:
        RecurringSeriesMember.objects.create(
            series=series,
            transaction=make_transaction(
                owner, checking, transaction_date=extra_rent_on, amount_minor=-90_000,
                description="Synthetic Rent",
            ),
        )
    return owner, checking, series


def _week_low(calendar, today):
    return min(row.balance_minor for row in calendar.days if row.balance_minor is not None and (row.date - today).days < 7)


@pytest.mark.django_db
def test_charge_a_day_late_stays_in_the_forecast_and_flags_the_shortfall():
    today = date(2026, 10, 13)
    owner, checking, series = _late_rent_setup()

    calendar = build_month(
        owner, year=2026, month=10, today=today, account_ids=[checking.pk], threshold_minor=50_000
    )

    assert _week_low(calendar, today) == 10_000
    assert calendar.first_below.date == today
    assert [row.item.name for row in calendar.upcoming if row.date == today] == ["Synthetic Rent"]
    # The same dip drives the daily expected-balance alert.
    save_calendar_settings(owner, account_ids=[checking.pk], threshold_minor=50_000)
    assert first_below_in_next_days(owner, today=today) == today
    # Next month's charge is still the regular occurrence, not a second late one.
    november = build_month(owner, year=2026, month=11, today=today, account_ids=[checking.pk])
    assert [row.date for row in november.days if any(i.name == "Synthetic Rent" for i in row.items)] == [
        date(2026, 11, 12)
    ]


@pytest.mark.django_db
def test_late_charge_that_posts_today_is_not_counted_twice():
    today = date(2026, 10, 13)
    owner, checking, series = _late_rent_setup(extra_rent_on=today)

    calendar = build_month(
        owner, year=2026, month=10, today=today, account_ids=[checking.pk], threshold_minor=50_000
    )

    # 1,000.00 snapshot minus the 900.00 that posted on the 13th, counted once.
    assert calendar.start_balance_minor == 10_000
    assert _week_low(calendar, today) == 10_000
    assert calendar.upcoming == []


@pytest.mark.django_db
def test_charge_past_its_tolerance_is_missed_not_forecast():
    today = date(2026, 10, 16)  # expected the 12th; a monthly series tolerates 3 days
    owner, checking, series = _late_rent_setup()

    calendar = build_month(
        owner, year=2026, month=10, today=today, account_ids=[checking.pk], threshold_minor=50_000
    )

    assert _week_low(calendar, today) == 100_000
    assert calendar.first_below is None
    assert calendar.upcoming == []


@pytest.mark.django_db
def test_charge_on_the_last_tolerated_day_is_still_forecast():
    today = date(2026, 10, 15)
    owner, checking, series = _late_rent_setup()

    calendar = build_month(owner, year=2026, month=10, today=today, account_ids=[checking.pk])

    assert _week_low(calendar, today) == 10_000


@pytest.mark.django_db
@pytest.mark.parametrize("year, month", [(1, 1), (1, 12), (9999, 1), (9999, 12)])
@patch("django.utils.timezone.localdate", return_value=TODAY)
def test_a_month_at_the_end_of_the_calendar_shows_the_current_month(_localdate, year, month):
    """January of year 1 has no month before it to link to, nor December 9999 one after it (#1081)."""
    owner = make_person("owner")
    make_household(owner)
    client = signed_in(owner)

    page = client.get(reverse("bills-calendar"), {"year": year, "month": month})
    assert page.status_code == 200
    assert (page.context["calendar"].year, page.context["calendar"].month) == (TODAY.year, TODAY.month)
    # An invalid form renders the month again; a valid one goes back to it.
    form = {"year": year, "month": month, "threshold_amount": "not money"}
    assert client.post(reverse("bills-calendar"), form).status_code == 200
    saved = client.post(reverse("bills-calendar"), {**form, "threshold_amount": "5.00"})
    assert saved.url == f"{reverse('bills-calendar')}?year={TODAY.year}&month={TODAY.month}"


@pytest.mark.django_db
@pytest.mark.parametrize("year, month", [(2, 1), (9998, 12)])
def test_the_first_and_last_month_shown_link_to_an_address_that_answers(year, month):
    owner = make_person("owner")
    make_household(owner)
    client = signed_in(owner)

    calendar = client.get(reverse("bills-calendar"), {"year": year, "month": month}).context["calendar"]
    assert (calendar.year, calendar.month) == (year, month)
    for link in ((calendar.prev_year, calendar.prev_month), (calendar.next_year, calendar.next_month)):
        assert client.get(reverse("bills-calendar"), {"year": link[0], "month": link[1]}).status_code == 200
