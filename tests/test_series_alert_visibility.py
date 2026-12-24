"""A recurring series alert stays visible only while every account behind it is (#520). Synthetic data only."""

from datetime import date

import pytest
from django.urls import reverse

from finance.alert_ntfy import fake_transport, send_run_ntfy
from finance.alert_services import alerts_for, raise_alert, settings_for, unread_alert_count
from finance.lifecycle_services import delete_account, leave_household, unshare_account
from finance.models import Account, Alert, RecurringSeries
from finance.recurring_review import raise_recurring_review_alerts, series_accounts
from finance.recurring_services import add_recurring_members, confirm_recurring_series, refresh_recurring_series
from finance.untracked_transfers import mark_untracked_transfer
from tests.test_alerts import signed_in
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

TODAY = date(2026, 7, 20)
TITLE = "Synthetic Streaming changed from 10.00 USD to 12.34 USD"


def household_with_split_series():
    """Six 10.00 charges on a co-owned joint account, then 12.34 on the owner's lent account."""
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    joint = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    lent = make_account(
        owner,
        name="Synthetic Lent",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.LENT,
    )
    series = confirmed_series(owner, joint, "Synthetic Streaming", -1000, lent, -1234)
    return owner, member, joint, lent, series


def confirmed_series(owner, account, description, amount_minor, latest_account, latest_minor):
    """Confirm a monthly series of six charges, then add a seventh at a new price."""
    add_monthly_charges(owner, account, description=description, amount_minor=amount_minor, count=6)
    refresh_recurring_series(owner, today=TODAY)
    series = RecurringSeries.objects.get(person=owner, display_name=description)
    confirm_recurring_series(owner, series.pk)
    make_transaction(
        owner, latest_account, transaction_date=date(2026, 7, 15), amount_minor=latest_minor, description=description
    )
    refresh_recurring_series(owner, today=TODAY)
    Alert.objects.all().delete()
    return RecurringSeries.objects.prefetch_related("members__transaction__account").get(pk=series.pk)


def visible_titles(person):
    return list(alerts_for(person).values_list("title", flat=True))


def test_price_alert_reaches_both_members_while_every_account_is_shared():
    owner, member, _joint, _lent, series = household_with_split_series()

    raise_recurring_review_alerts(owner, [series], today=TODAY)

    assert visible_titles(owner) == [TITLE]
    assert visible_titles(member) == [TITLE]


def test_unsharing_an_account_in_the_series_hides_the_alert_from_the_other_member():
    owner, member, _joint, lent, series = household_with_split_series()
    raise_recurring_review_alerts(owner, [series], today=TODAY)

    unshare_account(owner, lent.pk)

    assert visible_titles(member) == []
    assert unread_alert_count(member) == 0
    page = signed_in(member).get(reverse("alert-list"))
    assert b"12.34" not in page.content
    assert visible_titles(owner) == [TITLE]
    assert unread_alert_count(owner) == 1


def test_missed_charge_alert_is_hidden_the_same_way():
    owner, member, _joint, lent, series = household_with_split_series()
    # Long after the next expected charge, with none seen.
    raise_recurring_review_alerts(owner, [series], today=date(2026, 10, 1))
    missed = Alert.objects.filter(kind=Alert.Kind.RECURRING_MISSED)
    assert sorted(missed.values_list("recipient_id", flat=True)) == sorted([owner.pk, member.pk])

    unshare_account(owner, lent.pk)

    assert not alerts_for(member).filter(kind=Alert.Kind.RECURRING_MISSED).exists()
    assert alerts_for(owner).filter(kind=Alert.Kind.RECURRING_MISSED).count() == 1


def test_alerts_raised_after_the_unshare_go_only_to_the_owner():
    owner, member, _joint, lent, _series = household_with_split_series()
    unshare_account(owner, lent.pk)
    series = RecurringSeries.objects.prefetch_related("members__transaction__account").get(
        person=owner, display_name="Synthetic Streaming"
    )

    raise_recurring_review_alerts(owner, [series], today=TODAY)

    assert list(Alert.objects.values_list("recipient_id", flat=True)) == [owner.pk]


def test_a_member_who_leaves_no_longer_sees_the_series_alert():
    owner, member, _joint, _lent, series = household_with_split_series()
    raise_recurring_review_alerts(owner, [series], today=TODAY)

    leave_household(member)

    assert visible_titles(member) == []
    assert visible_titles(owner) == [TITLE]


