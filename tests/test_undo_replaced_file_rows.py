"""Undoing a SimpleFIN import names the file rows it had replaced, which then count nowhere.

A SimpleFIN row retires the provisional file row of the same purchase (#923),
and the retired row stays archived when the SimpleFIN import is undone. The
file import still looks active for those days, so the import pages say what is
missing and how to get it back, before and after the undo. The steps go
through the real pages; only SimpleFIN's answer is replaced. Synthetic data only.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection as db_connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance.csv_import.services import undo_import_batch
from finance.models import AccountLink, ImportBatch, SimpleFinConnection, Transaction
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.test_simplefin import make_account, make_household, make_person, signed_in
from tests.test_simplefin_relink import NEW, OLD, Bank, _text, txn

SF = ImportBatch.Source.SIMPLEFIN
RETURNS = "The next SimpleFIN sync brings"
AGAIN = "Import that file again"


def ago(days):
    return timezone.localdate() - timedelta(days=days)


class Undo(Bank):
    """A linked account whose bank file came first, used through the import pages."""

    def linked(self, days=30):
        self.sends(OLD)
        self.link(OLD, ago(days))

    def page(self):
        return self.client.get(reverse("csv-import-preview", args=[self.account.pk]))

    def hub(self):
        return self.client.get(reverse("csv-import"))

    def batches(self, source=SF):
        return ImportBatch.objects.filter(
            account=self.account, source=source, status=ImportBatch.Status.ACTIVE
        ).order_by("pk")

    def synced(self):
        """The one active SimpleFIN import that holds rows."""
        [batch] = self.batches().filter(transactions__status="active").distinct()
        return batch

    def undo(self, batch=None):
        batch = batch or self.synced()
        return self.client.post(reverse("csv-import-undo", args=[self.account.pk, batch.pk]), follow=True)

    def disconnect(self):
        self.client.post(reverse("simplefin-disconnect"))
        assert not SimpleFinConnection.objects.exists()


@pytest.fixture
def bank(db, monkeypatch, settings):
    return Undo(monkeypatch, settings)


GROCER, SHOP = ("-10.00", "GROCER"), ("-20.00", "SHOP")


def file_then_sync(bank, first=5, second=4):
    """Two purchases from a file; the sync sends both, and the file's rows retire."""
    bank.import_file((ago(first), *GROCER), (ago(second), *SHOP))
    bank.sends(OLD, txn("a", ago(first)), txn("b", ago(second), "-20.00"))
    assert bank.sync() == 2
    assert bank.totals() == (2, -3000)


def covered(first=5, second=4):
    return f"from the Huntington Bank import for {ago(first)} to {ago(second)}"


def named(count, *days):
    listed = " and ".join(str(ago(day)) for day in days)
    return f"{count} row{'' if count == 1 else 's'} dated {listed} from the Huntington Bank import"


# The reported steps, in both orders.

def test_undo_then_disconnect_names_the_days_and_how_they_come_back(bank):
    bank.linked()
    file_then_sync(bank)

    text = _text(bank.undo())

    assert bank.totals() == (0, 0)
    assert f"{named(2, 5, 4)} for {ago(5)} to {ago(4)} no longer count" in text
    assert f"{RETURNS} them back" in text
    assert "If you unlink the account or disconnect first, import that file again." in text
    bank.disconnect()
    bank.import_file((ago(5), *GROCER), (ago(4), *SHOP))
    assert bank.totals() == (2, -3000)


def test_disconnect_then_undo_says_to_import_the_file_again(bank):
    bank.linked()
    file_then_sync(bank)
    bank.disconnect()

    text = _text(bank.undo())

    assert named(2, 5, 4) in text
    assert f"{AGAIN} to restore them." in text
    assert RETURNS not in text


