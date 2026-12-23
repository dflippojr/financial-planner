from datetime import date
import re
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client
from django.utils import timezone
from django.urls import reverse

from finance.models import (
    Account,
    AuditEvent,
    BalanceSnapshot,
    Household,
    ImportBatch,
    Membership,
    Person,
    PlannedItem,
    RecurringSeries,
    RecurringSeriesMember,
    SavingsGoal,
    Transaction,
    TransferPair,
)
from finance.bills_calendar import calendar_inputs
from finance.refund_links import link_refund
from finance.planning_services import projected_months_for, visible_projection_inputs
from finance.savings_goal_plan import (
    ALREADY_FUNDED,
    BEYOND_HORIZON,
    LATE,
    ON_TIME,
    build_funding_plan,
    fill_goals,
    months_label,
    order_goals,
    plan_account_ids,
    set_savings_buffer,
    target_check,
)
from finance.savings_goal_services import save_savings_goal
from tests.test_categorization import make_transaction

PASSWORD = "Synthetic-passphrase-42!"
TODAY = date(2026, 10, 1)


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_household(*people):
    household = Household.objects.create(name="Synthetic Household")
    for person in people:
        Membership.objects.create(person=person, household=household)
    return household


def make_account(
    owner, *, name="Synthetic Checking", scope=Account.Scope.PRIVATE, household=None, account_type=Account.Type.CHECKING
):
    return Account.objects.create(
        name=name,
        account_type=account_type,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else "",
    )


def add_spending(owner, account, months, amount_minor):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="c" * 64,
        date_range_start=date(2026, 1, 1),
        date_range_end=date(2026, 12, 28),
    )
    for index, month in enumerate(months):
        Transaction.objects.create(
            account=account,
            import_batch=batch,
            transaction_date=date(2026, month, 10),
            amount_minor=-amount_minor,
            description=f"Synthetic spend {month}",
            kind=Transaction.Kind.CASH_FLOW,
            source_row_number=index + 2,
            fingerprint=f"{account.pk}-{month}".encode().hex().ljust(64, "a")[:64],
            original_fields={"Synthetic Amount": str(-amount_minor)},
        )


def plan_item(owner, name, kind, amount_minor, *, household=None):
    return PlannedItem.objects.create(
        owner=owner,
        household=household,
        scope=PlannedItem.Scope.HOUSEHOLD if household else PlannedItem.Scope.PRIVATE,
        name=name,
        kind=kind,
        amount_minor=amount_minor,
        start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY,
    )


def monthly_surplus(owner, income_minor, expense_minor, *, household=None):
    plan_item(owner, "Synthetic pay", PlannedItem.Kind.INCOME, income_minor, household=household)
    plan_item(owner, "Synthetic rent", PlannedItem.Kind.EXPENSE, expense_minor, household=household)


def make_goal(owner, name, target_amount_minor, **kwargs):
    return SavingsGoal.objects.create(owner=owner, name=name, target_amount_minor=target_amount_minor, **kwargs)


def rows_by_name(plan):
    return {row.goal.name: row for row in plan.rows}


def month_label(row):
    return row.funded_month.strftime("%Y-%m") if row.funded_month else None


def summary(plan):
    return (
        [(row.goal.name, month_label(row), row.remaining_minor, row.check) for row in plan.rows],
        plan.buffer_minor,
        [(month.surplus_display, month.held_display, month.available_display) for month in plan.months],
    )


# -- pure fill and ordering ---------------------------------------------------


def goal_stub(pk, priority=None, depends_on_id=None):
    return SimpleNamespace(pk=pk, priority=priority, depends_on_id=depends_on_id)


def test_order_uses_priority_then_id_with_unranked_last():
    goals = [goal_stub(5), goal_stub(4, priority=2), goal_stub(3, priority=1), goal_stub(2, priority=2), goal_stub(1)]
    assert [goal.pk for goal in order_goals(goals)] == [3, 2, 4, 1, 5]


def test_order_places_a_goal_after_its_dependency():
    first_by_rank = goal_stub(1, priority=1, depends_on_id=2)
    dependency = goal_stub(2, priority=5)
    unrelated = goal_stub(3, priority=3)
    assert [goal.pk for goal in order_goals([first_by_rank, dependency, unrelated])] == [3, 2, 1]


def test_order_ignores_a_dependency_outside_the_plan():
    assert [goal.pk for goal in order_goals([goal_stub(1, priority=1, depends_on_id=99), goal_stub(2)])] == [1, 2]


def test_order_survives_a_corrupt_cycle():
    ordered = order_goals([goal_stub(1, depends_on_id=2), goal_stub(2, depends_on_id=1)])
    assert sorted(goal.pk for goal in ordered) == [1, 2]


def test_fill_is_sequential_and_spills_leftover_into_the_next_goal():
    funded, months = fill_goals([(1, 1_500), (2, 1_000), (3, 5_000)], [1_000, 1_000, 1_000], 0)
    # Month 0: 1,000 to goal 1. Month 1: 500 finishes goal 1, 500 starts goal 2.
    # Month 2: 500 finishes goal 2, 500 starts goal 3.
    assert funded == {1: 1, 2: 2, 3: None}
    assert [month.available_minor for month in months] == [1_000, 1_000, 1_000]


def test_fill_sets_the_buffer_aside_once_before_funding_goals():
    funded, months = fill_goals([(1, 1_500)], [1_000, 1_000, 1_000], 1_200)
    assert [(month.held_minor, month.available_minor) for month in months] == [(1_000, 0), (200, 800), (0, 1_000)]
    assert funded == {1: 2}


def test_fill_negative_month_adds_nothing_and_never_unfunds():
    funded, months = fill_goals([(1, 1_000)], [600, -5_000, 600], 0)
    assert funded == {1: 2}
    assert [month.available_minor for month in months] == [600, 0, 600]


def test_fill_negative_month_does_not_count_toward_the_buffer():
    funded, months = fill_goals([(1, 100)], [-300, 250], 200)
    assert [(month.held_minor, month.available_minor) for month in months] == [(0, 0), (200, 50)]
    assert funded == {1: None}


def test_fill_marks_an_already_funded_goal_and_leaves_surplus_to_the_next():
    funded, _months = fill_goals([(1, 0), (2, 400)], [500], 0)
    assert funded == {1: ALREADY_FUNDED, 2: 0}


def test_target_check_treats_the_target_month_as_on_time():
    months = [SimpleNamespace(start=date(2026, 11, 1)), SimpleNamespace(start=date(2026, 12, 1))]
    assert target_check(None, 0, months) is None
    assert target_check(date(2026, 11, 3), 0, months) == ON_TIME
    assert target_check(date(2026, 11, 30), 1, months) == LATE
    assert target_check(date(2026, 12, 1), ALREADY_FUNDED, months) == ON_TIME
    assert target_check(date(2026, 12, 20), None, months) == LATE
    assert target_check(date(2027, 3, 1), None, months) == BEYOND_HORIZON


# -- plan on real data ----------------------------------------------------------


@pytest.mark.django_db
def test_plan_orders_by_priority_and_dates_each_goal():
    owner = make_person("owner")
    monthly_surplus(owner, 300_000, 200_000)
    later = make_goal(owner, "Bicycle", 150_000, priority=2)
    first = make_goal(owner, "Laptop", 200_000, priority=1)
    unranked = make_goal(owner, "Sofa", 100_000)

    plan = build_funding_plan(owner.user, today=TODAY)

    assert [row.goal.pk for row in plan.rows] == [first.pk, later.pk, unranked.pk]
    # 1,000.00 a month from November: Laptop done Dec; Bicycle takes Jan and half of Feb;
    # Sofa takes the other half of Feb and half of Mar.
    assert [month_label(row) for row in plan.rows] == ["2026-12", "2027-02", "2027-03"]


