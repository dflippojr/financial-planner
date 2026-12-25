"""When recurring detection runs, and what a member can do before it has run (#958).

An answer that changes no charge does not run it, a sync runs it only for new
charges and after its commit, and a sync the daily pass follows leaves it to
that pass. Until it has run, a bill can still hold a charge SimpleFIN has
replaced; a member's choice made then must last. All data is synthetic.
"""

import logging
import re
from datetime import UTC, date, datetime
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import connection as database
from django.test import Client
from django.urls import reverse

from finance import recurring_services, simplefin_services
from finance.models import (
    Alert,
    RecurringExclusion,
    RecurringSeries,
    RecurringSeriesMember,
    SimpleFinConnection,
    Transaction,
)
from finance.recurring_services import (
    add_recurring_members,
    cancel_recurring_series,
    confirm_recurring_series,
    dismiss_recurring_series,
    keep_cancelled_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
)
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row, simplefin_payload
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction

NAME = "SYN GYM"
pytestmark = pytest.mark.django_db


@pytest.fixture
def detections(monkeypatch):
    """One entry per detection run: whether a transaction was open."""
    runs = []
    real = recurring_services.detect_recurring_series_with_skips

    def counting(rows):
        runs.append(database.in_atomic_block)
        return real(rows)

    monkeypatch.setattr(recurring_services, "detect_recurring_series_with_skips", counting)
    return runs


# Answers on the Recurring page ----------------------------------------------


class Page:
    """The Recurring page of a member with bills of every kind the detection treats differently."""

    def __init__(self):
        self.owner = make_person("owner")
        make_household(self.owner)
        account = make_account(self.owner)
        add_monthly_charges(self.owner, account, description="Synthetic Stream", count=6)
        make_transaction(
            self.owner, account, transaction_date=date(2026, 7, 15), amount_minor=-1899, description="Synthetic Stream"
        )
        # The same merchant with another amount, and a merchant with a skipped month.
        add_monthly_charges(
            self.owner, account, description="Synthetic Stream", amount_minor=-9900, start=date(2026, 1, 3), count=5
        )
        for month in (1, 2, 3, 5, 6, 7):
            make_transaction(
                self.owner, account, transaction_date=date(2026, month, 9), amount_minor=-4200, description="Synthetic Gap"
            )
        self.client = Client()
        self.client.force_login(self.owner.user)
        self.html()

    def html(self):
        content = self.client.get(reverse("recurring-review")).content.decode()
        return re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "", content)

    def series(self, name, amount_minor):
        return RecurringSeries.objects.get(person=self.owner, display_name=name, typical_amount_minor=-amount_minor)

    def post(self, action, series, **fields):
        response = self.client.post(
            reverse("recurring-review"), {"action": action, "series_id": series.pk, **fields}, follow=True
        )
        assert response.status_code == 200


BILLS = [("Synthetic Stream", 1599), ("Synthetic Stream", 9900), ("Synthetic Gap", 4200)]
ANSWERS = {
    "confirm": {},
    "dismiss": {},
    "cancel": {},
    "undo_cancel": {},
    "confirm_resume": {},
    "set_kind": {"kind": "subscription"},
    "dismiss_price": {},
}


@pytest.mark.parametrize("bill", BILLS, ids=lambda bill: f"{bill[0]} {bill[1]}")
@pytest.mark.parametrize("action", ANSWERS)
def test_an_answer_that_changes_no_charge_runs_no_detection_and_shows_the_same_page(action, bill, detections):
    page = Page()
    series = page.series(*bill)
    if action not in ("confirm", "dismiss"):
        confirm_recurring_series(page.owner, series.pk)
    if action in ("undo_cancel", "confirm_resume"):
        cancel_recurring_series(page.owner, series.pk)
    page.html()
    detections.clear()

    page.post(action, series, **ANSWERS[action])

    assert detections == []
    # The page a full refresh would have shown, as it did after every action before #958.
    shown = page.html()
    refresh_recurring_series(page.owner)
    assert page.html() == shown


def test_an_action_that_changes_charges_still_runs_detection(detections):
    page = Page()
    stream, other = page.series("Synthetic Stream", 1599), page.series("Synthetic Stream", 9900)
    charge = stream.members.first().transaction_id
    for action, fields in (
        ("remove", {"transaction_id": charge}),
        ("add", {"transaction_id": charge}),
        ("merge", {"target_id": other.pk}),
    ):
        detections.clear()
        page.post(action, stream, **fields)
        assert len(detections) == 1, action


