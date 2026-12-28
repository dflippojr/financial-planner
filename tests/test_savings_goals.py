from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance import savings_goal_views
from finance.lifecycle_services import leave_household
from finance.models import Account, BalanceSnapshot, Household, Membership, Person, SavingsGoal
from finance.savings_goal_services import (
    goal_progress,
    months_left,
    save_savings_goal,
    set_savings_goal_archived,
    set_savings_goal_completed,
)

PASSWORD = "Synthetic-passphrase-42!"
SECRET_ACCOUNT = "Owner Secret Vault"


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_household(*people, name="Synthetic Household"):
    household = Household.objects.create(name=name)
    for person in people:
        Membership.objects.create(person=person, household=household)
    return household


def make_account(
    owner, *, name="Synthetic Savings", scope=Account.Scope.PRIVATE, household=None, account_type=Account.Type.SAVINGS
):
    return Account.objects.create(
        name=name,
        account_type=account_type,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else "",
    )


def add_snapshot(account, snapshot_date, amount_minor, source=BalanceSnapshot.Source.MANUAL):
    return BalanceSnapshot.objects.create(
        account=account,
        snapshot_date=snapshot_date,
        amount_minor=amount_minor,
        currency="USD",
        source=source,
    )


def make_goal(owner, *, name="Vacation", target_amount_minor=100_000, target_date=date(2026, 12, 31), **kwargs):
    return SavingsGoal.objects.create(
        owner=owner,
        name=name,
        target_amount_minor=target_amount_minor,
        target_date=target_date,
        **kwargs,
    )


def signed_in(person):
    client = Client()
    client.force_login(person.user)
    return client


# -- months_left, the issue owner's pinned formula --


def test_months_left_worked_examples():
    today = date(2026, 10, 2)
    assert months_left(today, date(2026, 12, 15)) == 3
    assert months_left(today, date(2026, 12, 1)) == 2
    assert months_left(today, date(2026, 10, 31)) == 1


def test_months_left_is_at_least_one_when_target_is_today():
    today = date(2026, 10, 2)
    assert months_left(today, today) == 1


# -- progress math --


@pytest.mark.django_db
def test_progress_uses_linked_account_latest_snapshot():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    add_snapshot(account, date(2026, 1, 1), 40_000)
    add_snapshot(account, date(2026, 2, 1), 60_000)
    goal = make_goal(owner, target_amount_minor=100_000, linked_account=account)

    progress = goal_progress(owner.user, goal, today=date(2026, 2, 15))

    assert progress.source == "snapshot"
    assert progress.current_amount_minor == 60_000
    assert progress.as_of == date(2026, 2, 1)
    assert progress.percent == 60
    assert progress.remaining_minor == 40_000


@pytest.mark.django_db
def test_progress_falls_back_to_manual_when_no_linked_account():
    owner = make_person("owner")
    make_household(owner)
    goal = make_goal(
        owner,
        target_amount_minor=100_000,
        manual_amount_minor=25_000,
        manual_amount_date=date(2026, 1, 15),
    )

    progress = goal_progress(owner.user, goal, today=date(2026, 2, 1))

    assert progress.source == "manual"
    assert progress.current_amount_minor == 25_000
    assert progress.as_of == date(2026, 1, 15)


@pytest.mark.django_db
def test_progress_falls_back_to_manual_when_linked_account_has_no_snapshot():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    goal = make_goal(
        owner,
        target_amount_minor=100_000,
        linked_account=account,
        manual_amount_minor=10_000,
        manual_amount_date=date(2026, 1, 1),
    )

    progress = goal_progress(owner.user, goal, today=date(2026, 2, 1))

    assert progress.source == "manual"
    assert progress.current_amount_minor == 10_000


@pytest.mark.django_db
def test_monthly_amount_needed_rounds_up_to_the_cent():
    owner = make_person("owner")
    make_household(owner)
    goal = make_goal(
        owner,
        target_amount_minor=100_000,
        target_date=date(2026, 12, 15),
        manual_amount_minor=1_000,
        manual_amount_date=date(2026, 10, 1),
    )

    progress = goal_progress(owner.user, goal, today=date(2026, 10, 2))

    # remaining = 99000 cents over 3 months = 33000.0 exactly -> no rounding needed, check a case that does round up
    assert progress.monthly_needed_minor == 33_000

    goal.manual_amount_minor = 1
    goal.save()
    progress = goal_progress(owner.user, goal, today=date(2026, 10, 2))
    assert progress.monthly_needed_minor == 33_333  # 99999 / 3 = 33333.0 exactly
    goal.manual_amount_minor = 0
    goal.manual_amount_date = date(2026, 10, 1)
    goal.save()
    progress = goal_progress(owner.user, goal, today=date(2026, 10, 2))
    assert progress.monthly_needed_minor == 33_334  # 100000 / 3 = 33333.33 -> rounds up to the cent


@pytest.mark.django_db
def test_goal_shown_as_past_due_when_target_date_has_passed():
    owner = make_person("owner")
    make_household(owner)
    goal = make_goal(
        owner,
        target_amount_minor=100_000,
        target_date=date(2026, 1, 1),
        manual_amount_minor=10_000,
        manual_amount_date=date(2025, 12, 1),
    )

    progress = goal_progress(owner.user, goal, today=date(2026, 2, 1))

    assert progress.past_due is True
    assert progress.reached is False
    assert progress.monthly_needed_minor is None


@pytest.mark.django_db
def test_reached_takes_precedence_over_past_due():
    owner = make_person("owner")
    make_household(owner)
    goal = make_goal(
        owner,
        target_amount_minor=100_000,
        target_date=date(2026, 1, 1),
        manual_amount_minor=150_000,
        manual_amount_date=date(2025, 12, 1),
    )

    progress = goal_progress(owner.user, goal, today=date(2026, 2, 1))

    assert progress.reached is True
    assert progress.past_due is False
    assert progress.monthly_needed_minor is None
    assert progress.remaining_minor == 0


# -- access --


@pytest.mark.django_db
def test_household_goal_visible_to_current_members_only():
    owner = make_person("owner")
    member = make_person("member")
    former_member = make_person("former")
    household = make_household(owner, member)
    membership = Membership.objects.create(person=former_member, household=household)
    membership.ended_at = timezone.now()
    membership.save()
    goal = make_goal(owner, scope=SavingsGoal.Scope.HOUSEHOLD, household=household)

    assert SavingsGoal.objects.visible_to(owner.user).filter(pk=goal.pk).exists()
    assert SavingsGoal.objects.visible_to(member.user).filter(pk=goal.pk).exists()
    assert not SavingsGoal.objects.visible_to(former_member.user).filter(pk=goal.pk).exists()


