"""A file import beside a failing SimpleFIN link (#735), under the provisional-row rule (#923).

A link counts as failing when the latest stored read lists an error for the
account's bank, when that read no longer lists the account, when the
connection is disabled, or when no read has succeeded for
LINK_FAILING_AFTER. Since #923 that no longer changes which rows a file may
supply: failing or healthy, rows from the cut-over import as provisional, and
a row SimpleFIN already sent (same day and amount) is a duplicate. The preview
still says when the link is failing.
"""

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from finance.csv_import.parser import Mapping, preview_csv, read_csv
from finance.csv_import.services import classify_overlap
from finance.models import Account, ImportBatch, SimpleFinConnection, Transaction
from finance.simplefin_services import sync_connection
from tests.properties import harness as ledger
from tests.properties.strategies import Row, simplefin_payload
from tests.test_simplefin import signed_in

CUTOVER = date(2026, 10, 1)
LAST_SYNCED = date(2026, 10, 5)
SYNCED = [
    ("a", Row(date(2026, 10, 2), -1100, "SYN SF COFFEE", "", "")),
    ("b", Row(LAST_SYNCED, -2200, "SYN SF GROCER", "", "")),
]
CSV = (
    b"Date,Description,Amount\n"
    b"2026-09-30,SYN CSV BEFORE CUTOVER,-1.00\n"
    b"2026-10-05,SYN CSV GROCER,-22.00\n"
    b"2026-10-06,SYN CSV GAP ONE,-3.00\n"
    b"2026-10-08,SYN CSV GAP TWO,-4.00\n"
)
MAPPING = Mapping(date_column="Date", description_column="Description", date_format="iso",
                  number_format="dot_none", amount_mode="signed", amount_column="Amount")
# The N the issue asks the worker to propose: three days without a successful read.
N_DAYS = timedelta(days=3)
# The 2026-10-05 row is SimpleFIN's grocer row; the two after it are provisional.
STATUSES = ["new", "duplicate", "new", "new"]
PROVISIONAL = ["", "", "provisional", "provisional"]


def _synced_checking():
    owner = ledger.make_member()
    ledger.make_household(owner)
    checking = ledger.make_account(owner, Account.Type.CHECKING)
    connection = ledger.link_simplefin(owner, checking, CUTOVER)
    ledger.sync(owner, connection, SYNCED)
    return owner, checking, connection


def _sync_payload(owner, connection, payload):
    with patch("finance.simplefin_services.fetch_accounts", return_value=payload):
        return sync_connection(owner, connection.pk, ignore_rate_limit=True)


def _read_with_bank_error(conn_id="CON-1"):
    payload = simplefin_payload([])
    payload["errlist"].append({"code": "con.auth", "conn_id": conn_id, "msg": "Synthetic sign-in required."})
    return payload


def _read_without_the_account():
    payload = simplefin_payload([])
    payload["accounts"][0]["id"] = "sf-other"
    return payload


def _preview(account):
    return classify_overlap(account, preview_csv(read_csv(CSV), MAPPING))


def _statuses(preview):
    return [row.overlap_status for row in preview.rows]


def _provisional(preview):
    return [row.provisional for row in preview.rows]


@pytest.mark.django_db
def test_a_link_listed_with_an_error_is_failing_and_its_rows_are_provisional():
    owner, checking, connection = _synced_checking()
    _sync_payload(owner, connection, _read_with_bank_error())

    preview = _preview(checking)

    assert _statuses(preview) == STATUSES
    assert _provisional(preview) == PROVISIONAL
    assert all(row.is_valid for row in preview.rows)
    window = preview.simplefin_window
    assert (window.failing, window.last_synced) == (True, LAST_SYNCED)


@pytest.mark.django_db
def test_a_link_absent_from_the_latest_read_is_failing_and_its_rows_are_provisional():
    owner, checking, connection = _synced_checking()
    _sync_payload(owner, connection, _read_without_the_account())

    preview = _preview(checking)

    assert _statuses(preview) == STATUSES
    assert _provisional(preview) == PROVISIONAL
    assert preview.simplefin_window.failing is True


@pytest.mark.django_db
def test_a_healthy_link_takes_the_same_rows_as_provisional():
    owner, checking, connection = _synced_checking()
    ledger.sync(owner, connection, SYNCED)

    preview = _preview(checking)

    assert _statuses(preview) == STATUSES
    assert _provisional(preview) == PROVISIONAL
    assert preview.simplefin_window.failing is False


