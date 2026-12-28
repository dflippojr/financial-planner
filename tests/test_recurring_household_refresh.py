"""A sync brings every household member's bills up to date, so an answer reaches the other copies too (#1084). All data is synthetic."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse

from finance import recurring_services
from finance.alert_services import refresh_all_recurring_series
from finance.lifecycle_services import leave_household
from finance.models import (
    Alert,
    PlannedItem,
    RecurringPriceAcknowledgement,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
)
from finance.planning_services import hidden_item_links, save_planned_item
from finance.recurring_services import (
    cancel_recurring_series,
    confirm_recurring_series,
    confirm_resume_recurring_series,
    dismiss_price_change,
    refresh_recurring_series,
    set_recurring_series_kind,
    undo_cancel_recurring_series,
)
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row
from tests.sync_races import run_during_sync

pytestmark = pytest.mark.django_db

HELD = 4  # The charges the file holds, July to October 2026.
OWNER, PARTNER = 0, 1
by_either = pytest.mark.parametrize("by", [OWNER, PARTNER], ids=["owner", "partner"])


def gym(index, amount=-4000, *, name="SYN GYM", day=5):
    """A charge in the month with this number, counted from July 2026."""
    return Row(date(2026 + (6 + index) // 12, (6 + index) % 12 + 1, day), amount, name, "", "")


def pool(index, day=5):
    return gym(index, name="SYN POOL", day=day)


BILL = [gym(index) for index in range(HELD)]


class Home:
    """Members with a joint card that the first one syncs, who all confirmed every bill that the file holds."""

    def __init__(self, rows=BILL, members=2):
        self.people = [ledger.make_member(f"member{index}") for index in range(members)]
        self.household = ledger.make_household(*self.people)
        self.card = ledger.make_account(self.people[OWNER], "credit_card", household=self.household)
        self.connection = ledger.link_simplefin(self.people[OWNER], self.card, date(2026, 7, 1))
        ledger.import_rows(self.people[OWNER], self.card, APPLE_CARD, list(rows))
        self.confirm()

    def confirm(self):
        for person in self.people:
            refresh_recurring_series(person)
            for series in RecurringSeries.objects.filter(person=person, status=RecurringSeries.Status.SUGGESTED):
                confirm_recurring_series(person, series.pk)

    def sync(self, rows=BILL):
        """SimpleFIN sends these charges; those that the file holds too replace the file's."""
        ledger.sync(self.people[OWNER], self.connection, [(f"s{index}", row) for index, row in enumerate(rows)])

    def refresh(self):
        for person in self.people:
            refresh_recurring_series(person)

    def bill(self, who, name="SYN GYM"):
        return RecurringSeries.objects.get(person=self.people[who], display_name=name, is_active=True)

    def cancelled(self, name="SYN GYM"):
        return [self.bill(who, name).cancelled_at is not None for who in range(len(self.people))]

    def held(self, person):
        rows = RecurringSeriesMember.objects.filter(series__person=person, series__is_active=True)
        return set(rows.values_list("transaction_id", flat=True))

    def charges(self):
        rows = Transaction.objects.filter(account=self.card, status=Transaction.Status.ACTIVE)
        return set(rows.values_list("pk", flat=True))


# An answer after a sync that replaced the bill's charges ---------------------


@by_either
@pytest.mark.parametrize("first", [0, 1], ids=["every charge", "all but one"])
def test_cancelling_a_shared_bill_cancels_both_copies(first, by):
    home = Home()
    home.sync(BILL[first:])

    cancel_recurring_series(home.people[by], home.bill(by).pk)

    assert home.cancelled() == [True, True]
    home.refresh()
    assert home.cancelled() == [True, True]


@by_either
@pytest.mark.parametrize("resume", [undo_cancel_recurring_series, confirm_resume_recurring_series])
def test_resuming_a_shared_bill_resumes_both_copies(resume, by):
    home = Home()
    cancel_recurring_series(home.people[OWNER], home.bill(OWNER).pk)
    home.sync()
    assert home.cancelled() == [True, True]

    resume(home.people[by], home.bill(by).pk)
    home.refresh()

    assert home.cancelled() == [False, False]


@by_either
def test_the_kind_goes_to_both_copies(by):
    home = Home()
    home.sync()

    set_recurring_series_kind(home.people[by], home.bill(by).pk, RecurringSeries.Kind.SUBSCRIPTION)
    home.refresh()

    assert home.bill(OWNER).kind == home.bill(PARTNER).kind == RecurringSeries.Kind.SUBSCRIPTION