@pytest.mark.django_db
def test_plan_funds_a_dependency_before_the_goal_that_waits_on_it():
    owner = make_person("owner")
    monthly_surplus(owner, 300_000, 200_000)
    dependency = make_goal(owner, "Desk", 100_000, priority=5)
    make_goal(owner, "Monitor", 100_000, priority=1, depends_on=dependency)

    plan = build_funding_plan(owner.user, today=TODAY)

    assert [row.goal.name for row in plan.rows] == ["Desk", "Monitor"]
    assert [month_label(row) for row in plan.rows] == ["2026-11", "2026-12"]
    assert rows_by_name(plan)["Monitor"].depends_on_name == "Desk"


@pytest.mark.django_db
def test_default_buffer_is_one_month_of_average_spending_and_zero_removes_it():
    owner = make_person("owner")
    household = make_household(owner)
    monthly_surplus(owner, 300_000, 200_000)
    add_spending(owner, make_account(owner), [7, 8, 9], 90_000)
    make_goal(owner, "Laptop", 30_000, priority=1)

    default_plan = build_funding_plan(owner.user, today=TODAY)
    set_savings_buffer(owner.user, 0)
    no_buffer_plan = build_funding_plan(owner.user, today=TODAY)

    assert default_plan.buffer_minor == 90_000 and default_plan.buffer_source == "default"
    # The same spending is also the everyday baseline (#962): July to September
    # average 900.00, so the surplus is 1,000.00 - 900.00 = 100.00 a month. The 900.00 buffer takes nine months
    # (November to July), so 300.00 is funded in October 2027 instead of January.
    assert default_plan.everyday_minor == 90_000
    assert month_label(default_plan.rows[0]) == "2027-10"
    assert no_buffer_plan.buffer_minor == 0 and no_buffer_plan.buffer_source == "household"
    assert month_label(no_buffer_plan.rows[0]) == "2027-01"
    household.refresh_from_db()
    assert household.savings_buffer_minor == 0


@pytest.mark.django_db
def test_default_buffer_averages_only_the_last_three_complete_months():
    owner = make_person("owner")
    account = make_account(owner)
    add_spending(owner, account, [6], 999_999)
    add_spending(owner, account, [10], 999_999)
    add_spending(owner, make_account(owner, name="Synthetic Card"), [7, 8, 9], 30_001)

    plan = build_funding_plan(owner.user, today=TODAY)

    assert plan.buffer_minor == 30_001


@pytest.mark.django_db
def test_negative_surplus_month_draws_nothing_from_goals():
    owner = make_person("owner")
    plan_item(owner, "Synthetic pay", PlannedItem.Kind.INCOME, 100_000)
    plan_item(owner, "Synthetic rent", PlannedItem.Kind.EXPENSE, 60_000)
    PlannedItem.objects.create(
        owner=owner,
        scope=PlannedItem.Scope.PRIVATE,
        name="Synthetic repair",
        kind=PlannedItem.Kind.EXPENSE,
        amount_minor=500_000,
        start_date=date(2026, 12, 15),
        cadence=PlannedItem.Cadence.ONE_TIME,
    )
    make_goal(owner, "Laptop", 80_000, priority=1)

    plan = build_funding_plan(owner.user, today=TODAY, horizon=6)

    assert [month.available_display for month in plan.months][:3] == ["400.00 USD", "0.00 USD", "400.00 USD"]
    assert month_label(plan.rows[0]) == "2027-01"


@pytest.mark.django_db
def test_goal_already_funded_by_its_linked_balance_takes_no_surplus():
    owner = make_person("owner")
    monthly_surplus(owner, 300_000, 200_000)
    savings = make_account(owner, name="Synthetic Savings")
    BalanceSnapshot.objects.create(
        account=savings, snapshot_date=date(2026, 9, 30), amount_minor=120_000, currency="USD",
        source=BalanceSnapshot.Source.MANUAL,
    )
    make_goal(owner, "Camera", 100_000, priority=1, linked_account=savings, target_date=date(2026, 12, 31))
    make_goal(owner, "Laptop", 100_000, priority=2)

    plan = build_funding_plan(owner.user, today=TODAY)
    rows = rows_by_name(plan)

    assert rows["Camera"].already_funded and rows["Camera"].check == ON_TIME
    assert rows["Camera"].remaining_minor == 0
    assert month_label(rows["Laptop"]) == "2026-11"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("source", "stored_minor"),
    [
        # Both mean 5,000.00 owed: manual stores it positive, SimpleFIN negative.
        pytest.param(BalanceSnapshot.Source.MANUAL, 500_000, id="manual"),
        pytest.param(BalanceSnapshot.Source.SIMPLEFIN, -500_000, id="simplefin"),
    ],
)
def test_a_goal_linked_to_a_debt_is_not_funded_by_it(source, stored_minor):
    owner = make_person("owner")
    monthly_surplus(owner, 300_000, 200_000)
    card = make_account(owner, name="Synthetic Card", account_type=Account.Type.CREDIT_CARD)
    BalanceSnapshot.objects.create(
        account=card, snapshot_date=date(2026, 9, 30), amount_minor=stored_minor, currency="USD", source=source,
    )
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    BalanceSnapshot.objects.create(
        account=savings, snapshot_date=date(2026, 9, 30), amount_minor=20_000, currency="USD",
        source=BalanceSnapshot.Source.MANUAL,
    )
    make_goal(owner, "Card goal", 100_000, priority=1, linked_account=card)
    make_goal(owner, "Camera", 100_000, priority=2, linked_account=savings)

    rows = rows_by_name(build_funding_plan(owner.user, today=TODAY))

    # 1,000.00 target less 5,000.00 owed: 6,000.00 to go at 1,000.00 a month.
    assert not rows["Card goal"].already_funded
    assert rows["Card goal"].current_display == "-5,000.00 USD"
    assert rows["Card goal"].remaining_minor == 600_000
    assert month_label(rows["Card goal"]) == "2027-04"
    assert rows["Camera"].remaining_minor == 80_000
    assert month_label(rows["Camera"]) == "2027-05"


@pytest.mark.django_db
def test_time_sensitive_goal_that_misses_its_target_is_flagged():
    owner = make_person("owner")
    monthly_surplus(owner, 300_000, 200_000)
    make_goal(owner, "Laptop", 300_000, priority=1)
    make_goal(owner, "Concert", 100_000, priority=2, time_sensitive=True, target_date=date(2026, 12, 20))
    make_goal(owner, "Trip", 100_000, priority=3, target_date=date(2026, 12, 20))

    plan = build_funding_plan(owner.user, today=TODAY)
    rows = rows_by_name(plan)

    assert month_label(rows["Concert"]) == "2027-02"
    assert rows["Concert"].check == LATE and rows["Concert"].flagged
    assert rows["Trip"].check == LATE and not rows["Trip"].flagged
    assert [row.goal.name for row in plan.flagged] == ["Concert"]


@pytest.mark.django_db
def test_goal_not_funded_inside_the_horizon_is_reported_as_such():
    owner = make_person("owner")
    monthly_surplus(owner, 300_000, 200_000)
    make_goal(owner, "Car", 5_000_000, priority=1, target_date=date(2026, 12, 31), time_sensitive=True)
    make_goal(owner, "Boat", 900_000, priority=2, target_date=date(2030, 1, 1))

    plan = build_funding_plan(owner.user, today=TODAY, horizon=3)
    rows = rows_by_name(plan)

    assert not rows["Car"].within_horizon and rows["Car"].funded_month is None
    assert rows["Car"].check == LATE and rows["Car"].flagged
    assert rows["Boat"].check == BEYOND_HORIZON