@pytest.mark.django_db
def test_linked_account_that_becomes_private_falls_back_without_leaking():
    owner = make_person("owner")
    viewer = make_person("viewer")
    household = make_household(owner, viewer)
    shared_account = make_account(owner, name=SECRET_ACCOUNT, scope=Account.Scope.HOUSEHOLD, household=household)
    add_snapshot(shared_account, date(2026, 1, 1), 90_000)
    goal = make_goal(
        owner,
        scope=SavingsGoal.Scope.HOUSEHOLD,
        household=household,
        linked_account=shared_account,
        manual_amount_minor=5_000,
        manual_amount_date=date(2025, 12, 1),
    )

    before = goal_progress(viewer.user, goal, today=date(2026, 2, 1))
    assert before.source == "snapshot"
    assert before.current_amount_minor == 90_000

    # The account becomes private to its owner, so the viewer can no longer see it.
    shared_account.scope = Account.Scope.PRIVATE
    shared_account.household = None
    shared_account.share_mode = ""
    shared_account.save()

    after = goal_progress(viewer.user, goal, today=date(2026, 2, 1))
    assert after.source == "manual"
    assert after.current_amount_minor == 5_000
    assert after.linked_account is None

    owner_view = goal_progress(owner.user, goal, today=date(2026, 2, 1))
    assert owner_view.source == "snapshot"
    assert owner_view.current_amount_minor == 90_000


# -- save/edit/complete/archive permissions --


@pytest.mark.django_db
def test_non_owner_cannot_edit_a_private_goal():
    owner = make_person("owner")
    other = make_person("other")
    make_household(owner)
    make_household(other, name="Other Household")
    goal = make_goal(owner)
    payload = {
        "scope": SavingsGoal.Scope.PRIVATE,
        "name": "Hijacked",
        "target_amount_minor": 1,
        "target_date": date(2026, 1, 1),
        "linked_account": None,
        "manual_amount_minor": None,
        "manual_amount_date": None,
    }

    with pytest.raises(PermissionDenied):
        save_savings_goal(other.user, payload, goal=goal)


@pytest.mark.django_db
def test_household_member_can_edit_and_complete_a_household_goal():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    goal = make_goal(owner, scope=SavingsGoal.Scope.HOUSEHOLD, household=household)

    save_savings_goal(
        member.user,
        {
            "scope": SavingsGoal.Scope.HOUSEHOLD,
            "name": "Renamed by member",
            "target_amount_minor": 50_000,
            "target_date": date(2026, 6, 1),
            "linked_account": None,
            "manual_amount_minor": None,
            "manual_amount_date": None,
        },
        goal=goal,
    )
    goal.refresh_from_db()
    assert goal.name == "Renamed by member"

    set_savings_goal_completed(member.user, goal, True)
    goal.refresh_from_db()
    assert goal.completed_at is not None

    set_savings_goal_archived(member.user, goal, True)
    goal.refresh_from_db()
    assert goal.status == SavingsGoal.Status.ARCHIVED
    assert goal.archived_at is not None


@pytest.mark.django_db
def test_cannot_link_an_account_the_actor_cannot_see():
    owner = make_person("owner")
    other = make_person("other")
    make_household(owner)
    make_household(other, name="Other Household")
    other_private_account = make_account(other, name="Other Private")
    payload = {
        "scope": SavingsGoal.Scope.PRIVATE,
        "name": "Bad link",
        "target_amount_minor": 1_000,
        "target_date": date(2026, 1, 1),
        "linked_account": other_private_account,
        "manual_amount_minor": None,
        "manual_amount_date": None,
    }

    with pytest.raises(PermissionDenied):
        save_savings_goal(owner.user, payload)


# -- view-level smoke tests --


@pytest.mark.django_db
def test_goals_page_shows_only_visible_goals_and_supports_actions():
    owner = make_person("owner")
    outsider = make_person("outsider")
    make_household(owner)
    make_household(outsider, name="Other Household")
    goal = make_goal(owner, name=SECRET_ACCOUNT)

    owner_client = signed_in(owner)
    outsider_client = signed_in(outsider)

    owner_page = owner_client.get(reverse("savings-goals"))
    outsider_page = outsider_client.get(reverse("savings-goals"))
    assert SECRET_ACCOUNT in owner_page.content.decode()
    assert SECRET_ACCOUNT not in outsider_page.content.decode()

    complete = owner_client.post(reverse("savings-goal-complete", args=[goal.pk]))
    assert complete.status_code == 302
    goal.refresh_from_db()
    assert goal.completed_at is not None

    missing = outsider_client.post(reverse("savings-goal-complete", args=[goal.pk]))
    assert missing.status_code == 404


@pytest.mark.django_db
def test_add_goal_via_the_page():
    owner = make_person("owner")
    make_household(owner)
    client = signed_in(owner)

    response = client.post(
        reverse("savings-goals"),
        {
            "name": "Emergency fund",
            "target_amount": "500.00",
            "target_date": "2026-12-31",
            "scope": "private",
            "linked_account": "",
            "manual_amount": "100.00",
            "manual_amount_date": "2026-01-01",
        },
    )
    assert response.status_code == 302
    goal = SavingsGoal.objects.get(name="Emergency fund")
    assert goal.target_amount_minor == 50_000
    assert goal.manual_amount_minor == 10_000


@pytest.mark.django_db
def test_progress_prefers_simplefin_over_manual_on_the_same_day():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    add_snapshot(account, date(2026, 2, 1), 60_000, source=BalanceSnapshot.Source.SIMPLEFIN)
    # Entered by hand later the same day; Accounts and Net worth still use SimpleFIN.
    add_snapshot(account, date(2026, 2, 1), 10_000)
    goal = make_goal(owner, target_amount_minor=100_000, linked_account=account)

    progress = goal_progress(owner.user, goal, today=date(2026, 2, 15))

    assert progress.current_amount_minor == 60_000


# Manual liability snapshots store the amount owed as positive; SimpleFIN keeps
# the protocol sign, owed negative. Both mean 5,000.00 owed.
OWED_5000 = [
    pytest.param(BalanceSnapshot.Source.MANUAL, 500_000, id="manual"),
    pytest.param(BalanceSnapshot.Source.SIMPLEFIN, -500_000, id="simplefin"),
]
LIABILITY_TYPES = [pytest.param(Account.Type.CREDIT_CARD, id="card"), pytest.param(Account.Type.LOAN, id="loan")]


@pytest.mark.django_db
@pytest.mark.parametrize("account_type", LIABILITY_TYPES)
@pytest.mark.parametrize(("source", "stored_minor"), OWED_5000)
def test_a_debt_is_never_counted_as_money_saved(account_type, source, stored_minor):
    owner = make_person("owner")
    make_household(owner)
    debt = make_account(owner, name="Synthetic Debt", account_type=account_type)
    add_snapshot(debt, date(2026, 8, 31), stored_minor, source=source)
    goal = make_goal(owner, target_amount_minor=100_000, linked_account=debt)

    progress = goal_progress(owner.user, goal, today=date(2026, 9, 1))

    assert progress.current_amount_minor == -500_000
    assert progress.current_amount_display == "-5,000.00 USD"
    assert not progress.reached
    assert progress.percent == 0
    assert progress.remaining_minor == 600_000


