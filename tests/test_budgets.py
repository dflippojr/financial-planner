from datetime import date
import re
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance import budget_services, budget_views
from finance.budget_services import (
    amount_for,
    month_budget_cards,
    reset_budget_rollover,
    save_budget,
    set_budget_archived,
    set_budget_rollover,
)
from finance.cash_flow import spending_by_category_report
from finance.category_services import assign_category
from finance.export import collect_export_tables
from finance.input_limits import BUDGET_FUTURE_MONTHS
from finance.months import add_months, month_start
from finance.models import (
    Account,
    Budget,
    BudgetAmount,
    BudgetRolloverReset,
    Household,
    ImportBatch,
    Membership,
    Person,
    Transaction,
)
from tests.lock_races import race_two_transactions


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


def make_account(owner, *, name="Synthetic Checking", account_type=Account.Type.CHECKING, scope=Account.Scope.PRIVATE, household=None):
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
    transaction_date=date(2026, 1, 15),
    amount_minor=-1000,
    description="Synthetic row",
    fingerprint=None,
):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="b" * 64,
        date_range_start=date(transaction_date.year, transaction_date.month, 1),
        date_range_end=date(transaction_date.year, transaction_date.month, 28),
    )
    digest = fingerprint or (f"{account.pk}-{amount_minor}-{transaction_date}".encode().hex().ljust(64, "a")[:64])
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        description=description,
        kind=Transaction.Kind.CASH_FLOW,
        source_row_number=2,
        fingerprint=digest,
        original_fields={"Synthetic Amount": str(amount_minor)},
    )


def add_budget(owner, *, category=None, amount_minor=10_000, month=date(2026, 1, 1), scope=Budget.Scope.PRIVATE, household=None, rollover=False):
    return save_budget(
        owner.user,
        {
            "scope": scope,
            "category": category,
            "amount_minor": amount_minor,
            "effective_month": month,
            "rollover_enabled": rollover,
        },
    )


def signed_in(person):
    client = Client()
    client.force_login(person.user)
    return client


@pytest.mark.django_db
def test_spent_matches_spending_by_category_for_same_month_and_accounts():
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
    assign_category(owner, grocery_tx.pk, groceries.pk)
    assign_category(owner, dining_tx.pk, dining.pk)
    grocery_budget = add_budget(owner, category=groceries, amount_minor=8000)
    overall = add_budget(owner, category=None, amount_minor=20_000)
    month = date(2026, 1, 1)
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, month)}
    report = spending_by_category_report(owner, date_from=date(2026, 1, 1), date_to=date(2026, 1, 31))
    by_name = {row.name: row for row in report.rows}

    assert cards[grocery_budget.pk].spent_minor == by_name["Groceries"].spending_minor
    assert cards[overall.pk].spent_minor == report.total_spending_minor


@pytest.mark.django_db
def test_rollover_carries_unspent_and_overspent():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    jan = make_transaction(owner, checking, amount_minor=-4000, transaction_date=date(2026, 1, 10))
    assign_category(owner, jan.pk, groceries.pk)
    budget = add_budget(owner, category=groceries, amount_minor=10_000, rollover=True)
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 2, 1))}
    assert cards[budget.pk].carry_minor == 6000
    assert cards[budget.pk].available_minor == 16_000

    feb = make_transaction(
        owner,
        checking,
        amount_minor=-18_000,
        transaction_date=date(2026, 2, 10),
        fingerprint="d" * 64,
    )
    assign_category(owner, feb.pk, groceries.pk)
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 3, 1))}
    # January leftover 60.00 minus February overspend of 80.00 against 100.00.
    assert cards[budget.pk].carry_minor == -2000


@pytest.mark.django_db
def test_amount_change_leaves_past_months_unchanged():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    budget = add_budget(owner, category=groceries, amount_minor=10_000, month=date(2026, 1, 1))
    save_budget(
        owner.user,
        {
            "scope": Budget.Scope.PRIVATE,
            "category": groceries,
            "amount_minor": 25_000,
            "effective_month": date(2026, 3, 1),
        },
        budget=budget,
    )
    assert amount_for(budget, date(2026, 1, 1)) == 10_000
    assert amount_for(budget, date(2026, 2, 1)) == 10_000
    assert amount_for(budget, date(2026, 3, 1)) == 25_000