@pytest.mark.django_db
def test_completed_and_archived_goals_are_left_out_and_do_not_hold_back_a_dependent():
    owner = make_person("owner")
    monthly_surplus(owner, 300_000, 200_000)
    done = make_goal(owner, "Done", 100_000, priority=1)
    SavingsGoal.objects.filter(pk=done.pk).update(completed_at="2026-09-01T00:00:00Z")
    make_goal(owner, "Next", 100_000, priority=2, depends_on=done)

    plan = build_funding_plan(owner.user, today=TODAY)

    assert [row.goal.name for row in plan.rows] == ["Next"]
    assert month_label(plan.rows[0]) == "2026-11"


@pytest.mark.django_db
def test_goals_do_not_change_the_projection():
    owner = make_person("owner")
    monthly_surplus(owner, 300_000, 200_000)

    def numbers():
        return [
            (month.income_minor, month.spending_minor, month.net_minor)
            for month in projected_months_for(owner.user, today=TODAY, horizon=6)
        ]

    before = numbers()
    make_goal(owner, "Laptop", 100_000, priority=1)
    make_goal(owner, "Sofa", 100_000, priority=2, time_sensitive=True, target_date=date(2026, 12, 1))
    build_funding_plan(owner.user, today=TODAY)

    assert numbers() == before


# -- visibility --------------------------------------------------------------------


def household_fixture():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    monthly_surplus(owner, 400_000, 100_000, household=household)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    add_spending(owner, shared, [7, 8, 9], 60_000)
    make_goal(owner, "Shared sofa", 450_000, priority=1, scope="household", household=household)
    return owner, member, household


@pytest.mark.django_db
def test_household_plan_is_identical_for_every_member_whatever_private_data_exists():
    owner, member, household = household_fixture()
    before_owner = summary(build_funding_plan(owner.user, today=TODAY, scope="household"))
    before_member = summary(build_funding_plan(member.user, today=TODAY, scope="household"))
    assert before_owner == before_member

    private_account = make_account(owner, name=SECRET_ACCOUNT)
    add_spending(owner, private_account, [7, 8, 9], 700_000)
    BalanceSnapshot.objects.create(
        account=private_account, snapshot_date=date(2026, 9, 30), amount_minor=9_000_000, currency="USD",
        source=BalanceSnapshot.Source.MANUAL,
    )
    monthly_surplus(owner, 900_000, 100_000)
    make_goal(owner, "Secret vault", 100_000, priority=1)
    SavingsGoal.objects.filter(name="Shared sofa").update(linked_account=private_account)

    after_owner = summary(build_funding_plan(owner.user, today=TODAY, scope="household"))
    after_member = summary(build_funding_plan(member.user, today=TODAY, scope="household"))

    assert after_owner == after_member == before_owner
    assert [name for name, *_ in after_member[0]] == ["Shared sofa"]


def make_confirmed_series(person, name, account, *, months=(7, 8, 9), amount_minor=300_000, same_charges_as=None):
    """A confirmed monthly series with its charge history.

    `same_charges_as` attaches another member's charges instead of creating
    new ones, as happens when two members confirm the same joint bill.
    """
    series = RecurringSeries.objects.create(
        person=person,
        merchant_key=name.casefold(),
        display_name=name,
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=-amount_minor,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint=sha256(f"series-{person.pk}-{name}-{amount_minor}".encode()).hexdigest(),
    )
    if same_charges_as is not None:
        for member in same_charges_as.members.all():
            RecurringSeriesMember.objects.create(series=series, transaction=member.transaction)
        return series
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=person,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256=sha256(f"batch-{series.pk}".encode()).hexdigest(),
        date_range_start=date(2026, 1, 1),
        date_range_end=date(2026, 12, 28),
    )
    for index, month in enumerate(months):
        row = Transaction.objects.create(
            account=account,
            import_batch=batch,
            transaction_date=date(2026, month, 20),
            amount_minor=-amount_minor,
            description=name,
            kind=Transaction.Kind.CASH_FLOW,
            source_row_number=index + 2,
            fingerprint=sha256(f"txn-{series.pk}-{month}".encode()).hexdigest(),
            original_fields={"Synthetic Amount": str(-amount_minor)},
        )
        RecurringSeriesMember.objects.create(series=series, transaction=row)
    return series


def household_series_names(principal):
    return sorted(
        item.name
        for item in visible_projection_inputs(principal, today=TODAY, scope="household")
        if item.source == "series"
    )


@pytest.mark.django_db
def test_household_plan_is_identical_when_only_one_member_confirmed_a_household_bill():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    before = summary(build_funding_plan(owner.user, today=TODAY, scope="household"))
    make_confirmed_series(owner, "Synthetic Electric", shared)

    owner_plan = build_funding_plan(owner.user, today=TODAY, scope="household")
    member_plan = build_funding_plan(member.user, today=TODAY, scope="household")

    assert summary(owner_plan) == summary(member_plan)
    assert summary(member_plan) != before, "the household bill should reduce the surplus for everyone"


@pytest.mark.django_db
def test_household_projection_counts_a_bill_both_members_confirmed_once():
    owner, member, household = household_fixture()
    # A fixed buffer keeps the second member's charges out of the default buffer.
    household.savings_buffer_minor = 0
    household.save(update_fields=("savings_buffer_minor",))
    shared = Account.objects.get(name="Synthetic Joint")
    owner_series = make_confirmed_series(owner, "Synthetic Electric", shared)
    owner_only = summary(build_funding_plan(member.user, today=TODAY, scope="household"))

    make_confirmed_series(member, "Synthetic Electric", shared, same_charges_as=owner_series)

    assert household_series_names(owner.user) == household_series_names(member.user) == ["Synthetic Electric"]
    assert summary(build_funding_plan(owner.user, today=TODAY, scope="household")) == owner_only


@pytest.mark.django_db
def test_dismissed_or_cancelled_series_stay_out_of_the_household_projection_for_everyone():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    cancelled = make_confirmed_series(owner, "Synthetic Cancelled", shared)
    RecurringSeries.objects.filter(pk=cancelled.pk).update(cancelled_at=timezone.now())
    dismissed = make_confirmed_series(member, "Synthetic Dismissed", shared)
    RecurringSeries.objects.filter(pk=dismissed.pk).update(status=RecurringSeries.Status.DISMISSED)

    assert household_series_names(owner.user) == household_series_names(member.user) == []


@pytest.mark.django_db
def test_private_account_series_never_reach_a_household_projection():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    private_account = make_account(owner, name=SECRET_ACCOUNT)
    make_confirmed_series(owner, "Synthetic Private Bill", private_account)
    mixed = make_confirmed_series(owner, "Synthetic Mixed Bill", shared, months=(7, 8))
    private_row = Transaction.objects.filter(account=private_account).first()
    RecurringSeriesMember.objects.create(series=mixed, transaction=private_row)
    before = summary(build_funding_plan(member.user, today=TODAY, scope="household"))

    assert household_series_names(owner.user) == household_series_names(member.user) == []
    assert summary(build_funding_plan(owner.user, today=TODAY, scope="household")) == before
    assert not any(
        item.source == "series"
        for item in visible_projection_inputs(member.user, today=TODAY, scope="household")
    )


