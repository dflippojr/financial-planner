"""Stale balance flags on Net worth and Accounts by source age (#860). Synthetic data only."""

import re
from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance.models import Account, Alert, BalanceSnapshot, Household, Membership, Person
from finance.net_worth import net_worth_report
from finance.staleness import STALE_AFTER_DAYS, is_stale, stale_count_label

PASSWORD = "Synthetic-passphrase-42!"
SIMPLEFIN = BalanceSnapshot.Source.SIMPLEFIN
MANUAL = BalanceSnapshot.Source.MANUAL
CALCULATED = BalanceSnapshot.Source.CALCULATED
TODAY = date(2026, 12, 28)


def days_ago(days, today=TODAY):
    return today - timedelta(days=days)


# --- the flag itself (criteria 1 and 5) ---


def test_thresholds_are_the_owner_decision():
    assert STALE_AFTER_DAYS == {SIMPLEFIN: 7, MANUAL: 45}


@pytest.mark.parametrize(
    ("source", "age", "stale"),
    [
        (SIMPLEFIN, 0, False),
        (SIMPLEFIN, 7, False),
        (SIMPLEFIN, 8, True),
        (MANUAL, 8, False),
        (MANUAL, 45, False),
        (MANUAL, 46, True),
    ],
)
def test_a_balance_is_stale_only_past_its_source_threshold(source, age, stale):
    assert is_stale(source, days_ago(age), TODAY) is stale


def test_a_future_dated_balance_is_not_stale():
    assert is_stale(SIMPLEFIN, TODAY + timedelta(days=3), TODAY) is False


@pytest.mark.parametrize(
    ("anchor_source", "anchor_age", "stale"),
    [
        (SIMPLEFIN, 7, False),
        (SIMPLEFIN, 8, True),
        (MANUAL, 45, False),
        (MANUAL, 46, True),
    ],
)
def test_a_calculated_balance_follows_its_anchor_not_its_own_date(anchor_source, anchor_age, stale):
    # The calculated row itself is a year old; only the anchor's age and threshold count.
    assert (
        is_stale(
            CALCULATED,
            days_ago(365),
            TODAY,
            anchor_source=anchor_source,
            anchor_date=days_ago(anchor_age),
        )
        is stale
    )


def test_a_calculated_balance_without_an_anchor_is_not_flagged():
    assert is_stale(CALCULATED, days_ago(365), TODAY) is False


def test_note_wording():
    assert stale_count_label(0) == ""
    assert stale_count_label(1) == "Includes 1 stale balance"
    assert stale_count_label(2) == "Includes 2 stale balances"


# --- fixtures ---


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_account(owner, name, *, account_type=Account.Type.CHECKING, household=None):
    scope = Account.Scope.HOUSEHOLD if household else Account.Scope.PRIVATE
    return Account.objects.create(
        name=name,
        account_type=account_type,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED if household else "",
    )


def add_snapshot(account, snapshot_date, source, amount_minor=100_000):
    return BalanceSnapshot.objects.create(
        account=account,
        snapshot_date=snapshot_date,
        amount_minor=amount_minor,
        currency="USD",
        source=source,
    )


def signed_in(person):
    client = Client()
    client.force_login(person.user)
    return client


def report_on(person, today, *, date_from=None, date_to=None, scope=""):
    return net_worth_report(
        person.user,
        date_from=date_from or today.replace(day=1),
        date_to=date_to or today,
        scope=scope,
        today=today,
    )


def stale_names(report):
    return sorted(row.account_name for row in report.periods[-1].accounts if row.is_stale)


# --- net worth report (criteria 1, 3 and 5) ---


@pytest.mark.django_db
def test_net_worth_flags_each_source_at_its_boundary_and_counts_them():
    owner = make_person("owner")
    add_snapshot(make_account(owner, "Feed 7 days"), days_ago(7), SIMPLEFIN)
    add_snapshot(make_account(owner, "Feed 8 days"), days_ago(8), SIMPLEFIN)
    add_snapshot(make_account(owner, "Manual 45 days"), days_ago(45), MANUAL)
    add_snapshot(make_account(owner, "Manual 46 days"), days_ago(46), MANUAL)

    report = report_on(owner, TODAY, date_from=date(2026, 10, 1))

    assert stale_names(report) == ["Feed 8 days", "Manual 46 days"]
    assert report.summary.stale_count == 2
    assert report.summary.stale_note == "Includes 2 stale balances"