@pytest.mark.django_db
def test_edit_prefill_uses_amount_in_effect_for_viewed_month():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    budget = add_budget(owner, category=groceries, amount_minor=10_000, month=date(2026, 3, 1))
    client = signed_in(owner)
    page = client.get(reverse("budget-edit", args=[budget.pk]) + "?month=2026-01")
    assert page.status_code == 200
    prefill = page.context["form"].initial.get("amount")
    assert prefill is None
    posted_amount = ""
    client.post(
        reverse("budget-edit", args=[budget.pk]) + "?month=2026-01",
        {
            "amount": posted_amount,
            "effective_month": "2026-01",
            "month": "2026-01",
        },
    )
    assert amount_for(budget, date(2026, 1, 1)) == 0
    assert amount_for(budget, date(2026, 2, 1)) == 0
    assert amount_for(budget, date(2026, 3, 1)) == 10_000


@pytest.mark.django_db
def test_rollover_reset_zeroes_carry_from_that_month():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    jan = make_transaction(owner, checking, amount_minor=-1000, transaction_date=date(2026, 1, 10))
    assign_category(owner, jan.pk, groceries.pk)
    budget = add_budget(owner, category=groceries, amount_minor=10_000, rollover=True)
    reset_budget_rollover(owner.user, budget, month=date(2026, 2, 1))
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 2, 1))}
    assert cards[budget.pk].carry_minor == 0
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 3, 1))}
    assert cards[budget.pk].carry_minor == 10_000


@pytest.mark.django_db
def test_turning_rollover_on_starts_carry_that_month():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    jan = make_transaction(owner, checking, amount_minor=-1000, transaction_date=date(2026, 1, 10))
    assign_category(owner, jan.pk, groceries.pk)
    budget = add_budget(owner, category=groceries, amount_minor=10_000, rollover=False)
    set_budget_rollover(owner.user, budget, True, month=date(2026, 2, 1))
    budget.refresh_from_db()
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 2, 1))}
    assert cards[budget.pk].carry_minor == 0
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 3, 1))}
    assert cards[budget.pk].carry_minor == 10_000


@pytest.mark.django_db
def test_household_budget_excludes_private_spending():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    shared = make_account(owner, name="Shared", scope=Account.Scope.HOUSEHOLD, household=household)
    private = make_account(owner, name="Private")
    groceries = household.categories.get(name="Groceries")
    shared_tx = make_transaction(owner, shared, amount_minor=-3000, description="Synthetic shared groceries")
    private_tx = make_transaction(
        owner,
        private,
        amount_minor=-9000,
        description="Synthetic private groceries",
        fingerprint="e" * 64,
    )
    assign_category(owner, shared_tx.pk, groceries.pk)
    assign_category(owner, private_tx.pk, groceries.pk)
    budget = add_budget(
        owner,
        category=groceries,
        amount_minor=10_000,
        scope=Budget.Scope.HOUSEHOLD,
        household=household,
    )
    cards = {card.budget.pk: card for card in month_budget_cards(member.user, date(2026, 1, 1))}
    report = spending_by_category_report(
        member,
        date_from=date(2026, 1, 1),
        date_to=date(2026, 1, 31),
        scope=Account.Scope.HOUSEHOLD,
    )
    by_name = {row.name: row for row in report.rows}
    assert cards[budget.pk].spent_minor == by_name["Groceries"].spending_minor == 3000
    page = signed_in(member).get(reverse("budgets") + "?month=2026-01")
    body = page.content.decode()
    assert "90.00" not in body
    assert "Over by" not in body


@pytest.mark.django_db
def test_former_member_loses_household_budget_access():
    owner = make_person("owner")
    former = make_person("former")
    household = make_household(owner, former)
    groceries = household.categories.get(name="Groceries")
    budget = add_budget(
        owner,
        category=groceries,
        amount_minor=10_000,
        scope=Budget.Scope.HOUSEHOLD,
        household=household,
    )
    membership = Membership.objects.get(person=former, household=household)
    membership.ended_at = timezone.now()
    membership.save()
    assert not Budget.objects.visible_to(former.user).filter(pk=budget.pk).exists()
    response = signed_in(former).get(reverse("budget-edit", args=[budget.pk]))
    assert response.status_code == 404
    with pytest.raises(PermissionDenied):
        save_budget(
            former.user,
            {
                "scope": Budget.Scope.HOUSEHOLD,
                "category": groceries,
                "amount_minor": 1,
                "effective_month": date(2026, 1, 1),
            },
            budget=budget,
        )