def test_keeping_a_bill_cancelled_still_runs_detection(detections):
    page = Page()
    gap = page.series("Synthetic Gap", 4200)
    confirm_recurring_series(page.owner, gap.pk)
    cancel_recurring_series(page.owner, gap.pk)
    # Cancelled in June, so July's charge came later.
    RecurringSeries.objects.filter(pk=gap.pk).update(cancelled_at=datetime(2026, 6, 20, 12, tzinfo=UTC))
    detections.clear()

    page.post("keep_cancelled", gap)

    assert len(detections) == 1
    assert len(charges(gap)) == 5


# Syncs ----------------------------------------------------------------------


def gym(month):
    return Row(date(2026, month, 5), -4000, NAME, "", "")


def items(*months):
    return [(f"m{month}", gym(month)) for month in months]


class Card:
    """A synced card with file charges from July to October, all provisional, that form one suggestion."""

    def __init__(self, owner=None, household=None):
        self.owner = owner or ledger.make_member()
        self.account = ledger.make_account(self.owner, "credit_card", household=household)
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 7, 1))
        ledger.import_rows(self.owner, self.account, APPLE_CARD, [gym(month) for month in (7, 8, 9, 10)])
        refresh_recurring_series(self.owner)

    def sync(self, *months):
        return ledger.sync(self.owner, self.connection, items(*months))

    def sync_without_refresh(self, *months):
        """A sync whose refresh after the commit fails."""
        with patch("finance.recurring_services.refresh_recurring_series", side_effect=RuntimeError("synthetic")):
            return self.sync(*months)

    def ids(self):
        rows = Transaction.objects.filter(account=self.account, status="active").order_by("transaction_date")
        return list(rows.values_list("pk", flat=True))


def charges(series):
    rows = RecurringSeriesMember.objects.filter(series=series).order_by("transaction__transaction_date")
    return list(rows.values_list("transaction_id", flat=True))


def only_series(person):
    return RecurringSeries.objects.get(person=person)


def test_a_sync_with_nothing_new_runs_no_detection(detections):
    card = Card()
    card.sync(10)
    detections.clear()

    card.sync(10)

    assert detections == []


@pytest.mark.django_db(transaction=True)
def test_a_sync_with_a_new_charge_updates_the_bills_after_its_commit(detections):
    card = Card()
    detections.clear()

    card.sync(11)

    assert detections == [False]
    assert charges(only_series(card.owner)) == card.ids()
    assert len(card.ids()) == 5


def test_a_fix_check_with_a_new_charge_updates_the_bills():
    """It skips the 15-minute wait as a scheduled sync does, but no daily pass follows it."""
    card = Card()
    with patch.object(simplefin_services, "fetch_accounts", return_value=simplefin_payload(items(11))):
        simplefin_services.sync_connection(card.owner, card.connection.pk, ignore_rate_limit=True, scheduled=False)
    assert charges(only_series(card.owner)) == card.ids()


def test_a_failed_refresh_keeps_the_sync_and_the_next_page_view_catches_up(caplog):
    card = Card()
    client = Client()
    client.force_login(card.owner.user)
    SimpleFinConnection.objects.filter(pk=card.connection.pk).update(last_sync_at=None)
    secret = "synthetic merchant detail"

    with (
        caplog.at_level(logging.ERROR),
        patch.object(simplefin_services, "fetch_accounts", return_value=simplefin_payload(items(11))),
        patch("finance.recurring_services.refresh_recurring_series", side_effect=RuntimeError(secret)),
    ):
        page = client.post(reverse("simplefin-sync"), follow=True)

    assert [str(message) for message in page.context["messages"]] == ["Synced 1 new transaction(s)."]
    assert len(card.ids()) == 5
    assert "RuntimeError" in caplog.text
    assert secret not in caplog.text
    assert len(charges(only_series(card.owner))) == 4
    client.get(reverse("recurring-review"))
    assert charges(only_series(card.owner)) == card.ids()


def daily_run(*months):
    with patch.object(simplefin_services, "fetch_accounts", return_value=simplefin_payload(items(*months))):
        call_command("sync_simplefin")


