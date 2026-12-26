"""Members' copies of one household bill stay linked after a sync replaced its charges (#1084). All data is synthetic."""

from datetime import date
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse

from finance.lifecycle_services import leave_household
from finance.bill_grouping import certain_replacements, group_bills
from finance.models import RecurringPriceAcknowledgement, RecurringSeries, Transaction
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

pytestmark = pytest.mark.django_db

MONTHS = (7, 8, 9, 10)


def gym(month, amount=-4000, day=5, name="SYN GYM"):
    return Row(date(2026, month, day), amount, name, "", "")


def pool(month, day=5):
    return gym(month, day=day, name="SYN POOL")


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

    def bill(self, person, name="SYN GYM"):
        return RecurringSeries.objects.get(person=person, display_name=name)

    def cancelled(self, name):
        """Whether the owner's and the partner's copy of the bill are cancelled."""
        return [self.bill(person, name).cancelled_at is not None for person in (self.owner, self.partner)]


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


# A sync pairs file rows with SimpleFIN rows by day and amount, never by name, so with
# two bills of one price on one day it can replace the gym's row with the pool's.


@pytest.mark.parametrize("crossed", [MONTHS, MONTHS[:1], MONTHS[-1:]], ids=["every month", "first", "last"])
@pytest.mark.parametrize("by", ["owner", "partner"])
def test_a_crosswise_replacement_does_not_link_two_bills(crossed, by):
    home = Home([row(month) for month in MONTHS for row in (gym, pool)])
    home.sync([row(month) for month in MONTHS for row in ((pool, gym) if month in crossed else (gym, pool))])

    cancel_recurring_series(getattr(home, by), home.bill(getattr(home, by)).pk)

    assert (home.cancelled("SYN GYM"), home.cancelled("SYN POOL")) == ([True, True], [False, False])
    home.refresh()
    assert (home.cancelled("SYN GYM"), home.cancelled("SYN POOL")) == ([True, True], [False, False])


def _gym_and_pool_on_one_day_in_july():
    home = Home([gym(month) for month in MONTHS] + [pool(month, 5 if month == 7 else 6) for month in MONTHS])
    home.sync([*home.rows[4:], *home.rows[:4]])
    return home


def test_cancelling_the_gym_leaves_the_pool():
    home = _gym_and_pool_on_one_day_in_july()

    cancel_recurring_series(home.owner, home.bill(home.owner).pk)
    home.refresh()

    assert home.cancelled("SYN POOL") == [False, False]


def test_two_bills_count_twice_after_the_sync():
    home = _gym_and_pool_on_one_day_in_july()
    client = Client()
    client.force_login(home.owner.user)

    page = client.get(reverse("recurring-review")).content.decode()

    assert "960.00" in page  # 2 x 40.00 x 12


@pytest.mark.parametrize("by", ["owner", "partner"])
def test_a_feed_that_sends_the_pool_first_and_the_gym_later_does_not_link_them(by):
    home = Home([row(month) for month in MONTHS for row in (gym, pool)])
    pools, gyms = [(f"p{month}", pool(month)) for month in MONTHS], [(f"g{month}", gym(month)) for month in MONTHS]
    ledger.sync(home.owner, home.connection, pools)
    assert _linked("SYN GYM", "SYN POOL") is False
    ledger.sync(home.owner, home.connection, pools + gyms)
    home.confirm(home.owner)

    cancel_recurring_series(getattr(home, by), home.bill(getattr(home, by), "SYN POOL").pk)
    home.refresh()

    assert (home.cancelled("SYN GYM"), home.cancelled("SYN POOL")) == ([False, False], [True, True])


def _linked(*names):
    """Whether any bill holds confirmed series of two of these names."""
    series = dict(RecurringSeries.objects.filter(status="confirmed").values_list("pk", "display_name"))
    return any(len({series[pk] for pk in bill} & set(names)) > 1 for bill in group_bills(series))


@pytest.mark.parametrize("by", ["owner", "partner"])
def test_a_file_with_only_the_gym_and_a_feed_with_only_the_pool_link_nothing(by):
    """In October no other row of that day and price exists on either side."""
    home = Home([gym(month) for month in MONTHS] + [pool(month, 6) for month in MONTHS[:-1]])
    home.sync([gym(month) for month in MONTHS[:-1]] + [pool(month, 6) for month in MONTHS[:-1]] + [pool(10)])
    assert _linked("SYN GYM", "SYN POOL") is False

    cancel_recurring_series(getattr(home, by), home.bill(getattr(home, by)).pk)

    assert (home.cancelled("SYN GYM"), home.cancelled("SYN POOL")) == ([True, True], [False, False])