@pytest.mark.django_db
def test_household_bills_calendar_and_projection_match_for_every_member():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    make_confirmed_series(owner, "Synthetic Electric", shared)

    def view(person):
        return (
            [(row.name, row.amount_minor, row.start) for row in calendar_inputs(person.user, today=TODAY, scope="household")],
            [(m.start, m.income_minor, m.spending_minor) for m in projected_months_for(person.user, today=TODAY, scope="household")],
        )

    assert view(owner) == view(member)
    assert any(name == "Synthetic Electric" for name, *_ in view(member)[0])


@pytest.mark.django_db
def test_household_projection_keeps_two_distinct_bills_from_the_same_merchant():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    make_confirmed_series(owner, "Synthetic Insurance", shared, amount_minor=40_000)
    make_confirmed_series(owner, "Synthetic Insurance", shared, amount_minor=90_000)
    make_confirmed_series(member, "Synthetic Insurance", shared, amount_minor=40_000)

    owner_items = [i for i in visible_projection_inputs(owner.user, today=TODAY, scope="household") if i.source == "series"]
    member_items = [i for i in visible_projection_inputs(member.user, today=TODAY, scope="household") if i.source == "series"]

    assert sorted(i.amount_minor for i in owner_items) == [40_000, 40_000, 90_000]
    assert [i.amount_minor for i in owner_items] == [i.amount_minor for i in member_items]


@pytest.mark.django_db
def test_a_planned_item_replacing_a_bill_still_replaces_it_after_the_replaced_series_is_cancelled():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    owner_series = make_confirmed_series(owner, "Synthetic Electric", shared)
    make_confirmed_series(member, "Synthetic Electric", shared, same_charges_as=owner_series)
    PlannedItem.objects.create(
        owner=owner, household=household, scope=PlannedItem.Scope.HOUSEHOLD, name="Synthetic Electric plan",
        kind=PlannedItem.Kind.EXPENSE, amount_minor=250_000, start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY, replaces_series=owner_series,
    )
    RecurringSeries.objects.filter(pk=owner_series.pk).update(cancelled_at=timezone.now())

    for person in (owner, member):
        names = [i.name for i in visible_projection_inputs(person.user, today=TODAY, scope="household")]
        assert "Synthetic Electric" not in names
        assert "Synthetic Electric plan" in names


@pytest.mark.django_db
def test_a_household_bill_that_moved_between_accounts_survives_a_single_account_view():
    owner, member, household = household_fixture()
    old_account = Account.objects.get(name="Synthetic Joint")
    new_account = make_account(owner, name="Synthetic Joint Two", scope=Account.Scope.HOUSEHOLD, household=household)
    series = make_confirmed_series(owner, "Synthetic Electric", old_account, months=(6, 7))
    batch = ImportBatch.objects.create(
        account=new_account, imported_by=owner, source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="d" * 64, date_range_start=date(2026, 1, 1), date_range_end=date(2026, 12, 28),
    )
    row = Transaction.objects.create(
        account=new_account, import_batch=batch, transaction_date=date(2026, 9, 20), amount_minor=-300_000,
        description="Synthetic Electric", kind=Transaction.Kind.CASH_FLOW, source_row_number=2,
        fingerprint="e" * 64, original_fields={"Synthetic Amount": "-300000"},
    )
    RecurringSeriesMember.objects.create(series=series, transaction=row)

    for person in (owner, member):
        names = [
            i.name for i in visible_projection_inputs(person.user, today=TODAY, account=new_account, scope="household") if i.source == "series"
        ]
        assert names == ["Synthetic Electric"]


SECRET_ACCOUNT = "Owner Secret Vault"


@pytest.mark.django_db
def test_private_plan_excludes_household_goals_and_household_items():
    owner, _member, _household = household_fixture()
    plan_item(owner, "Synthetic stipend", PlannedItem.Kind.INCOME, 50_000)
    make_goal(owner, "Private pen", 25_000, priority=1)

    plan = build_funding_plan(owner.user, today=TODAY, scope="private")

    assert [row.goal.name for row in plan.rows] == ["Private pen"]
    assert plan.months[0].surplus_display == "500.00 USD"


@pytest.mark.django_db
def test_household_scope_without_a_household_is_empty():
    loner = make_person("loner")
    make_goal(loner, "Private pen", 25_000)

    plan = build_funding_plan(loner.user, today=TODAY, scope="household")

    assert plan.rows == [] and plan.needs_household and not plan.can_set_buffer


# -- buffer setting ------------------------------------------------------------------


@pytest.mark.django_db
def test_buffer_change_is_audited_and_unchanged_value_is_not():
    owner = make_person("owner")
    household = make_household(owner)

    set_savings_buffer(owner.user, 12_345)
    set_savings_buffer(owner.user, 12_345)
    set_savings_buffer(owner.user, None)
    with pytest.raises(ValidationError):
        set_savings_buffer(owner.user, -1)

    events = AuditEvent.objects.filter(household=household, target_type=AuditEvent.TargetType.SETTING)
    assert [event.changed_fields for event in events] == [["buffer"], ["buffer"]]
    household.refresh_from_db()
    assert household.savings_buffer_minor is None


# -- pages ------------------------------------------------------------------------------


def signed_in(person):
    client = Client()
    client.force_login(person.user)
    return client


@pytest.mark.django_db
def test_plan_page_shows_assumptions_and_ignores_bad_query_values():
    owner = make_person("owner")
    make_household(owner)
    monthly_surplus(owner, 300_000, 200_000)
    make_goal(owner, "Laptop", 200_000, priority=1)

    with patch("finance.savings_goal_plan_views.timezone.localdate", return_value=TODAY):
        page = signed_in(owner).get(reverse("savings-goal-plan"), {"scope": "bogus", "horizon": "7"})

    body = page.content.decode()
    assert page.status_code == 200
    assert page.context["plan"].horizon == 12 and page.context["plan"].scope == ""
    for needle in ("Assumptions", "Horizon: the next 12 months", "Safety buffer", "Laptop", "December 2026"):
        assert needle in body


@pytest.mark.django_db
def test_buffer_form_saves_and_rejects_bad_input():
    owner = make_person("owner")
    household = make_household(owner)
    client = signed_in(owner)

    assert client.post(reverse("savings-goal-buffer"), {"buffer": "250.50"}).status_code == 302
    household.refresh_from_db()
    assert household.savings_buffer_minor == 25_050
    client.post(reverse("savings-goal-buffer"), {"buffer": "-3"})
    household.refresh_from_db()
    assert household.savings_buffer_minor == 25_050
    client.post(reverse("savings-goal-buffer"), {"buffer": ""})
    household.refresh_from_db()
    assert household.savings_buffer_minor is None


@pytest.mark.django_db
def test_buffer_form_rejects_an_amount_too_large_to_store_without_an_error_page():
    owner = make_person("owner")
    household = make_household(owner)

    response = signed_in(owner).post(reverse("savings-goal-buffer"), {"buffer": "99999999999999.00"})

    assert response.status_code == 302
    household.refresh_from_db()
    assert household.savings_buffer_minor is None


@pytest.mark.django_db
def test_buffer_form_needs_a_household():
    owner = make_person("owner")
    assert signed_in(owner).post(reverse("savings-goal-buffer"), {"buffer": "5"}).status_code == 404


# -- dependency rules on save ------------------------------------------------------------


def payload(**overrides):
    values = {"scope": "private", "name": "Goal", "target_amount_minor": 10_000, "target_date": None}
    values.update(overrides)
    return values


