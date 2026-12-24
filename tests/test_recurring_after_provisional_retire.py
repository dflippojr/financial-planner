"""A member's choices about a recurring charge survive SimpleFIN replacing its provisional row (#1033).

The SimpleFIN row is the same charge under SimpleFIN's description, so it takes
the retired row's place in every bill a member put it in, and stays out of the
bills they removed it from. All data is synthetic.
"""

from datetime import date

import pytest

from finance.models import PlannedItem, RecurringExclusion, RecurringSeries, RecurringSeriesMember, Transaction
from finance.recurring_services import (
    create_manual_series,
    refresh_recurring_series,
    remove_recurring_member,
    set_recurring_series_note,
)
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row

SENT = "SYNGYM MEMBERSHIP"


def gym(month, description="SYN GYM"):
    return Row(date(2026, month, 5), -4000, description, "", "")


class Card:
    def __init__(self):
        self.owner = ledger.make_member()
        self.partner = ledger.make_member("partner")
        self.account = ledger.make_account(
            self.owner, "credit_card", household=ledger.make_household(self.owner, self.partner)
        )
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 10, 1))

    def file(self, *months):
        ledger.import_rows(self.owner, self.account, APPLE_CARD, [gym(month) for month in months])

    def sync(self, *months, description=SENT):
        ledger.sync(self.owner, self.connection, [(f"m{month}", gym(month, description)) for month in months])

    def ids(self, **filters):
        rows = Transaction.objects.filter(account=self.account, status="active", **filters)
        return list(rows.order_by("transaction_date").values_list("pk", flat=True))


@pytest.fixture
def card(db):
    return Card()


def charges(bill):
    return list(
        RecurringSeriesMember.objects.filter(series=bill)
        .order_by("transaction__transaction_date").values_list("transaction_id", flat=True)
    )


def test_a_hand_made_bill_survives_the_sync_with_everything_the_member_set(card):
    card.file(10, 11)
    bill = create_manual_series(card.owner, "Gym", "monthly", card.ids())
    set_recurring_series_note(card.owner, bill.pk, "Synthetic gym note")
    item = PlannedItem.objects.create(
        name="Gym", kind="expense", amount_minor=4000, start_date=date(2026, 12, 5), cadence="monthly",
        owner=card.owner, scope="household", household=card.account.household, replaces_series=bill,
    )

    card.sync(10, 11)

    after = RecurringSeries.objects.get(pk=bill.pk)
    assert after.is_active and after.status == "confirmed"
    assert (after.display_name, after.note, after.cadence) == ("Gym", "Synthetic gym note", "monthly")
    assert charges(bill) == card.ids()
    item.refresh_from_db()
    assert item.replaces_series_id == bill.pk
    # The same charges raise no second bill or suggestion under SimpleFIN's description.
    assert RecurringSeries.objects.filter(person=card.owner).count() == 1


def test_a_charge_the_member_put_in_a_bill_stays_in_it(card):
    card.file(8, 9, 10)
    bill = create_manual_series(card.owner, "Gym", "monthly", card.ids())
    card.sync(10)
    assert charges(bill) == card.ids()
    assert len(card.ids()) == 3


@pytest.mark.parametrize("description", ["SYN GYM", SENT])
def test_a_charge_the_member_removed_stays_removed(card, description):
    card.file(8, 9, 10)
    bill = create_manual_series(card.owner, "Gym", "monthly", card.ids())
    remove_recurring_member(card.owner, bill.pk, card.ids()[2])

    card.sync(10, description=description)

    assert charges(bill) == card.ids()[:2]


def test_every_members_choices_carry_over_not_only_those_of_the_member_who_synced(card):
    card.file(8, 9, 10)
    owners = create_manual_series(card.owner, "Gym", "monthly", card.ids())
    partners = create_manual_series(card.partner, "Our gym", "monthly", card.ids())
    october = card.ids()[2]
    remove_recurring_member(card.partner, partners.pk, october)

    card.sync(10)
    refresh_recurring_series(card.partner)

    assert charges(owners) == card.ids()
    assert charges(partners) == card.ids()[:2]
    exclusion = RecurringExclusion.objects.get()
    assert (exclusion.person, exclusion.transaction_id) == (card.partner, card.ids()[2])


def test_a_series_whose_charges_were_only_detected_regroups_as_before(card):
    """No one chose these charges, so SimpleFIN's description decides where its row belongs."""
    card.file(7, 8, 9, 10)
    refresh_recurring_series(card.owner)
    bill = RecurringSeries.objects.get(person=card.owner)
    assert len(charges(bill)) == 4

    card.sync(10)
    assert charges(RecurringSeries.objects.get(person=card.owner)) == card.ids()[:3]


def test_a_detected_charge_rejoins_its_series_when_simplefin_names_the_merchant_alike(card):
    card.file(7, 8, 9, 10)
    refresh_recurring_series(card.owner)
    card.sync(10, description="SYN GYM")
    assert charges(RecurringSeries.objects.get(person=card.owner)) == card.ids()
