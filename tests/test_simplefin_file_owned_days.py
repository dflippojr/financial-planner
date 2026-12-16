"""Days a file import supplied after a SimpleFIN cut-over belong to the file (#743), for batches from before #923.

Before #923, while a link was failing (#735), a file could fill the days after
its last synced row, and the import stored on its batch the last day it owns
(`owns_simplefin_through`). A sync skips SimpleFIN rows posted on or before the
latest such day among active batches, so a recovered link never supplies a day
the file already did, and undoing the gap file clears its boundary. Batches
that already own days keep that rule (one exists in production), so these
tests build such a batch with `_legacy_gap_file`.

A file imported now never owns days: its rows from the cut-over are
provisional and a matching SimpleFIN row retires them (#923); the tests near
the end say so. All data is synthetic.
"""

from collections import defaultdict
from datetime import date

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance.csv_import.parser import preview_csv, read_csv
from finance.csv_import.services import commit_csv_import, undo_import_batch
from finance.models import Account, AccountLink, ImportBatch, Transaction
from tests.properties import harness as ledger
from tests.properties.strategies import Row
from tests.test_csv_failing_link import (
    CUTOVER,
    MAPPING,
    SYNCED,
    _read_with_bank_error,
    _sync_payload,
    _synced_checking,
    staging,  # noqa: F401 - a pytest fixture used by the preview test below
)
from tests.test_simplefin import signed_in

SF = ImportBatch.Source.SIMPLEFIN
FILE = ImportBatch.Source.HUNTINGTON

GAP_CSV = (
    b"Date,Description,Amount\n"
    b"2026-10-06,SYN CSV GAP ONE,-3.00\n"
    b"2026-10-08,SYN CSV GAP TWO,-4.00\n"
)
# What SimpleFIN returns for the same purchases once the link recovers.
BACKFILL = [
    ("g1", Row(date(2026, 10, 6), -300, "SYN SF GAP ONE", "", "")),
    ("g2", Row(date(2026, 10, 8), -400, "SYN SF GAP TWO", "", "")),
]
LATER = [("c", Row(date(2026, 10, 10), -500, "SYN SF LATER", "", ""))]


def _import_file(owner, account, content, *, end=None):
    """Commit a file the way the import page does, with the date range the member confirmed."""
    document = read_csv(content)
    dates = [row.transaction_date for row in preview_csv(document, MAPPING).rows if row.transaction_date]
    return commit_csv_import(
        owner, account.pk, content=content, document=document, mapping=MAPPING, source=FILE,
        date_range_start=min(dates), date_range_end=end or max(dates),
    )


def _legacy_gap_file(owner, account, content, *, end=None):
    """Import a gap file as a pre-#923 import stored it: owning its days, its rows permanent.

    The boundary is the later of the confirmed range end and the latest row
    day, which is what the import stored before #923 (owner decision, option A).
    """
    imported = _import_file(owner, account, content, end=end)
    batch = imported.batch
    rows = Transaction.objects.filter(import_batch=batch)
    days = [day for day in rows.values_list("provisional_day", flat=True) if day is not None]
    batch.owns_simplefin_through = max([batch.date_range_end, *days])
    batch.save(update_fields=("owns_simplefin_through",))
    rows.update(provisional_day=None, needs_gap_confirmation=False)
    return imported


def _fail(owner, connection):
    _sync_payload(owner, connection, _read_with_bank_error())


def _ledger(account):
    rows = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE)
    return sorted(rows.values_list("transaction_date", "amount_minor", "import_batch__source"))


def _assert_no_day_from_both_sources(account):
    sources = defaultdict(set)
    for day, _amount, source in _ledger(account):
        sources[day].add(source)
    assert {day: found for day, found in sources.items() if len(found) > 1} == {}


@pytest.mark.django_db
def test_a_recovered_sync_skips_the_days_a_gap_file_supplied():
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    _legacy_gap_file(owner, checking, GAP_CSV)

    ledger.sync(owner, connection, SYNCED + BACKFILL + LATER)

    assert _ledger(checking) == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -2200, SF),
        (date(2026, 10, 6), -300, FILE), (date(2026, 10, 8), -400, FILE),
        (date(2026, 10, 10), -500, SF),
    ]
    _assert_no_day_from_both_sources(checking)
    assert ledger.totals(owner, [checking]).spending == 1100 + 2200 + 300 + 400 + 500