def test_another_series_alert_is_unaffected_by_an_unrelated_unshare():
    owner, member, joint, lent, series = household_with_split_series()
    household = joint.household
    other = make_account(owner, name="Synthetic Other Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    gym = confirmed_series(owner, other, "Synthetic Gym", -2000, other, -2400)
    series = RecurringSeries.objects.prefetch_related("members__transaction__account").get(pk=series.pk)
    raise_recurring_review_alerts(owner, [series, gym], today=TODAY)

    unshare_account(owner, lent.pk)

    assert visible_titles(member) == ["Synthetic Gym changed from 20.00 USD to 24.00 USD"]


def test_alert_stays_hidden_after_the_series_drops_the_now_private_charge():
    # The series belongs to the member; its latest charge sits on the owner's lent account.
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    joint = make_account(member, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    lent = make_account(
        owner,
        name="Synthetic Lent",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.LENT,
    )
    series = confirmed_series(member, joint, "Synthetic Streaming", -1000, lent, -1234)
    assert {account.pk for account in series_accounts(series)} == {joint.pk, lent.pk}
    raise_recurring_review_alerts(member, [series], today=TODAY)
    assert visible_titles(member) == [TITLE]

    unshare_account(owner, lent.pk)
    # The member's next refresh drops the charge they can no longer see.
    refresh_recurring_series(member, today=TODAY)
    series = RecurringSeries.objects.get(pk=series.pk)
    assert {account.pk for account in series_accounts(series)} == {joint.pk}

    # A missed-charge alert for the joint-only series may follow; nothing quotes 12.34.
    assert not any("12.34" in title for title in visible_titles(member))
    assert TITLE in visible_titles(owner)


def test_deleting_an_account_removes_the_alerts_that_quote_it():
    owner, member, _joint, lent, series = household_with_split_series()
    raise_recurring_review_alerts(owner, [series], today=TODAY)

    delete_account(owner, lent.pk)

    assert not Alert.objects.filter(kind=Alert.Kind.RECURRING_PRICE).exists()


def test_migration_drops_series_alerts_raised_without_sources_and_the_pass_raises_them_again():
    from importlib import import_module

    from django.apps import apps

    migrate = import_module("finance.migrations.0070_alert_source_accounts").drop_unsourced_series_alerts
    owner, member, joint, lent, series = household_with_split_series()
    raise_recurring_review_alerts(owner, [series], today=TODAY)
    Alert.source_accounts.through.objects.all().delete()  # As before the migration.

    migrate(apps, None)

    assert not Alert.objects.exists()
    raise_recurring_review_alerts(owner, [series], today=TODAY)
    assert visible_titles(member) == [TITLE]
    unshare_account(owner, lent.pk)
    assert visible_titles(member) == []


def test_a_repeat_raise_keeps_the_sources_of_the_original_alert():
    owner, member, joint, lent, _series = household_with_split_series()
    args = ([owner, member], Alert.Kind.RECURRING_PRICE, TITLE, "/recurring/", "recurring-price:synthetic")
    raise_alert(*args, source_accounts=[joint])

    # A later charge on the lent account repeats the same condition.
    assert raise_alert(*args, source_accounts=[joint, lent]) == []

    assert set(Alert.source_accounts.through.objects.values_list("account_id", flat=True)) == {joint.pk}
    unshare_account(owner, lent.pk)
    assert visible_titles(member) == [TITLE]
    delete_account(owner, lent.pk)
    assert visible_titles(owner) == [TITLE]


GYM = "Synthetic Gym"
SHOP = "Synthetic Joint Shop"
# The joint charges' amounts from February to May, and the day each alert is due.
BILL_ALERTS = {
    "missed": ((-777, -777, -777, -777), date(2026, 7, 10), "was expected on"),
    "price": ((-777, -777, -777, -999), date(2026, 5, 21), "changed from"),
}


def bill_with_a_copy_each(joint_minors):
    """A bill both members confirmed, linked by joint charges.

    The builder's copy started on, and is named after, charges of an account
    they lend. The other member's copy holds the joint charges only.
    """
    other, builder = make_person("other"), make_person("builder")
    household = make_household(other, builder)
    joint = make_account(other, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    lent = make_account(
        builder,
        name="Synthetic Lent",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.LENT,
    )
    first = [
        make_transaction(
            builder, lent, transaction_date=date(2026, month, 15), amount_minor=-4321, description=GYM
        )
        for month in (1, 2, 3, 4)
    ]
    refresh_recurring_series(builder, today=date(2026, 4, 16))
    named = RecurringSeries.objects.get(person=builder, display_name=GYM)
    confirm_recurring_series(builder, named.pk)
    shared = [
        make_transaction(
            other, joint, transaction_date=date(2026, month, 20), amount_minor=minor, description=SHOP
        )
        for month, minor in zip((2, 3, 4, 5), joint_minors, strict=True)
    ]
    add_recurring_members(builder, named.pk, [row.pk for row in shared])
    refresh_recurring_series(other, today=date(2026, 5, 20))
    confirm_recurring_series(other, RecurringSeries.objects.get(person=other, display_name=SHOP).pk)
    Alert.objects.all().delete()
    return other, builder, lent, first, shared


def bill_titles(person, text):
    return [title for title in visible_titles(person) if text in title]


@pytest.fixture
def pushed(settings):
    """The push notices sent, as text."""
    settings.NTFY_URL = "https://ntfy.example.invalid"
    settings.NTFY_TOKEN = "tk_synthetic_ntfy_token_0000"
    fake_transport.messages.clear()
    yield lambda: [message["title"] + message["body"] for message in fake_transport.messages]
    fake_transport.messages.clear()


def turn_on_push(person):
    prefs = settings_for(person)
    prefs.ntfy_enabled, prefs.ntfy_topic = True, "synthetic-topic_1"
    prefs.save()


@pytest.mark.parametrize("first_pass", ["builder", "other"])
@pytest.mark.parametrize("kind", list(BILL_ALERTS))
def test_an_alert_follows_the_accounts_of_the_copy_that_names_it(kind, first_pass, pushed):
    joint_minors, today, text = BILL_ALERTS[kind]
    other, builder, lent, first, shared = bill_with_a_copy_each(joint_minors)
    turn_on_push(other)
    # The lent account's charges stop counting; each daily pass refreshes only its own member's copy.
    for row in [*first, shared[0]]:
        mark_untracked_transfer(builder, row.pk)
    for person in (builder, other) if first_pass == "builder" else (other, builder):
        refresh_recurring_series(person, only_if_changed=True, today=today)
    assert bill_titles(other, text)

    unshare_account(builder, lent.pk)

    # Before the next refreshes, and after them.
    assert bill_titles(other, GYM) == []
    for person in (builder, other):
        refresh_recurring_series(person, today=today)
    assert bill_titles(other, GYM) == []
    page = signed_in(other).get(reverse("alert-list"))
    assert GYM.encode() not in page.content
    send_run_ntfy()
    assert [notice for notice in pushed() if GYM in notice] == []
    assert bill_titles(builder, text)


@pytest.mark.parametrize("kind", list(BILL_ALERTS))
def test_an_alert_named_by_a_copy_on_accounts_the_member_still_sees_stays(kind, pushed):
    joint_minors, today, text = BILL_ALERTS[kind]
    other, builder, lent, first, shared = bill_with_a_copy_each(joint_minors)
    turn_on_push(other)
    for row in [*first, shared[0]]:
        mark_untracked_transfer(builder, row.pk)
    # The builder's copy is refreshed first, so it holds and is named after joint charges only.
    refresh_recurring_series(builder, today=today)
    refresh_recurring_series(other, today=today)

    unshare_account(builder, lent.pk)

    assert [title.startswith(SHOP) for title in bill_titles(other, text)] == [True]
    send_run_ntfy()
    # Push notices carry price changes only.
    assert any(SHOP in notice for notice in pushed()) == (kind == "price")


def test_an_alert_named_by_a_copy_on_a_lent_account_shows_while_it_is_shared():
    joint_minors, today, text = BILL_ALERTS["missed"]
    other, builder, lent, first, shared = bill_with_a_copy_each(joint_minors)
    for row in [*first, shared[0]]:
        mark_untracked_transfer(builder, row.pk)

    refresh_recurring_series(other, today=today)

    alert = alerts_for(other).get(title__contains=text)
    assert alert.title.startswith(GYM)
    assert lent in alert.source_accounts.all()
