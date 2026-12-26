"""Members' copies of one household bill stay linked after a sync replaced its charges (#1084). All data is synthetic."""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse

from finance.lifecycle_services import leave_household
from finance.bill_grouping import certain_replacements, group_bills
from finance.models import Account, RecurringPriceAcknowledgement, RecurringSeries, Transaction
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

    def sync(self, rows=None, *, refresh=True):
        """SimpleFIN sends every purchase; only the owner's copy is brought up to date, or none without `refresh`."""
        feed = [(f"m{index}", row) for index, row in enumerate(self.rows if rows is None else rows)]
        if refresh:
            ledger.sync(self.owner, self.connection, feed)
        else:  # As a scheduled sync, which leaves the refresh to the daily pass.
            with patch("finance.simplefin_services._refresh_recurring"):
                ledger.sync(self.owner, self.connection, feed)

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


# Files and SimpleFIN often name a merchant differently. A refresh finds a copy by the charges
# it holds, so an answered copy takes the renamed rows when nothing says they are another bill's.


def renamed(month, amount=-4000, day=5):
    return gym(month, amount, day, name="FITNESS CLUB CO")


def _cancel(person, pk):
    cancel_recurring_series(person, pk)
    return lambda series: series.cancelled_at is not None


def _undo(person, pk):
    undo_cancel_recurring_series(person, pk)
    return lambda series: series.cancelled_at is None


def _kind(person, pk):
    set_recurring_series_kind(person, pk, RecurringSeries.Kind.SUBSCRIPTION)
    return lambda series: series.kind == RecurringSeries.Kind.SUBSCRIPTION


def _price(person, pk):
    dismiss_price_change(person, pk)
    return lambda series: set(
        RecurringPriceAcknowledgement.objects.filter(person=person, series=series)
        .values_list("transaction__status", flat=True)
    ) == {Transaction.Status.ACTIVE}


ANSWERS = pytest.mark.parametrize("answer", [_cancel, _undo, _kind, _price], ids=["cancel", "undo", "kind", "price"])


def _renamed_home(answer, *, older=()):
    home = Home([*older, *BILL[:3], gym(10, -4600)])
    if answer is _undo:
        cancel_recurring_series(home.owner, home.bill(home.owner).pk)
    return home, [*(renamed(month) for month in MONTHS[:3]), renamed(10, -4600)]


@ANSWERS
@pytest.mark.parametrize("by", ["owner", "partner"])
def test_an_answer_outlasts_the_refresh_when_simplefin_renamed_the_bill(answer, by):
    """Nobody's bills are refreshed yet: the copies are one bill by the file's charges and stay one."""
    home, feed = _renamed_home(answer)
    home.sync(feed, refresh=False)

    holds = answer(getattr(home, by), home.bill(getattr(home, by)).pk)
    home.refresh()

    for person in (home.owner, home.partner):
        (series,) = RecurringSeries.objects.filter(person=person)
        assert series.status == "confirmed" and series.is_active and holds(series)
        assert series.members.filter(transaction__status=Transaction.Status.ACTIVE).count() == 4


@ANSWERS
def test_the_partners_answer_outlasts_the_refresh_after_the_owners_copy_is_gone(answer):
    home, feed = _renamed_home(answer)
    home.sync(feed)
    assert not RecurringSeries.objects.filter(person=home.owner, status="confirmed").exists()

    holds = answer(home.partner, home.bill(home.partner).pk)
    home.refresh()

    (series,) = RecurringSeries.objects.filter(person=home.partner)
    assert series.status == "confirmed" and series.is_active and holds(series)


def test_a_cancelled_bill_with_older_charges_does_not_come_back_under_its_new_name():
    """Five charges from before the cut-over are not replaced; the cancelled copy still takes the renamed rows."""
    older = [gym(month) for month in (2, 3, 4, 5, 6)]
    home, feed = _renamed_home(_cancel, older=older)
    home.sync(feed)

    cancel_recurring_series(home.partner, home.bill(home.partner).pk)
    home.refresh()

    (series,) = RecurringSeries.objects.filter(person=home.partner)
    assert series.cancelled_at is not None and series.members.count() == 9