@pytest.mark.django_db
def test_undoing_the_gap_file_lets_a_later_sync_supply_its_days():
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    gap = _legacy_gap_file(owner, checking, GAP_CSV)
    ledger.sync(owner, connection, SYNCED + BACKFILL + LATER)

    undo_import_batch(owner, checking.pk, gap.batch.pk)
    ledger.sync(owner, connection, SYNCED + BACKFILL + LATER)

    assert _ledger(checking) == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -2200, SF),
        (date(2026, 10, 6), -300, SF), (date(2026, 10, 8), -400, SF),
        (date(2026, 10, 10), -500, SF),
    ]


@pytest.mark.django_db
def test_a_file_exported_partway_through_its_last_day_owns_that_day():
    """The boundary is the range the member confirmed, not the latest row date."""
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    # Exported on the morning of 10-09, before that day's purchase posted.
    _legacy_gap_file(owner, checking, GAP_CSV, end=date(2026, 10, 9))
    evening = [("e", Row(date(2026, 10, 9), -900, "SYN SF EVENING", "", ""))]

    ledger.sync(owner, connection, SYNCED + BACKFILL + evening + LATER)

    assert _ledger(checking) == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -2200, SF),
        (date(2026, 10, 6), -300, FILE), (date(2026, 10, 8), -400, FILE),
        (date(2026, 10, 10), -500, SF),
    ]


@pytest.mark.django_db
def test_two_gap_files_own_their_days_and_undoing_the_later_hands_back_only_its_days():
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    _legacy_gap_file(owner, checking, GAP_CSV)
    between = LATER + [("d", Row(date(2026, 10, 12), -600, "SYN SF BETWEEN", "", ""))]
    ledger.sync(owner, connection, SYNCED + BACKFILL + between)
    _fail(owner, connection)
    second = _legacy_gap_file(owner, checking, (
        b"Date,Description,Amount\n"
        b"2026-10-12,SYN CSV BETWEEN,-6.00\n"
        b"2026-10-14,SYN CSV GAP THREE,-7.00\n"
        b"2026-10-15,SYN CSV GAP FOUR,-8.00\n"
    ))
    # SimpleFIN already sent the 10-12 row, so the file's copy is a duplicate (#923).
    assert (second.new_count, second.duplicate_count) == (2, 1)
    backfill_two = [
        ("g3", Row(date(2026, 10, 14), -700, "SYN SF GAP THREE", "", "")),
        ("g4", Row(date(2026, 10, 15), -800, "SYN SF GAP FOUR", "", "")),
    ]
    after = [("f", Row(date(2026, 10, 17), -1000, "SYN SF AFTER", "", ""))]
    feed = SYNCED + BACKFILL + between + backfill_two + after

    ledger.sync(owner, connection, feed)

    assert _ledger(checking) == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -2200, SF),
        (date(2026, 10, 6), -300, FILE), (date(2026, 10, 8), -400, FILE),
        (date(2026, 10, 10), -500, SF), (date(2026, 10, 12), -600, SF),
        (date(2026, 10, 14), -700, FILE), (date(2026, 10, 15), -800, FILE),
        (date(2026, 10, 17), -1000, SF),
    ]
    _assert_no_day_from_both_sources(checking)

    undo_import_batch(owner, checking.pk, second.batch.pk)
    ledger.sync(owner, connection, feed)

    assert _ledger(checking) == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -2200, SF),
        (date(2026, 10, 6), -300, FILE), (date(2026, 10, 8), -400, FILE),
        (date(2026, 10, 10), -500, SF), (date(2026, 10, 12), -600, SF),
        (date(2026, 10, 14), -700, SF), (date(2026, 10, 15), -800, SF),
        (date(2026, 10, 17), -1000, SF),
    ]


@pytest.mark.django_db
def test_a_gap_file_does_not_trap_the_link_when_its_cutover_is_changed():
    """check_cutover measures "after every active file row" only up to the cut-over; the gap is owned."""
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    _legacy_gap_file(owner, checking, GAP_CSV)

    assert ledger.save_link(owner, connection, checking, date(2026, 9, 28)) is True
    assert AccountLink.objects.get(account=checking).cutover_date == date(2026, 9, 28)
    # The earliest synced row still bounds it from above.
    assert ledger.save_link(owner, connection, checking, date(2026, 10, 3)) is False
    assert ledger.save_link(owner, connection, checking, CUTOVER) is True