@by_either
def test_dismissing_a_price_change_covers_both_copies(by):
    home = Home([*BILL[:3], gym(3, -4600)])
    home.sync([*BILL[:3], gym(3, -4600)])

    dismiss_price_change(home.people[by], home.bill(by).pk)

    dismissed = RecurringPriceAcknowledgement.objects.filter(person=home.people[by])
    assert set(dismissed.values_list("series_id", flat=True)) == {home.bill(OWNER).pk, home.bill(PARTNER).pk}


@by_either
@pytest.mark.parametrize("undo", [False, True], ids=["cancel", "undo cancel"])
@pytest.mark.parametrize("new", [2, 3, 8])
def test_an_answer_reaches_both_copies_when_the_sync_also_brings_new_charges(new, undo, by):
    home = Home()
    if undo:
        cancel_recurring_series(home.people[OWNER], home.bill(OWNER).pk)
    home.sync([gym(index) for index in range(HELD + new)])

    answer = undo_cancel_recurring_series if undo else cancel_recurring_series
    answer(home.people[by], home.bill(by).pk)
    home.refresh()

    assert home.cancelled() == [not undo, not undo]


@pytest.mark.parametrize("when", ["before the sync", "after the sync"])
@pytest.mark.parametrize("field", ["amount", "date"])
def test_a_corrected_bill_is_cancelled_for_both(field, when):
    home = Home()

    def correct():
        for txn in Transaction.objects.filter(status=Transaction.Status.ACTIVE):
            correct_transaction(home.people[OWNER], txn, {
                "transaction_date": txn.transaction_date.replace(day=7 if field == "date" else 5),
                "amount": Decimal("-41.00") if field == "amount" else Decimal("-40.00"),
                "description": txn.description,
            })
        refresh_recurring_series(home.people[OWNER])

    if when == "before the sync":
        correct()
    home.sync()
    if when == "after the sync":
        correct()

    cancel_recurring_series(home.people[OWNER], home.bill(OWNER).pk)

    assert home.cancelled() == [True, True]


# An answer never reaches another bill ----------------------------------------


def cancel_on_the_page(person, series):
    client = Client()
    client.force_login(person.user)
    assert client.post(reverse("recurring-review"), {"series_id": series.pk, "action": "cancel"}).status_code == 302


@by_either
@pytest.mark.parametrize("order", [1, -1], ids=["file order", "newest first"])
@pytest.mark.parametrize("new", [1, 2, 3, 4, 6])
def test_cancelling_the_40_membership_leaves_the_90_one(new, order, by):
    """Two memberships of one gym on one day; only the 40.00 one has new charges (#1104)."""
    home = Home([*BILL, *(gym(index, -9000) for index in range(HELD))])
    home.sync([*(gym(index) for index in range(HELD + new)), *(gym(index, -9000) for index in range(HELD))][::order])
    forty, ninety = (
        RecurringSeries.objects.filter(is_active=True, typical_amount_minor=amount) for amount in (-4000, -9000)
    )

    cancel_on_the_page(home.people[by], forty.get(person=home.people[by]))

    for refreshed in (False, True):
        if refreshed:
            home.refresh()
        assert [row.cancelled_at is None for row in forty.all()] == [False, False]
        assert [row.cancelled_at is None for row in ninety.all()] == [True, True]


@by_either
@pytest.mark.parametrize("crossed", [range(HELD), [0], [HELD - 1]], ids=["every month", "first", "last"])
def test_a_crosswise_replacement_does_not_link_two_bills(crossed, by):
    """The sync pairs by day and amount, never by name, so it can replace the gym's row with the pool's."""
    home = Home([row(index) for index in range(HELD) for row in (gym, pool)])
    home.sync([row(index) for index in range(HELD) for row in ((pool, gym) if index in crossed else (gym, pool))])

    cancel_recurring_series(home.people[by], home.bill(by).pk)

    for refreshed in (False, True):
        if refreshed:
            home.refresh()
        assert (home.cancelled("SYN GYM"), home.cancelled("SYN POOL")) == ([True, True], [False, False])