@pytest.mark.django_db
def test_private_budgets_are_owner_only():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    groceries = household.categories.get(name="Groceries")
    budget = add_budget(owner, category=groceries, amount_minor=10_000)
    assert Budget.objects.visible_to(owner.user).filter(pk=budget.pk).exists()
    assert not Budget.objects.visible_to(member.user).filter(pk=budget.pk).exists()
    response = signed_in(member).get(reverse("budget-edit", args=[budget.pk]))
    assert response.status_code == 404


@pytest.mark.django_db
def test_export_includes_visible_budgets_only():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    groceries = household.categories.get(name="Groceries")
    private = add_budget(owner, category=groceries, amount_minor=10_000)
    household_budget = add_budget(
        owner,
        category=None,
        amount_minor=50_000,
        scope=Budget.Scope.HOUSEHOLD,
        household=household,
    )
    set_budget_rollover(owner.user, household_budget, True, month=date(2026, 1, 1))
    reset_budget_rollover(owner.user, household_budget, month=date(2026, 2, 1))
    owner_tables = collect_export_tables(owner)
    member_tables = collect_export_tables(member)
    owner_ids = {row["id"] for row in owner_tables["budgets"]}
    member_ids = {row["id"] for row in member_tables["budgets"]}
    assert private.pk in owner_ids
    assert household_budget.pk in owner_ids
    assert private.pk not in member_ids
    assert household_budget.pk in member_ids
    assert any(row["budget_id"] == household_budget.pk for row in owner_tables["budget_amounts"])
    assert any(row["budget_id"] == household_budget.pk for row in owner_tables["budget_rollover_resets"])
    assert not any(row["budget_id"] == private.pk for row in member_tables["budget_amounts"])


@pytest.mark.django_db
def test_budgets_page_and_dashboard_card():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    tx = make_transaction(owner, checking, amount_minor=-12_000, transaction_date=date(2026, 10, 2))
    assign_category(owner, tx.pk, groceries.pk)
    add_budget(owner, category=groceries, amount_minor=10_000, month=date(2026, 10, 1))
    client = signed_in(owner)
    page = client.get(reverse("budgets") + "?month=2026-10")
    body = page.content.decode()
    assert page.status_code == 200
    assert "Groceries" in body
    assert "Over by" in body
    # The phone cards use the shared money format, like the table beside them (#857).
    assert '<span class="font-semibold">Over by $20.00</span>' in body
    assert '<span class="opacity-80">\u2212$120.00 of $100.00</span>' in body
    assert re.search(r"\d USD", body) is None
    home = client.get(reverse("home"))
    assert "Open budgets" in home.content.decode()
    assert reverse("budgets") in home.content.decode()


@pytest.mark.django_db
def test_add_edit_archive_and_reset_confirmation():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    client = signed_in(owner)
    add = client.post(
        reverse("budgets") + "?month=2026-10",
        {
            "scope": "private",
            "category": str(groceries.pk),
            "amount": "40.00",
            "effective_month": "2026-10",
            "month": "2026-10",
        },
    )
    assert add.status_code == 302
    budget = Budget.objects.get(owner=owner, category=groceries)
    edit = client.post(
        reverse("budget-edit", args=[budget.pk]),
        {
            "amount": "50.00",
            "effective_month": "2026-11",
            "month": "2026-10",
        },
    )
    assert edit.status_code == 302
    assert amount_for(budget, date(2026, 10, 1)) == 4000
    assert amount_for(budget, date(2026, 11, 1)) == 5000
    client.post(
        reverse("budget-rollover-toggle", args=[budget.pk]),
        {"month": "2026-10", "enabled": "1"},
    )
    confirm = client.get(reverse("budget-rollover-reset", args=[budget.pk]) + "?month=2026-10")
    assert confirm.status_code == 200
    assert "Reset rollover" in confirm.content.decode()
    client.post(reverse("budget-rollover-reset", args=[budget.pk]), {"month": "2026-10"})
    client.post(reverse("budget-archive", args=[budget.pk]), {"month": "2026-10"})
    budget.refresh_from_db()
    assert budget.status == Budget.Status.ARCHIVED


def _freeze_clock(monkeypatch):
    from django.utils import timezone as django_timezone

    frozen = django_timezone.now()
    monkeypatch.setattr("finance.budget_services.timezone.now", lambda: frozen)
    monkeypatch.setattr("django.utils.timezone.now", lambda: frozen)