def _preview_page(owner, account, content):
    client = signed_in(owner)
    url = reverse("csv-import-preview", args=(account.pk,))
    token = client.post(url, {
        "action": "upload", "csv_file": SimpleUploadedFile("synthetic.csv", content, "text/csv"),
    }).context["mapping_form"].initial["token"]
    return client.post(url, {
        "token": token, "date_column": "Date", "description_column": "Description",
        "date_format": "iso", "number_format": "dot_none", "amount_mode": "signed",
        "amount_column": "Amount", "debit_column": "", "credit_column": "", "currency_column": "",
        "action": "preview",
    }).content.decode()


@pytest.mark.django_db
def test_the_preview_labels_a_failing_links_rows_provisional_and_claims_no_days(staging):  # noqa: F811 - the imported fixture
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)

    page = _preview_page(owner, checking, GAP_CSV)

    assert "This file will own" not in page
    assert page.count("Provisional: replaced when SimpleFIN sends the matching transaction") == 2


@pytest.mark.django_db
def test_a_row_on_a_day_simplefin_covered_without_a_row_is_a_gap_row(staging):  # noqa: F811 - the imported fixture
    """SimpleFIN covered 10-03 and sent rows after it but none that day: the file's row needs confirming (#923)."""
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    content = b"Date,Description,Amount\n2026-10-03,SYN CSV SYNCED DAY,-1.00\n"

    page = _preview_page(owner, checking, content)

    assert "Gap: SimpleFIN covered this day but sent no transaction for it" in page
    assert "This file will own" not in page
    imported = _import_file(owner, checking, content)
    assert imported.batch.owns_simplefin_through is None
    row = Transaction.objects.get(import_batch=imported.batch)
    assert (row.provisional_day, row.needs_gap_confirmation) == (date(2026, 10, 3), True)


@pytest.mark.django_db
def test_the_preview_of_a_duplicates_only_reimport_claims_no_range(staging):  # noqa: F811 - the imported fixture
    """A reimport finds its provisional rows standing and stores nothing, and no file owns days now (#923)."""
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    _import_file(owner, checking, GAP_CSV)

    page = _preview_page(owner, checking, GAP_CSV)

    assert "<strong>2</strong> duplicate;" in page
    assert "This file will own" not in page


@pytest.mark.django_db
def test_no_new_import_stores_a_boundary_and_undo_clears_a_legacy_one():
    owner, checking, connection = _synced_checking()
    healthy = _import_file(owner, checking, GAP_CSV, end=date(2026, 10, 9))
    assert healthy.batch.owns_simplefin_through is None
    undo_import_batch(owner, checking.pk, healthy.batch.pk)
    _fail(owner, connection)
    failing = _import_file(owner, checking, GAP_CSV, end=date(2026, 10, 9))
    assert failing.batch.owns_simplefin_through is None
    undo_import_batch(owner, checking.pk, failing.batch.pk)
    gap = _legacy_gap_file(owner, checking, GAP_CSV, end=date(2026, 10, 9))
    assert gap.batch.owns_simplefin_through == date(2026, 10, 9)

    undo_import_batch(owner, checking.pk, gap.batch.pk)

    gap.batch.refresh_from_db()
    assert (gap.batch.status, gap.batch.owns_simplefin_through) == (ImportBatch.Status.ARCHIVED, None)


@pytest.mark.django_db
def test_connections_says_which_days_file_imports_own():
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    _legacy_gap_file(owner, checking, GAP_CSV)

    page = signed_in(owner).get(reverse("simplefin-connections")).content.decode()

    assert "File imports own 2026-10-06 through 2026-10-08" in page
    assert "skips SimpleFIN transactions posted on or before 2026-10-08" in page


@pytest.mark.django_db
def test_connections_names_no_owned_days_without_a_gap_file():
    owner, _checking, _connection = _synced_checking()

    page = signed_in(owner).get(reverse("simplefin-connections")).content.decode()

    assert "File imports own" not in page


@pytest.mark.django_db
def test_a_file_imported_while_the_link_is_healthy_owns_no_days():
    """Its rows on or after the cut-over are provisional, so the sync's rows retire them (#923)."""
    owner, checking, connection = _synced_checking()
    provisional = _import_file(owner, checking, GAP_CSV, end=date(2026, 10, 9))
    assert (provisional.new_count, provisional.invalid_count) == (2, 0)

    ledger.sync(owner, connection, SYNCED + BACKFILL + LATER)

    assert [source for _day, _amount, source in _ledger(checking)] == [SF] * 5
    page = signed_in(owner).get(reverse("simplefin-connections")).content.decode()
    assert "skips SimpleFIN transactions" not in page