def test_a_sync_brings_the_named_rows_back(bank):
    bank.linked()
    file_then_sync(bank)
    assert f"{RETURNS} them back" in _text(bank.undo())
    assert bank.sync() == 2
    assert bank.totals() == (2, -3000)


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("where", ["page", "hub"])
def test_the_days_are_named_before_the_undo_too(bank, linked, where):
    bank.linked()
    file_then_sync(bank)
    if not linked:
        bank.disconnect()

    text = _text(getattr(bank, where)())

    assert f"Undoing this import stops {named(2, 5, 4)}" in text
    assert (RETURNS in text) is linked
    assert bank.totals() == (2, -3000)


# Which rows are missing.

def test_a_second_undo_after_a_sync_names_them_again(bank):
    """The second sync's rows retire nothing: the file's rows are archived already."""
    bank.linked()
    file_then_sync(bank)
    bank.undo()
    assert bank.sync() == 2
    assert named(2, 5, 4) in _text(bank.page())
    assert named(2, 5, 4) in _text(bank.undo())


def test_a_file_imported_twice_is_named_once(bank):
    bank.linked()
    file_then_sync(bank)
    bank.undo()
    bank.import_file((ago(5), *GROCER), (ago(4), *SHOP))
    assert bank.sync() == 2
    text = _text(bank.undo())
    assert text.count("no longer count") == 1
    assert named(2, 5, 4) in text


def test_equal_purchases_name_only_the_missing_one(bank):
    bank.linked()
    bank.import_file((ago(5), *GROCER), (ago(5), *GROCER))
    bank.sends(OLD, txn("a", ago(5)))
    bank.sync()
    assert bank.totals() == (2, -2000)
    text = _text(bank.undo())
    assert bank.totals() == (1, -1000)
    assert f"{named(1, 5)} for {ago(5)} to {ago(5)} no longer counts" in text
    assert f"{RETURNS} it back" in text


def test_another_purchase_of_the_same_day_and_amount_does_not_hide_a_missing_one(bank):
    bank.linked()
    bank.import_file((ago(5), "-10.00", "GROCER"), (ago(5), "-10.00", "BAKERY"))
    bank.sends(OLD, txn("a", ago(5)))
    bank.sync()
    assert named(1, 5) in _text(bank.undo())


def test_a_row_another_import_supplies_is_not_missing(bank):
    """An earlier SimpleFIN id and the current one can both hold a purchase, under two descriptions (#837)."""
    bank.linked()
    file_then_sync(bank)
    old = bank.synced()
    AccountLink.objects.all().delete()
    bank.sends(NEW, txn("c", ago(5), description="Other words"), txn("d", ago(4), "-20.00", "Other words"))
    bank.sync()
    bank.link(NEW, ago(30), overlap="again")
    assert bank.totals() == (4, -6000)
    assert "Undoing this import stops" not in _text(bank.page())
    assert "no longer count" not in _text(bank.undo(old))
    assert bank.totals() == (2, -3000)


def test_a_file_row_that_came_back_is_not_missing(bank):
    bank.linked()
    file_then_sync(bank)
    synced = bank.synced()
    bank.disconnect()
    # Without a link only the description is compared (#837), so this row is stored beside SimpleFIN's.
    bank.import_file((ago(4), *SHOP))
    assert named(1, 5) in _text(bank.undo(synced))


def test_an_undone_file_claims_no_days(bank):
    bank.linked()
    file_then_sync(bank)
    undo_import_batch(bank.owner, bank.account.pk, bank.batches(ImportBatch.Source.HUNTINGTON).get().pk)
    assert "Undoing this import stops" not in _text(bank.page())
    assert "no longer count" not in _text(bank.undo())


def test_a_second_file_that_skipped_the_replaced_rows_is_named_when_the_first_was_undone(bank):
    bank.linked()
    file_then_sync(bank)
    first = bank.batches(ImportBatch.Source.HUNTINGTON).get()
    assert bank.import_file((ago(5), *GROCER), (ago(4), *SHOP)).duplicate_count == 2
    undo_import_batch(bank.owner, bank.account.pk, first.pk)
    assert named(2, 5, 4) in _text(bank.undo())