@ANSWERS
def test_a_renamed_copy_never_takes_rows_that_another_confirmed_bill_holds(answer):
    """The owner confirmed the bill under its new name; the data are the same when it is another bill."""
    home, feed = _renamed_home(answer)
    home.sync(feed)
    home.confirm(home.owner)
    new = RecurringSeries.objects.get(person=home.owner)
    before = (new.cancelled_at, new.kind)

    answer(home.partner, home.bill(home.partner).pk)

    new.refresh_from_db()
    assert (new.cancelled_at, new.kind) == before
    assert not RecurringPriceAcknowledgement.objects.filter(series=new).exists()
    assert _linked("SYN GYM", "FITNESS CLUB CO") is False


@ANSWERS
@pytest.mark.parametrize("known", ["in the file", "in the feed"])
def test_one_charge_replaced_by_the_pool_never_moves(answer, known):
    """In October the file has only the gym and SimpleFIN only the pool; one of them knows the other's name."""
    pools = [pool(month, 6) for month in MONTHS[:-1]] if known == "in the file" else []
    home = Home([*BILL, *pools])
    if answer is _undo:
        for series in RecurringSeries.objects.filter(person=home.owner):
            cancel_recurring_series(home.owner, series.pk)
    home.sync([*BILL[:-1], *pools, pool(10)])
    pool_rows = Transaction.objects.filter(description="SYN POOL", status=Transaction.Status.ACTIVE)

    holds = answer(home.partner, home.bill(home.partner).pk)

    assert not home.bill(home.partner).members.filter(transaction__in=pool_rows).exists()
    home.refresh()
    assert not home.bill(home.partner).members.filter(transaction__in=pool_rows).exists()
    # The answer survives on the charges of the other months; a price dismissal named October's.
    assert answer is _price or holds(home.bill(home.partner))
    for series in RecurringSeries.objects.filter(display_name="SYN POOL", status="confirmed"):
        assert not holds(series)


def test_an_answer_moves_a_private_bill_too():
    home, feed = _renamed_home(_cancel)
    home.sync(feed, refresh=False)
    Account.objects.filter(pk=home.card.pk).update(
        scope=Account.Scope.PRIVATE, household=None, share_mode=""
    )

    cancel_recurring_series(home.owner, home.bill(home.owner).pk)
    refresh_recurring_series(home.owner)

    (series,) = RecurringSeries.objects.filter(person=home.owner)
    assert series.cancelled_at is not None


def test_a_renamed_bill_follows_beside_one_whose_replacement_is_certain():
    """Both cost the same on the same day; the pool keeps its name, so only the gym can have the new one."""
    home = Home([row(month) for month in MONTHS for row in (gym, pool)])
    home.sync([row(month) for month in MONTHS for row in (pool, renamed)])

    pk = home.bill(home.partner).pk
    cancel_recurring_series(home.partner, pk)
    home.refresh()

    series = RecurringSeries.objects.get(pk=pk)
    assert (series.display_name, series.cancelled_at is not None) == ("FITNESS CLUB CO", True)
    assert home.cancelled("SYN POOL") == [False, False]


def test_two_renamed_bills_of_one_day_and_price_are_left_alone():
    """Nothing says which new name is the gym's, so the answer is not put on either."""
    home = Home([row(month) for month in MONTHS for row in (gym, pool)])
    home.sync([row for month in MONTHS for row in (gym(month, name="AQUA CENTRE LTD"), renamed(month))])

    cancel_recurring_series(home.partner, home.bill(home.partner).pk)
    home.refresh()

    assert not RecurringSeries.objects.filter(is_active=True, cancelled_at__isnull=False).exists()


def test_two_equal_memberships_keep_the_answer_under_the_new_name():
    """Two charges of one merchant, day and price: whichever row replaced which, it is the same merchant's."""
    home = Home([row for row in BILL for _twice in range(2)])
    home.sync([renamed(month) for month in MONTHS for _twice in range(2)])
    series = RecurringSeries.objects.filter(person=home.partner, status="confirmed").first()

    cancel_recurring_series(home.partner, series.pk)
    home.refresh()

    series.refresh_from_db()
    assert series.is_active and series.cancelled_at is not None