@pytest.mark.parametrize("day", [5, 26], ids=["same day", "another day"])
@pytest.mark.parametrize("other", ["amount", "account"])
def test_another_bill_of_the_partner_with_the_same_name_stays(other, day):
    home = Home()
    owner, partner = home.people
    shared, copy = home.bill(OWNER), home.bill(PARTNER)
    # A second membership that only the partner confirmed.
    second = (
        home.card if other == "amount"
        else ledger.make_account(partner, "credit_card", name="Second Card", household=home.household)
    )
    amount = -9000 if other == "amount" else -4000
    ledger.import_rows(partner, second, APPLE_CARD, [gym(index, amount, day=day) for index in range(HELD)])
    refresh_recurring_series(partner)
    own = RecurringSeries.objects.exclude(pk=copy.pk).get(person=partner)
    confirm_recurring_series(partner, own.pk)
    home.sync()

    cancel_recurring_series(owner, shared.pk)

    copy.refresh_from_db()
    own.refresh_from_db()
    assert (copy.cancelled_at is not None, own.cancelled_at is None) == (True, True)


@by_either
@pytest.mark.parametrize("days", [(5, 5), (5, 6), (5, 26)], ids=["same day", "next day", "three weeks apart"])
def test_two_memberships_at_one_price_the_answer_reaches_the_copy_with_the_same_charges(days, by):
    """Nothing tells the two apart but their charges, and after the sync both members' bills hold the same ones."""
    home = Home([gym(index, day=day) for index in range(HELD) for day in days])
    home.sync([gym(index, day=day) for index in range(HELD + 2) for day in days])
    mine = RecurringSeries.objects.filter(person=home.people[by], is_active=True)
    assert mine.count() == 2

    cancel_recurring_series(home.people[by], mine.order_by("pk")[0].pk)

    def bills(person):
        rows = RecurringSeries.objects.filter(person=person, is_active=True)
        return {frozenset(row.members.values_list("transaction_id", flat=True)): bool(row.cancelled_at) for row in rows}

    for refreshed in (False, True):
        if refreshed:
            home.refresh()
        assert bills(home.people[OWNER]) == bills(home.people[PARTNER])
        assert sorted(bills(home.people[by]).values()) == [False, True]


def test_a_former_members_copy_stays():
    home = Home()
    home.sync()
    copy = home.bill(PARTNER)
    leave_household(home.people[PARTNER])

    cancel_recurring_series(home.people[OWNER], home.bill(OWNER).pk)

    assert not RecurringSeries.objects.filter(pk=copy.pk, cancelled_at__isnull=False).exists()


# The refresh itself ----------------------------------------------------------


def test_every_members_bills_are_up_to_date_after_a_sync():
    home = Home(members=4)

    home.sync([gym(index) for index in range(HELD + 2)])

    assert all(home.held(person) == home.charges() for person in home.people)


def test_a_former_member_is_not_refreshed():
    home = Home()
    leave_household(home.people[PARTNER])

    with patch.object(recurring_services, "refresh_recurring_series") as refresh:
        home.sync([gym(index) for index in range(HELD + 1)])

    assert [call.args[0] for call in refresh.call_args_list] == [home.people[OWNER]]


@pytest.mark.parametrize("failing", [0, 1, 2])
def test_a_failing_refresh_stops_neither_the_sync_nor_the_others(failing, caplog):
    home = Home(members=3)
    real, unlucky = recurring_services.refresh_recurring_series, home.people[failing]

    def sometimes(person, **options):
        if person.pk == unlucky.pk:
            raise RuntimeError("synthetic merchant detail")
        return real(person, **options)

    with patch.object(recurring_services, "refresh_recurring_series", sometimes):
        home.sync([gym(index) for index in range(HELD + 2)])

    assert len(home.charges()) == HELD + 2
    assert [home.held(person) == home.charges() for person in home.people] == [who != failing for who in range(3)]
    assert f"member {unlucky.pk} " in caplog.text and "RuntimeError" in caplog.text
    assert "synthetic merchant detail" not in caplog.text
    # Their next page view catches up.
    client = Client()
    client.force_login(unlucky.user)
    client.get(reverse("recurring-review"))
    assert home.held(unlucky) == home.charges()


def test_a_price_alert_comes_once_for_each_member():
    home = Home(members=3)

    home.sync([*(gym(index) for index in range(HELD + 1)), gym(HELD + 1, -4900)])
    refresh_all_recurring_series()

    raised = Alert.objects.filter(kind=Alert.Kind.RECURRING_PRICE).values_list("recipient_id", flat=True)
    assert sorted(raised) == sorted(person.pk for person in home.people)