def test_a_corrected_row_is_named_by_the_day_its_file_gave(bank):
    bank.linked()
    file_then_sync(bank)
    row = bank.rows().get(amount_minor=-1000)
    correct_transaction(bank.owner, row, {
        "transaction_date": ago(9), "description": row.description, "amount": Decimal("-11.00"),
    })
    assert named(2, 5, 4) in _text(bank.undo())


def test_a_card_row_is_named_by_its_transaction_day(bank):
    bank.account = make_account(bank.owner, name="Synthetic Card", account_type="credit_card")
    bank.linked()
    ledger.import_file(bank.owner, bank.account, (
        "Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
        f"{ago(7)},{ago(5)},0000,SYNTHETIC GROCER,Merchandise,10.00,\n"
    ).encode(), profile="capital_one")
    bank.sends(OLD, txn("a", ago(5)))
    bank.sync()
    assert f"1 row dated {ago(7)} from the Capital One import" in _text(bank.undo())


# Whether the next sync brings them back.

def test_days_the_next_sync_does_not_reach_say_to_import_the_file(bank):
    """Bridge sends 90 days at most (#640): one day is inside, one is not."""
    bank.linked(120)
    bank.import_file((ago(100), *GROCER), (ago(5), *SHOP))
    bank.sends(OLD, txn("a", ago(100)), txn("b", ago(5), "-20.00"))
    bank.sync()
    text = _text(bank.undo())
    assert f"{named(1, 5)} for {ago(100)} to {ago(5)} no longer counts" in text
    assert f"{RETURNS} it back" in text
    assert f"{named(1, 100)} for {ago(100)} to {ago(5)} no longer counts" in text
    assert f"{AGAIN} to restore it." in text


def test_days_before_a_later_start_date_say_to_import_the_file(bank):
    bank.linked()
    file_then_sync(bank)
    AccountLink.objects.update(cutover_date=ago(4))
    text = _text(bank.undo())
    assert f"{named(1, 4)}" in text and f"{RETURNS} it back" in text
    assert f"{named(1, 5)}" in text and f"{AGAIN} to restore it." in text


def test_a_failing_link_does_not_promise_a_sync(bank):
    bank.linked()
    file_then_sync(bank)
    SimpleFinConnection.objects.update(disabled=True)
    text = _text(bank.undo())
    assert named(2, 5, 4) in text
    assert RETURNS not in text


@pytest.mark.parametrize("stored_id", ["CON-1:" + OLD, ""], ids=["earlier-id", "before-ids-were-stored"])
def test_an_import_of_an_earlier_simplefin_id_does_not_promise_a_sync(bank, stored_id):
    """The account's link asks for its own id (#837), whose feed need not hold what the earlier one sent."""
    bank.linked()
    file_then_sync(bank)
    old = bank.synced()
    ImportBatch.objects.filter(pk=old.pk).update(simplefin_account_id=stored_id)
    AccountLink.objects.all().delete()
    bank.sends(NEW)
    bank.sync()
    bank.link(NEW, ago(30), overlap="again")
    assert bank.cutover() == ago(30)

    assert RETURNS not in _text(bank.page())
    text = _text(bank.undo(old))

    assert named(2, 5, 4) in text
    assert RETURNS not in text
    assert f"{AGAIN} to restore them." in text
    assert bank.sync() == 0
    bank.import_file((ago(5), *GROCER), (ago(4), *SHOP))
    assert bank.totals() == (2, -3000)