def test_a_few_replacements_do_not_rename_a_bill():
    """Two renamed bills of one day and price: July and August name only the pool, the other months both."""
    home = Home([*BILL, *(pool(month) for month in MONTHS[2:])])
    new_pool = [gym(month, name="AQUA CENTRE LTD") for month in MONTHS]
    home.sync([*new_pool, *(renamed(month) for month in MONTHS[2:])])

    cancel_recurring_series(home.partner, home.bill(home.partner).pk)
    home.refresh()

    assert not RecurringSeries.objects.filter(is_active=True, cancelled_at__isnull=False).exists()


@ANSWERS
@pytest.mark.parametrize("feed", [(renamed, pool), (pool, renamed)], ids=["new name first", "pool first"])
def test_two_charges_that_one_row_replaces_leave_one_place(answer, feed):
    """The file has two gym charges a day, both in one copy, and SimpleFIN sends only one, under a new name."""
    home = Home([row(month) for month in MONTHS for row in (gym, gym, pool)])
    first, second = RecurringSeries.objects.filter(person=home.partner, display_name="SYN GYM").order_by("pk")
    second.members.update(series=first)
    second.delete()
    if answer is _undo:
        cancel_recurring_series(home.partner, first.pk)
    home.sync([row(month) for month in MONTHS for row in feed], refresh=False)

    holds = answer(home.partner, first.pk)

    assert set(first.members.values_list("transaction__description", flat=True)) == {"FITNESS CLUB CO"}
    assert first.members.count() == 4
    home.refresh()
    first.refresh_from_db()
    assert first.is_active and holds(first)


def _later(count):
    """The `count` months after September."""
    return [Row(date(2026 + month // 12, month % 12 + 1, 5), -4000, "SYN GYM", "", "") for month in range(9, 9 + count)]


@pytest.mark.parametrize("undo", [False, True], ids=["cancel", "undo cancel"])
@pytest.mark.parametrize("by", ["owner", "partner"])
@pytest.mark.parametrize("new", [2, 3, 8])
def test_an_answer_reaches_both_copies_when_the_sync_also_brings_new_charges(new, by, undo):
    """One sync replaces all three charges of the file and brings as many new ones, or more."""
    home = Home(BILL[:3])
    person = getattr(home, by)
    if undo:
        cancel_recurring_series(person, home.bill(person).pk)
    home.sync([*BILL[:3], *_later(new)])

    (undo_cancel_recurring_series if undo else cancel_recurring_series)(person, home.bill(person).pk)
    home.refresh()

    assert home.cancelled("SYN GYM") == [not undo] * 2


def test_new_charges_of_an_earlier_month_do_not_count_against_a_copy():
    """SimpleFIN also sends months before the file's first one."""
    home = Home(BILL[1:])
    home.sync([*BILL, *(gym(month) for month in (11, 12))])

    cancel_recurring_series(home.owner, home.bill(home.owner).pk)

    assert home.cancelled("SYN GYM") == [True, True]


@pytest.mark.parametrize("answered", [False, True], ids=["both stale", "one answered before"])
def test_two_bills_that_follow_each_other_are_not_joined_by_a_series_that_holds_both(answered):
    """The partner keeps two bills of one gym, one after the other; the owner's series holds the charges of both."""
    home = Home([*BILL[:3], *_later(3)])
    first = home.bill(home.partner)
    second = RecurringSeries.objects.get(pk=first.pk)
    second.pk, second.fingerprint = None, "synthetic"
    second.save()
    first.members.filter(transaction__transaction_date__gte=date(2026, 10, 1)).update(series=second)
    home.sync()
    if answered:
        set_recurring_series_kind(home.partner, first.pk, "subscription")

    cancel_recurring_series(home.owner, home.bill(home.owner).pk)

    second.refresh_from_db()
    assert second.cancelled_at is None