def _budget_with_a_june_reset_and_a_new_rollover_period(owner, groceries):
    budget = add_budget(owner, category=groceries, amount_minor=10_000, month=date(2026, 1, 1), rollover=True)
    reset_budget_rollover(owner.user, budget, month=date(2026, 6, 1))
    set_budget_rollover(owner.user, budget, False, month=date(2026, 6, 1))
    set_budget_rollover(owner.user, budget, True, month=date(2026, 3, 1))
    budget.refresh_from_db()
    return budget


@pytest.mark.django_db
@pytest.mark.parametrize("same_clock_tick", [False, True], ids=["normal-time", "frozen-time"])
def test_a_reset_from_an_earlier_rollover_period_does_not_carry_into_the_new_period(same_clock_tick, monkeypatch):
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    if same_clock_tick:
        _freeze_clock(monkeypatch)
    budget = _budget_with_a_june_reset_and_a_new_rollover_period(owner, groceries)

    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 7, 1))}

    # March through June leftover at 100.00 each; the June reset belongs to the prior period.
    assert cards[budget.pk].carry_minor == 40_000
    assert BudgetRolloverReset.objects.filter(budget=budget, month=date(2026, 6, 1)).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("same_clock_tick", [False, True], ids=["normal-time", "frozen-time"])
def test_resetting_the_same_month_again_counts_in_the_new_rollover_period(same_clock_tick, monkeypatch):
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    if same_clock_tick:
        _freeze_clock(monkeypatch)
    budget = _budget_with_a_june_reset_and_a_new_rollover_period(owner, groceries)

    reset_budget_rollover(owner.user, budget, month=date(2026, 6, 1))

    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 7, 1))}
    # The June reset is part of the current period again: only June's leftover carries.
    assert cards[budget.pk].carry_minor == 10_000
    assert BudgetRolloverReset.objects.filter(budget=budget, month=date(2026, 6, 1)).count() == 1


@pytest.mark.django_db
def test_home_budget_meter_never_shows_another_members_private_overall_budget():
    """#847: the home meter lists only overall budgets the viewer may see."""
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    member_card = make_account(member, name="Synthetic Member Card")
    groceries = household.categories.get(name="Groceries")
    shared_tx = make_transaction(owner, shared, amount_minor=-4_000, transaction_date=date(2026, 10, 3))
    assign_category(owner, shared_tx.pk, groceries.pk)
    private_tx = make_transaction(member, member_card, amount_minor=-77_700, transaction_date=date(2026, 10, 4))
    assign_category(member, private_tx.pk, groceries.pk)
    add_budget(owner, category=None, amount_minor=50_000, month=date(2026, 10, 1),
               scope=Budget.Scope.HOUSEHOLD, household=household)
    add_budget(member, category=None, amount_minor=123_400, month=date(2026, 10, 1))

    with patch("finance.dashboard_views.timezone.localdate", return_value=date(2026, 10, 15)):
        body = signed_in(owner).get(reverse("home")).content.decode()

    assert body.count("data-budget-meter=") == 1
    assert 'data-budget-meter="household"' in body
    assert "Household overall" in body
    assert "$40.00</span> of $500.00" in body
    assert "Private overall" not in body
    assert "1,234.00" not in body
    assert "777.00" not in body


MONTH_WINDOW_ERROR = "Budget month must be from January 2000 through the next 24 months."


@pytest.mark.django_db
@pytest.mark.parametrize("mistyped", ["abc", "2026-13", "2026-00", "2026-02-30", "2026-1"])
def test_add_budget_rejects_a_mistyped_effective_month_and_saves_nothing(mistyped):
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    response = signed_in(owner).post(
        reverse("budgets") + "?month=2026-10",
        {"scope": "private", "category": str(groceries.pk), "amount": "40.00",
         "effective_month": mistyped, "month": "2026-10"},
    )
    assert response.status_code == 200
    assert response.context["add_form"].errors["effective_month"]
    assert not Budget.objects.exists()
    assert not BudgetAmount.objects.exists()


@pytest.mark.django_db
def test_add_budget_rejects_a_month_outside_the_window_as_a_field_error():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    too_late = add_months(month_start(timezone.localdate()), BUDGET_FUTURE_MONTHS + 1)
    client = signed_in(owner)
    for month in ("1999-12", too_late.isoformat()[:7]):
        response = client.post(
            reverse("budgets") + "?month=2026-10",
            {"scope": "private", "category": str(groceries.pk), "amount": "40.00",
             "effective_month": month, "month": "2026-10"},
        )
        assert response.status_code == 200
        assert response.context["add_form"].errors["effective_month"] == [MONTH_WINDOW_ERROR]
    assert not BudgetAmount.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("accepted", ["2026-10", "2026-10-15"])
