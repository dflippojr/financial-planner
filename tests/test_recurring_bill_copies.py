"""Members' copies of one household bill stay linked after a sync replaced its charges (#1084). All data is synthetic."""

from datetime import date

import pytest

from finance.lifecycle_services import leave_household
from finance.models import RecurringPriceAcknowledgement, RecurringSeries
from finance.recurring_services import (
    cancel_recurring_series,
    confirm_recurring_series,
    confirm_resume_recurring_series,
    dismiss_price_change,
    refresh_recurring_series,
    set_recurring_series_kind,
    undo_cancel_recurring_series,
)
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row

pytestmark = pytest.mark.django_db

MONTHS = (7, 8, 9, 10)


def gym(month, amount=-4000):
    return Row(date(2026, month, 5), amount, "SYN GYM", "", "")


BILL = tuple(gym(month) for month in MONTHS)


class Home:
    """Two members, a joint card linked to SimpleFIN, and a bill imported from files that both confirmed."""

    def __init__(self, rows=BILL):
        self.owner, self.partner = ledger.make_member(), ledger.make_member("partner")
        self.household = ledger.make_household(self.owner, self.partner)
        self.card = ledger.make_account(self.owner, "credit_card", household=self.household)
        self.connection = ledger.link_simplefin(self.owner, self.card, date(2026, 7, 1))
        self.rows = rows
        ledger.import_rows(self.owner, self.card, APPLE_CARD, list(rows))
        self.confirm(self.owner, self.partner)

    @staticmethod
    def confirm(*people):
        for person in people:
            refresh_recurring_series(person)
            for series in RecurringSeries.objects.filter(person=person, status=RecurringSeries.Status.SUGGESTED):
                confirm_recurring_series(person, series.pk)

    def sync(self, rows=None):
        """SimpleFIN sends every purchase; only the owner's copy is brought up to date."""
        rows = self.rows if rows is None else rows
        ledger.sync(self.owner, self.connection, [(f"m{index}", row) for index, row in enumerate(rows)])

    def refresh(self):
        for person in (self.owner, self.partner):
            refresh_recurring_series(person)

    def bill(self, person):
        return RecurringSeries.objects.get(person=person, display_name="SYN GYM")


@pytest.mark.parametrize("replaced", [MONTHS, MONTHS[1:]], ids=["every charge", "all but one"])
@pytest.mark.parametrize("by", ["owner", "partner"])
def test_cancelling_a_shared_bill_cancels_both_copies(replaced, by):
    home = Home()
    home.sync([gym(month) for month in replaced])

    cancel_recurring_series(getattr(home, by), home.bill(getattr(home, by)).pk)
    home.refresh()

    assert home.bill(home.owner).cancelled_at is not None
    assert home.bill(home.partner).cancelled_at is not None


@pytest.mark.parametrize("resume", [undo_cancel_recurring_series, confirm_resume_recurring_series])
@pytest.mark.parametrize("by", ["owner", "partner"])
def test_resuming_a_shared_bill_resumes_both_copies(resume, by):
    home = Home()
    cancel_recurring_series(home.owner, home.bill(home.owner).pk)
    assert home.bill(home.partner).cancelled_at is not None
    home.sync()

    resume(getattr(home, by), home.bill(getattr(home, by)).pk)
    home.refresh()

    assert home.bill(home.owner).cancelled_at is None
    assert home.bill(home.partner).cancelled_at is None


def test_the_kind_goes_to_both_copies():
    home = Home()
    home.sync()

    set_recurring_series_kind(home.owner, home.bill(home.owner).pk, RecurringSeries.Kind.SUBSCRIPTION)

    assert home.bill(home.owner).kind == home.bill(home.partner).kind == RecurringSeries.Kind.SUBSCRIPTION


def test_dismissing_a_price_change_covers_both_copies():
    home = Home((*BILL[:3], gym(10, -4600)))
    home.sync()

    dismiss_price_change(home.owner, home.bill(home.owner).pk)

    dismissed = RecurringPriceAcknowledgement.objects.filter(person=home.owner)
    assert set(dismissed.values_list("series_id", flat=True)) == {home.bill(home.owner).pk, home.bill(home.partner).pk}


@pytest.mark.parametrize("day", [5, 26], ids=["same day", "another day"])
@pytest.mark.parametrize("other", ["amount", "account"])
def test_another_bill_of_the_partner_with_the_same_name_stays(other, day):
    home = Home()
    shared, copy = home.bill(home.owner), home.bill(home.partner)
    # A second membership that only the partner confirmed.
    second = (
        home.card if other == "amount"
        else ledger.make_account(home.partner, "credit_card", name="Second Card", household=home.household)
    )
    amount = -9000 if other == "amount" else -4000
    ledger.import_rows(
        home.partner, second, APPLE_CARD,
        [Row(date(2026, month, day), amount, "SYN GYM", "", "") for month in MONTHS],
    )
    home.confirm(home.partner)
    own = RecurringSeries.objects.exclude(pk=copy.pk).get(person=home.partner)
    home.sync()

    cancel_recurring_series(home.owner, shared.pk)

    for series in (copy, own):
        series.refresh_from_db()
    assert copy.cancelled_at is not None
    assert own.cancelled_at is None


def test_a_former_members_copy_stays():
    home = Home()
    home.sync()
    copy = home.bill(home.partner)
    leave_household(home.partner)
    before = RecurringSeries.objects.filter(pk=copy.pk).values_list("cancelled_at", flat=True).first()

    cancel_recurring_series(home.owner, home.bill(home.owner).pk)

    after = RecurringSeries.objects.filter(pk=copy.pk).values_list("cancelled_at", flat=True).first()
    assert before is after is None


def test_a_private_bill_stays():
    home = Home()
    private = ledger.make_account(home.partner, "credit_card", name="Private Card")
    ledger.import_rows(home.partner, private, APPLE_CARD, [
        Row(date(2026, month, 5), -4000, "SYN POOL", "", "") for month in MONTHS
    ])
    home.confirm(home.partner)
    home.sync()

    cancel_recurring_series(home.owner, home.bill(home.owner).pk)

    assert RecurringSeries.objects.get(person=home.partner, display_name="SYN POOL").cancelled_at is None
