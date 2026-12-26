"""Bills of one merchant at different prices stay apart, and one bill whose price changes stays one (#1104). All data is synthetic."""

from datetime import date

import pytest

from finance import recurring_services
from finance.models import RecurringSeries, Transaction
from finance.recurring_services import (
    candidate_transactions,
    cancel_recurring_series,
    confirm_recurring_series,
    detect_recurring_series_with_skips,
    refresh_recurring_series,
)
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row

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


@pytest.mark.parametrize("by", ["owner", "partner"])
@pytest.mark.parametrize("order", [1, -1], ids=["file order", "newest first"])
@pytest.mark.parametrize("new", [1, 2, 3, 4, 6])
@pytest.mark.parametrize(
    ("prices", "going_on"),
    [((40, 90), 40), ((40, 90), 90), ((40, 90, 150), 40), ((40, 90, 150), 90), ((40, 90, 150), 150)],
    ids=["40 of two", "90 of two", "40 of three", "90 of three", "150 of three"],
)
def test_cancelling_one_membership_leaves_the_others(prices, going_on, new, order, by):
    home = Home(*prices)
    home.sync(going_on, new, order)
    person = getattr(home, by)

    row = RecurringSeries.objects.get(person=person, typical_amount_minor=-100 * going_on, is_active=True)
    cancel_recurring_series(person, row.pk)
    for member in (home.owner, home.partner):
        refresh_recurring_series(member)

    for member in (home.owner, home.partner):
        assert home.bills(member) == {price: ({price}, price == going_on) for price in prices}


def detected(**bills):
    """The prices of each detected chain, oldest first, for charges given as name=[(month, dollars), ...]."""
    owner = ledger.make_member()
    card = ledger.make_account(owner, "credit_card")
    ledger.import_rows(owner, card, APPLE_CARD, [charge(*item) for bill in bills.values() for item in bill])
    rows = candidate_transactions(owner)
    dollars = {row.pk: row.amount_minor // -100 for row in rows}
    chains, _skipped = detect_recurring_series_with_skips(rows)
    assert Transaction.objects.count() == len(rows)
    return sorted([dollars[pk] for pk in chain.transaction_ids] for chain in chains)


def at(dollars, *months):
    return [(month, dollars) for month in months]


@pytest.mark.parametrize(
    "bills",
    [
        {"a": at(40, *range(5, 10)), "b": at(90, *range(8))},
        {"a": at(40, 4, 5, 6, 8, 9), "b": at(90, *range(4, 8))},
        {"a": at(90, *range(4, 12)), "b": at(120, *range(8, 12))},
        {"a": at(90, *range(4, 12)), "b": at(40, *range(8, 12))},
        {"a": at(40, *range(7)), "b": at(60, *range(4, 10))},
    ],
    ids=["the other is older", "a missing month", "a dearer one starts", "a cheaper one starts", "three months side by side"],
)
def test_two_bills_side_by_side_are_two(bills):
    assert detected(**bills) == sorted([dollars for _month, dollars in bill] for bill in bills.values())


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

    assert detected(bill=bill, **others) == sorted([[dollars for _m, dollars in b] for b in (bill, *others.values())])


def test_one_charge_at_the_old_price_after_a_rise_does_not_split_the_bill():
    """The old price is billed once more in the month of the rise."""
    chains = detected(bill=at(40, *range(5)) + at(60, *range(4, 9)))

    assert [40, 40, 40, 40, 60, 60, 60, 60, 60] in chains


def test_a_bill_that_falls_near_the_price_of_one_that_just_ended_stays_one():
    """75.00 is within 25% of 90.00, but it is the 150.00 bill's new price, not the 90.00 bill going on."""
    falls, ended = at(150, *range(7)) + at(75, 7, 8), at(90, *range(7))

    assert detected(a=falls, b=ended) == sorted([[dollars for _m, dollars in bill] for bill in (falls, ended)])


@pytest.mark.parametrize("new", [2, 4])
def test_a_bill_stored_mixed_before_keeps_its_charges(new, monkeypatch):
    """A member's merge looks the same, so the upgrade takes nothing off a confirmed bill."""
    home = Home(40, 90)
    with monkeypatch.context() as before:
        before.setattr(recurring_services, "_untangle", lambda chains: chains)
        before.setattr(recurring_services, "DETECTION_VERSION", "6")
        home.sync(40, new, 1)
    mixed = RecurringSeries.objects.get(person=home.owner, status=RecurringSeries.Status.CONFIRMED)
    held = set(mixed.members.values_list("transaction_id", flat=True))
    assert {minor // -100 for minor in mixed.members.values_list("transaction__amount_minor", flat=True)} == {40, 90}

    for _again in range(2):
        refresh_recurring_series(home.owner)

    mixed.refresh_from_db()
    assert mixed.status == RecurringSeries.Status.CONFIRMED and mixed.is_active
    assert held <= set(mixed.members.values_list("transaction_id", flat=True))