def test_add_budget_saves_a_valid_effective_month_to_that_month(accepted):
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    response = signed_in(owner).post(
        reverse("budgets") + "?month=2026-10",
        {"scope": "private", "category": str(groceries.pk), "amount": "40.00",
         "effective_month": accepted, "month": "2026-10"},
    )
    assert response.status_code == 302
    budget = Budget.objects.get(owner=owner, category=groceries)
    assert list(budget.amounts.values_list("effective_month", "amount_minor")) == [(date(2026, 10, 1), 4000)]


@pytest.mark.django_db
def test_edit_budget_rejects_a_mistyped_effective_month_and_keeps_the_amount():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    budget = add_budget(owner, category=groceries, amount_minor=4000, month=date(2026, 10, 1))
    response = signed_in(owner).post(
        reverse("budget-edit", args=[budget.pk]) + "?month=2026-10",
        {"amount": "50.00", "effective_month": "2026-1x", "month": "2026-10"},
    )
    assert response.status_code == 200
    assert response.context["form"].errors["effective_month"]
    assert list(budget.amounts.values_list("effective_month", "amount_minor")) == [(date(2026, 10, 1), 4000)]


@pytest.mark.django_db
def test_budgets_page_url_month_stays_lenient_and_shows_the_current_month():
    owner = make_person("owner")
    make_household(owner)
    response = signed_in(owner).get(reverse("budgets") + "?month=garbage")
    assert response.status_code == 200
    assert response.context["month"] == month_start(timezone.localdate())


@pytest.mark.django_db
def test_budget_is_left_out_of_months_before_its_first_amount():
    """#851: a budget effective next month is not shown over this month."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    jan = make_transaction(owner, checking, amount_minor=-12_000, transaction_date=date(2026, 1, 10))
    assign_category(owner, jan.pk, groceries.pk)
    budget = add_budget(owner, category=groceries, amount_minor=30_000, month=date(2026, 2, 1))

    january = {card.budget.pk for card in month_budget_cards(owner.user, date(2026, 1, 1))}
    assert budget.pk not in january

    february = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 2, 1))}
    card = february[budget.pk]
    assert card.amount_minor == 30_000
    assert card.spent_minor == 0
    assert not card.over_budget


@pytest.mark.django_db
def test_rollover_enabled_from_an_earlier_month_starts_at_the_first_amount():
    """#851: no carry builds from months before the budget's first amount."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    for day, amount in ((date(2026, 1, 10), -5000), (date(2026, 2, 10), -6000), (date(2026, 3, 10), -4000)):
        txn = make_transaction(owner, checking, amount_minor=amount, transaction_date=day)
        assign_category(owner, txn.pk, groceries.pk)
    budget = add_budget(owner, category=groceries, amount_minor=10_000, month=date(2026, 3, 1))
    set_budget_rollover(owner.user, budget, True, month=date(2026, 1, 1))
    budget.refresh_from_db()

    assert budget.rollover_started_month == date(2026, 3, 1)
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 4, 1))}
    # Only March's leftover: 100.00 budgeted minus 40.00 spent.
    assert cards[budget.pk].carry_minor == 6000