def test_a_private_bill_of_the_syncing_member_reaches_nobody():
    """The private card's price rises too, so it raises an alert for its owner."""
    home = Home()
    owner, partner = home.people
    private = ledger.make_account(owner, "credit_card", name="Synthetic Private Card")
    hidden = [gym(index, -7700, name="SYN HIDDEN CLUB") for index in range(HELD)]
    ledger.import_rows(owner, private, APPLE_CARD, [*hidden, gym(HELD, -9900, name="SYN HIDDEN CLUB")])
    refresh_recurring_series(owner)
    confirm_recurring_series(owner, home.bill(OWNER, "SYN HIDDEN CLUB").pk)

    home.sync([*(gym(index) for index in range(HELD + 1)), gym(HELD + 1, -4900)])

    assert Alert.objects.filter(recipient=owner, title__contains="HIDDEN").exists()
    assert not Alert.objects.filter(recipient=partner, title__contains="HIDDEN").exists()
    assert not RecurringSeriesMember.objects.filter(series__person=partner, transaction__account=private).exists()
    client = Client()
    client.force_login(partner.user)
    assert "HIDDEN" not in client.get(reverse("recurring-review")).content.decode()


@pytest.mark.django_db(transaction=True)
@by_either
def test_two_members_refresh_at_the_same_moment(by):
    home = Home()
    with patch("finance.simplefin_services._refresh_recurring"):
        home.sync([gym(index) for index in range(HELD + 2)])
    first, second = home.people[by], home.people[1 - by]

    outcomes = run_during_sync(
        lambda: refresh_recurring_series(second),
        lambda: refresh_recurring_series(first),
        module=recurring_services,
        pause_at="_write_detected",
    )

    assert outcomes == {"action": "ok", "sync": "ok"}
    assert all(home.held(person) == home.charges() for person in home.people)
    assert home.bill(OWNER).pk != home.bill(PARTNER).pk


@pytest.mark.django_db(transaction=True)
@by_either
def test_a_member_opens_the_page_while_the_sync_refreshes(by):
    home = Home()

    outcomes = run_during_sync(
        lambda: refresh_recurring_series(home.people[by], only_if_changed=True),
        lambda: home.sync([gym(index) for index in range(HELD + 2)]),
        module=recurring_services,
        pause_at="_write_detected",
    )

    assert outcomes == {"action": "ok", "sync": "ok"}
    assert all(home.held(person) == home.charges() for person in home.people)
    assert home.bill(by).members.count() == HELD + 2


# SimpleFIN's name for the bill is another one --------------------------------


def renamed(index):
    return gym(index, name="FITNESS HOLDINGS LLC")


def test_a_renamed_bill_is_a_suggestion_for_every_member():
    """Nothing says that the new name is the same bill, so each member confirms it anew, as the syncing one always did."""
    home = Home()

    home.sync([renamed(index) for index in range(HELD)])

    for person in home.people:
        client = Client()
        client.force_login(person.user)
        page = client.get(reverse("recurring-review"))
        assert [series.display_name for series in page.context["suggestions"]] == ["FITNESS HOLDINGS LLC"]
        assert page.context["confirmed"] == []


@by_either
def test_a_renamed_bill_keeps_the_charges_from_before_the_link(by):
    """It goes on with them beside the new name, so a member can still answer it, and that reaches both copies."""
    home = Home([gym(-1), *BILL])

    home.sync([renamed(index) for index in range(HELD)])

    for who in (OWNER, PARTNER):
        assert home.bill(who).members.count() == 1
        assert home.bill(who, "FITNESS HOLDINGS LLC").status == RecurringSeries.Status.SUGGESTED
    cancel_recurring_series(home.people[by], home.bill(by).pk)
    home.refresh()
    assert home.cancelled() == [True, True]


@pytest.mark.django_db(transaction=True)
@by_either
def test_an_answer_given_while_the_sync_refreshes_is_never_lost(by):
    """The answer lands between the sync's commit and the refresh, on a row whose charges are already replaced."""
    home = Home()
    bill = home.bill(by)

    outcomes = run_during_sync(
        lambda: cancel_recurring_series(home.people[by], bill.pk),
        lambda: home.sync([renamed(index) for index in range(HELD)]),
        module=recurring_services,
        pause_at="_write_detected",
    )

    assert outcomes["sync"] == "ok"
    cancelled = RecurringSeries.objects.filter(person=home.people[by], cancelled_at__isnull=False, is_active=True)
    if outcomes["action"] == "ok":
        assert [series.display_name for series in cancelled] == ["FITNESS HOLDINGS LLC"]
    else:  # Refused, because the refresh came first: the member is told, and nothing is half done.
        assert outcomes["action"].startswith("PermissionDenied")
        assert not cancelled.exists()