@pytest.mark.django_db
def test_dependency_cycles_self_and_cross_scope_links_are_rejected():
    owner = make_person("owner")
    household = make_household(owner)
    first = save_savings_goal(owner.user, payload(name="First"))
    second = save_savings_goal(owner.user, payload(name="Second", depends_on=first))
    shared = save_savings_goal(owner.user, payload(name="Shared", scope="household"))

    with pytest.raises(ValidationError):
        save_savings_goal(owner.user, payload(name="First", depends_on=second), goal=first)
    with pytest.raises(ValidationError):
        save_savings_goal(owner.user, payload(name="First", depends_on=first), goal=first)
    with pytest.raises(ValidationError):
        save_savings_goal(owner.user, payload(name="Third", depends_on=shared))
    with pytest.raises(ValidationError):
        save_savings_goal(owner.user, payload(name="Shared two", scope="household", depends_on=first))
    with pytest.raises(ValidationError):
        save_savings_goal(owner.user, payload(name="Second", scope="household"), goal=second)
    assert household.pk == shared.household_id


@pytest.mark.django_db
def test_dependency_on_a_goal_the_editor_cannot_see_is_denied():
    owner = make_person("owner")
    other = make_person("other")
    hidden = make_goal(owner, "Hidden", 10_000)

    with pytest.raises(PermissionDenied):
        save_savings_goal(other.user, payload(name="Mine", depends_on=hidden))


@pytest.mark.django_db
def test_omitted_payload_keys_leave_the_goal_as_it_is():
    owner = make_person("owner")
    savings = make_account(owner, name="Synthetic Savings")
    dependency = make_goal(owner, "Dependency", 10_000)
    goal = save_savings_goal(
        owner.user,
        payload(
            name="Goal",
            priority=3,
            time_sensitive=True,
            depends_on=dependency,
            linked_account=savings,
            target_date=date(2027, 1, 1),
        ),
    )

    save_savings_goal(owner.user, {"scope": "private", "name": "Goal", "target_amount_minor": 20_000}, goal=goal)

    goal.refresh_from_db()
    assert (goal.priority, goal.time_sensitive, goal.depends_on_id, goal.linked_account_id) == (
        3,
        True,
        dependency.pk,
        savings.pk,
    )
    assert goal.target_date == date(2027, 1, 1) and goal.target_amount_minor == 20_000


@pytest.mark.django_db
def test_goal_form_shows_a_dependency_error_and_saves_the_new_fields():
    owner = make_person("owner")
    make_household(owner)
    first = make_goal(owner, "First", 10_000)
    second = make_goal(owner, "Second", 10_000, depends_on=first)
    client = signed_in(owner)
    base = {"name": "First", "target_amount": "100.00", "scope": "private", "priority": "2", "depends_on": second.pk}

    rejected = client.post(reverse("savings-goal-edit", args=[first.pk]), base)
    assert rejected.status_code == 200
    assert "wait on each other" in rejected.content.decode()

    accepted = client.post(
        reverse("savings-goal-edit", args=[second.pk]),
        {**base, "name": "Second", "depends_on": first.pk, "time_sensitive": "on"},
    )
    assert accepted.status_code == 302
    second.refresh_from_db()
    assert (second.priority, second.time_sensitive, second.target_date) == (2, True, None)


@pytest.mark.django_db
def test_goal_list_shows_goals_without_a_date_and_new_badges():
    owner = make_person("owner")
    first = make_goal(owner, "First", 10_000, priority=1, time_sensitive=True)
    make_goal(owner, "Second", 10_000, depends_on=first)

    page = signed_in(owner).get(reverse("savings-goals"))
    body = page.content.decode()

    assert page.status_code == 200
    assert "No target date" in body and "Priority 1" in body and "Time-sensitive" in body
    assert "Buy after First" in body and "None/month" not in body


@pytest.mark.django_db
def test_unknown_scope_and_horizon_are_rejected_for_a_member():
    owner = make_person("owner")
    with pytest.raises(ValueError, match="scope"):
        build_funding_plan(owner.user, today=TODAY, scope="everyone")
    with pytest.raises(ValueError, match="Horizon"):
        build_funding_plan(owner.user, today=TODAY, horizon=5)


@pytest.mark.django_db
def test_plan_page_prefills_a_saved_buffer():
    owner = make_person("owner")
    make_household(owner)
    set_savings_buffer(owner.user, 12_345)

    page = signed_in(owner).get(reverse("savings-goal-plan"))

    assert 'value="123.45"' in page.content.decode()


@pytest.mark.django_db
def test_unarchiving_and_completing_keep_working_with_wishlist_fields():
    owner = make_person("owner")
    goal = make_goal(owner, "Laptop", 10_000, priority=1)
    client = signed_in(owner)

    for name in ("savings-goal-archive", "savings-goal-unarchive", "savings-goal-complete", "savings-goal-reopen"):
        assert client.post(reverse(name, args=[goal.pk])).status_code == 302
    goal.refresh_from_db()
    assert goal.status == "active" and goal.completed_at is None and goal.priority == 1


@pytest.mark.django_db
def test_household_projection_counts_a_bill_once_when_histories_chain_through_a_third_series():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    early = make_confirmed_series(owner, "Synthetic Electric", shared, months=(1, 2, 3, 4))
    middle = make_confirmed_series(member, "Synthetic Electric", shared, months=(4,))
    RecurringSeriesMember.objects.filter(series=middle).delete()
    RecurringSeriesMember.objects.create(
        series=middle, transaction=early.members.order_by("transaction__transaction_date").last().transaction
    )
    late = make_confirmed_series(owner, "Synthetic Electric", shared, months=(7, 8, 9), amount_minor=310_000)
    RecurringSeriesMember.objects.create(
        series=middle, transaction=late.members.order_by("transaction__transaction_date").first().transaction
    )

    for person in (owner, member):
        items = [i for i in visible_projection_inputs(person.user, today=TODAY, scope="household") if i.source == "series"]
        assert len(items) == 1


@pytest.mark.django_db
def test_a_combined_view_of_only_household_accounts_keeps_the_viewers_own_series():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    make_confirmed_series(owner, "Synthetic Electric", shared)
    accounts = Account.objects.visible_to(member.user).filter(scope=Account.Scope.HOUSEHOLD)

    items = visible_projection_inputs(member.user, today=TODAY, accounts=accounts)

    assert [i for i in items if i.source == "series"] == []


@pytest.mark.django_db
def test_household_projection_counts_one_bill_when_members_series_use_different_merchant_keys():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    owner_series = make_confirmed_series(owner, "Synthetic Electric", shared)
    renamed = make_confirmed_series(member, "Synthetic Power Co", shared, same_charges_as=owner_series)
    RecurringSeries.objects.filter(pk=renamed.pk).update(cadence=RecurringSeries.Cadence.QUARTERLY)

    for person in (owner, member):
        items = [i for i in visible_projection_inputs(person.user, today=TODAY, scope="household") if i.source == "series"]
        assert len(items) == 1


@pytest.mark.django_db
def test_calendar_links_another_members_household_bill_to_its_latest_charge():
    from finance.bills_calendar import _item_url

    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    series = make_confirmed_series(owner, "Synthetic Electric", shared)
    latest = series.members.order_by("transaction__transaction_date").last().transaction

    def bill_url(person):
        (row,) = [r for r in calendar_inputs(person.user, today=TODAY, scope="household") if r.name == "Synthetic Electric"]
        return _item_url(row)

    assert bill_url(owner) == f"{reverse('recurring-review')}#series-{series.pk}"
    assert bill_url(member) == reverse("transaction-edit", args=[latest.pk])