@pytest.mark.parametrize("by", ["owner", "partner"])
def test_a_replacement_under_another_name_never_links(by):
    """Every gym row replaced by a pool row: the data of a renamed gym are the same, so the two stay apart."""
    home = Home()
    home.sync([pool(month) for month in MONTHS])
    home.confirm(home.owner)
    names = {"owner": "SYN POOL", "partner": "SYN GYM"}

    cancel_recurring_series(getattr(home, by), home.bill(getattr(home, by), names[by]).pk)

    other = "partner" if by == "owner" else "owner"
    assert home.bill(getattr(home, other), names[other]).cancelled_at is None


def _two_memberships():
    """Two at one gym and one price, on the 5th and the 6th; in September both post on the 5th."""
    other = [gym(month, day=5 if month == 9 else 6) for month in MONTHS]
    return Home([row for pair in zip(other, BILL, strict=True) for row in pair]), other


def test_two_equal_charges_of_one_day_are_not_certain():
    home, _other = _two_memberships()
    home.sync()
    replaced = Transaction.objects.filter(retired_by__isnull=False)

    certain = certain_replacements(replaced.values_list("pk", flat=True))

    assert set(replaced.exclude(pk__in=certain).values_list("transaction_date", flat=True)) == {date(2026, 9, 5)}
    assert len(certain) == 6


def test_a_series_that_detection_made_of_two_bills_joins_neither_copy():
    """SimpleFIN sends one membership first, and the owner's refresh then holds both in one series."""
    home, other = _two_memberships()
    assert RecurringSeries.objects.filter(person=home.partner).count() == 2
    first = [(f"o{index}", row) for index, row in enumerate(other)]
    ledger.sync(home.owner, home.connection, first)
    ledger.sync(home.owner, home.connection, first + [(f"b{index}", row) for index, row in enumerate(BILL)])
    merged = RecurringSeries.objects.get(person=home.owner)
    assert merged.members.count() == 8

    cancel_recurring_series(home.owner, merged.pk)

    assert not RecurringSeries.objects.filter(person=home.partner, cancelled_at__isnull=False).exists()


@pytest.mark.parametrize("when", ["before the sync", "after the sync"])
@pytest.mark.parametrize("field", ["amount", "date"])
def test_corrected_charges_still_link(field, when):
    """Every charge is compared by the day and amount it was imported with."""
    home = Home()

    def correct():
        for txn in Transaction.objects.filter(status=Transaction.Status.ACTIVE):
            correct_transaction(home.owner, txn, {
                "transaction_date": txn.transaction_date.replace(day=7 if field == "date" else 5),
                "amount": Decimal("-41.00") if field == "amount" else Decimal("-40.00"),
                "description": txn.description,
            })
        home.refresh() if when == "before the sync" else refresh_recurring_series(home.owner)

    if when == "before the sync":
        correct()
    home.sync()
    if when == "after the sync":
        correct()

    cancel_recurring_series(home.owner, home.bill(home.owner).pk)

    assert home.cancelled("SYN GYM") == [True, True]


def test_a_dismissed_price_change_names_the_bills_own_charge():
    """The pool's row replaced the gym's; its own price flag must stay up."""
    home = Home([row for month in MONTHS[:3] for row in (gym(month), pool(month))]
                + [gym(10, -4600), gym(10, -4600, name="SYN POOL")])
    home.sync([*home.rows[:6], home.rows[7], home.rows[6]])

    dismiss_price_change(home.partner, home.bill(home.partner).pk)

    dismissed = RecurringPriceAcknowledgement.objects.filter(person=home.partner)
    # The row that counts now, not the retired one: a dismissal also holds by its charge's id.
    charges = set(dismissed.values_list("transaction__description", "transaction__status"))
    assert charges == {("SYN GYM", Transaction.Status.ACTIVE)}
    assert set(dismissed.values_list("series__display_name", flat=True)) == {"SYN GYM"}
