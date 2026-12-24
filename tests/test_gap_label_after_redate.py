"""The labels on a provisional file row follow the days SimpleFIN sent, not a member's corrections (#1044).

A gap row is on a day SimpleFIN sent nothing for; a "not matched" row has a
later SimpleFIN row after it. Correcting the date of a SimpleFIN row changes
neither fact. All data is synthetic.
"""

import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from finance.models import Transaction, TransactionCorrectionHistory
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
    def __init__(self, username="owner"):
        self.owner = ledger.make_member(username)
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


def flags_and_queries():
    """Each row's "not matched" flag as the transaction list reads it, and the queries that took."""
    with CaptureQueriesContext(connection) as queries:
        flags = {row.description: row.provisional_overtaken for row in with_provisional_flags(Transaction.objects.all())}
    return flags, [query["sql"] for query in queries]


def test_the_list_makes_no_extra_query_per_row(card):
    card.file(*(purchase(day, -100 - day, f"SYN FILE {day}") for day in (2, 3)))
    card.sync(CAFE, LATER)
    card.redate(LATER, 3)
    flags, few = flags_and_queries()
    assert flags == {"SYN CAFE": False, "SYN BOOKS": False, "SYN FILE 2": True, "SYN FILE 3": True}

    card.file(*(purchase(day, -100 - day, f"SYN FILE {day}") for day in (4, 5, 6, 7, 8, 9, 13)))
    Transaction.objects.update(needs_gap_confirmation=False)
    flags, many = flags_and_queries()
    assert flags == ({"SYN CAFE": False, "SYN BOOKS": False, "SYN FILE 13": False}
                     | {f"SYN FILE {day}": True for day in range(2, 10)})
    assert len(many) == len(few)


def test_a_list_without_provisional_rows_reads_no_history(card):
    card.sync(CAFE, LATER)
    card.redate(LATER, 3)
    flags, statements = flags_and_queries()
    assert flags == {"SYN CAFE": False, "SYN BOOKS": False}
    assert not any("correctionhistory" in sql for sql in statements)


def test_an_account_is_not_judged_by_what_simplefin_sent_to_another(card):
    other = Card("other")
    card.file(BAKERY)
    other.sync(LATER)
    assert card.not_matched() == []


def _most_runs_of_one_step(statements):
    """The most often PostgreSQL ran one step of the plans of `statements`: a count, so it depends on no clock."""
    runs = []
    with connection.cursor() as cursor:
        for sql in statements:
            cursor.execute("EXPLAIN (ANALYZE, TIMING OFF, COSTS OFF) " + sql)
            runs += [int(count) for (line,) in cursor.fetchall() for count in re.findall(r"loops=(\d+)", line)]
    return max(runs)


def test_a_few_redated_rows_do_not_make_the_list_read_every_rows_history(card):
    """With 20 redated rows among 2,000, PostgreSQL looked up a history over 40,000 times for 50 file rows."""
    card.sync(CAFE)
    card.file(*(purchase(8 + i % 6, -1000 - i, f"SYN FILE {i}") for i in range(50)))
    sent = Transaction.objects.get(description="SYN CAFE")
    fields = {field.attname: getattr(sent, field.attname) for field in Transaction._meta.concrete_fields
              if not field.primary_key}
    history = Transaction.objects.bulk_create([
        Transaction(**fields | {"transaction_date": date(2026, 10, 7) - timedelta(days=i % 900),
                                "fingerprint": f"{i:064x}"})
        for i in range(2000)
    ])
    TransactionCorrectionHistory.objects.bulk_create([
        TransactionCorrectionHistory(transaction=row, actor=card.owner, field_name="transaction_date",
                                     previous_date=date(2026, 9, 1), new_date=row.transaction_date)
        for row in history[:20]
    ])
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE")
    _flags, statements = flags_and_queries()

    if connection.vendor == "postgresql":
        # One pass over the rows is fine; a pass for every file row is not.
        assert _most_runs_of_one_step(statements) <= Transaction.objects.count()
    # On every database: the history is read once, and not by the query that reads the rows.
    assert ["correctionhistory" in sql for sql in statements].count(True) == 1
    assert "correctionhistory" not in statements[-1]