@pytest.mark.django_db
def test_carry_ignores_months_before_the_first_amount_for_an_existing_early_start():
    """#851: a budget saved earlier with a start before its first amount carries
    nothing from those months."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    txn = make_transaction(owner, checking, amount_minor=-5000, transaction_date=date(2026, 1, 10))
    assign_category(owner, txn.pk, groceries.pk)
    budget = add_budget(owner, category=groceries, amount_minor=10_000, month=date(2026, 3, 1))
    Budget.objects.filter(pk=budget.pk).update(
        rollover_enabled=True, rollover_started_month=date(2026, 1, 1), rollover_enabled_at=timezone.now()
    )
    cards = {card.budget.pk: card for card in month_budget_cards(owner.user, date(2026, 4, 1))}
    assert cards[budget.pk].carry_minor == 10_000


@pytest.mark.django_db
def test_budgets_phone_cards_show_left_carried_and_overall_in_the_shared_money_format():
    # #857: the phone branch printed "180.00 USD left" while the table used "$180.00".
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    tx = make_transaction(owner, checking, amount_minor=-2_000, transaction_date=date(2026, 10, 2))
    assign_category(owner, tx.pk, groceries.pk)
    add_budget(owner, category=groceries, amount_minor=10_000, month=date(2026, 9, 1), rollover=True)
    add_budget(owner, category=None, amount_minor=50_000, month=date(2026, 10, 1))
    body = signed_in(owner).get(reverse("budgets") + "?month=2026-10").content.decode()
    phone = body.split('<div class="md:hidden">', 1)[1].split('<div class="page-columns', 1)[0]
    assert '<span class="font-semibold">$180.00 left</span>' in phone
    assert '+$100.00 carried' in phone
    assert "of $500.00</span>" in phone
    assert "$480.00 left" in phone
    assert re.search(r"\d USD", phone) is None


def _budget_and_earlier_copy():
    ann, ben = make_person("ann"), make_person("ben")
    household = make_household(ann, ben)
    data = {"scope": "household", "category": household.categories.get(name="Dining"),
            "amount_minor": 10_000, "effective_month": date(2026, 12, 1)}
    budget = save_budget(ann, data)
    return ann, ben, budget, Budget.objects.get(pk=budget.pk), {**data, "amount_minor": 12_000}


@pytest.mark.django_db
def test_amount_edit_starts_from_the_stored_status():
    ann, ben, budget, earlier, data = _budget_and_earlier_copy()
    set_budget_archived(ben, budget, True)
    with pytest.raises(ValidationError, match="This budget is archived, so the amount was not saved."):
        save_budget(ann, data, budget=earlier)
    budget.refresh_from_db()
    assert budget.status == Budget.Status.ARCHIVED and budget.archived_at is not None
    assert amount_for(budget, date(2026, 12, 1)) == 10_000


@pytest.mark.django_db
def test_amount_edit_starts_from_the_stored_rollover():
    ann, ben, budget, earlier, data = _budget_and_earlier_copy()
    set_budget_rollover(ben, budget, True, month=date(2026, 12, 1))
    save_budget(ann, data, budget=earlier)
    budget.refresh_from_db()
    assert budget.rollover_enabled and budget.rollover_started_month == date(2026, 12, 1)


@pytest.mark.django_db
def test_amount_edit_starts_from_the_stored_budget():
    ann, ben, budget, earlier, data = _budget_and_earlier_copy()
    save_budget(ann, {**data, "scope": "private", "amount_minor": 10_000}, budget=budget)
    with pytest.raises(PermissionDenied):
        save_budget(ben, data, budget=earlier)
    budget.refresh_from_db()
    assert (budget.scope, budget.household_id) == ("private", None)
    assert amount_for(budget, date(2026, 12, 1)) == 10_000


@pytest.mark.django_db(transaction=True)
def test_a_waiting_amount_edit_starts_from_the_stored_budget():
    """The second save waits for the first one's locks, then starts from the stored budget."""
    if connection.vendor != "postgresql":
        pytest.skip("row locks need PostgreSQL")
    ann, ben, budget, earlier, data = _budget_and_earlier_copy()
    errors = race_two_transactions(
        lambda: save_budget(ann, {**data, "scope": "private", "amount_minor": 10_000}, budget=budget),
        lambda: save_budget(ben, data, budget=earlier),
        budget_services, "changes_on_stored",
    )
    assert errors["first"] is None
    assert isinstance(errors["competing"], PermissionDenied), errors
    stored = Budget.objects.get(pk=budget.pk)
    assert (stored.scope, stored.household_id) == ("private", None)
    assert amount_for(stored, date(2026, 12, 1)) == 10_000


@pytest.mark.django_db
@pytest.mark.parametrize("month", [date(2026, 12, 1), date(2027, 1, 1)], ids=["its first month", "a later month"])
@pytest.mark.parametrize(("typed", "expected"), [("100.00", 20_000), ("120.00", 12_000)], ids=["unchanged", "changed"])
def test_edit_page_writes_an_amount_that_differs(month, typed, expected, monkeypatch):
    """The page reads 100.00, and 200.00 is stored before it saves."""
    ann, ben, budget, _earlier, data = _budget_and_earlier_copy()
    save = budget_views.save_budget

    def change_then_save(*args, **kwargs):
        save_budget(ben, {**data, "amount_minor": 20_000, "effective_month": month},
                    budget=Budget.objects.get(pk=budget.pk))
        return save(*args, **kwargs)

    monkeypatch.setattr(budget_views, "save_budget", change_then_save)
    response = signed_in(ann).post(
        f"{reverse('budget-edit', args=[budget.pk])}?month={month:%Y-%m}",
        {"amount": typed, "effective_month": f"{month:%Y-%m}"},
    )
    assert response.status_code == 302
    assert amount_for(budget, month) == expected