@pytest.mark.django_db
@pytest.mark.parametrize("account_type", LIABILITY_TYPES)
@pytest.mark.parametrize(("source", "stored_minor"), OWED_5000)
def test_a_household_goal_on_a_shared_debt_counts_it_as_owed(account_type, source, stored_minor):
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    debt = make_account(
        owner, name="Synthetic Joint Debt", scope=Account.Scope.HOUSEHOLD, household=household,
        account_type=account_type,
    )
    add_snapshot(debt, date(2026, 8, 31), stored_minor, source=source)
    goal = make_goal(
        owner, target_amount_minor=100_000, linked_account=debt, scope=SavingsGoal.Scope.HOUSEHOLD,
        household=household,
    )

    for person in (owner, member):
        progress = goal_progress(person.user, goal, today=date(2026, 9, 1), household_only=True)
        assert progress.source == "snapshot"
        assert progress.current_amount_minor == -500_000
        assert not progress.reached


@pytest.mark.django_db
def test_goals_page_shows_a_debt_as_owed_and_not_reached():
    owner = make_person("owner")
    make_household(owner)
    card = make_account(owner, name="Synthetic Card", account_type=Account.Type.CREDIT_CARD)
    add_snapshot(card, timezone.localdate(), 500_000)
    make_goal(owner, name="Card goal", target_amount_minor=100_000, target_date=None, linked_account=card)

    page = signed_in(owner).get(reverse("savings-goals")).content.decode()

    assert "−$5,000.00" in page
    assert "0% complete" in page
    assert "$6,000.00 remaining" in page
    assert "Reached" not in page


@pytest.mark.django_db
@pytest.mark.parametrize(
    "account_type", [Account.Type.CHECKING, Account.Type.SAVINGS, Account.Type.INVESTMENT]
)
@pytest.mark.parametrize("source", [BalanceSnapshot.Source.MANUAL, BalanceSnapshot.Source.SIMPLEFIN])
@pytest.mark.parametrize("stored_minor", [120_000, -30_000])
def test_an_asset_goal_shows_the_snapshot_balance_unchanged(account_type, source, stored_minor):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner, account_type=account_type)
    add_snapshot(account, date(2026, 8, 31), stored_minor, source=source)
    goal = make_goal(owner, target_amount_minor=100_000, linked_account=account)

    progress = goal_progress(owner.user, goal, today=date(2026, 9, 1))

    assert progress.current_amount_minor == stored_minor
    assert progress.reached is (stored_minor >= 100_000)


@pytest.mark.django_db
def test_a_member_edit_keeps_the_owners_private_linked_account():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    private = make_account(owner, name="Owner Private Savings")
    goal = make_goal(
        owner, scope=SavingsGoal.Scope.HOUSEHOLD, household=household, linked_account=private,
    )

    response = signed_in(member).post(
        reverse("savings-goal-edit", args=[goal.pk]),
        {
            "name": "Vacation renamed",
            "target_amount": "1000.00",
            "target_date": "2026-12-31",
            "scope": "household",
            "linked_account": "",
            "manual_amount": "",
            "manual_amount_date": "",
        },
    )

    assert response.status_code == 302
    goal.refresh_from_db()
    assert goal.name == "Vacation renamed"
    assert goal.linked_account_id == private.pk


@pytest.mark.django_db
@pytest.mark.parametrize("current_minor,percent", [(996_000, 99), (999_999, 99), (1_000_000, 100), (1_200_000, 100)])
def test_percent_reads_100_only_once_the_goal_is_reached(current_minor, percent):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    add_snapshot(account, date(2026, 2, 1), current_minor)
    goal = make_goal(owner, target_amount_minor=1_000_000, linked_account=account)

    progress = goal_progress(owner.user, goal, today=date(2026, 2, 15))

    assert progress.percent == percent


# -- #853: service validation errors re-render the form; past-due cards show what is left --

SERVICE_ERROR = "Synthetic service check failed."


def _goal_post(name="Service checked goal"):
    return {
        "name": name,
        "target_amount": "500.00",
        "target_date": "2026-12-31",
        "scope": "private",
        "linked_account": "",
        "manual_amount": "",
        "manual_amount_date": "",
    }


def _raise(exc):
    def raiser(*args, **kwargs):
        raise exc

    return raiser


@pytest.mark.django_db
def test_add_goal_service_validation_error_rerenders_the_form(monkeypatch):
    owner = make_person("owner")
    make_household(owner)
    monkeypatch.setattr("finance.savings_goal_views.save_savings_goal", _raise(ValidationError(SERVICE_ERROR)))

    response = signed_in(owner).post(reverse("savings-goals"), _goal_post())

    assert response.status_code == 200
    assert SERVICE_ERROR in response.content.decode()
    assert not SavingsGoal.objects.filter(name="Service checked goal").exists()


@pytest.mark.django_db
def test_edit_goal_service_validation_error_rerenders_the_form(monkeypatch):
    owner = make_person("owner")
    make_household(owner)
    goal = make_goal(owner, name="Original name", target_amount_minor=100_000)
    monkeypatch.setattr("finance.savings_goal_views.save_savings_goal", _raise(ValidationError(SERVICE_ERROR)))

    response = signed_in(owner).post(reverse("savings-goal-edit", args=[goal.pk]), _goal_post("Renamed"))

    assert response.status_code == 200
    assert SERVICE_ERROR in response.content.decode()
    goal.refresh_from_db()
    assert goal.name == "Original name"
    assert goal.target_amount_minor == 100_000


@pytest.mark.django_db
def test_edit_goal_service_error_after_save_rolls_back_and_rerenders(monkeypatch):
    # The real save path: the service writes the goal, then fails inside its transaction.
    owner = make_person("owner")
    make_household(owner)
    goal = make_goal(owner, name="Original name", target_amount_minor=100_000)
    monkeypatch.setattr("finance.savings_goal_services.record", _raise(ValidationError(SERVICE_ERROR)))

    response = signed_in(owner).post(reverse("savings-goal-edit", args=[goal.pk]), _goal_post("Renamed"))

    assert response.status_code == 200
    assert SERVICE_ERROR in response.content.decode()
    goal.refresh_from_db()
    assert goal.name == "Original name"
    assert goal.target_amount_minor == 100_000


