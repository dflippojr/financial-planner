"""The labels on a provisional file row follow the days SimpleFIN sent, not a member's corrections (#1044).

A gap row is on a day SimpleFIN sent nothing for; a "not matched" row has a
later SimpleFIN row after it. Correcting the date of a SimpleFIN row changes
neither fact. All data is synthetic.
"""

from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from finance.models import Transaction
from finance.provisional_flags import overtaken_q
from finance.transaction_filters import with_provisional_flags
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row

pytestmark = pytest.mark.django_db


def purchase(day, amount_minor, payee):
    return Row(date(2026, 10, day), amount_minor, payee, "", "")


CAFE = purchase(5, -1500, "SYN CAFE")
BAKERY = purchase(5, -700, "SYN BAKERY")
LATER = purchase(12, -900, "SYN BOOKS")


class Card:
    def __init__(self):
        self.owner = ledger.make_member()
        self.account = ledger.make_account(self.owner, "credit_card")
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 10, 1))

    def file(self, *rows):
        ledger.import_rows(self.owner, self.account, APPLE_CARD, list(rows))

    def sync(self, *rows):
        ledger.sync(self.owner, self.connection, [(row.payee, row) for row in rows])

    def redate(self, row, *days):
        stored = Transaction.objects.get(description=row.payee, status="active")
        for day in days:
            correct_transaction(self.owner, stored, {
                "transaction_date": date(2026, 10, day), "description": stored.description,
                "amount": Decimal(stored.amount_minor) / 100,
            })
            stored.refresh_from_db()

    def is_gap(self, row):
        return Transaction.objects.get(description=row.payee, status="active").needs_gap_confirmation

    def not_matched(self):
        return list(Transaction.objects.filter(overtaken_q()).values_list("description", flat=True))


@pytest.fixture
def card():
    return Card()


@pytest.mark.parametrize("days", [(), (6,), (20,), (6, 7)], ids=["never", "once", "past-the-last", "twice"])
def test_a_day_simplefin_sent_a_row_for_is_not_a_gap(card, days):
    card.sync(CAFE, LATER)
    card.redate(CAFE, *days)
    card.file(BAKERY)
    assert not card.is_gap(BAKERY)


@pytest.mark.parametrize("day", [None, 5, 3])
def test_a_day_simplefin_sent_nothing_for_is_still_a_gap(card, day):
    """Also when a member moves a SimpleFIN row onto that day, or moves the later row before it."""
    card.sync(purchase(2, -300, "SYN EARLY"), LATER)
    if day is not None:
        card.redate(LATER, day)
    card.file(BAKERY)
    assert card.is_gap(BAKERY)


@pytest.mark.parametrize("days", [(), (8,), (8, 9)], ids=["never", "once", "twice"])
def test_only_a_later_row_from_simplefin_flags_a_file_row_as_not_matched(card, days):
    card.file(BAKERY)
    card.sync(CAFE)
    card.redate(CAFE, *days)
    assert card.not_matched() == []


@pytest.mark.parametrize("days", [(), (3,), (20, 3)], ids=["never", "once", "twice"])
def test_moving_the_later_simplefin_row_back_does_not_hide_the_not_matched_flag(card, days):
    card.file(BAKERY)
    card.sync(LATER)
    card.redate(LATER, *days)
    assert card.not_matched() == ["SYN BAKERY"]


def test_another_correction_of_a_simplefin_row_changes_no_label(card):
    card.file(BAKERY)
    card.sync(CAFE)
    stored = Transaction.objects.get(description="SYN CAFE", status="active")
    correct_transaction(card.owner, stored, {
        "transaction_date": stored.transaction_date, "description": "SYN COFFEE", "amount": Decimal("-12.00"),
    })
    assert card.not_matched() == []
    card.sync(CAFE, LATER)
    assert card.not_matched() == ["SYN BAKERY"]


def test_the_list_reads_the_flags_of_every_row_in_one_query(card):
    card.file(*(purchase(day, -100 - day, f"SYN FILE {day}") for day in range(2, 9)))
    card.sync(CAFE, LATER)
    card.redate(LATER, 3)
    with CaptureQueriesContext(connection) as queries:
        flags = {row.description: row.provisional_overtaken for row in with_provisional_flags(Transaction.objects.all())}
    assert len(queries) == 1
    assert flags == {"SYN CAFE": False, "SYN BOOKS": False} | {f"SYN FILE {day}": True for day in range(2, 9)}