def test_undoing_an_older_sync_names_only_its_own_day(bank):
    bank.linked()
    bank.import_file((ago(5), *GROCER), (ago(4), *SHOP))
    grocer, shop = txn("a", ago(5)), txn("b", ago(4), "-20.00")
    bank.sends(OLD, grocer)
    bank.sync()
    older = bank.synced()
    # As if that sync ran on the grocer's day; the next one covers the days since.
    ImportBatch.objects.filter(pk=older.pk).update(date_range_end=ago(5))
    bank.sends(OLD, grocer, shop)
    assert bank.sync() == 1
    assert bank.totals() == (2, -3000)

    before = {batch.pk: warnings for batch, warnings in bank.page().context["undoable_imports"]}
    newer = bank.rows().get(amount_minor=-2000).import_batch
    assert newer.pk != older.pk
    assert [named(1, 5) in warning for warning in before[older.pk]] == [True]
    assert [named(1, 4) in warning for warning in before[newer.pk]] == [True]

    response = bank.undo(older)
    [warning] = response.context["import_result"]["hole_warnings"]
    assert warning.startswith(named(1, 5)) and f"{RETURNS} it back" in warning
    assert bank.totals() == (1, -2000)
    assert bank.sync() == 1
    assert bank.totals() == (2, -3000)


# What stays as it was.

def test_undoing_a_file_import_says_nothing_new(bank):
    bank.linked()
    file_then_sync(bank)
    text = _text(bank.undo(bank.batches(ImportBatch.Source.HUNTINGTON).get()))
    assert "The selected import was undone. Earlier imports were left in place." in text
    assert "no longer count" not in text
    assert bank.totals() == (2, -3000)


def test_a_sync_that_replaced_nothing_says_nothing(bank):
    bank.linked()
    bank.sends(OLD, txn("a", ago(5)))
    bank.sync()
    assert "Undoing this import stops" not in _text(bank.page())
    assert "no longer count" not in _text(bank.undo())


def test_one_warning_when_the_file_was_read_twice_with_simplefins_words(bank):
    """The rule for skipped duplicates (#796) finds the same purchase when the descriptions are equal."""
    bank.linked()
    bank.import_file((ago(5), *GROCER))
    bank.sends(OLD, txn("a", ago(5), description="GROCER - Purchase"))
    bank.sync()
    bank.import_file((ago(5), *GROCER))
    text = _text(bank.undo())
    assert named(1, 5) in text
    assert "still marked as covered" not in text


# Who may read it.

def test_a_member_who_cannot_see_the_account_learns_nothing(bank):
    other = make_person("other")
    make_household(other, name="Second Synthetic Household")
    membership = other.memberships.get()
    membership.household = bank.owner.memberships.get().household
    membership.save()
    bank.linked()
    file_then_sync(bank)
    outsider = signed_in(other)
    synced = bank.synced()

    hub = _text(outsider.get(reverse("csv-import")))
    assert "Undoing this import stops" not in hub and str(ago(5)) not in hub
    assert outsider.get(reverse("csv-import-preview", args=[bank.account.pk])).status_code == 404
    refused = outsider.post(reverse("csv-import-undo", args=[bank.account.pk, synced.pk]))
    assert refused.status_code == 404
    assert "no longer count" not in _text(outsider.get(reverse("csv-import")))
    assert bank.totals() == (2, -3000)


def test_the_page_asks_no_more_queries_for_more_syncs(bank):
    """An account has one SimpleFIN batch for each day that brought a gap to cover."""
    bank.linked()
    file_then_sync(bank)

    def count():
        with CaptureQueriesContext(db_connection) as queries:
            assert named(2, 5, 4) in _text(bank.page())
        return len(queries)

    before = count()
    for day in range(6, 26):
        batch = ImportBatch.objects.create(
            account=bank.account, imported_by=bank.owner, source=SF, source_file_sha256="a" * 64,
            simplefin_account_id=f"CON-1:{OLD}", date_range_start=ago(day), date_range_end=ago(day),
        )
        Transaction.objects.create(
            account=bank.account, import_batch=batch, transaction_date=ago(day), amount_minor=-100,
            description="Synthetic", kind="cash_flow", source_row_number=1, fingerprint=f"{day:064d}", original_fields={},
        )
    assert count() == before