@pytest.mark.django_db
@pytest.mark.parametrize("view", ["savings-goals", "savings-goal-edit"])
def test_service_permission_denied_still_returns_404(monkeypatch, view):
    owner = make_person("owner")
    make_household(owner)
    goal = make_goal(owner, name="Original name")
    monkeypatch.setattr("finance.savings_goal_views.save_savings_goal", _raise(PermissionDenied("denied")))
    url = reverse(view, args=[goal.pk]) if view == "savings-goal-edit" else reverse(view)

    response = signed_in(owner).post(url, _goal_post())

    assert response.status_code == 404


@pytest.mark.django_db
def test_another_members_private_goal_edit_still_returns_404():
    owner = make_person("owner")
    other = make_person("other")
    make_household(owner, other)
    goal = make_goal(owner, name="Owner private goal")
    client = signed_in(other)

    assert client.get(reverse("savings-goal-edit", args=[goal.pk])).status_code == 404
    assert client.post(reverse("savings-goal-edit", args=[goal.pk]), _goal_post("Hijacked")).status_code == 404
    goal.refresh_from_db()
    assert goal.name == "Owner private goal"


@pytest.mark.django_db
def test_past_due_goal_card_shows_remaining_without_a_monthly_amount():
    owner = make_person("owner")
    make_household(owner)
    make_goal(
        owner,
        name="Overdue goal",
        target_amount_minor=100_000,
        target_date=date(2020, 1, 1),
        manual_amount_minor=10_000,
        manual_amount_date=date(2019, 12, 1),
    )

    html = signed_in(owner).get(reverse("savings-goals")).content.decode()

    assert "Past due" in html
    assert "$900.00 remaining" in html
    assert "/month" not in html


@pytest.mark.django_db
def test_completed_past_due_goal_card_is_unchanged():
    owner = make_person("owner")
    make_household(owner)
    make_goal(
        owner,
        name="Closed goal",
        target_amount_minor=100_000,
        target_date=date(2020, 1, 1),
        manual_amount_minor=10_000,
        manual_amount_date=date(2019, 12, 1),
        completed_at=timezone.now(),
    )

    html = signed_in(owner).get(reverse("savings-goals")).content.decode()

    assert "Complete" in html
    assert "remaining" not in html


# -- a save starts from the goal as it is stored --


def _household_goal(**kwargs):
    ann, ben = make_person("ann"), make_person("ben")
    household = make_household(ann, ben)
    goal = make_goal(ben, name="Synthetic Trip", scope=SavingsGoal.Scope.HOUSEHOLD, household=household, **kwargs)
    return ann, ben, goal


@pytest.mark.django_db
@pytest.mark.parametrize("change", [set_savings_goal_completed, set_savings_goal_archived])
def test_edit_starts_from_the_stored_status(change):
    ann, ben, goal = _household_goal()
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    change(ben, goal, True)
    closed = SavingsGoal.objects.get(pk=goal.pk)
    save_savings_goal(ann, {"scope": "household", "name": "Synthetic Trip 2"}, goal=earlier)
    goal.refresh_from_db()
    assert goal.name == "Synthetic Trip 2"
    assert (goal.status, goal.archived_at, goal.completed_at) == (
        closed.status, closed.archived_at, closed.completed_at
    )
    assert goal.completed_at is not None or goal.status == SavingsGoal.Status.ARCHIVED


@pytest.mark.django_db
def test_edit_starts_from_the_stored_goal():
    ann, ben, goal = _household_goal()
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    save_savings_goal(ben, {"scope": "private"}, goal=goal)
    with pytest.raises(PermissionDenied):
        save_savings_goal(ann, {"scope": "household", "name": "Synthetic Trip 2"}, goal=earlier)
    goal.refresh_from_db()
    assert (goal.scope, goal.household_id, goal.name) == ("private", None, "Synthetic Trip")


@pytest.mark.django_db
@pytest.mark.parametrize("change", [set_savings_goal_completed, set_savings_goal_archived])
def test_status_change_starts_from_the_stored_goal(change):
    ann, ben, goal = _household_goal()
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    save_savings_goal(ben, {"scope": "private"}, goal=goal)
    with pytest.raises(PermissionDenied):
        change(ann, earlier, True)
    goal.refresh_from_db()
    assert goal.completed_at is None and goal.status == SavingsGoal.Status.ACTIVE


@pytest.mark.django_db
def test_edit_writes_only_what_it_changed():
    ann, ben, goal = _household_goal()
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    shown = {"scope": "household", "name": goal.name, "target_amount_minor": goal.target_amount_minor,
             "target_date": goal.target_date, "manual_amount_minor": None, "manual_amount_date": None}
    save_savings_goal(ben, {**shown, "target_amount_minor": 250_000, "manual_amount_minor": 9_000,
                            "manual_amount_date": date(2026, 2, 1)}, goal=goal)
    save_savings_goal(ann, {**shown, "name": "Synthetic Trip 2"}, goal=earlier)
    goal.refresh_from_db()
    assert (goal.name, goal.target_amount_minor) == ("Synthetic Trip 2", 250_000)
    assert (goal.manual_amount_minor, goal.manual_amount_date) == (9_000, date(2026, 2, 1))


@pytest.mark.django_db
def test_edit_of_a_goal_that_no_longer_exists_saves_nothing():
    _ann, ben, goal = _household_goal()
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    goal.delete()
    with pytest.raises(PermissionDenied):
        save_savings_goal(ben, {"scope": "household", "name": "Synthetic Trip 2"}, goal=earlier)
    assert not SavingsGoal.objects.exists()


def _before_the_save(monkeypatch, change):
    """Run `change` after the edit page has read the goal and before it saves."""
    save = savings_goal_views.save_savings_goal

    def change_then_save(*args, **kwargs):
        change()
        return save(*args, **kwargs)

    monkeypatch.setattr(savings_goal_views, "save_savings_goal", change_then_save)


@pytest.mark.django_db
@pytest.mark.parametrize(("change", "word"), [
    (set_savings_goal_completed, "complete"), (set_savings_goal_archived, "archived"),
])
def test_goals_page_names_the_stored_status_after_an_edit(change, word, monkeypatch):
    ann, ben, goal = _household_goal()
    _before_the_save(monkeypatch, lambda: change(ben, SavingsGoal.objects.get(pk=goal.pk), True))
    response = signed_in(ann).post(
        reverse("savings-goal-edit", args=[goal.pk]),
        {"name": "Synthetic Trip 2", "target_amount": "500", "scope": "household"},
        follow=True,
    )
    assert f"Goal saved. It is still {word}." in response.content.decode()
    goal.refresh_from_db()
    assert goal.name == "Synthetic Trip 2"


