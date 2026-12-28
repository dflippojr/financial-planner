"""A bank file for an account whose SimpleFIN link is gone does not repeat what that link supplied (#1116).

The bank describes a transaction differently than SimpleFIN, so the file's rows
meet SimpleFIN's by day and amount, as they do on a linked account. A row left
out this way was never stored, so undoing the SimpleFIN import has to name it.
Synthetic data only.
"""

from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance.models import ImportBatch
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.test_simplefin import connect_owner, make_account
from tests.test_simplefin_relink import NEW, OLD, _text, huntington, txn
from tests.test_undo_replaced_file_rows import (
    AGAIN, BY_HAND, FILE, GROCER, SF, Undo, add_by_hand, ago, file_then_sync, listed, named,
)

LEFT_OUT = "SimpleFIN already supplied a transaction of this day and amount"
UNLINKED = "No SimpleFIN link supplies this account's transactions now."


@pytest.fixture
def bank(db, monkeypatch, settings, tmp_path):
    settings.CSV_IMPORT_STAGING_DIR = tmp_path
    return Undo(monkeypatch, settings)


def synced_then_unlinked(bank, *transactions):
    bank.linked()
    bank.sends(OLD, *(transactions or (txn("a", ago(5)), txn("b", ago(4), "-20.00"))))
    bank.sync()
    bank.disconnect()


def preview(bank, *rows):
    """The page after uploading a file and choosing Preview rows."""
    page = bank.client.post(reverse("csv-import"), {
        "account_id": str(bank.account.pk), "import_profile": "huntington",
        "csv_file": SimpleUploadedFile("activity.csv", huntington(*rows), "text/csv"),
    }, follow=True)
    form = page.context["mapping_form"]
    data = {name: form[name].value() for name in form.fields if form[name].value() is not None}
    return bank.client.post(page.request["PATH_INFO"], {**data, "action": "preview"})


# The steps of the issue.

def test_a_file_after_unlinking_does_not_repeat_the_synced_days(bank):
    synced_then_unlinked(bank)
    result = bank.import_file(*FILE, (ago(3), "-5.00", "BAKERY"))
    assert (result.new_count, result.duplicate_count) == (1, 2)
    assert bank.totals() == (3, -3500)
    assert bank.import_file(*FILE, (ago(3), "-5.00", "BAKERY")).new_count == 0


@pytest.mark.parametrize("sent", [1, 2])
def test_two_equal_purchases_of_one_day_both_count(bank, sent):
    synced_then_unlinked(bank, *[txn(f"a{number}", ago(5)) for number in range(sent)])
    bank.import_file((ago(5), *GROCER), (ago(5), "-10.00", "BAKERY"))
    assert bank.totals() == (2, -2000)
    bank.import_file((ago(5), "-10.00", "BAKERY"), (ago(5), *GROCER))
    assert bank.totals() == (2, -2000)


def test_a_stored_file_row_and_a_synced_row_each_stand_for_one(bank):
    """The first file came before the link; SimpleFIN then sent another purchase of that day and amount."""
    bank.import_file((ago(5), *GROCER))
    synced_then_unlinked(bank, txn("a", ago(5)))
    count, _total = bank.totals()
    bank.import_file((ago(5), *GROCER), (ago(5), "-10.00", "BAKERY"))
    assert bank.totals()[0] == max(count, 2)


def test_a_corrected_synced_row_still_stands_for_its_purchase(bank):
    synced_then_unlinked(bank)
    row = bank.rows().get(amount_minor=-1000)
    correct_transaction(bank.owner, row, {"transaction_date": ago(2), "description": "Mine", "amount": Decimal("-12.34")})
    bank.import_file(*FILE)
    assert bank.totals() == (2, -3234)


def test_a_card_row_is_compared_by_the_day_it_posted(bank):
    bank.account = make_account(bank.owner, name="Synthetic Card", account_type="credit_card")
    synced_then_unlinked(bank)
    ledger.import_file(bank.owner, bank.account, (
        "Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
        f"{ago(7)},{ago(5)},0000,GROCER,Merchandise,10.00,\n"
        f"{ago(5)},{ago(3)},0000,BAKERY,Merchandise,10.00,\n"
    ).encode(), profile="capital_one")
    assert bank.totals() == (3, -4000)


def test_an_account_that_never_had_a_link_imports_as_before(bank):
    result = bank.import_file(*FILE, (ago(5), *GROCER))
    assert (result.new_count, bank.totals()) == (3, (3, -4000))
    assert UNLINKED not in _text(preview(bank, *FILE))


def test_an_undone_sync_stands_for_nothing(bank):
    synced_then_unlinked(bank)
    bank.undo()
    bank.import_file(*FILE)
    assert bank.totals() == (2, -3000)