# Serializing a sync with a file import (review of #744) ----------------------


def _locks_on(sql, table, pk):
    return [i for i, q in enumerate(sql) if q.lstrip().startswith("SELECT") and f'FROM "{table}"' in q
            and "FOR " in q and "UPDATE" in q and str(pk) in q]


@pytest.mark.django_db
def test_a_member_without_a_household_serializes_a_sync_and_a_file_import():
    """Without a household the membership locks lock nothing, so the import takes the sync's connection lock first.

    Otherwise a gap import could commit between the sync's read of the
    file-owned days and its writes, and both would supply those days. Neither
    path locks the member's Person row: the recurring refresh updates it after
    locking their series, so that lock could deadlock (re-review of #744).
    """
    from django.db import connection as db_connection
    from django.test.utils import CaptureQueriesContext

    if not db_connection.features.has_select_for_update:
        pytest.skip("Row locks need PostgreSQL")
    owner = ledger.make_member()
    checking = ledger.make_account(owner, Account.Type.CHECKING)
    connection = ledger.link_simplefin(owner, checking, CUTOVER)
    ledger.sync(owner, connection, SYNCED)
    _fail(owner, connection)

    with CaptureQueriesContext(db_connection) as queries:
        _import_file(owner, checking, GAP_CSV)
    sql = [query["sql"] for query in queries.captured_queries]
    connection_locks = [i for i, q in enumerate(sql) if q.lstrip().startswith("SELECT")
                        and 'FROM "finance_simplefinconnection"' in q and "FOR UPDATE" in q]
    assert connection_locks, "the import did not take the connection lock"
    assert connection_locks[0] < _locks_on(sql, "finance_account", checking.pk)[0]
    assert not _locks_on(sql, "finance_person", owner.pk)

    with CaptureQueriesContext(db_connection) as queries:
        ledger.sync(owner, connection, SYNCED + BACKFILL + LATER)
    sql = [query["sql"] for query in queries.captured_queries]
    first_write = next(i for i, q in enumerate(sql) if q.lstrip().startswith('INSERT INTO "finance_transaction"'))
    assert any(i < first_write for i in _locks_on(sql, "finance_simplefinconnection", connection.pk))
    assert not _locks_on(sql, "finance_person", owner.pk)
    assert [row for row in _ledger(checking) if row[0] == date(2026, 10, 10)] == [(date(2026, 10, 10), -500, SF)]


@pytest.mark.django_db
def test_a_generic_mapped_card_file_before_the_cutover_owns_no_days():
    """Re-review of #744: the generic mapper compares a card row by the column it maps, not the Posted Date.

    A row dated 09-29 by its mapped Transaction Date, with a Posted Date of
    10-08, was imported while the link was healthy (cut-over 10-01) under a
    confirmed range ending 09-29. It supplied no day past the cut-over, so the
    sync still supplies 10-02 through 10-08.
    """
    from finance.csv_import.parser import Mapping

    owner, checking, connection = _synced_checking()
    content = (
        b"Transaction Date,Posted Date,Description,Amount\n"
        b"2026-09-29,2026-10-08,SYN CSV CARD,-9.00\n"
    )
    mapping = Mapping(date_column="Transaction Date", description_column="Description", date_format="iso",
                      number_format="dot_none", amount_mode="signed", amount_column="Amount")
    document = read_csv(content)
    imported = commit_csv_import(
        owner, checking.pk, content=content, document=document, mapping=mapping,
        source=ImportBatch.Source.CAPITAL_ONE, date_range_start=date(2026, 9, 29), date_range_end=date(2026, 9, 29),
    )
    assert imported.new_count == 1

    ledger.sync(owner, connection, SYNCED + BACKFILL)

    assert [row for row in _ledger(checking) if row[2] == SF] == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -2200, SF),
        (date(2026, 10, 6), -300, SF), (date(2026, 10, 8), -400, SF),
    ]


# The boundary is stored on the batch (owner decision, option A) -------------
#
# The three cases from the review of #744 at bcbea69: no rule derived only from
# the ledger gets all of them right, because the ledger records neither which
# date an import compared nor whether the link was failing at the time.