@pytest.mark.django_db
@pytest.mark.parametrize("stored", ["household", "private", "deleted"])
def test_edit_checks_the_editor_first(stored, monkeypatch):
    ann, ben, goal = _household_goal()

    def change():
        leave_household(ann.user)
        if stored == "private":
            save_savings_goal(ben, {"scope": "private"}, goal=SavingsGoal.objects.get(pk=goal.pk))
        elif stored == "deleted":
            SavingsGoal.objects.filter(pk=goal.pk).delete()

    _before_the_save(monkeypatch, change)
    response = signed_in(ann).post(
        reverse("savings-goal-edit", args=[goal.pk]),
        {"name": "Synthetic Trip 2", "target_amount": "500", "scope": "household"},
    )
    assert response.status_code == 404
    assert not SavingsGoal.objects.filter(name="Synthetic Trip 2").exists()


@pytest.mark.django_db(transaction=True)
def test_a_waiting_edit_starts_from_the_stored_goal():
    """The second save waits for the first one's locks, then starts from the stored goal."""
    from finance import savings_goal_services
    from tests.lock_races import race_two_transactions

    if connection.vendor != "postgresql":
        pytest.skip("row locks need PostgreSQL")
    ann, ben, goal = _household_goal()
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    errors = race_two_transactions(
        lambda: save_savings_goal(ben, {"scope": "private"}, goal=goal),
        lambda: save_savings_goal(ann, {"scope": "household", "name": "Synthetic Trip 2"}, goal=earlier),
        savings_goal_services, "_apply_payload",
    )
    assert errors["first"] is None
    assert isinstance(errors["competing"], PermissionDenied), errors
    stored = SavingsGoal.objects.get(pk=goal.pk)
    assert (stored.scope, stored.household_id, stored.name) == ("private", None, "Synthetic Trip")


@pytest.mark.django_db
def test_status_changes_lock_the_household_before_the_goal():
    from django.test.utils import CaptureQueriesContext

    if connection.vendor != "postgresql":
        pytest.skip("SQLite emits no FOR UPDATE")
    ann, _ben, goal = _household_goal()
    for change in (set_savings_goal_completed, set_savings_goal_archived):
        for value in (True, False):
            with CaptureQueriesContext(connection) as queries:
                change(ann, goal, value)
            locked = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
            assert len(locked) == 2
            assert 'FROM "finance_membership"' in locked[0] and 'FROM "finance_savingsgoal"' in locked[1]


def _form_values(goal, person, **changes):
    """What the edit page posts for this copy of the goal, with some values changed."""
    account = goal.linked_account
    if account is not None and not Account.objects.visible_to(person).filter(pk=account.pk).exists():
        account = None
    names = ("scope", "name", "target_amount_minor", "target_date", "priority", "depends_on", "time_sensitive",
             "manual_amount_minor", "manual_amount_date", "share_of_account", "funds_planned_item")
    return {name: getattr(goal, name) for name in names} | {"linked_account": account} | changes


@pytest.mark.django_db
@pytest.mark.parametrize("new", [True, False], ids=["new goal", "edit"])
def test_save_reads_the_goal_to_buy_after_as_stored(new):
    ann, _ben, goal = _household_goal()
    first = make_goal(ann, name="Synthetic First", scope="household", household=goal.household)
    earlier = SavingsGoal.objects.get(pk=first.pk)
    save_savings_goal(ann, {"scope": "private"}, goal=first)
    payload = {"scope": "household", "name": "Synthetic Next", "target_amount_minor": 5_000, "depends_on": earlier}
    with pytest.raises(ValidationError):
        save_savings_goal(ann, payload, goal=None if new else goal)
    assert not SavingsGoal.objects.filter(depends_on=first).exists()


@pytest.mark.django_db
def test_save_reads_the_linked_account_as_stored():
    from finance.lifecycle_services import unshare_account

    ann, ben, goal = _household_goal()
    joint = make_account(ann, scope="household", household=goal.household)
    earlier = Account.objects.get(pk=joint.pk)
    unshare_account(ben, joint.pk)
    with pytest.raises(ValidationError):
        save_savings_goal(ann, _form_values(goal, ann, linked_account=earlier, share_of_account=True), goal=goal)
    goal.refresh_from_db()
    assert (goal.linked_account_id, goal.share_of_account) == (None, False)


@pytest.mark.django_db
def test_save_reads_the_funded_planned_item_as_stored():
    from finance.models import PlannedItem
    from tests.test_sinking_funds import make_item

    ann, _ben, goal = _household_goal()
    joint = make_account(ann, scope="household", household=goal.household)
    item = make_item(ann, household=goal.household)
    earlier = PlannedItem.objects.get(pk=item.pk)
    PlannedItem.objects.filter(pk=item.pk).update(scope="private", household=None)
    with pytest.raises(ValidationError):
        save_savings_goal(ann, _form_values(goal, ann, linked_account=joint, share_of_account=True,
                                            funds_planned_item=earlier), goal=goal)
    goal.refresh_from_db()
    assert goal.funds_planned_item_id is None


@pytest.mark.django_db
def test_rename_leaves_the_stored_account_as_it_is():
    ann, ben, goal = _household_goal()
    account = make_account(ben)
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    values = _form_values(earlier, ann, name="Synthetic Trip 2")
    save_savings_goal(ben, _form_values(goal, ben, linked_account=account), goal=goal)
    save_savings_goal(ann, values, goal=earlier)
    goal.refresh_from_db()
    assert (goal.name, goal.linked_account_id) == ("Synthetic Trip 2", account.pk)


@pytest.mark.django_db
def test_rename_leaves_the_stored_fund_as_it_is():
    ann, ben, goal = _household_goal()
    joint = make_account(ben, scope="household", household=goal.household)
    goal.linked_account = make_account(ben, name="Synthetic Other Savings")
    goal.save()
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    values = _form_values(earlier, ann, name="Synthetic Trip 2")
    save_savings_goal(ben, _form_values(goal, ben, linked_account=joint, share_of_account=True), goal=goal)
    save_savings_goal(ann, values, goal=earlier)
    goal.refresh_from_db()
    assert (goal.name, goal.linked_account_id, goal.share_of_account) == ("Synthetic Trip 2", joint.pk, True)


@pytest.mark.django_db
def test_manual_amount_for_a_stored_fund_is_answered_with_a_reason():
    ann, ben, goal = _household_goal()
    joint = make_account(ben, scope="household", household=goal.household)
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    values = _form_values(earlier, ann, manual_amount_minor=9_000, manual_amount_date=date(2026, 2, 1))
    save_savings_goal(ben, _form_values(goal, ben, linked_account=joint, share_of_account=True), goal=goal)
    with pytest.raises(ValidationError, match="A fund's amount comes from what you assign to it"):
        save_savings_goal(ann, values, goal=earlier)
    goal.refresh_from_db()
    assert goal.share_of_account and goal.manual_amount_minor is None