@pytest.mark.django_db
def test_a_cancelled_series_still_links_the_histories_it_bridges():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    early = make_confirmed_series(owner, "Synthetic Electric", shared, months=(1, 2, 3, 4))
    late = make_confirmed_series(member, "Synthetic Electric", shared, months=(7, 8, 9), amount_minor=310_000)
    bridge = make_confirmed_series(member, "Synthetic Electric", shared, months=(5,), amount_minor=305_000)
    RecurringSeriesMember.objects.filter(series=bridge).delete()
    RecurringSeriesMember.objects.create(
        series=bridge, transaction=early.members.order_by("transaction__transaction_date").last().transaction
    )
    RecurringSeriesMember.objects.create(
        series=bridge, transaction=late.members.order_by("transaction__transaction_date").first().transaction
    )
    RecurringSeries.objects.filter(pk=bridge.pk).update(cancelled_at=timezone.now())

    for person in (owner, member):
        items = [i for i in visible_projection_inputs(person.user, today=TODAY, scope="household") if i.source == "series"]
        assert len(items) == 1


def link_charges(series, *sources):
    """Attach the first and last charge of each source series to `series`."""
    for source in sources:
        ordered = source.members.order_by("transaction__transaction_date")
        for member in (ordered.first(), ordered.last()):
            RecurringSeriesMember.objects.get_or_create(series=series, transaction=member.transaction)


@pytest.mark.django_db
def test_a_series_touching_a_private_account_never_bridges_household_bills():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    private_account = make_account(owner, name=SECRET_ACCOUNT)
    # Both still charge recently enough to project (#975); only a bridge could merge them.
    first = make_confirmed_series(owner, "Synthetic Insurance", shared, months=(6, 7, 8), amount_minor=40_000)
    second = make_confirmed_series(member, "Synthetic Insurance", shared, months=(7, 8, 9), amount_minor=90_000)
    mixed = make_confirmed_series(owner, "Synthetic Mixed", private_account, months=(5,))
    link_charges(mixed, first, second)
    before = sorted(i.amount_minor for i in visible_projection_inputs(member.user, today=TODAY, scope="household") if i.source == "series")

    assert before == [40_000, 90_000]
    assert before == sorted(
        i.amount_minor for i in visible_projection_inputs(owner.user, today=TODAY, scope="household") if i.source == "series"
    )


@pytest.mark.django_db
def test_a_replacement_reaches_the_whole_bill_through_cancelled_bridges():
    owner, member, household = household_fixture()
    shared = Account.objects.get(name="Synthetic Joint")
    replaced = make_confirmed_series(owner, "Synthetic Electric", shared, months=(1, 2, 3))
    active = make_confirmed_series(member, "Synthetic Electric", shared, months=(7, 8, 9))
    bridge = make_confirmed_series(member, "Synthetic Electric", shared, months=(5,), amount_minor=305_000)
    link_charges(bridge, replaced, active)
    RecurringSeries.objects.filter(pk__in=(replaced.pk, bridge.pk)).update(cancelled_at=timezone.now())
    PlannedItem.objects.create(
        owner=owner, household=household, scope=PlannedItem.Scope.HOUSEHOLD, name="Synthetic Electric plan",
        kind=PlannedItem.Kind.EXPENSE, amount_minor=250_000, start_date=date(2026, 11, 1),
        cadence=PlannedItem.Cadence.MONTHLY, replaces_series=replaced,
    )

    for person in (owner, member):
        names = [i.name for i in visible_projection_inputs(person.user, today=TODAY, scope="household")]
        assert "Synthetic Electric" not in names
        assert "Synthetic Electric plan" in names


@pytest.mark.django_db
def test_single_account_household_view_picks_the_series_with_the_current_price():
    owner, member, household = household_fixture()
    account_a = Account.objects.get(name="Synthetic Joint")
    account_b = make_account(owner, name="Synthetic Joint Two", scope=Account.Scope.HOUSEHOLD, household=household)
    stale = make_confirmed_series(owner, "Synthetic Electric", account_a, months=(7,), amount_minor=300_000)
    current = make_confirmed_series(member, "Synthetic Electric", account_b, months=(9,), amount_minor=350_000)
    RecurringSeriesMember.objects.create(series=current, transaction=stale.members.get().transaction)

    for person in (owner, member):
        items = [
            i for i in visible_projection_inputs(person.user, today=TODAY, account=account_a, scope="household")
            if i.source == "series"
        ]
        assert [i.amount_minor for i in items] == [350_000]


def add_charge(series, account, on, amount_minor, *, number):
    batch = ImportBatch.objects.create(
        account=account, imported_by=series.person, source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256=sha256(f"extra-{series.pk}-{number}".encode()).hexdigest(),
        date_range_start=date(2026, 1, 1), date_range_end=date(2026, 12, 28),
    )
    row = Transaction.objects.create(
        account=account, import_batch=batch, transaction_date=on, amount_minor=-amount_minor,
        description=series.display_name, kind=Transaction.Kind.CASH_FLOW, source_row_number=number,
        fingerprint=sha256(f"extra-txn-{series.pk}-{number}".encode()).hexdigest(),
        original_fields={"Synthetic Amount": str(-amount_minor)},
    )
    RecurringSeriesMember.objects.create(series=series, transaction=row)
    return row


def household_series_inputs(person, **kwargs):
    return [i for i in visible_projection_inputs(person.user, today=TODAY, scope="household", **kwargs) if i.source == "series"]


@pytest.mark.django_db
def test_single_account_view_reaches_the_current_series_through_a_cancelled_bridge():
    owner, member, household = household_fixture()
    account_a = Account.objects.get(name="Synthetic Joint")
    account_b = make_account(owner, name="Synthetic Joint Two", scope=Account.Scope.HOUSEHOLD, household=household)
    old = make_confirmed_series(owner, "Synthetic Electric", account_a, months=(5, 6), amount_minor=40_000)
    current = make_confirmed_series(member, "Synthetic Electric", account_b, months=(8, 9), amount_minor=90_000)
    bridge = make_confirmed_series(member, "Synthetic Electric", account_a, months=(7,), amount_minor=65_000)
    link_charges(bridge, old, current)
    RecurringSeries.objects.filter(pk=bridge.pk).update(cancelled_at=timezone.now())

    for person in (owner, member):
        everything = [i.amount_minor for i in household_series_inputs(person)]
        assert everything == [90_000]
        for account in (account_a, account_b):
            assert [i.amount_minor for i in household_series_inputs(person, account=account)] == everything


@pytest.mark.django_db
def test_single_account_view_takes_the_schedule_from_the_whole_bill():
    owner, member, household = household_fixture()
    account_a = Account.objects.get(name="Synthetic Joint")
    account_b = make_account(owner, name="Synthetic Joint Two", scope=Account.Scope.HOUSEHOLD, household=household)
    series = make_confirmed_series(owner, "Synthetic Electric", account_a, months=(7,), amount_minor=90_000)
    add_charge(series, account_b, date(2026, 9, 29), 90_000, number=20)

    for person in (owner, member):
        whole = [(i.amount_minor, i.start) for i in household_series_inputs(person)]
        assert [(i.amount_minor, i.start) for i in household_series_inputs(person, account=account_a)] == whole
        assert [(i.amount_minor, i.start) for i in household_series_inputs(person, account=account_b)] == whole
        assert whole[0][1].month == 10 and whole[0][1].day == 29


@pytest.mark.django_db
def test_single_account_view_hides_a_bill_with_no_charge_on_that_account():
    owner, member, household = household_fixture()
    account_a = Account.objects.get(name="Synthetic Joint")
    account_b = make_account(owner, name="Synthetic Joint Two", scope=Account.Scope.HOUSEHOLD, household=household)
    make_confirmed_series(owner, "Synthetic Electric", account_a, months=(8, 9))
    make_confirmed_series(owner, "Synthetic Water", account_b, months=(8, 9))

    for person in (owner, member):
        assert [i.name for i in household_series_inputs(person, account=account_a)] == ["Synthetic Electric"]
        assert [i.name for i in household_series_inputs(person, account=account_b)] == ["Synthetic Water"]
        assert [i.name for i in household_series_inputs(person)] == ["Synthetic Electric", "Synthetic Water"]


