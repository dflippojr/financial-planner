"""File rows on or after a transactions-mode cut-over import as provisional (#923).

A provisional row counts like any other row until SimpleFIN sends the same
transaction: same account, same amount, same day as SimpleFIN dates it (a card
export's posted day). That SimpleFIN row always imports, and it retires
(archives) exactly one provisional row, so identical purchases match one for
one. All data is synthetic.
"""

from datetime import date

import pytest

from finance.models import Account, ImportBatch, Transaction
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, HUNTINGTON, Row

CUTOVER = date(2026, 10, 1)
SF = ImportBatch.Source.SIMPLEFIN
CARD = ImportBatch.Source.APPLE_CARD
CAFE = Row(date(2026, 10, 5), -1500, "SYN CAFE", "", "")


def _card():
    owner = ledger.make_member()
    ledger.make_household(owner)
    card = ledger.make_account(owner, Account.Type.CREDIT_CARD)
    connection = ledger.link_simplefin(owner, card, CUTOVER)
    return owner, card, connection


def _active(account):
    rows = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE)
    return sorted(rows.values_list("transaction_date", "amount_minor", "import_batch__source"))


def _provisional(account):
    return Transaction.objects.filter(
        account=account, status=Transaction.Status.ACTIVE, provisional_day__isnull=False
    )


def _retired(account):
    return Transaction.objects.filter(
        account=account, status=Transaction.Status.ARCHIVED, retired_by__isnull=False
    )


@pytest.mark.django_db
def test_one_simplefin_row_retires_the_matching_provisional_row():
    owner, card, connection = _card()
    imported = ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    assert imported.new_count == 1
    assert list(_provisional(card).values_list("provisional_day", flat=True)) == [CAFE.day]

    ledger.sync(owner, connection, [("cafe", CAFE)])

    assert _active(card) == [(CAFE.day, -1500, SF)]
    retired = _retired(card).get()
    assert retired.import_batch.source == CARD
    assert retired.retired_by.import_batch.source == SF
    assert retired.retired_by.status == Transaction.Status.ACTIVE


@pytest.mark.django_db
def test_two_identical_purchases_retire_against_two_simplefin_rows():
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE, CAFE])
    assert _provisional(card).count() == 2

    ledger.sync(owner, connection, [("cafe-1", CAFE), ("cafe-2", CAFE)])

    assert _active(card) == [(CAFE.day, -1500, SF), (CAFE.day, -1500, SF)]
    assert _retired(card).count() == 2
    # Each SimpleFIN row retires its own provisional row.
    assert _retired(card).values("retired_by").distinct().count() == 2


@pytest.mark.django_db
def test_two_identical_purchases_against_one_simplefin_row_leave_one_provisional():
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE, CAFE])

    ledger.sync(owner, connection, [("cafe-1", CAFE)])

    assert _active(card) == [(CAFE.day, -1500, CARD), (CAFE.day, -1500, SF)]
    assert _provisional(card).count() == 1
    assert _retired(card).count() == 1


@pytest.mark.django_db
def test_a_card_row_matches_by_its_posted_day_not_its_transaction_day():
    owner, card, connection = _card()
    posted_later = Row(date(2026, 10, 3), -1500, "SYN CAFE", "", "", posted=date(2026, 10, 5))
    ledger.import_rows(owner, card, APPLE_CARD, [posted_later])
    assert list(_provisional(card).values_list("transaction_date", "provisional_day")) == [
        (date(2026, 10, 3), date(2026, 10, 5))
    ]

    # Another purchase of the same amount, dated the transaction day: not a match.
    ledger.sync(owner, connection, [("other", Row(date(2026, 10, 3), -1500, "SYN SF OTHER", "", ""))])
    assert _provisional(card).count() == 1
    assert not _retired(card).exists()

    ledger.sync(owner, connection, [
        ("other", Row(date(2026, 10, 3), -1500, "SYN SF OTHER", "", "")),
        ("cafe", Row(date(2026, 10, 5), -1500, "SYN SF CAFE", "", "")),
    ])
    assert _active(card) == [(date(2026, 10, 3), -1500, SF), (date(2026, 10, 5), -1500, SF)]
    assert _retired(card).count() == 1


@pytest.mark.django_db
def test_a_file_imported_after_simplefin_sent_the_row_adds_nothing():
    owner, card, connection = _card()
    ledger.sync(owner, connection, [("cafe", CAFE)])

    imported = ledger.import_rows(owner, card, APPLE_CARD, [CAFE])

    assert (imported.new_count, imported.duplicate_count) == (0, 1)
    assert _active(card) == [(CAFE.day, -1500, SF)]


@pytest.mark.django_db
def test_reimporting_a_file_after_its_rows_retired_adds_nothing():
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE, CAFE])
    ledger.sync(owner, connection, [("cafe-1", CAFE), ("cafe-2", CAFE)])

    again = ledger.import_rows(owner, card, APPLE_CARD, [CAFE, CAFE])

    assert again.new_count == 0
    assert _active(card) == [(CAFE.day, -1500, SF), (CAFE.day, -1500, SF)]


@pytest.mark.django_db
def test_a_checking_file_row_matches_by_its_date():
    owner = ledger.make_member()
    ledger.make_household(owner)
    checking = ledger.make_account(owner, Account.Type.CHECKING)
    connection = ledger.link_simplefin(owner, checking, CUTOVER)
    grocer = Row(date(2026, 10, 7), -2200, "SYN GROCER", "", "")
    ledger.import_rows(owner, checking, HUNTINGTON, [grocer])

    ledger.sync(owner, connection, [("grocer", grocer)])

    assert _active(checking) == [(grocer.day, -2200, SF)]
    assert _retired(checking).count() == 1