@pytest.mark.django_db
@pytest.mark.parametrize("change", [
    {"manual_amount_date": date(2026, 2, 1)}, {"manual_amount_minor": 9_500},
], ids=["date", "amount"])
def test_rename_leaves_the_stored_manual_amount_and_date_as_they_are(change):
    ann, ben, goal = _household_goal(manual_amount_minor=9_000, manual_amount_date=date(2026, 1, 1))
    earlier = SavingsGoal.objects.get(pk=goal.pk)
    save_savings_goal(ben, _form_values(goal, ben, **change), goal=goal)
    save_savings_goal(ann, _form_values(earlier, ann, name="Synthetic Trip 2"), goal=earlier)
    expected = {"name": "Synthetic Trip 2", "manual_amount_minor": 9_000,
                "manual_amount_date": date(2026, 1, 1)} | change
    assert SavingsGoal.objects.filter(pk=goal.pk).values(*expected).get() == expected


def _shared_fund(**kwargs):
    """A household fund with a target of 500.00 for a planned item of 1,200.00, next due on 2090-03-15."""
    from tests.test_sinking_funds import make_item

    ann, ben, goal = _household_goal(**{"target_amount_minor": 50_000, "target_date": date(2090, 4, 30)} | kwargs)
    goal.linked_account = make_account(ben, scope="household", household=goal.household)
    goal.share_of_account = True
    goal.funds_planned_item = make_item(ben, start=date(2090, 3, 15), household=goal.household)
    goal.save()
    return ann, ben, goal


def _change_the_fund(ben, goal, change):
    """Another member's save of the fund, by the name of the change."""
    from finance.models import PlannedItem
    from tests.test_sinking_funds import make_item

    if change == "account":
        payload = {"linked_account": make_account(ben, name="Synthetic Two", scope="household",
                                                  household=goal.household)}
    elif change == "share":
        payload = {"share_of_account": False}
    elif change == "no item":
        payload = {"funds_planned_item": None}
    else:
        start = date(2020, 6, 1) if change == "ended item" else date(2090, 6, 1)
        cadence = PlannedItem.Cadence.ONE_TIME if change == "ended item" else PlannedItem.Cadence.ANNUAL
        other = make_item(ben, name="Synthetic Tax", amount=70_000, start=start, cadence=cadence,
                          household=goal.household)
        payload = {"funds_planned_item": other}
    save_savings_goal(ben, payload, goal=SavingsGoal.objects.get(pk=goal.pk))
    if change == "private item":
        PlannedItem.objects.filter(pk=other.pk).update(scope="private", household=None)


def _post_fund_edit(ann, goal, **changes):
    target_date = goal.target_date.isoformat() if goal.target_date else ""
    data = {"name": goal.name, "target_amount": "500", "target_date": target_date, "scope": "household",
            "share_of_account": "on" if goal.share_of_account else "", "linked_account": goal.linked_account_id or "",
            "funds_planned_item": goal.funds_planned_item_id or ""}
    return signed_in(ann).post(reverse("savings-goal-edit", args=[goal.pk]), data | changes)


@pytest.mark.django_db
@pytest.mark.parametrize(("change", "blank", "expected"), [
    ("account", "target_amount", (120_000, date(2090, 4, 30))),
    ("account", "target_date", (50_000, date(2090, 3, 15))),
    ("other item", "target_amount", (70_000, date(2090, 4, 30))),
    ("other item", "target_date", (50_000, date(2090, 6, 1))),
    ("ended item", "target_amount", (70_000, date(2090, 4, 30))),
    ("ended item", "target_date", (50_000, None)),
])
def test_blank_takes_the_value_of_the_stored_item(change, blank, expected, monkeypatch):
    ann, ben, goal = _shared_fund()
    _before_the_save(monkeypatch, lambda: _change_the_fund(ben, goal, change))
    assert _post_fund_edit(ann, goal, **{blank: ""}).status_code == 302
    before = (goal.linked_account_id, goal.funds_planned_item_id)
    goal.refresh_from_db()
    assert (goal.target_amount_minor, goal.target_date) == expected
    kept = (goal.linked_account_id == before[0], goal.funds_planned_item_id == before[1])
    assert kept == ((False, True) if change == "account" else (True, False))


@pytest.mark.django_db
@pytest.mark.parametrize(("change", "blank"), [
    ("no item", "target_amount"), ("no item", "target_date"),
    ("share", "target_amount"), ("share", "target_date"),
    ("private item", "target_amount"), ("private item", "target_date"),
])
def test_blank_that_no_stored_item_fills_is_answered_with_a_reason(change, blank, monkeypatch):
    ann, ben, goal = _shared_fund()
    _before_the_save(monkeypatch, lambda: _change_the_fund(ben, goal, change))
    response = _post_fund_edit(ann, goal, name="Synthetic Trip 2", **{blank: ""})
    assert response.status_code == 200
    reason = "Enter a target amount, or choose" if blank == "target_amount" else "Enter a target date, or choose"
    assert reason in response.content.decode()
    goal.refresh_from_db()
    assert (goal.name, goal.target_amount_minor, goal.target_date) == ("Synthetic Trip", 50_000, date(2090, 4, 30))


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["no item", "share"])
def test_rename_of_a_fund_without_a_date_needs_no_item(change, monkeypatch):
    ann, ben, goal = _shared_fund(target_date=None)
    _before_the_save(monkeypatch, lambda: _change_the_fund(ben, goal, change))
    assert _post_fund_edit(ann, goal, name="Synthetic Trip 2").status_code == 302
    goal.refresh_from_db()
    assert (goal.name, goal.target_date, goal.funds_planned_item_id) == ("Synthetic Trip 2", None, None)


@pytest.mark.django_db
def test_blank_date_takes_the_date_of_an_item_linked_meanwhile(monkeypatch):
    ann, ben, goal = _shared_fund()
    goal.funds_planned_item = None
    goal.save()
    _before_the_save(monkeypatch, lambda: _change_the_fund(ben, goal, "other item"))
    assert _post_fund_edit(ann, goal, target_date="").status_code == 302
    goal.refresh_from_db()
    assert goal.target_date == date(2090, 6, 1)


@pytest.mark.django_db
def test_date_cleared_without_the_item_field_stays_clear():
    """A payload that carries no item, as an import's, clears the date of a fund."""
    ann, _ben, goal = _shared_fund()
    save_savings_goal(ann, {"target_date": None}, goal=goal)
    goal.refresh_from_db()
    assert goal.target_date is None