def test_the_daily_run_detects_once_per_member_and_a_later_sync_detects_again(detections):
    people = [ledger.make_member(), ledger.make_member("partner")]
    household = ledger.make_household(*people)
    cards = [Card(person, household) for person in people]
    for person in people:
        refresh_recurring_series(person)
    detections.clear()

    daily_run(11)

    assert len(detections) == 2
    held = {frozenset(charges(series)) for series in RecurringSeries.objects.filter(person=people[0])}
    assert set().union(*held) == {*cards[0].ids(), *cards[1].ids()}

    detections.clear()
    cards[0].sync(12)
    assert len(detections) == 1
    assert cards[0].ids()[-1] in set(
        RecurringSeriesMember.objects.filter(series__person=people[0]).values_list("transaction_id", flat=True)
    )


def test_the_daily_run_alerts_once_about_a_shared_bill_whose_charges_were_all_replaced():
    people = [ledger.make_member(), ledger.make_member("partner")]
    household = ledger.make_household(*people)
    cards = [Card(person, household) for person in people]
    RecurringSeries.objects.all().delete()
    # Only the first card's charges form a bill, which both members confirmed.
    Transaction.objects.filter(account=cards[1].account).update(untracked_transfer=True)
    for person in people:
        refresh_recurring_series(person)
        confirm_recurring_series(person, only_series(person).pk)

    daily_run(7, 8, 9, 10)

    raised = Alert.objects.filter(kind=Alert.Kind.RECURRING_MISSED).values_list("recipient_id", flat=True)
    assert sorted(raised) == sorted(person.pk for person in people)


def test_the_daily_run_updates_the_bills_of_a_deactivated_owner():
    card = Card()
    card.owner.user.is_active = False
    card.owner.user.save(update_fields=("is_active",))

    daily_run(11)

    assert charges(only_series(card.owner)) == card.ids()


# Between a sync's commit and the refresh -------------------------------------


@pytest.fixture(params=["owner", "partner"])
def replaced(request):
    """(member, card) after a sync replaced October's charge and nobody's bills were refreshed yet."""
    owner, partner = ledger.make_member(), ledger.make_member("partner")
    card = Card(owner, ledger.make_household(owner, partner))
    refresh_recurring_series(partner)
    return {"owner": owner, "partner": partner}[request.param], card


def test_a_dismissal_covers_the_replacement(replaced):
    member, card = replaced
    bill = only_series(member)
    card.sync_without_refresh(10)

    dismiss_recurring_series(member, bill.pk)
    refresh_recurring_series(member)

    assert only_series(member).status == "dismissed"
    assert charges(bill) == card.ids()


def test_removing_the_replaced_charge_is_refused(replaced):
    member, card = replaced
    bill = only_series(member)
    october = card.ids()[-1]
    card.sync_without_refresh(10)

    with pytest.raises(PermissionDenied):
        remove_recurring_member(member, bill.pk, october)

    assert not RecurringExclusion.objects.exists()
    refresh_recurring_series(member)
    assert charges(bill) == card.ids()


def test_keeping_a_bill_cancelled_removes_the_replacement(replaced):
    member, card = replaced
    bill = only_series(member)
    confirm_recurring_series(member, bill.pk)
    cancel_recurring_series(member, bill.pk)
    RecurringSeries.objects.filter(pk=bill.pk).update(cancelled_at=datetime(2026, 9, 20, 12, tzinfo=UTC))
    card.sync_without_refresh(10)

    keep_cancelled_recurring_series(member, bill.pk)
    refresh_recurring_series(member)

    assert charges(bill) == card.ids()[:3]


@pytest.mark.parametrize("change", ["remove", "add", "merge"])
def test_changing_a_bill_keeps_its_replaced_charges(replaced, change):
    member, card = replaced
    bill = only_series(member)
    others = [
        make_transaction(member, card.account, transaction_date=day, amount_minor=-4000, description="Other").pk
        for day in (date(2026, 5, 5), date(2026, 6, 5))
    ]
    # Every charge but July's is replaced, so the bill would be left with one.
    card.sync_without_refresh(8, 9, 10)
    july, *rest = card.ids()[2:]

    if change == "remove":
        remove_recurring_member(member, bill.pk, july)
        expected = rest
    elif change == "add":
        add_recurring_members(member, bill.pk, others)
        expected = [*others, july, *rest]
    else:
        target = recurring_services.create_manual_series(member, "Other", "monthly", others)
        merge_recurring_series(member, bill.pk, target.pk)
        bill, expected = target, [*others, july, *rest]

    assert charges(bill) == expected
