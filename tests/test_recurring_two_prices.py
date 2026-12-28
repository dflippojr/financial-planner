"""Bills of one merchant at different prices stay apart, and one bill whose price changes stays one (#1104). All data is synthetic."""

from datetime import UTC, date, datetime
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import Client
from django.urls import reverse

from finance import recurring_services
from finance.models import RecurringSeries, RecurringSeriesMember
from finance.recurring_review import is_resumed
from finance.recurring_services import (
    add_recurring_members,
    cancel_recurring_series,
    confirm_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
)
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row
from tests.recurring_chains import chains_taken_side_by_side

pytestmark = pytest.mark.django_db

HELD = 4  # The months that the file holds; the sync replaces them and brings later ones.


def charge(month, dollars, day=5):
    """A charge in the month with this number, counted from January 2025."""
    return Row(date(2025 + month // 12, month % 12 + 1, day), -100 * dollars, "SYN GYM", "", "")


class Home:
    """Two members who both confirmed every membership of one gym, all due on the same day of a joint card."""

    def __init__(self, *prices):
        self.owner, self.partner = ledger.make_member(), ledger.make_member("partner")
        household = ledger.make_household(self.owner, self.partner)
        self.card = ledger.make_account(self.owner, "credit_card", household=household)
        self.connection = ledger.link_simplefin(self.owner, self.card, date(2025, 1, 1))
        self.prices = prices
        ledger.import_rows(self.owner, self.card, APPLE_CARD, [charge(m, price) for price in prices for m in range(HELD)])
        for person in (self.owner, self.partner):
            refresh_recurring_series(person)
            for series in RecurringSeries.objects.filter(person=person, status=RecurringSeries.Status.SUGGESTED):
                confirm_recurring_series(person, series.pk)

    def sync(self, going_on, new, order):
        """SimpleFIN replaces every charge and sends `new` later ones of one membership; both members are refreshed."""
        feed = [charge(m, price) for price in self.prices for m in range(HELD + (new if price == going_on else 0))]
        ledger.sync(self.owner, self.connection, [(f"s{index}", row) for index, row in enumerate(feed[::order])])
        for person in (self.owner, self.partner):
            refresh_recurring_series(person)

    def bills(self, person):
        """{price: (the prices of its charges, whether it is cancelled)} of the member's bills."""
        return {
            series.typical_amount_minor // -100: (
                {minor // -100 for minor in series.members.values_list("transaction__amount_minor", flat=True)},
                series.cancelled_at is not None,
            )
            for series in RecurringSeries.objects.filter(person=person, is_active=True)
        }


@pytest.mark.parametrize("order", [1, -1], ids=["file order", "newest first"])
@pytest.mark.parametrize("new", [1, 2, 3, 4, 6])
@pytest.mark.parametrize(
    ("prices", "going_on"),
    [((40, 90), 40), ((40, 90), 90), ((40, 90, 150), 40), ((40, 90, 150), 90), ((40, 90, 150), 150)],
    ids=["40 of two", "90 of two", "40 of three", "90 of three", "150 of three"],
)
def test_cancelling_one_membership_leaves_the_others(prices, going_on, new, order):
    """Whoever of the two members cancels it: each does so in turn, from the same state."""
    home = Home(*prices)
    home.sync(going_on, new, order)

    for person in (home.owner, home.partner):
        with transaction.atomic():
            row = RecurringSeries.objects.get(person=person, typical_amount_minor=-100 * going_on, is_active=True)
            cancel_recurring_series(person, row.pk)
            for member in (home.owner, home.partner):
                refresh_recurring_series(member)

            for member in (home.owner, home.partner):
                assert home.bills(member) == {price: ({price}, price == going_on) for price in prices}
            transaction.set_rollback(True)


def dollars_of(series):
    """The prices of a series' charges, oldest first."""
    minors = series.members.order_by("transaction__transaction_date", "transaction_id")
    return [minor // -100 for minor in minors.values_list("transaction__amount_minor", flat=True)]


def suggested(**bills):
    """The prices of each bill suggested to a new member, for charges given as name=[(month, dollars), ...]."""
    owner = ledger.make_member()
    card = ledger.make_account(owner, "credit_card")
    ledger.import_rows(owner, card, APPLE_CARD, [charge(*item) for bill in bills.values() for item in bill])
    refresh_recurring_series(owner)
    return sorted(dollars_of(series) for series in RecurringSeries.objects.filter(person=owner))


def at(dollars, *months):
    return [(month, dollars) for month in months]


@pytest.mark.parametrize(
    "bills",
    [
        {"a": at(40, *range(5, 10)), "b": at(90, *range(8))},
        {"a": at(90, *range(4, 12)), "b": at(120, *range(8, 12))},
        {"a": at(90, *range(4, 12)), "b": at(40, *range(8, 12))},
        {"a": at(40, *range(7)), "b": at(60, *range(4, 10))},
    ],
    ids=["the other is older", "a dearer one starts", "a cheaper one starts", "three months side by side"],
)
def test_two_bills_side_by_side_are_two(bills):
    assert suggested(**bills) == sorted([dollars for _month, dollars in bill] for bill in bills.values())


@pytest.mark.parametrize(
    ("bill", "beside"),
    [
        (bill, beside)
        for bill, besides in (
            (at(40, *range(4)) + at(60, *range(4, 8)), (None, 25, 60, 70, 150)),  # A rise.
            (at(60, *range(4)) + at(40, *range(4, 8)), (None, 25, 60, 70, 150)),  # A fall.
            (at(40, *range(4)) + at(60, 4, 5), (None, 25, 60, 70, 150)),  # A rise just now.
            (at(40, *range(4)) + at(60, 4, 5, 6) + at(40, *range(7, 11)), (None, 25, 60, 70, 150)),  # Dearer for a while.
            (at(40, *range(4)) + at(60, 4, 5) + at(40, *range(6, 10)), (None, 25, 60, 70, 150)),
            ([(month, 40 + 4 * month) for month in range(10)], (None, 25, 150)),  # A drift.
            (at(40, 0, 1, 2) + at(60, 3, 4, 5) + at(90, 6, 7, 8), (None, 25, 150)),  # Two rises.
        )
        for beside in besides
    ],
)
def test_one_bill_whose_price_changes_stays_one(bill, beside):
    """Alone, and beside a steady bill, also one at the price that this one changes to or near it."""
    months = [month for month, _dollars in bill]
    others = {"beside": at(beside, *months)} if beside else {}

    assert suggested(bill=bill, **others) == sorted([[dollars for _m, dollars in b] for b in (bill, *others.values())])


def test_one_charge_at_the_old_price_after_a_rise_does_not_split_the_bill():
    """The old price is billed once more in the month of the rise."""
    chains = suggested(bill=at(40, *range(5)) + at(60, *range(4, 9)))

    assert [40, 40, 40, 40, 60, 60, 60, 60, 60] in chains


def test_a_bill_that_falls_near_the_price_of_one_that_just_ended_stays_one():
    """75.00 is within 25% of 90.00, but it is the 150.00 bill's new price, not the 90.00 bill going on."""
    falls, ended = at(150, *range(7)) + at(75, 7, 8), at(90, *range(7))

    assert suggested(a=falls, b=ended) == sorted([[dollars for _m, dollars in bill] for bill in (falls, ended)])


@pytest.mark.parametrize("new", [2, 4])
def test_a_bill_stored_mixed_before_keeps_its_charges(new, monkeypatch):
    """A member's merge looks the same, so the upgrade takes nothing off a confirmed bill and adds nothing to it."""
    home = Home(40, 90)
    with monkeypatch.context() as before:
        before.setattr(recurring_services, "_untangle", lambda chains, _held: chains)
        before.setattr(recurring_services, "DETECTION_VERSION", "6")
        home.sync(40, new, 1)
    mixed = RecurringSeries.objects.get(person=home.owner, status=RecurringSeries.Status.CONFIRMED)
    held = set(mixed.members.values_list("transaction_id", flat=True))
    assert {minor // -100 for minor in mixed.members.values_list("transaction__amount_minor", flat=True)} == {40, 90}

    for _again in range(2):
        refresh_recurring_series(home.owner)

    mixed.refresh_from_db()
    assert mixed.status == RecurringSeries.Status.CONFIRMED and mixed.is_active
    assert set(mixed.members.values_list("transaction_id", flat=True)) == held


class Card:
    """One member and a card with confirmed bills of one gym."""

    def __init__(self, **bills):
        self.me = ledger.make_member()
        self.account = ledger.make_account(self.me, "credit_card")
        self.add(*(item for bill in bills.values() for item in bill))
        for series in RecurringSeries.objects.filter(person=self.me):
            confirm_recurring_series(self.me, series.pk)
        self.series = {name: self.priced(bill[-1][1]) for name, bill in bills.items()}

    def priced(self, dollars):
        return RecurringSeries.objects.get(person=self.me, typical_amount_minor=-100 * dollars)

    def add(self, *charges):
        ledger.import_rows(self.me, self.account, APPLE_CARD, [charge(*item) for item in charges])
        refresh_recurring_series(self.me)

    def cancel(self, name, month, day=20):
        with patch("django.utils.timezone.now", return_value=datetime(2025, month + 1, day, tzinfo=UTC)):
            cancel_recurring_series(self.me, self.series[name].pk)

    def bills(self):
        for series in self.series.values():
            series.refresh_from_db()
        return {name: dollars_of(series) for name, series in self.series.items()}

    def resumed(self):
        return [name for name, series in self.series.items() if is_resumed(series)]


@pytest.mark.parametrize("change", [8, 9], ids=["the month after", "a month later"])
def test_a_bill_that_moves_to_a_cancelled_bills_price_keeps_its_charges(change):
    """Basic (40.00) was cancelled in its last month; Premium (60.00) then falls to 40.00."""
    card = Card(premium=at(60, *range(change)), basic=at(40, *range(4, 8)))
    card.cancel("basic", 7)

    card.add(*at(40, change, change + 1))

    assert card.bills() == {"premium": [60] * change + [40, 40], "basic": [40] * 4}
    assert card.resumed() == []
    card.add(*at(40, change + 2))  # So it stays with the next charge.
    assert card.bills() == {"premium": [60] * change + [40] * 3, "basic": [40] * 4}


@pytest.mark.parametrize("change", [8, 9], ids=["the month after", "a month later"])
def test_two_charges_at_the_price_of_a_bill_nobody_cancelled_are_that_bill(change):
    """Decision of 2026-12-26: one bill that stops beside another is ordinary, a change to exactly its price is rare."""
    card = Card(premium=at(60, *range(change)), basic=at(40, *range(4, 8)))

    card.add(*at(40, change, change + 1))

    assert card.bills() == {"premium": [60] * change, "basic": [40] * 6}


@pytest.mark.parametrize("together", [True, False], ids=["at once", "one by one"])
def test_a_new_bill_at_the_old_price_of_a_rising_one_goes_on_as_that_bill(together):
    """The same decision the other way round: 60.00 rises to 90.00 while a new 60.00 bill starts.

    The charges of 60.00 stay with the 60.00 bill, and 90.00 is a new entry. Once confirmed, both go on at their price.
    """
    card = Card(a=at(60, *range(4)))
    charges = [at(90, 4) + at(60, 4), at(90, 5) + at(60, 5)]
    for batch in [sum(charges, [])] if together else charges:
        card.add(*batch)

    assert card.bills() == {"a": [60] * 6}
    entry = card.priced(90)
    assert (entry.status, dollars_of(entry)) == ("possible", [90, 90])

    confirm_recurring_series(card.me, entry.pk)
    card.add(*at(90, 6), *at(60, 6))
    assert card.bills() == {"a": [60] * 7} and dollars_of(entry) == [90] * 3


@pytest.mark.parametrize(("old", "new"), [(60, 90), (90, 60)], ids=["rises", "falls"])
def test_a_bill_goes_on_at_its_new_price_when_that_arrives_before_the_new_bill(old, new):
    """The same as above, but each charge at the new price is stored alone, a day before the other one. As on main."""
    card = Card(a=at(old, *range(4)))
    for month in (4, 5):
        card.add((month, new, 4))
        card.add((month, old))

    entry = card.priced(old)
    assert card.bills() == {"a": [old] * 4 + [new] * 2}
    assert (entry.status, dollars_of(entry)) == ("possible", [old, old])

    confirm_recurring_series(card.me, entry.pk)
    card.add((6, new, 4))
    card.add((6, old))
    assert card.bills() == {"a": [old] * 4 + [new] * 3} and dollars_of(entry) == [old] * 3


def test_a_running_bill_gets_its_charges_rather_than_a_cancelled_one():
    """90.00 was cancelled and stopped, and 40.00 goes on."""
    card = Card(gym=at(90, *range(4)), pool=at(40, *range(4)))
    card.cancel("gym", 3)

    card.add(*at(40, 4, 5))

    assert card.bills() == {"gym": [90] * 4, "pool": [40] * 6}
    assert card.resumed() == []


def test_a_charge_from_before_the_cancel_that_arrives_late_belongs_to_the_cancelled_bill():
    """The date of the charge counts, not of its arrival: a sync gives every row a new arrival."""
    card = Card(gym=at(90, *range(4)), pool=at(40, *range(4)))
    card.cancel("pool", 5)

    card.add(*at(40, 4, 5))

    assert card.bills() == {"gym": [90] * 4, "pool": [40] * 6}
    assert card.resumed() == []


@pytest.mark.parametrize("confirms", [(), (60,), (40, 60)], ids=["nothing", "the running one", "both, after the cancel"])
def test_a_bill_that_another_member_cancelled_takes_no_charge_either(confirms):
    """The partner's own list holds the cancelled Basic as a suggestion, or as a bill confirmed later."""
    owner, partner = ledger.make_member(), ledger.make_member("partner")
    card = ledger.make_account(owner, "credit_card", household=ledger.make_household(owner, partner))
    ledger.import_rows(owner, card, APPLE_CARD, [charge(*item) for item in at(60, *range(8)) + at(40, *range(4, 8))])
    refresh_recurring_series(owner)
    for series in RecurringSeries.objects.filter(person=owner):
        confirm_recurring_series(owner, series.pk)
    with patch("django.utils.timezone.now", return_value=datetime(2025, 8, 20, tzinfo=UTC)):
        cancel_recurring_series(owner, RecurringSeries.objects.get(person=owner, typical_amount_minor=-4000).pk)
    refresh_recurring_series(partner)
    for dollars in confirms:
        series = RecurringSeries.objects.get(person=partner, typical_amount_minor=-100 * dollars)
        confirm_recurring_series(partner, series.pk)

    ledger.import_rows(owner, card, APPLE_CARD, [charge(*item) for item in at(40, 8, 9)])

    for person in (owner, partner):
        refresh_recurring_series(person)
        bills = RecurringSeries.objects.filter(person=person)
        assert sorted(dollars_of(series) for series in bills) == [[40] * 4, [60] * 8 + [40, 40]]


@pytest.mark.parametrize("private", [False, True], ids=["household charges only", "one private charge"])
def test_another_members_cancel_counts_only_when_the_page_shows_it(private):
    """A bill with a private charge is its owner's alone, so nothing in the partner's list may depend on its cancel.

    40.00 skips month 8 and is charged in months 9 and 10; the owner cancels it after month 9. The partner never
    confirmed it. Knowing of the cancel, they see it go on over the missing month, as the owner does.
    """
    owner, partner = ledger.make_member(), ledger.make_member("partner")
    card = ledger.make_account(owner, "credit_card", household=ledger.make_household(owner, partner))
    ledger.import_rows(owner, card, APPLE_CARD, [charge(*item) for item in at(60, *range(9)) + at(40, *range(4, 8))])
    refresh_recurring_series(owner)
    basic = RecurringSeries.objects.get(person=owner, typical_amount_minor=-4000)
    confirm_recurring_series(owner, basic.pk)
    if private:
        own_card = ledger.make_account(owner, "credit_card", name="Own card")
        ledger.import_rows(owner, own_card, APPLE_CARD, [charge(3, 40)])
        add_recurring_members(owner, basic.pk, list(own_card.transactions.values_list("pk", flat=True)))
    with patch("django.utils.timezone.now", return_value=datetime(2025, 10, 20, tzinfo=UTC)):
        cancel_recurring_series(owner, basic.pk)
    ledger.import_rows(owner, card, APPLE_CARD, [charge(*item) for item in at(40, 9, 10)])

    refresh_recurring_series(partner)

    page = Client()
    page.force_login(partner.user)
    shown = [item.series.pk for item in page.get(reverse("recurring-review")).context["cancelled_series"]]
    assert shown == ([] if private else [basic.pk])
    bills = sorted(dollars_of(series) for series in RecurringSeries.objects.filter(person=partner))
    assert bills == ([[40] * 4, [60] * 9 + [40, 40]] if private else [[40] * 6, [60] * 9])


@pytest.mark.parametrize("together", [True, False], ids=["at once", "one by one"])
def test_charges_from_after_the_cancel_follow_a_late_one_to_the_cancelled_bill(together):
    """40.00 is charged in month 8, Basic is cancelled after that, and then all of the charges arrive.

    The first of them is dated before the cancel, so it is Basic's, and Basic goes on.
    """
    card = Card(premium=at(60, *range(8)), basic=at(40, *range(4, 8)))
    card.cancel("basic", 8)

    charges = at(40, 8, 9, 10)
    for batch in [charges] if together else [[item] for item in charges]:
        card.add(*batch)

    assert card.bills() == {"premium": [60] * 8, "basic": [40] * 7}
    assert card.resumed() == ["basic"]


def test_a_cancelled_bill_that_already_held_the_first_charge_goes_on():
    """90.00 stopped, 40.00 went on, was cancelled later and is charged once more; a sync has replaced every charge."""
    home = Home(40, 90)
    ledger.import_rows(home.owner, home.card, APPLE_CARD, [charge(*item) for item in at(40, 4, 5)])
    for person in (home.owner, home.partner):
        refresh_recurring_series(person)
    pool = RecurringSeries.objects.get(person=home.owner, typical_amount_minor=-4000)
    with patch("django.utils.timezone.now", return_value=datetime(2025, 6, 20, tzinfo=UTC)):
        cancel_recurring_series(home.owner, pool.pk)

    home.sync(40, 3, 1)

    for person in (home.owner, home.partner):
        assert home.bills(person) == {40: ({40}, True), 90: ({90}, False)}
    assert is_resumed(RecurringSeries.objects.get(pk=pool.pk))


@pytest.mark.parametrize("together", [True, False], ids=["at once", "one by one"])
@pytest.mark.parametrize("before", [1, 2, 5])
def test_a_cancelled_bill_goes_on_with_charges_from_before_and_after_the_cancel(before, together):
    """90.00 stopped; 40.00 went on, was cancelled on the 20th and is charged once more. The first charge decides."""
    card = Card(gym=at(90, *range(4)), pool=at(40, *range(4)))
    card.cancel("pool", 3 + before)

    charges = at(40, *range(4, 5 + before))
    for batch in [charges] if together else [[item] for item in charges]:
        card.add(*batch)

    assert card.bills() == {"gym": [90] * 4, "pool": [40] * (5 + before)}
    assert card.resumed() == ["pool"]


@pytest.mark.parametrize("new_price", [117, 135])
def test_a_rising_bill_and_one_that_stops_keep_their_charges_after_a_sync(new_price):
    """320.00 stops, 90.00 goes on and rises, and a sync replaces every charge. Only one may stay confirmed (a limit)."""
    home = Home(90, 320)
    feed = [charge(*item) for item in at(90, *range(7)) + at(new_price, 7, 8) + at(320, *range(4))]
    ledger.sync(home.owner, home.connection, [(f"s{index}", row) for index, row in enumerate(feed)])

    for person in (home.owner, home.partner):
        refresh_recurring_series(person)
        bills = RecurringSeries.objects.filter(person=person, is_active=True)
        assert sorted(dollars_of(series) for series in bills) == [[90] * 7 + [new_price] * 2, [320] * 4]


@pytest.mark.parametrize("beside", [{}, {"gym": at(90, *range(7))}], ids=["alone", "beside a running one"])
def test_a_cancelled_bill_that_goes_on_is_shown_as_resumed(beside):
    card = Card(pool=at(40, *range(4)), **{name: bill[:4] for name, bill in beside.items()})
    card.cancel("pool", 3)

    card.add(*at(40, 4, 5, 6), *(item for bill in beside.values() for item in bill[4:]))

    assert card.bills() == {"pool": [40] * 7, **{name: [90] * 7 for name in beside}}
    assert card.resumed() == ["pool"]


def test_a_confirmed_bill_goes_on_over_a_missing_month():
    card = Card(pool=at(40, 4, 5, 6), gym=at(90, *range(4, 8)))

    card.add(*at(40, 8, 9))

    assert card.bills() == {"pool": [40] * 5, "gym": [90] * 4}


def test_a_new_members_rising_bill_stays_whole_beside_one_that_ended_earlier():
    """Nothing is confirmed yet, and only over a missing month could the 60.00 bill go on."""
    rising, ended = at(40, *range(4)) + at(60, 4, 5), at(60, 1, 2)

    assert suggested(rising=rising, ended=ended) == [[40, 40, 40, 40, 60, 60], [60, 60]]


@pytest.mark.parametrize("cancelled", [True, False])
def test_the_bill_that_stopped_keeps_its_last_charge(cancelled):
    """The 40.00 bill skips a month, so the chain that mixes the two has room for one of the last month's charges only."""
    card = Card(pool=at(40, *range(4)), gym=at(90, *range(4)))
    if cancelled:
        card.cancel("pool", 3)

    card.add(*at(40, 5, 6))

    assert card.bills() == {"pool": [40] * 6, "gym": [90] * 4}


def page(card, month):
    """What the Recurring page shows at the end of the month: the charges of each row, by section, and its text."""
    client = Client()
    client.force_login(card.me.user)
    with patch("django.utils.timezone.now", return_value=datetime(2025, month + 1, 28, tzinfo=UTC)):
        response = client.get(reverse("recurring-review"))
    rows = {name: sorted(dollars_of(row) for row in response.context[name]) for name in ("confirmed", "suggestions")}
    rows["cancelled"] = [dollars_of(item.series) for item in response.context["cancelled_series"]]
    return rows, "May have resumed" in response.content.decode()


# The other membership of the gym: none, one that runs, and one whose charge of the last month is still to come.
OTHER_MEMBERSHIP = pytest.mark.parametrize("other", [None, 0, 1], ids=["alone", "beside another", "beside a late one"])


@OTHER_MEMBERSHIP
@pytest.mark.parametrize("together", [True, False], ids=["at once", "one by one"])
@pytest.mark.parametrize("pause", [0, 1])
def test_subscribing_again_soon_shows_the_cancelled_bill_as_resumed(pause, together, other):
    """Somebody cancels 40.00 and takes it again at the same price, with at most one month left out."""
    first = 4 + pause
    others = [] if other is None else at(90, *range(4, first + 2 - other))
    card = Card(pool=at(40, *range(4)), **({} if other is None else {"gym": at(90, *range(4))}))
    card.cancel("pool", 3)

    batches = [[(first, 40), (first + 1, 40), *others]] if together else [[(first, 40), *others], [(first + 1, 40)]]
    for batch in batches:
        card.add(*batch)

    running = [] if other is None else [[90] * (4 + len(others))]
    assert page(card, first + 1) == ({"confirmed": running, "suggestions": [], "cancelled": [[40] * 6]}, True)


@OTHER_MEMBERSHIP
@pytest.mark.parametrize("pause", [2, 4])
def test_subscribing_again_later_is_a_suggestion_of_its_own(pause, other):
    """After a longer pause the cancelled bill stays as it is, and the new charges are a bill to confirm from the second on."""
    first = 4 + pause
    others = [] if other is None else at(90, *range(4, first + 2 - other))
    card = Card(pool=at(40, *range(4)), **({} if other is None else {"gym": at(90, *range(4))}))
    card.cancel("pool", 3)

    card.add((first, 40), *others)
    running = [] if other is None else [[90] * (4 + len(others))]
    assert page(card, first) == ({"confirmed": running, "suggestions": [], "cancelled": [[40] * 4]}, False)
    card.add((first + 1, 40))

    assert page(card, first + 1) == ({"confirmed": running, "suggestions": [[40, 40]], "cancelled": [[40] * 4]}, False)


@pytest.mark.parametrize(("cancelled", "running"), [(60, 40), (40, 60)], ids=["the dearer one", "the cheaper one"])
def test_subscribing_again_later_can_go_on_in_a_running_bill(cancelled, running):
    """Each new charge is stored alone, a day before the running bill's, which reads as that bill's new price (a limit)."""
    card = Card(pool=[(month, cancelled, 4) for month in range(4)], gym=at(running, *range(4)))
    card.cancel("pool", 3)
    card.add(*at(running, 4, 5))
    for month in (6, 7):
        card.add((month, cancelled, 4))
        card.add((month, running))

    bills = {"pool": [cancelled] * 4, "gym": [running] * 6 + [cancelled] * 2}
    entry = RecurringSeries.objects.get(person=card.me, status=RecurringSeries.Status.POSSIBLE)
    assert (card.bills(), card.resumed(), dollars_of(entry)) == (bills, [], [running] * 2)

    confirm_recurring_series(card.me, entry.pk)
    card.add((8, cancelled, 4))
    card.add((8, running))
    assert card.bills() == bills | {"gym": [running] * 6 + [cancelled] * 3} and dollars_of(entry) == [running] * 3


def side_by_side(new_price):
    """90.00 never changes; 149.00 rises in month 3 and has no charge in month 4, after which both are confirmed.

    In month 5 detection mixes the two in both of its chains, and the confirmed 90.00 bill shares charges with each.
    """
    card = Card.__new__(Card)  # Card(...) looks each bill up by price, and the first dearer charge has no bill yet.
    card.me = ledger.make_member()
    card.account = ledger.make_account(card.me, "credit_card")
    card.add(*at(90, 1, 2, 3, 4), *at(149, 1, 2), (3, new_price))
    for series in RecurringSeries.objects.filter(person=card.me):
        confirm_recurring_series(card.me, series.pk)
    return card


def holding(card, dollars):
    """The member's bill that holds the newest charge at this price."""
    held = RecurringSeries.objects.filter(
        person=card.me, is_active=True, members__transaction__amount_minor=-100 * dollars
    )
    return held.order_by("-members__transaction__transaction_date").first()


@pytest.mark.parametrize("new_price", [209, 253])
def test_cancelling_a_bill_that_rose_and_missed_a_month_leaves_the_steady_one(new_price):
    card = side_by_side(new_price)
    for month in (5, 6, 7):
        card.add((month, 90), (month, new_price))
        assert dollars_of(holding(card, 90)) == [90] * month

    assert dollars_of(holding(card, new_price)) == [149] * 2 + [new_price] * 4
    cancel_recurring_series(card.me, holding(card, new_price).pk)
    refresh_recurring_series(card.me)

    assert holding(card, 90).cancelled_at is None


def test_bills_that_a_member_merged_stay_one():
    """Both of the merged bill's prices go on, and it takes each month's charges."""
    card = Card(gym=at(90, *range(4)), pool=at(40, *range(4)))
    merge_recurring_series(card.me, card.series["pool"].pk, card.series["gym"].pk)

    for month in (4, 5):
        card.add((month, 90), (month, 40))

    (bill,) = RecurringSeries.objects.filter(person=card.me)
    assert sorted(dollars_of(bill)) == [40] * 6 + [90] * 6


def test_a_bill_that_held_both_chains_before_keeps_both():
    """Stored as one bill before this rule, with no charge added by hand: nobody can tell it from a member's choice."""
    card = Card(gym=at(90, *range(4)), pool=at(40, *range(4)))
    merge_recurring_series(card.me, card.series["pool"].pk, card.series["gym"].pk)
    RecurringSeriesMember.objects.filter(series__person=card.me).update(source=RecurringSeriesMember.Source.DETECTED)

    for month in (4, 5):
        card.add((month, 90), (month, 40))

    (bill,) = RecurringSeries.objects.filter(person=card.me)
    assert sorted(dollars_of(bill)) == [40] * 6 + [90] * 6


@pytest.mark.parametrize("dollars", [40, 90], ids=["the added price", "the bill's own price"])
def test_a_bill_with_a_charge_added_by_hand_takes_both_chains(dollars):
    """The member added the first 40.00 charge, after the bill's last 90.00 one so far, so the two never overlapped in it."""
    card = Card(gym=at(90, *range(4)))
    card.add((4, 40))
    added = card.account.transactions.get(amount_minor=-4000)
    add_recurring_members(card.me, card.series["gym"].pk, [added.pk])
    if dollars == 90:  # The hand-made mark is on a charge at the bill's own price instead.
        members = RecurringSeriesMember.objects.filter(series=card.series["gym"])
        members.filter(transaction=added).update(source=RecurringSeriesMember.Source.DETECTED)
        members.filter(transaction__transaction_date=date(2025, 1, 5)).update(source=RecurringSeriesMember.Source.MANUAL)

    card.add(*at(90, 4, 5, 6), *at(40, 5, 6))

    (bill,) = RecurringSeries.objects.filter(person=card.me)
    assert sorted(dollars_of(bill)) == [40] * 3 + [90] * 7


def stored(confirmed, known, new):
    """A member with the known charges stored, as confirmed bills or as suggestions, after an import with the new ones."""
    card = Card()
    card.add(*known)
    if confirmed:
        for series in RecurringSeries.objects.filter(person=card.me):
            confirm_recurring_series(card.me, series.pk)
    card.add(*new)
    return card


# (month, dollars, day): the known charges, and those of the next import.
A_NEW_BILL_STARTS = (
    [(0, 14, 5), (1, 14, 5), (2, 14, 6), (1, 37, 7), (2, 37, 6)],
    [(3, 37, 6), (4, 37, 6), (5, 14, 6), (4, 95, 5), (5, 95, 5)],
)
DAYS = {37: (7, 7, 6, 6, 6, 7, 6, 7), 95: (6, 6, 5, 6, 5, 5, 5, 6), 14: (5, 5, 6, 6, 6, 6, 5, 5)}
THREE_STEADY_BILLS = tuple(
    [(month, dollars, days[month]) for dollars, days in DAYS.items() for month in months]
    for months in (range(3), range(3, 8))
)


@pytest.mark.parametrize("confirmed", [True, False], ids=["bills", "suggestions"])
@pytest.mark.parametrize("charges", [A_NEW_BILL_STARTS, THREE_STEADY_BILLS], ids=["a new bill starts", "three steady bills"])
def test_the_rest_of_a_split_chain_does_not_join_a_bill_it_ran_beside(charges, confirmed):
    """One chain mixes two bills in each layout. The part that its bill refuses shares charges with the 37.00 bill."""
    with chains_taken_side_by_side() as wrong:
        card = stored(confirmed, *charges)
        refresh_recurring_series(card.me)
        newest = [bill.pk for bill in (holding(card, dollars) for dollars in (14, 37, 95)) if bill]

    assert wrong == []
    assert len(set(newest)) == len(newest)  # So a cancel of one stops only that one.


def test_cancelling_a_bill_leaves_a_new_one_that_started_beside_it():
    """37.00 and 14.00 are confirmed. One import then brings two more 37.00, one 14.00 and a new 95.00 bill."""
    card = stored(True, *A_NEW_BILL_STARTS)

    cancel_recurring_series(card.me, holding(card, 37).pk)

    assert holding(card, 95) is None or holding(card, 95).cancelled_at is None