@pytest.mark.django_db
def test_an_error_on_another_bank_leaves_the_link_healthy():
    owner, checking, connection = _synced_checking()
    payload = _read_with_bank_error("CON-2")
    payload["connections"].append({"conn_id": "CON-2", "name": "Other Synthetic Bank", "org_id": "ORG-2"})
    _sync_payload(owner, connection, payload)

    preview = _preview(checking)
    assert preview.simplefin_window.failing is False
    assert _statuses(preview) == STATUSES


@pytest.mark.django_db
@pytest.mark.parametrize(("age", "failing"), [
    (N_DAYS - timedelta(hours=1), False),
    (N_DAYS + timedelta(hours=1), True),
], ids=["recent-read", "no-read-for-n-days"])
def test_a_link_with_no_successful_read_for_n_days_is_failing(age, failing):
    from finance.simplefin_health import LINK_FAILING_AFTER

    assert LINK_FAILING_AFTER == N_DAYS
    _owner, checking, connection = _synced_checking()
    read = SimpleFinConnection.objects.get(pk=connection.pk).last_read
    read["at"] = (timezone.now() - age).isoformat()
    SimpleFinConnection.objects.filter(pk=connection.pk).update(last_read=read)

    preview = _preview(checking)

    assert preview.simplefin_window.failing is failing
    assert _statuses(preview) == STATUSES


@pytest.mark.django_db
@pytest.mark.parametrize(("age", "failing"), [
    (N_DAYS - timedelta(hours=1), False),
    (N_DAYS + timedelta(hours=1), True),
], ids=["new-connection", "old-connection"])
def test_a_connection_with_no_stored_read_is_judged_by_its_age_not_its_last_failed_attempt(age, failing):
    """A failed sync stamps last_sync_at too, so only a stored read proves one succeeded (review of #740)."""
    _owner, checking, connection = _synced_checking()
    SimpleFinConnection.objects.filter(pk=connection.pk).update(
        last_read={}, last_sync_at=timezone.now(), created_at=timezone.now() - age,
    )

    preview = _preview(checking)

    assert preview.simplefin_window.failing is failing
    assert _statuses(preview) == STATUSES


@pytest.mark.django_db
def test_a_disabled_connection_is_failing():
    _owner, checking, connection = _synced_checking()
    SimpleFinConnection.objects.filter(pk=connection.pk).update(disabled=True)

    preview = _preview(checking)
    assert preview.simplefin_window.failing is True
    assert _statuses(preview) == STATUSES


@pytest.mark.django_db
def test_a_failing_link_with_no_synced_rows_takes_every_row_from_the_cutover_as_provisional():
    owner = ledger.make_member()
    ledger.make_household(owner)
    checking = ledger.make_account(owner, Account.Type.CHECKING)
    connection = ledger.link_simplefin(owner, checking, CUTOVER)
    _sync_payload(owner, connection, _read_with_bank_error())

    preview = _preview(checking)

    assert _statuses(preview) == ["new", "new", "new", "new"]
    assert _provisional(preview) == ["", "provisional", "provisional", "provisional"]


@pytest.mark.django_db
def test_gap_rows_import_once_and_a_reimport_finds_them_duplicate():
    owner, checking, connection = _synced_checking()
    _sync_payload(owner, connection, _read_with_bank_error())

    first = ledger.import_file(owner, checking, CSV, mapping=MAPPING, source=ImportBatch.Source.HUNTINGTON)
    again = ledger.import_file(owner, checking, CSV, mapping=MAPPING, source=ImportBatch.Source.HUNTINGTON)

    assert (first.new_count, first.duplicate_count, first.invalid_count) == (3, 1, 0)
    assert (again.new_count, again.duplicate_count, again.invalid_count) == (0, 4, 0)
    assert first.batch.owns_simplefin_through is None
    provisional = Transaction.objects.filter(account=checking, provisional_day__isnull=False)
    assert sorted(provisional.values_list("provisional_day", flat=True)) == [date(2026, 10, 6), date(2026, 10, 8)]
    assert provisional.filter(status=Transaction.Status.ACTIVE).count() == 2
    active = Transaction.objects.filter(account=checking, status=Transaction.Status.ACTIVE)
    assert sorted(active.values_list("transaction_date", "amount_minor")) == [
        (date(2026, 9, 30), -100), (date(2026, 10, 2), -1100), (date(2026, 10, 5), -2200),
        (date(2026, 10, 6), -300), (date(2026, 10, 8), -400),
    ]
    assert ledger.totals(owner, [checking]).spending == 100 + 1100 + 2200 + 300 + 400