@pytest.mark.django_db
def test_a_healthy_generic_mapped_card_file_with_a_range_past_the_cutover_owns_no_days():
    """Review case 1: the link was healthy, so however far the typed range runs the file owns nothing.

    The generic mapper compared the row by its mapped Transaction Date (09-29);
    its Posted Date (10-08) is past the cut-over, and the member typed a range
    ending 10-31. The sync must still supply every SimpleFIN purchase.
    """
    from finance.csv_import.parser import Mapping

    owner, checking, connection = _synced_checking()
    content = (
        b"Transaction Date,Posted Date,Description,Amount\n"
        b"2026-09-29,2026-10-08,SYN CSV CARD,-9.00\n"
    )
    mapping = Mapping(date_column="Transaction Date", description_column="Description", date_format="iso",
                      number_format="dot_none", amount_mode="signed", amount_column="Amount")
    imported = commit_csv_import(
        owner, checking.pk, content=content, document=read_csv(content), mapping=mapping,
        source=ImportBatch.Source.CAPITAL_ONE, date_range_start=date(2026, 9, 29),
        date_range_end=date(2026, 10, 31),
    )
    assert imported.new_count == 1

    ledger.sync(owner, connection, SYNCED + BACKFILL + LATER)

    assert [row for row in _ledger(checking) if row[2] == SF] == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -2200, SF),
        (date(2026, 10, 6), -300, SF), (date(2026, 10, 8), -400, SF),
        (date(2026, 10, 10), -500, SF),
    ]


CAPITAL_ONE_GAP = (
    b"Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\r\n"
    b"2026-09-30,2026-10-02,0000,SYN CSV STORE,Synthetic,42.00,\r\n"
)


@pytest.mark.django_db
def test_a_card_purchase_posted_after_the_default_range_counts_once_after_recovery():
    """Review case 2: the default range ends on the transaction date, before the cut-over.

    On a failing link with no synced row (cut-over 10-01), a Capital One
    purchase dated 09-30 and posted 10-02 imports as provisional by its posted
    date (#923). The recovered sync's row for it retires the file row, so the
    purchase counts once, now from SimpleFIN.
    """
    from finance.csv_import.profiles import CAPITAL_ONE_MAPPING

    owner = ledger.make_member()
    ledger.make_household(owner)
    card = ledger.make_account(owner, Account.Type.CREDIT_CARD)
    connection = ledger.link_simplefin(owner, card, CUTOVER)
    _fail(owner, connection)
    imported = commit_csv_import(
        owner, card.pk, content=CAPITAL_ONE_GAP, document=read_csv(CAPITAL_ONE_GAP), mapping=CAPITAL_ONE_MAPPING,
        source=ImportBatch.Source.CAPITAL_ONE, date_range_start=date(2026, 9, 30), date_range_end=date(2026, 9, 30),
    )
    assert imported.new_count == 1

    ledger.sync(owner, connection, [
        ("p", Row(date(2026, 10, 2), -4200, "SYN SF STORE", "", "")),
        ("q", Row(date(2026, 10, 3), -100, "SYN SF LATER", "", "")),
    ])

    assert _ledger(card) == [(date(2026, 10, 2), -4200, SF), (date(2026, 10, 3), -100, SF)]
    assert ledger.totals(owner, [card]).spending == 4200 + 100


@pytest.mark.django_db
def test_a_duplicates_only_file_owns_the_range_it_was_confirmed_for():
    """Review case 3: a file imported while failing owns its confirmed range even if it stores no row."""
    owner, checking, connection = _synced_checking()
    _fail(owner, connection)
    _legacy_gap_file(owner, checking, GAP_CSV)
    again = _legacy_gap_file(owner, checking, GAP_CSV, end=date(2026, 10, 9))
    assert (again.new_count, again.duplicate_count) == (0, 2)
    evening = [("e", Row(date(2026, 10, 9), -900, "SYN SF EVENING", "", ""))]

    ledger.sync(owner, connection, SYNCED + BACKFILL + evening + LATER)

    assert _ledger(checking) == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -2200, SF),
        (date(2026, 10, 6), -300, FILE), (date(2026, 10, 8), -400, FILE),
        (date(2026, 10, 10), -500, SF),
    ]
    page = signed_in(owner).get(reverse("simplefin-connections")).content.decode()
    assert "File imports own 2026-10-06 through 2026-10-09" in page