@pytest.mark.django_db
@pytest.mark.parametrize("when", ["before the page", "meanwhile", "meanwhile by a save", "newly chosen"])
def test_blank_date_stays_blank_for_an_item_without_a_next_date(when, monkeypatch):
    from finance.models import PlannedItem
    from finance.planning_services import save_planned_item
    from tests.test_sinking_funds import make_item

    ann, ben, goal = _shared_fund()
    ended = {"start_date": date(2020, 6, 1), "cadence": PlannedItem.Cadence.ONE_TIME}
    item = goal.funds_planned_item
    if when == "before the page":
        PlannedItem.objects.filter(pk=item.pk).update(**ended)
    elif when == "meanwhile":
        _before_the_save(monkeypatch, lambda: PlannedItem.objects.filter(pk=item.pk).update(**ended))
    elif when == "meanwhile by a save":
        stored = PlannedItem.objects.get(pk=item.pk)
        values = {name: getattr(stored, name) for name in ("scope", "name", "kind", "amount_minor")}
        _before_the_save(monkeypatch, lambda: save_planned_item(ben, values | ended, item=stored))
    else:
        item = make_item(ben, name="Synthetic Tax", start=ended["start_date"], cadence=ended["cadence"],
                         household=goal.household)
    response = _post_fund_edit(ann, goal, name="Synthetic Trip 2", target_date="", funds_planned_item=item.pk)
    assert response.status_code == 302
    goal.refresh_from_db()
    assert (goal.name, goal.target_date, goal.funds_planned_item_id) == ("Synthetic Trip 2", None, item.pk)


@pytest.mark.django_db
def test_new_fund_for_an_item_without_a_next_date_has_no_date():
    from finance.models import PlannedItem
    from tests.test_sinking_funds import make_item

    ann, ben, goal = _shared_fund()
    item = make_item(ben, name="Synthetic Tax", amount=70_000, start=date(2020, 6, 1),
                     cadence=PlannedItem.Cadence.ONE_TIME, household=goal.household)
    response = signed_in(ann).post(reverse("savings-goals"), {
        "name": "Synthetic New", "target_amount": "", "target_date": "", "scope": "household",
        "share_of_account": "on", "linked_account": goal.linked_account_id, "funds_planned_item": item.pk})
    assert response.status_code == 302
    new = SavingsGoal.objects.get(name="Synthetic New")
    assert (new.target_amount_minor, new.target_date) == (70_000, None)


def _make_it_a_fund(ben, goal, assigned=0):
    """Another member's save that makes the goal a fund, and money assigned to it."""
    from finance.fund_services import assign_to_fund
    from tests.test_sinking_funds import add_balance

    joint = make_account(ben, scope="household", household=goal.household)
    add_balance(joint, 500_000, on=timezone.localdate())
    save_savings_goal(ben, {"share_of_account": True, "linked_account": joint}, goal=SavingsGoal.objects.get(pk=goal.pk))
    if assigned:
        assign_to_fund(ben, SavingsGoal.objects.get(pk=goal.pk), assigned)


def _stored(goal):
    """Every stored value of the goal and the money assigned to it."""
    from finance.funds import assigned_minor

    return SavingsGoal.objects.filter(pk=goal.pk).values().get(), assigned_minor(goal)


def _remember_after(monkeypatch, goal, change):
    """Run `change` before the save, and return a list that then holds what was stored after it."""
    seen = []

    def change_and_remember():
        change()
        seen.append(_stored(goal))

    _before_the_save(monkeypatch, change_and_remember)
    return seen


@pytest.mark.django_db
@pytest.mark.parametrize("assigned", [0, 40_000])
def test_rename_of_a_goal_that_became_a_fund_leaves_the_fund_alone(assigned, monkeypatch):
    ann, ben, goal = _household_goal(target_amount_minor=50_000)
    seen = _remember_after(monkeypatch, goal, lambda: _make_it_a_fund(ben, goal, assigned))
    assert _post_fund_edit(ann, goal, name="Synthetic Trip 2").status_code == 302
    before, money = seen[0]
    after = _stored(goal)
    assert after == (before | {"name": "Synthetic Trip 2", "updated_at": after[0]["updated_at"]}, money)
    assert after[0]["share_of_account"] and money == assigned


@pytest.mark.django_db
@pytest.mark.parametrize("assigned", [0, 40_000])
@pytest.mark.parametrize(("typed", "reason"), [
    ({"manual_amount": "90", "manual_amount_date": "2026-02-01"}, "comes from what you assign to it"),
    ({"linked_account": "other"}, "This goal became a fund in the meantime"),
], ids=["manual amount", "account"])
def test_edit_that_does_not_fit_a_goal_that_became_a_fund(assigned, typed, reason, monkeypatch):
    ann, ben, goal = _household_goal(target_amount_minor=50_000)
    if "linked_account" in typed:
        typed = {"linked_account": make_account(ann, name="Synthetic Other", scope="household",
                                                household=goal.household).pk}
    seen = _remember_after(monkeypatch, goal, lambda: _make_it_a_fund(ben, goal, assigned))
    response = _post_fund_edit(ann, goal, name="Synthetic Trip 2", **typed)
    assert reason in str(response.context["form"].errors)
    assert "Release this fund" not in response.content.decode()
    assert _stored(goal) == seen[0]


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["linked_account", "funds_planned_item"])
def test_edit_that_does_not_fit_a_goal_that_is_no_fund_any_more(field, monkeypatch):
    from tests.test_sinking_funds import make_item

    ann, ben, goal = _shared_fund()
    other = (make_item(ann, name="Synthetic Tax", household=goal.household) if field == "funds_planned_item"
             else make_account(ann, name="Synthetic Other", scope="household", household=goal.household))
    seen = _remember_after(monkeypatch, goal, lambda: _change_the_fund(ben, goal, "share"))
    response = _post_fund_edit(ann, goal, name="Synthetic Trip 2", **{field: other.pk})
    assert "This goal stopped being a fund in the meantime" in str(response.context["form"].errors)
    assert _stored(goal) == seen[0]


@pytest.mark.django_db
def test_ending_a_fund_that_the_editor_saw_with_money_is_refused():
    from finance.savings_goal_services import FUND_OFF_ERROR

    ann, ben, goal = _household_goal(target_amount_minor=50_000)
    _make_it_a_fund(ben, goal, 40_000)
    seen = SavingsGoal.objects.get(pk=goal.pk)
    before = _stored(goal)
    with pytest.raises(ValidationError) as refused:
        save_savings_goal(ann, _form_values(seen, ann, name="Synthetic Trip 2", share_of_account=False), goal=seen)
    assert refused.value.messages == [FUND_OFF_ERROR]
    assert _stored(goal) == before


@pytest.mark.django_db
@pytest.mark.parametrize("change", [{"scope": "private", "household": None}, {"kind": "income"}, {"enabled": False}],
                         ids=["private", "income", "disabled"])
