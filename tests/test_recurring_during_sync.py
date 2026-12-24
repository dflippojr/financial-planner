"""A member's recurring actions queue behind a sync that is replacing the charge they act on (#1033).

The sync moves a charge's memberships and exclusions to the SimpleFIN row while
it holds the transactions. A member with no household has no membership lock to
queue on, so an action that already held one of those rows deadlocked with the
sync, or wrote the member's choice to the row being retired. All data is
synthetic.
"""

from datetime import UTC, date, datetime

import pytest
from django.db import connection

from finance.access import DENIED
from finance.models import RecurringExclusion, RecurringSeries, RecurringSeriesMember, Transaction
from finance.recurring_services import (
    add_recurring_members,
    create_manual_series,
    keep_cancelled_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
)
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row
from tests.sync_races import run_during_sync

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="needs PostgreSQL row locks"),
    pytest.mark.django_db(transaction=True),
]
OK = {"action": "ok", "sync": "ok"}
# The charge the page named was replaced meanwhile: the member gets "not found" and nothing changes.
REFUSED = {"action": f"PermissionDenied: {DENIED}", "sync": "ok"}


def gym(month):
    return Row(date(2026, month, 5), -4000, "SYN GYM", "", "")


class Card:
    """A private card of a member with no household; October on is provisional."""

    def __init__(self, *months):
        self.owner = ledger.make_member()
        self.account = ledger.make_account(self.owner, "credit_card")
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 10, 1))
        ledger.import_rows(self.owner, self.account, APPLE_CARD, [gym(month) for month in months])

    def ids(self):
        rows = Transaction.objects.filter(account=self.account, status="active").order_by("transaction_date")
        return list(rows.values_list("pk", flat=True))

    def bill(self, name, ids):
        return create_manual_series(self.owner, name, "monthly", ids)

    def during_sync(self, action, *months):
        return run_during_sync(
            action, lambda: ledger.sync(self.owner, self.connection, [(f"m{month}", gym(month)) for month in months])
        )


def charges(bill):
    rows = RecurringSeriesMember.objects.filter(series=bill).order_by("transaction__transaction_date")
    return list(rows.values_list("transaction_id", flat=True))


def test_removing_a_charge():
    card = Card(8, 9, 10)
    bill = card.bill("Gym", card.ids())
    october = card.ids()[2]
    assert card.during_sync(lambda: remove_recurring_member(card.owner, bill.pk, october), 10) == REFUSED
    assert charges(bill) == card.ids()
    assert not RecurringExclusion.objects.exists()


def test_putting_a_removed_charge_back():
    card = Card(8, 9, 10)
    bill = card.bill("Gym", card.ids())
    october = card.ids()[2]
    remove_recurring_member(card.owner, bill.pk, october)
    assert card.during_sync(lambda: add_recurring_members(card.owner, bill.pk, [october]), 10) == REFUSED
    assert charges(bill) == card.ids()[:2]
    assert RecurringExclusion.objects.get().transaction_id == card.ids()[2]


def test_making_a_bill_from_a_removed_charge():
    card = Card(8, 9, 10, 11)
    bill = card.bill("Gym", card.ids()[:3])
    chosen = card.ids()[2:]
    remove_recurring_member(card.owner, bill.pk, chosen[0])
    assert card.during_sync(lambda: card.bill("Other gym", chosen), 10, 11) == REFUSED
    assert not RecurringSeries.objects.filter(display_name="Other gym").exists()


def test_merging_two_bills_keeps_the_replaced_charge():
    card = Card(7, 8, 9, 10)
    into, other = card.bill("Gym", card.ids()[:2]), card.bill("Same gym", card.ids()[2:])
    assert card.during_sync(lambda: merge_recurring_series(card.owner, other.pk, into.pk), 10) == OK
    assert charges(into) == card.ids()


def test_keeping_a_cancelled_bill_cancelled_drops_the_replaced_charge():
    card = Card(8, 9, 10)
    bill = card.bill("Gym", card.ids())
    RecurringSeries.objects.filter(pk=bill.pk).update(cancelled_at=datetime(2026, 9, 15, 12, tzinfo=UTC))
    assert card.during_sync(lambda: keep_cancelled_recurring_series(card.owner, bill.pk), 10) == OK
    assert charges(bill) == card.ids()[:2]
    assert RecurringExclusion.objects.get().transaction_id == card.ids()[2]


def test_a_page_that_refreshes_the_bills():
    card = Card(8, 9, 10)
    bill = card.bill("Gym", card.ids())
    assert card.during_sync(lambda: refresh_recurring_series(card.owner), 10) == OK
    assert charges(bill) == card.ids()