@pytest.mark.django_db
def test_an_unlinked_account_has_no_window():
    owner, checking, connection = _synced_checking()
    _sync_payload(owner, connection, _read_with_bank_error())
    unlinked = ledger.make_account(owner, Account.Type.CHECKING, name="Synthetic Unlinked")
    from finance.csv_import.services import simplefin_window

    assert simplefin_window(unlinked) is None


# The preview page -------------------------------------------------------------


@pytest.fixture
def staging(tmp_path):
    with override_settings(CSV_IMPORT_STAGING_DIR=tmp_path, CSV_IMPORT_STAGE_TTL_SECONDS=3600):
        yield tmp_path


def _submit_file(owner, account, **fields):
    client = signed_in(owner)
    url = reverse("csv-import-preview", args=(account.pk,))
    token = client.post(url, {
        "action": "upload", "csv_file": SimpleUploadedFile("synthetic.csv", CSV, "text/csv"),
    }).context["mapping_form"].initial["token"]
    return client.post(url, {
        "token": token, "date_column": "Date", "description_column": "Description",
        "date_format": "iso", "number_format": "dot_none", "amount_mode": "signed",
        "amount_column": "Amount", "debit_column": "", "credit_column": "", "currency_column": "",
        **fields,
    }, follow=True)


def _preview_page(owner, account):
    return _submit_file(owner, account, action="preview")


def _commit_page(owner, account):
    return _submit_file(owner, account, action="commit", source="huntington",
                        date_range_start="2026-09-30", date_range_end="2026-10-08")


@pytest.mark.django_db
def test_the_preview_says_the_link_is_failing_and_labels_provisional_rows(staging):
    owner, checking, connection = _synced_checking()
    _sync_payload(owner, connection, _read_with_bank_error())

    page = _preview_page(owner, checking).content.decode()

    assert "SimpleFIN has stopped supplying this account." in page
    assert "Rows dated 2026-10-01 or later" in page
    assert page.count("Provisional: replaced when SimpleFIN sends the matching transaction") == 2
    assert "Covered by SimpleFIN" not in page


@pytest.mark.django_db
def test_the_preview_for_a_healthy_link_labels_provisional_rows_without_a_failing_note(staging):
    owner, checking, _connection = _synced_checking()

    page = _preview_page(owner, checking).content.decode()

    assert "SimpleFIN has stopped supplying" not in page
    assert page.count("Provisional: replaced when SimpleFIN sends the matching transaction") == 2
    assert "Covered by SimpleFIN" not in page


@pytest.mark.django_db
def test_the_import_summary_counts_every_row_it_left_out(staging):
    owner, checking, connection = _synced_checking()
    _sync_payload(owner, connection, _read_with_bank_error())
    # An earlier file supplied GAP ONE and a different purchase of GAP TWO's day and amount (#999).
    earlier = b"Date,Description,Amount\n2026-10-06,SYN CSV GAP ONE,-3.00\n2026-10-08,SYN CSV OTHER SHOP,-4.00\n"
    ledger.import_file(owner, checking, earlier, mapping=MAPPING, source=ImportBatch.Source.HUNTINGTON)

    preview = _preview_page(owner, checking)

    # SimpleFIN already sent the grocer row, and the earlier file holds GAP ONE.
    assert [(row.description, row.overlap_status) for row in preview.context["preview"].rows] == [
        ("SYN CSV BEFORE CUTOVER", "new"), ("SYN CSV GROCER", "duplicate"),
        ("SYN CSV GAP ONE", "duplicate"), ("SYN CSV GAP TWO", "new"),
    ]
    assert "<strong>2</strong> duplicate" in preview.content.decode()

    finished = _commit_page(owner, checking).content.decode()

    assert "Import finished: <strong>2</strong> new" in finished
    assert "<strong>2</strong> duplicate" in finished
    stored = Transaction.objects.filter(account=checking, status=Transaction.Status.ACTIVE)
    assert sorted(stored.filter(transaction_date=date(2026, 10, 8)).values_list("description", flat=True)) == [
        "SYN CSV GAP TWO", "SYN CSV OTHER SHOP"]