@pytest.mark.django_db
def test_private_charges_never_shape_a_single_account_household_bill():
    owner, member, household = household_fixture()
    account_a = Account.objects.get(name="Synthetic Joint")
    private_account = make_account(owner, name=SECRET_ACCOUNT)
    series = make_confirmed_series(owner, "Synthetic Electric", account_a, months=(8, 9), amount_minor=90_000)
    add_charge(series, private_account, date(2026, 9, 29), 90_000, number=20)
    alone = make_confirmed_series(owner, "Synthetic Gym", private_account, months=(9,))

    for person in (owner, member):
        assert alone.pk not in [i.source_id for i in household_series_inputs(person, account=account_a)]
        assert [i.name for i in household_series_inputs(person, account=account_a)] == []


@pytest.mark.django_db
def test_a_charge_the_projection_ignores_never_ranks_a_household_series():
    owner, member, household = household_fixture()
    account_a = Account.objects.get(name="Synthetic Joint")
    old = make_confirmed_series(owner, "Synthetic Insurance", account_a, months=(7,), amount_minor=40_000)
    current = make_confirmed_series(member, "Synthetic Insurance", account_a, months=(9,), amount_minor=90_000)
    link_charges(current, old)
    ignored = add_charge(old, account_a, date(2026, 10, 1), 40_000, number=30)
    Transaction.objects.filter(pk=ignored.pk).update(kind=Transaction.Kind.INVESTMENT_ACTIVITY)

    for person in (owner, member):
        assert [i.amount_minor for i in household_series_inputs(person)] == [90_000]
        assert [i.amount_minor for i in household_series_inputs(person, account=account_a)] == [90_000]


@pytest.mark.django_db
def test_default_buffer_never_goes_below_zero_when_a_refund_outweighs_spending():
    # A refund in the buffer window for an earlier purchase makes that window's
    # spending negative; the buffer must not turn into extra money to allocate.
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    purchase = make_transaction(
        owner, account, transaction_date=date(2026, 6, 5), amount_minor=-90_000, description="Synthetic laptop"
    )
    refund = make_transaction(
        owner, account, transaction_date=date(2026, 8, 5), amount_minor=90_000, description="Synthetic laptop return"
    )
    link_refund(owner, refund.pk, purchase.pk)
    monthly_surplus(owner, 300_000, 200_000)
    make_goal(owner, "Bike", 130_000, priority=1)

    plan = build_funding_plan(owner.user, today=TODAY)

    assert plan.buffer_minor == 0
    assert all(month.held_display == "0.00 USD" for month in plan.months)


def test_fill_goals_treats_a_negative_buffer_as_none():
    funded, months = fill_goals([(1, 1_100)], [1_000, 1_000], -100)
    assert months[0].held_minor == 0 and months[0].available_minor == 1_000
    assert funded == {1: 1}


@pytest.mark.django_db
def test_plan_page_shows_amounts_in_the_shared_money_format():
    # #857: remaining, target, buffer, surplus, held and available used to print "2,000.00 USD".
    owner = make_person("owner")
    make_household(owner)
    monthly_surplus(owner, 300_000, 200_000)
    make_goal(owner, "Laptop", 200_000, priority=1)

    with patch("finance.savings_goal_plan_views.timezone.localdate", return_value=TODAY):
        body = signed_in(owner).get(reverse("savings-goal-plan")).content.decode()

    assert "$2,000.00 <span" in body
    assert "of $2,000.00</span>" in body
    assert "Safety buffer: $" in body
    assert '<td class="tabular-nums">$1,000.00</td>' in body
    assert re.search(r"\d USD", body) is None


# -- everyday-spending baseline (#962) ----------------------------------------


def spend(owner, account, on, amount_minor, *, description="Synthetic groceries"):
    return make_transaction(owner, account, transaction_date=on, amount_minor=-amount_minor, description=description)


def card_spending(owner, account, amount_minor, *, months=(7, 8, 9)):
    """Ordinary card purchases on the first of each month, so each month is covered from its start."""
    return [spend(owner, account, date(2026, month, 1), amount_minor) for month in months]


@pytest.mark.django_db
def test_surplus_subtracts_everyday_spending_and_moves_the_funding_date_later():
    owner = make_person("owner")
    make_household(owner)
    set_savings_buffer(owner.user, 0)
    checking = make_account(owner)
    card = make_account(owner, name="Synthetic Card", account_type=Account.Type.CREDIT_CARD)
    plan_item(owner, "Synthetic pay", PlannedItem.Kind.INCOME, 500_000)
    plan_item(owner, "Synthetic rent", PlannedItem.Kind.EXPENSE, 100_000)
    make_confirmed_series(owner, "Synthetic Power", checking, amount_minor=50_000)
    card_spending(owner, card, 60_000)
    make_goal(owner, "Car", 1_050_000, priority=1)

    plan = build_funding_plan(owner.user, today=TODAY)

    # 5,000 in, 1,000 planned, 500 recurring: 3,500 before the baseline. The
    # recurring charges sit in the same months as the card purchases but are
    # already counted, so the baseline is the card spending alone.
    assert [month.surplus_display for month in plan.months][:2] == ["2,900.00 USD", "2,900.00 USD"]
    # 3 x 3,500 = 10,500 funded the goal in January; 3 x 2,900 = 8,700 falls
    # short, so it is funded in February.
    assert month_label(plan.rows[0]) == "2027-02"
    assert plan.everyday_minor == 60_000
    assert plan.everyday_months == [date(2026, 7, 1), date(2026, 8, 1), date(2026, 9, 1)]


@pytest.mark.django_db
def test_charges_of_a_series_a_planned_item_replaces_are_not_counted_twice():
    owner = make_person("owner")
    make_household(owner)
    set_savings_buffer(owner.user, 0)
    checking = make_account(owner)
    rent = make_confirmed_series(owner, "Synthetic Rent", checking, amount_minor=150_000)
    plan_item(owner, "Synthetic pay", PlannedItem.Kind.INCOME, 500_000)
    replacement = plan_item(owner, "New rent", PlannedItem.Kind.EXPENSE, 160_000)
    replacement.replaces_series = rent
    replacement.save()
    card_spending(owner, checking, 40_000)

    plan = build_funding_plan(owner.user, today=TODAY)

    # The old rent charges stand behind the planned item, so only the 400.00 of
    # card spending is everyday: 5,000 - 1,600 - 400 = 3,000.
    assert plan.everyday_minor == 40_000
    assert plan.months[0].surplus_display == "3,000.00 USD"


def make_pair(left, right, kind=TransferPair.Kind.TRANSFER):
    first, second = (left, right) if left.pk < right.pk else (right, left)
    return TransferPair.objects.create(
        leg_a=first, leg_b=second, status=TransferPair.Status.CONFIRMED, kind=kind,
        confidence=TransferPair.Confidence.HIGH, reasons=["synthetic"],
    )