def test_rename_leaves_an_item_alone_that_changed_meanwhile(change, monkeypatch):
    from finance.models import PlannedItem

    ann, _ben, goal = _shared_fund()
    items = PlannedItem.objects.filter(pk=goal.funds_planned_item_id)
    seen = _remember_after(monkeypatch, goal, lambda: items.update(name="Synthetic Secret", **change))
    response = _post_fund_edit(ann, goal, name="Synthetic Trip 2")
    assert response.status_code == 302
    after = _stored(goal)
    assert after[0] == seen[0][0] | {"name": "Synthetic Trip 2", "updated_at": after[0]["updated_at"]}
    if "scope" in change:
        page = signed_in(ann).get(reverse("savings-goals")).content.decode()
        assert "Synthetic Trip 2" in page and "Synthetic Secret" not in page


@pytest.mark.django_db
@pytest.mark.parametrize(("record", "change"), [
    ("item", {"kind": "income"}),
    ("item", {"scope": "private", "household": None}),
    ("account", {"scope": "private", "household": None, "share_mode": ""}),
    ("goal to buy after", {"scope": "private", "household": None}),
], ids=["item turned into income", "item made private", "account made private", "goal to buy after made private"])
def test_edit_is_refused_when_the_form_no_longer_offers_a_linked_record(record, change, monkeypatch):
    """The other member's change is stored after the page read the goal and before its form is built."""
    from finance.models import AuditEvent, PlannedItem

    ann, ben, goal = _shared_fund()
    before = make_goal(ben, name="Synthetic First", scope="household", household=goal.household)
    records, field = {
        "item": (PlannedItem.objects.filter(pk=goal.funds_planned_item_id), "funds_planned_item"),
        "account": (Account.objects.filter(pk=goal.linked_account_id), "linked_account"),
        "goal to buy after": (SavingsGoal.objects.filter(pk=before.pk), "depends_on"),
    }[record]
    posted = {"depends_on": before.pk} if field == "depends_on" else {}
    build, seen = savings_goal_views._form, []

    def change_then_build(*args, **kwargs):
        records.update(**change)
        seen.append((_stored(goal), AuditEvent.objects.count()))
        return build(*args, **kwargs)

    monkeypatch.setattr(savings_goal_views, "_form", change_then_build)
    response = _post_fund_edit(ann, goal, name="Synthetic Trip 2", **posted)
    assert response.status_code == 200
    assert "Select a valid choice" in str(response.context["form"].errors[field])
    assert [(_stored(goal), AuditEvent.objects.count())] == seen


def _before_the_form(monkeypatch, change):
    """Run `change` after the edit page has read the goal and before it builds its form."""
    build = savings_goal_views._form

    def change_then_build(*args, **kwargs):
        change()
        return build(*args, **kwargs)

    monkeypatch.setattr(savings_goal_views, "_form", change_then_build)


@pytest.mark.django_db
@pytest.mark.parametrize("moment", [_before_the_form, _before_the_save], ids=["before the form", "before the save"])
def test_rename_keeps_a_hidden_account_that_is_shared_meanwhile(moment, monkeypatch):
    from finance.lifecycle_services import share_account

    ann, ben, goal = _household_goal()
    account = make_account(ben)
    SavingsGoal.objects.filter(pk=goal.pk).update(linked_account=account)
    moment(monkeypatch, lambda: share_account(ben.user, account.pk, "lent"))
    response = signed_in(ann).post(reverse("savings-goal-edit", args=[goal.pk]),
                                   {"name": "Synthetic Trip 2", "target_amount": "500", "scope": "household"})
    assert response.status_code == 302
    goal.refresh_from_db()
    assert (goal.name, goal.linked_account_id) == ("Synthetic Trip 2", account.pk)


@pytest.mark.django_db
@pytest.mark.parametrize("moment", [_before_the_form, _before_the_save], ids=["before the form", "before the save"])
@pytest.mark.parametrize("hidden", ["private", "income"])
def test_rename_keeps_an_item_that_the_form_offers_again_meanwhile(hidden, moment, monkeypatch):
    from finance.models import AuditEvent, PlannedItem

    ann, _ben, goal = _shared_fund()
    items = PlannedItem.objects.filter(pk=goal.funds_planned_item_id)
    items.update(**{"scope": "private", "household": None} if hidden == "private" else {"kind": "income"})
    moment(monkeypatch, lambda: items.update(scope="household", household=goal.household, kind="expense"))
    assert _post_fund_edit(ann, goal, name="Synthetic Trip 2", funds_planned_item="").status_code == 302
    item = goal.funds_planned_item_id
    goal.refresh_from_db()
    assert (goal.name, goal.funds_planned_item_id) == ("Synthetic Trip 2", item)
    assert AuditEvent.objects.latest("pk").changed_fields == ["name"]


@pytest.mark.django_db
def test_rename_keeps_an_item_that_the_form_does_not_offer():
    from finance.models import PlannedItem

    ann, _ben, goal = _shared_fund()
    item = goal.funds_planned_item_id
    PlannedItem.objects.filter(pk=item).update(name="Synthetic Wages", kind="income")
    client = signed_in(ann)
    assert "Synthetic Wages" not in client.get(reverse("savings-goal-edit", args=[goal.pk])).content.decode()
    assert _post_fund_edit(ann, goal, name="Synthetic Trip 2", funds_planned_item="").status_code == 302
    goal.refresh_from_db()
    assert (goal.name, goal.funds_planned_item_id) == ("Synthetic Trip 2", item)


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["linked_account", "funds_planned_item"])
def test_removed_link_is_removed_when_the_record_is_made_private_meanwhile(field, monkeypatch):
    ann, _ben, goal = _shared_fund()
    if field == "linked_account":
        SavingsGoal.objects.filter(pk=goal.pk).update(share_of_account=False, funds_planned_item=None)
        goal.refresh_from_db()
    record = getattr(goal, field)
    change = {"scope": "private", "household": None} | ({"share_mode": ""} if field == "linked_account" else {})
    _before_the_save(monkeypatch, lambda: type(record).objects.filter(pk=record.pk).update(**change))
    assert _post_fund_edit(ann, goal, **{field: ""}).status_code == 302
    goal.refresh_from_db()
    assert getattr(goal, field) is None


@pytest.mark.django_db
@pytest.mark.parametrize("moment", [_before_the_form, _before_the_save], ids=["before the form", "before the save"])
def test_rename_gives_no_date_from_an_item_that_was_hidden(moment, monkeypatch):
    from finance.models import PlannedItem

    ann, _ben, goal = _shared_fund(target_date=None)
    items = PlannedItem.objects.filter(pk=goal.funds_planned_item_id)
    items.update(scope="private", household=None)
    moment(monkeypatch, lambda: items.update(scope="household", household=goal.household))
    assert _post_fund_edit(ann, goal, name="Synthetic Trip 2", funds_planned_item="").status_code == 302
    goal.refresh_from_db()
    assert (goal.name, goal.target_date) == ("Synthetic Trip 2", None)