# A planned item that replaces the bill --------------------------------------

LOST = "no longer replaces a bill"
ENDS = [renamed(index) for index in range(HELD)]


def plan_values(series, **changes):
    return {
        "scope": "private", "name": "Synthetic Gym Plan", "kind": "expense", "amount_minor": 4_000,
        "start_date": date(2027, 1, 1), "end_date": None, "cadence": "monthly", "category": None,
        "replaces_series": series,
    } | changes


def visit(person):
    client = Client()
    client.force_login(person.user)
    return client.get(reverse("recurring-review")).content.decode()


@by_either
@pytest.mark.parametrize("sent", [BILL, ENDS], ids=["same name", "renamed"])
def test_a_planned_item_keeps_the_bill_that_the_sync_keeps(sent, by):
    home = Home([gym(-1), *BILL])
    item = save_planned_item(home.people[by], plan_values(home.bill(by)))

    home.sync(sent)

    item.refresh_from_db()
    assert item.replaces_series == home.bill(by)
    assert LOST not in visit(home.people[by])


@by_either
@pytest.mark.parametrize("scope", ["private", "household"])
def test_a_planned_item_loses_the_bill_that_ends_at_the_sync(scope, by):
    """The next visit says so once, to each member who sees the item."""
    home = Home()
    item = save_planned_item(home.people[by], plan_values(home.bill(by), scope=scope))

    home.sync(ENDS)

    item.refresh_from_db()
    assert item.replaces_series_id is None
    for who, person in enumerate(home.people):
        told = scope == "household" or who == by
        assert [LOST in visit(person) for _ in range(2)] == [told, False]


@pytest.mark.django_db(transaction=True)
@by_either
def test_a_planned_item_saved_while_the_sync_ends_its_bill(by):
    """The save read the item with its bill and waits for the refresh: it stores the new name and not the ended bill."""
    home = Home()
    person = home.people[by]
    item = save_planned_item(person, plan_values(home.bill(by)))
    values, hidden = plan_values(home.bill(by), name="Synthetic Renamed"), hidden_item_links(person, item)
    note, refresh_of = recurring_services._note_lost_replacements, SimpleNamespace(person=lambda: None)

    def note_and_stop(member, replaced):
        if member.pk == person.pk:  # The bill is gone and its member's refresh holds its locks.
            refresh_of.person()
        note(member, replaced)

    with patch.object(recurring_services, "_note_lost_replacements", note_and_stop):
        outcomes = run_during_sync(
            lambda: save_planned_item(person, values, item=item, hidden=hidden),
            lambda: home.sync(ENDS),
            module=refresh_of,
            pause_at="person",
        )

    assert outcomes == {"action": "ok", "sync": "ok"}
    stored = PlannedItem.objects.get(pk=item.pk)
    assert (stored.name, stored.replaces_series_id) == ("Synthetic Renamed", None)
    assert LOST in visit(person)


@by_either
def test_a_planned_item_page_opened_before_the_sync_does_not_bring_back_the_ended_bill(by):
    """The form comes back with an error at the bill, and nothing is saved until the member sends it again."""
    home = Home()
    person, bill = home.people[by], home.bill(by)
    item = save_planned_item(person, plan_values(bill))
    client = Client()
    client.force_login(person.user)
    url = reverse("planned-item-edit", args=[item.pk])
    sent = {"name": "Synthetic Renamed", "kind": "expense", "amount": "40", "start_date": "2027-01-01",
            "cadence": "monthly", "scope": "private"}
    home.sync(ENDS)

    page = client.post(url, sent | {"replaces_series": bill.pk})

    assert page.status_code == 200 and list(page.context["form"].errors) == ["replaces_series"]
    item.refresh_from_db()
    assert (item.name, item.replaces_series_id) == ("Synthetic Gym Plan", None)
    assert client.post(url, sent).status_code == 302
    item.refresh_from_db()
    assert (item.name, item.replaces_series_id) == ("Synthetic Renamed", None)