# What the preview says.

def test_the_preview_names_the_rows_left_out_and_why(bank):
    synced_then_unlinked(bank)
    page = preview(bank, *FILE, (ago(3), "-5.00", "BAKERY"))
    rows = {row.description.split()[0]: row for row in page.context["preview"].rows}
    assert {name: row.overlap_status for name, row in rows.items()} == {
        "GROCER": "duplicate", "SHOP": "duplicate", "BAKERY": "new"}
    text = _text(page)
    assert UNLINKED in text and text.count(LEFT_OUT) == 2


def test_the_preview_does_not_blame_simplefin_for_a_row_a_file_stored(bank):
    bank.import_file(*FILE)
    text = _text(preview(bank, *FILE))
    assert "2 duplicate" in text and LEFT_OUT not in text and UNLINKED not in text


# Undoing the SimpleFIN import afterwards: the file's rows were left out, so nothing else holds them.

@pytest.mark.parametrize("unlink_first", [True, False], ids=["unlinked", "linked"])
def test_undoing_the_sync_names_the_rows_the_file_left_out(bank, unlink_first):
    bank.linked()
    bank.sends(OLD, txn("a", ago(5)), txn("b", ago(4), "-20.00"))
    bank.sync()
    if unlink_first:
        bank.disconnect()
    bank.import_file(*FILE)
    assert f"Undoing this import stops {named(2, 5, 4)}" in _text(bank.page())

    text = _text(bank.undo())

    assert bank.totals() == (0, 0)
    assert named(2, 5, 4) in text
    assert (f"{AGAIN} to restore them." in text) == unlink_first
    bank.import_file(*FILE)
    assert bank.totals() == (2, -3000)


def test_a_row_left_out_is_not_missing_while_another_import_holds_it(bank):
    bank.linked()
    file_then_sync(bank)
    bank.disconnect()
    bank.import_file(*FILE)
    text = _text(bank.undo())
    assert text.count("no longer count") == 1 and named(2, 5, 4) in text
    bank.import_file(*FILE)
    assert "no longer count" not in _text(bank.page())
    assert bank.totals() == (2, -3000)


def test_a_file_undone_after_the_sync_leaves_its_rows_to_the_file_that_left_them_out(bank):
    """Two undos: the second file stored what the first had left out, and hands it back (#796)."""
    synced_then_unlinked(bank)
    bank.import_file(*FILE)
    bank.undo()
    again = bank.import_file(*FILE).batch
    bank.undo(again)
    assert bank.totals() == (2, -3000)


def test_a_card_row_left_out_is_named_by_its_transaction_day(bank):
    bank.account = make_account(bank.owner, name="Synthetic Card", account_type="credit_card")
    synced_then_unlinked(bank, txn("a", ago(5)))
    ledger.import_file(bank.owner, bank.account, (
        "Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
        f"{ago(7)},{ago(5)},0000,GROCER,Merchandise,10.00,\n").encode(), profile="capital_one")
    assert f"1 row dated {ago(7)} from the Capital One import" in _text(bank.undo())


def test_a_row_left_out_is_listed_as_simplefin_sent_it_when_it_has_to_be_added_by_hand(bank):
    synced_then_unlinked(bank)
    bank.import_file(*FILE)
    add_by_hand(bank, [(ago(4), "Cash", "20.00", "out")])

    response = bank.undo()

    assert BY_HAND in _text(response)
    assert [row[:3:2] for row in listed(response)] == [(ago(5), "10.00")]
    add_by_hand(bank, listed(response))
    assert bank.totals() == (2, -3000)
    assert ImportBatch.objects.filter(source=SF, status="active").count() == 0


def test_an_import_from_before_the_record_says_nothing_it_does_not_know(bank):
    synced_then_unlinked(bank)
    batch = bank.import_file(*FILE).batch
    ImportBatch.objects.filter(pk=batch.pk).update(simplefin_duplicates=None)
    assert "Undoing this import stops" not in _text(bank.page())
    assert "no longer count" not in _text(bank.undo())


def test_a_second_link_after_the_file_repeats_nothing(bank):
    """Unlink, import, link again under a new id: the file, the old rows and the new feed count once."""
    synced_then_unlinked(bank)
    bank.import_file(*FILE)
    bank.connection = connect_owner(bank.owner, bank.monkeypatch)
    bank.sends(NEW, txn("c", ago(5)), txn("d", ago(4), "-20.00"), txn("e", ago(1), "-3.00"))
    bank.sync()
    bank.link(NEW, ago(30), overlap="again")
    assert bank.totals() == (3, -3300)
    bank.import_file(*FILE, (ago(1), "-3.00", "KIOSK"))
    assert bank.totals() == (3, -3300)