@pytest.mark.django_db
def test_net_worth_has_no_note_when_every_balance_is_current():
    owner = make_person("owner")
    add_snapshot(make_account(owner, "Feed"), days_ago(7), SIMPLEFIN)
    add_snapshot(make_account(owner, "Manual"), days_ago(45), MANUAL)

    report = report_on(owner, TODAY, date_from=date(2026, 10, 1))

    assert stale_names(report) == []
    assert report.summary.stale_count == 0
    assert report.summary.stale_note == ""


@pytest.mark.django_db
def test_a_newer_simplefin_balance_replaces_an_old_manual_one():
    owner = make_person("owner")
    account = make_account(owner, "Checking")
    add_snapshot(account, days_ago(200), MANUAL)
    add_snapshot(account, days_ago(2), SIMPLEFIN)

    assert stale_names(report_on(owner, TODAY)) == []


@pytest.mark.django_db
@pytest.mark.parametrize(("anchor_age", "stale"), [(7, False), (8, True)])
def test_a_calculated_net_worth_row_follows_its_simplefin_anchor(anchor_age, stale):
    owner = make_person("owner")
    account = make_account(owner, "Calculated checking")
    # A range ending before the anchor shows the calculated month-end balance.
    add_snapshot(account, date(2026, 10, 31), CALCULATED)
    add_snapshot(account, date(2026, 11, 10), SIMPLEFIN)
    today = date(2026, 11, 10) + timedelta(days=anchor_age)

    report = report_on(owner, today, date_from=date(2026, 10, 1), date_to=date(2026, 10, 31))

    (row,) = report.periods[-1].accounts
    assert row.is_calculated
    assert row.is_stale is stale
    assert report.summary.stale_count == int(stale)


@pytest.mark.django_db
def test_a_calculated_row_uses_the_earliest_real_balance_as_its_anchor():
    owner = make_person("owner")
    account = make_account(owner, "Calculated checking")
    add_snapshot(account, date(2026, 9, 30), CALCULATED)
    add_snapshot(account, date(2026, 10, 5), MANUAL)  # the anchor: 46 days old
    add_snapshot(account, date(2026, 11, 18), SIMPLEFIN)  # newer, but not what it works back from
    today = date(2026, 10, 5) + timedelta(days=46)

    report = report_on(owner, today, date_from=date(2026, 9, 1), date_to=date(2026, 9, 30))

    assert stale_names(report) == ["Calculated checking"]


@pytest.mark.django_db
def test_another_members_private_stale_balance_never_moves_the_household_note():
    owner = make_person("owner")
    member = make_person("member")
    household = Household.objects.create(name="Synthetic Household")
    for person in (owner, member):
        Membership.objects.create(person=person, household=household)
    add_snapshot(make_account(owner, "Shared current", household=household), days_ago(1), SIMPLEFIN)
    add_snapshot(make_account(owner, "Owner private stale"), days_ago(60), MANUAL)

    for scope in ("", "household"):
        report = report_on(member, TODAY, scope=scope)
        assert report.summary.stale_count == 0
        assert "Owner private stale" not in [row.account_name for row in report.periods[-1].accounts]

    assert report_on(owner, TODAY).summary.stale_count == 1


# --- pages (criteria 2, 3 and 4) ---


@pytest.mark.django_db
def test_net_worth_page_shows_badge_and_note_for_a_stale_balance():
    today = timezone.localdate()
    owner = make_person("owner")
    add_snapshot(make_account(owner, "Stale feed"), days_ago(8, today), SIMPLEFIN)
    add_snapshot(make_account(owner, "Current feed"), days_ago(1, today), SIMPLEFIN)

    response = signed_in(owner).get(reverse("net-worth"), {"date_from": days_ago(40, today).isoformat()})

    html = response.content.decode()
    assert response.status_code == 200
    assert "Includes 1 stale balance" in html
    badges = re.findall(r"data-stale-badge>([^<]*)<", html)
    assert badges == [f"Stale · {days_ago(8, today).isoformat()}"]
    panel = html.split('id="net-worth-accounts"', 1)[1]
    stale_item = panel.split("Stale feed", 1)[1].split("</li>", 1)[0]
    assert "data-stale-badge" in stale_item
    current_item = panel.split("Current feed", 1)[1].split("</li>", 1)[0]
    assert "data-stale-badge" not in current_item