@pytest.mark.django_db
def test_transfers_refunds_and_untracked_rows_stay_out_of_the_baseline():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    card = make_account(owner, name="Synthetic Card", account_type=Account.Type.CREDIT_CARD)
    card_spending(owner, card, 60_000)
    # A card payment between the member's own accounts.
    payment = spend(owner, checking, date(2026, 8, 5), 40_000, description="Synthetic card payment")
    received = make_transaction(
        owner, card, transaction_date=date(2026, 8, 5), amount_minor=40_000, description="Synthetic payment thanks"
    )
    make_pair(payment, received, TransferPair.Kind.CARD_PAYMENT)
    # A transfer to an account the app does not track.
    untracked = spend(owner, checking, date(2026, 8, 6), 70_000, description="Synthetic brokerage transfer")
    Transaction.objects.filter(pk=untracked.pk).update(untracked_transfer=True)
    # A purchase refunded in full nets to nothing.
    jacket = spend(owner, card, date(2026, 8, 7), 25_000, description="Synthetic jacket")
    returned = make_transaction(
        owner, card, transaction_date=date(2026, 8, 20), amount_minor=25_000, description="Synthetic jacket return"
    )
    link_refund(owner, returned.pk, jacket.pk)
    # A refund of a recurring charge leaves with the charge; it must not shrink everyday spending.
    power = make_confirmed_series(owner, "Synthetic Power", checking, amount_minor=50_000)
    credit = make_transaction(
        owner, checking, transaction_date=date(2026, 9, 25), amount_minor=50_000, description="Synthetic power credit"
    )
    link_refund(owner, credit.pk, power.members.order_by("transaction__transaction_date").last().transaction_id)

    plan = build_funding_plan(owner.user, today=TODAY)

    assert plan.everyday_minor == 60_000


@pytest.mark.django_db
def test_baseline_reads_only_the_rows_each_plan_scope_can_see():
    owner, partner = make_person("owner"), make_person("partner")
    household = make_household(owner, partner)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    card_spending(owner, shared, 30_000)
    card_spending(owner, make_account(owner, name="Owner Card"), 60_000)
    card_spending(partner, make_account(partner, name="Partner Card"), 90_000)

    def baseline(person, scope=""):
        return build_funding_plan(person.user, today=TODAY, scope=scope).everyday_minor

    assert baseline(owner) == 90_000
    assert baseline(partner) == 120_000
    assert baseline(owner, SavingsGoal.Scope.PRIVATE) == 60_000
    assert baseline(partner, SavingsGoal.Scope.PRIVATE) == 90_000
    assert baseline(owner, SavingsGoal.Scope.HOUSEHOLD) == baseline(partner, SavingsGoal.Scope.HOUSEHOLD) == 30_000


def history_from(owner, account, start, rows):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="d" * 64,
        date_range_start=start,
        date_range_end=date(2026, 9, 30),
    )
    for index, (on, amount_minor) in enumerate(rows):
        Transaction.objects.create(
            account=account, import_batch=batch, transaction_date=on, amount_minor=-amount_minor,
            description="Synthetic spend", kind=Transaction.Kind.CASH_FLOW, source_row_number=index + 2,
            fingerprint=sha256(f"history-{account.pk}-{index}".encode()).hexdigest(),
            original_fields={"Synthetic Amount": str(-amount_minor)},
        )


@pytest.mark.django_db
def test_baseline_averages_only_the_months_the_imported_history_covers():
    owner = make_person("owner")
    history_from(owner, make_account(owner), date(2026, 8, 1), [(date(2026, 8, 3), 40_000), (date(2026, 9, 3), 80_000)])

    plan = build_funding_plan(owner.user, today=TODAY)

    assert plan.everyday_months == [date(2026, 8, 1), date(2026, 9, 1)]
    assert plan.everyday_minor == 60_000
    assert plan.everyday_months_label == "August to September 2026"


@pytest.mark.django_db
@pytest.mark.parametrize("start", [None, date(2026, 9, 15)], ids=["no-history", "partial-month"])
def test_no_complete_month_says_the_baseline_could_not_be_computed(start):
    owner = make_person("owner")
    make_household(owner)
    monthly_surplus(owner, 300_000, 200_000)
    make_goal(owner, "Laptop", 200_000, priority=1)
    if start is not None:
        history_from(owner, make_account(owner), start, [(date(2026, 9, 20), 90_000)])

    plan = build_funding_plan(owner.user, today=TODAY)
    with patch("finance.savings_goal_plan_views.timezone.localdate", return_value=TODAY):
        body = signed_in(owner).get(reverse("savings-goal-plan")).content.decode()

    assert plan.everyday_minor is None and plan.everyday_months == []
    # Not silently zero: the surplus is left as it was, and the page says the dates may be early.
    assert plan.months[0].surplus_display == "1,000.00 USD"
    note = re.search(r'<p id="plan-everyday-note"[^>]*>(.*?)</p>', body, re.S).group(1)
    assumption = re.search(r'<li id="plan-everyday-assumption">(.*?)</li>', body, re.S).group(1)
    assert "could not be computed" in note and "may be early" in note
    assert "could not be computed" in assumption and "may be early" in assumption


@pytest.mark.django_db
def test_page_shows_the_baseline_amount_and_months_near_the_dates_and_in_the_assumptions():
    owner = make_person("owner")
    make_household(owner)
    monthly_surplus(owner, 300_000, 100_000)
    card_spending(owner, make_account(owner, name="Synthetic Card"), 60_000)
    make_goal(owner, "Laptop", 200_000, priority=1)

    with patch("finance.savings_goal_plan_views.timezone.localdate", return_value=TODAY):
        body = signed_in(owner).get(reverse("savings-goal-plan")).content.decode()

    note = re.search(r'<p id="plan-everyday-note"[^>]*>(.*?)</p>', body, re.S).group(1)
    assumption = re.search(r'<li id="plan-everyday-assumption">(.*?)</li>', body, re.S).group(1)
    assert "Everyday spending: about $600.00 a month, from July to September 2026." in note
    assert "Everyday spending: about $600.00 a month, the average over July to September 2026" in assumption
    assert "not a planned item or a confirmed recurring charge" in assumption
    assert "could not be computed" not in body


@pytest.mark.django_db
def test_plan_accounts_include_the_accounts_behind_the_baseline_whatever_the_buffer():
    owner = make_person("owner")
    make_household(owner)
    set_savings_buffer(owner.user, 0)
    # Checking holds the earliest import, so it alone sets the history start.
    checking = make_account(owner)
    history_from(owner, checking, date(2026, 1, 1), [])
    card = make_account(owner, name="Synthetic Card")
    card_spending(owner, card, 60_000)
    Account.objects.filter(pk=card.pk).update(status=Account.Status.ARCHIVED, archived_at=timezone.now())

    plan = build_funding_plan(owner.user, today=TODAY)

    assert plan.everyday_minor == 60_000
    assert plan.everyday_history_account_id == checking.pk
    assert card.pk in plan_account_ids(owner.user, plan)


@pytest.mark.django_db
def test_every_members_copy_of_a_projected_household_bill_stays_out_of_the_baseline():
    owner, partner = make_person("owner"), make_person("partner")
    household = make_household(owner, partner)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    card_spending(owner, shared, 30_000)
    mine = make_confirmed_series(owner, "Synthetic Water", shared, months=(7, 8), amount_minor=50_000)
    # The partner's copy shares the August charge and holds a September charge of its own.
    theirs = make_confirmed_series(partner, "Synthetic Water", shared, months=(9,), amount_minor=50_000)
    RecurringSeriesMember.objects.create(
        series=theirs, transaction=mine.members.order_by("transaction__transaction_date").last().transaction
    )

    for person in (owner, partner):
        for scope in ("", SavingsGoal.Scope.HOUSEHOLD):
            assert build_funding_plan(person.user, today=TODAY, scope=scope).everyday_minor == 30_000, (person, scope)


def test_months_label_reads_one_month_a_range_and_a_range_across_years():
    assert months_label([]) == ""
    assert months_label([date(2026, 9, 1)]) == "September 2026"
    assert months_label([date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1)]) == "November 2026 to January 2027"
