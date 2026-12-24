"""The newest SimpleFIN day and the days files own follow the days SimpleFIN sent, not a member's corrections (#1047).

All data is synthetic.
"""

from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from finance.csv_import.services import simplefin_window
from finance.models import Transaction
from finance.simplefin_file_days import file_owned_days
from finance.simplefin_health import last_synced_days
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.properties.strategies import Row
from tests.test_csv_failing_link import CUTOVER, LAST_SYNCED, SYNCED, _read_with_bank_error, _sync_payload, _synced_checking
from tests.test_simplefin_file_owned_days import BACKFILL, GAP_CSV, LATER, _fail, _legacy_gap_file

pytestmark = pytest.mark.django_db

COFFEE, GROCER, LATE = "SYN SF COFFEE", "SYN SF GROCER", "SYN SF LATER"  # Sent for 10-02, 10-05 and 10-10.
GAP = (date(2026, 10, 6), date(2026, 10, 8))


def redate(owner, description, *days):
    row = Transaction.objects.get(description=description, status="active")
    for day in days:
        correct_transaction(owner, row, {
            "transaction_date": date(2026, 10, day), "description": row.description,
            "amount": Decimal(row.amount_minor) / 100,
        })
        row.refresh_from_db()


MOVES = {
    "newest-back": [(GROCER, 1)],
    "older-past-the-newest": [(COFFEE, 20)],
    "twice": [(GROCER, 20, 3)],
    "both": [(GROCER, 1), (COFFEE, 9)],
}


@pytest.mark.parametrize("moves", MOVES.values(), ids=MOVES)
def test_the_newest_simplefin_day_is_the_one_simplefin_sent(moves):
    owner, checking, sf_connection = _synced_checking()
    for description, *days in moves:
        redate(owner, description, *days)
    _sync_payload(owner, sf_connection, _read_with_bank_error())

    assert last_synced_days({checking.pk}) == {checking.pk: LAST_SYNCED}
    assert simplefin_window(checking).last_synced == LAST_SYNCED


def test_each_account_keeps_its_own_newest_day():
    owner, checking, _connection = _synced_checking()
    other = ledger.make_account(owner, "savings", name="Synthetic Savings")
    redate(owner, GROCER, 20)
    assert last_synced_days({checking.pk, other.pk}) == {checking.pk: LAST_SYNCED}
    assert last_synced_days(set()) == {}


GAP_MOVES = {
    "last-before-the-gap-back": [(GROCER, 2)],
    "last-before-the-gap-into-it": [(GROCER, 7)],
    "last-before-the-gap-past-it": [(GROCER, 20)],
    "later-row-into-the-gap": [(LATE, 7)],
    "later-row-onto-the-gaps-end": [(LATE, 8)],
    "twice": [(LATE, 7, 9), (GROCER, 8, 1)],
}


@pytest.mark.parametrize("moves", GAP_MOVES.values(), ids=GAP_MOVES)
def test_the_days_a_file_owns_do_not_move_with_a_corrected_date(moves):
    owner, checking, sf_connection = _synced_checking()
    _fail(owner, sf_connection)
    _legacy_gap_file(owner, checking, GAP_CSV)
    ledger.sync(owner, sf_connection, SYNCED + BACKFILL + LATER)
    assert file_owned_days(checking, CUTOVER).ranges == (GAP,)

    for description, *days in moves:
        redate(owner, description, *days)

    owned = file_owned_days(checking, CUTOVER)
    assert (owned.through, owned.ranges) == (GAP[1], (GAP,))


def test_both_displays_read_the_corrections_once_however_many_rows_were_redated():
    owner, checking, sf_connection = _synced_checking()
    _fail(owner, sf_connection)
    _legacy_gap_file(owner, checking, GAP_CSV)
    more = [(f"n{day}", Row(date(2026, 10, day), -100 - day, f"SYN SF DAY {day}", "", "")) for day in range(11, 18)]
    ledger.sync(owner, sf_connection, SYNCED + LATER + more)

    def queries():
        with CaptureQueriesContext(connection) as captured:
            last_synced_days({checking.pk})
            file_owned_days(checking, CUTOVER)
        return len(captured)

    redate(owner, GROCER, 3)
    before = queries()
    for day in range(11, 18):
        redate(owner, f"SYN SF DAY {day}", 28)
    assert queries() == before