@pytest.mark.django_db
def test_net_worth_page_hides_the_note_when_nothing_is_stale():
    today = timezone.localdate()
    owner = make_person("owner")
    add_snapshot(make_account(owner, "Current feed"), days_ago(7, today), SIMPLEFIN)

    response = signed_in(owner).get(reverse("net-worth"), {"date_from": days_ago(40, today).isoformat()})

    html = response.content.decode()
    assert response.status_code == 200
    assert "Current feed" in html
    assert "data-stale-note" not in html
    assert "stale balance" not in html
    assert "data-stale-badge" not in html


def account_row(html, name):
    return html.split(name, 1)[1].split("</tr>", 1)[0]


@pytest.mark.django_db
def test_accounts_page_badges_a_stale_balance_in_both_layouts():
    today = timezone.localdate()
    owner = make_person("owner")
    add_snapshot(make_account(owner, "Old manual savings", account_type=Account.Type.SAVINGS), days_ago(46, today), MANUAL)
    add_snapshot(make_account(owner, "Fresh manual savings", account_type=Account.Type.SAVINGS), days_ago(45, today), MANUAL)

    html = signed_in(owner).get(reverse("account-list")).content.decode()

    stale_row = account_row(html, "Old manual savings")
    # One badge on the phone summary line and one in the desktop balance column.
    assert stale_row.count(f"data-stale-badge>Stale · {days_ago(46, today).isoformat()}<") == 2
    assert "data-stale-badge" not in account_row(html, "Fresh manual savings")


@pytest.mark.django_db
def test_accounts_page_follows_the_anchor_of_a_calculated_latest_balance():
    today = timezone.localdate()
    owner = make_person("owner")
    stale = make_account(owner, "Calc with stale anchor")
    fresh = make_account(owner, "Calc with fresh anchor")
    # Saved calculated rows lie before their anchor, so this synthetic latest calculated row
    # only exercises the anchor lookup; the badge must follow the anchor, not the row date.
    add_snapshot(stale, days_ago(9, today), SIMPLEFIN)
    add_snapshot(stale, days_ago(1, today), CALCULATED)
    add_snapshot(fresh, days_ago(3, today), SIMPLEFIN)
    add_snapshot(fresh, days_ago(1, today), CALCULATED)

    html = signed_in(owner).get(reverse("account-list")).content.decode()

    assert "data-stale-badge" in account_row(html, "Calc with stale anchor")
    assert "data-stale-badge" not in account_row(html, "Calc with fresh anchor")


@pytest.mark.django_db
def test_accounts_page_does_not_flag_an_archived_account():
    today = timezone.localdate()
    owner = make_person("owner")
    account = make_account(owner, "Archived savings", account_type=Account.Type.SAVINGS)
    add_snapshot(account, days_ago(200, today), MANUAL)
    Account.objects.filter(pk=account.pk).update(archived_at=timezone.now(), status=Account.Status.ARCHIVED)

    html = signed_in(owner).get(reverse("account-list")).content.decode()

    assert "Archived savings" in html
    assert "data-stale-badge" not in html


@pytest.mark.django_db
def test_a_stale_balance_raises_no_alert_or_email():
    today = timezone.localdate()
    owner = make_person("owner")
    add_snapshot(make_account(owner, "Stale feed"), days_ago(30, today), SIMPLEFIN)
    client = signed_in(owner)

    assert "data-stale-badge" in client.get(reverse("account-list")).content.decode()
    assert "data-stale-badge" in client.get(reverse("net-worth")).content.decode()

    assert Alert.objects.count() == 0
    assert mail.outbox == []
