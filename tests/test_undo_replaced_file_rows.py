"""Undoing a SimpleFIN import names the file rows it had replaced, which then count nowhere.

A SimpleFIN row retires the provisional file row of the same purchase (#923),
and the retired row stays archived when the SimpleFIN import is undone. The
file import still looks active for those days, so the import pages say what is
missing and how to get it back, before and after the undo. The steps go
through the real pages; only SimpleFIN's answer is replaced. Synthetic data only.
"""

from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from django.db import connection as db_connection
from django.db import transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance.csv_import.services import undo_import_batch
from finance.models import AccountLink, ImportBatch, SimpleFinConnection, Transaction
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.test_simplefin import account_payload, make_account, make_household, make_person, signed_in
from tests.test_simplefin_relink import NEW, OLD, Bank, _text, txn

SF = ImportBatch.Source.SIMPLEFIN
RETURNS = "The next SimpleFIN sync brings"
AGAIN = "Import that file again"
LATER = ("SimpleFIN or a file import may still bring one of them, perhaps with another description. Compare the day and "
         "amount in Activity: do not add a row if Activity already shows that purchase as often as you made it, and "
         "delete the one you added if it shows it once too often.")
SHOWN_ONCE = "The way back is shown only once, and no longer after you upload a file here. Write down what is still to do."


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
    assert ("To unlink the account or disconnect before that, import that file again first, "
            "while the account is still linked.") in text
    bank.import_file((ago(5), *GROCER), (ago(4), *SHOP))
    bank.disconnect()
    assert bank.totals() == (2, -3000)


def test_disconnect_then_undo_says_to_import_the_file_again(bank):
    bank.linked()
    file_then_sync(bank)
    bank.disconnect()

    text = _text(bank.undo())

    assert named(2, 5, 4) in text
    assert f"{AGAIN} to restore them." in text
    assert RETURNS not in text
    bank.import_file((ago(5), *GROCER), (ago(4), *SHOP))
    assert bank.totals() == (2, -3000)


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
    # The next sync's row would only replace the file row that still counts.
    assert RETURNS not in text and f"{AGAIN} to restore it, before you unlink the account or disconnect." in text
    bank.import_file((ago(5), *GROCER), (ago(5), *GROCER))
    bank.sync()
    assert bank.totals() == (2, -2000)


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


def test_a_file_row_that_came_back_is_not_missing(bank, monkeypatch):
    bank.linked()
    file_then_sync(bank)
    synced = bank.synced()
    bank.disconnect()
    # As imported before #1116, when a file for an account without a link repeated what SimpleFIN had supplied.
    with monkeypatch.context() as before:
        before.setattr("finance.csv_import.services.rows_a_file_repeats", lambda *_args: (Counter(), Counter()))
        bank.import_file((ago(4), *SHOP))
    assert bank.totals() == (3, -5000)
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
    assert f"{AGAIN} to restore it, before you unlink the account or disconnect." in text


def local(day, hour, minute=0):
    """That time on the household's clock, in UTC as the app's own clock gives it, so that days before it are 24 hours each."""
    return timezone.make_aware(datetime.combine(day, time(hour, minute))).astimezone(UTC)


def capped_bridge(monkeypatch, feed):
    """Bridge as the app knows it: 90 days counted back from the end of the request, with its notice when that cuts it (#640).

    `feed()` returns (SimpleFIN account id, transactions) as the bank has them at that moment.
    """
    def fetch(_url, start_date=None, end_date=None, **_kwargs):
        end = end_date or int(timezone.now().timestamp()) + 1
        first = max(start_date or 0, end - 90 * 86400)
        account_id, transactions = feed()
        payload = account_payload(account_id=account_id, transactions=[
            item for item in transactions if first <= item["posted"] < end])
        if start_date and start_date < first:
            payload["errlist"] = [
                {"code": "gen.api", "msg": "Requested date range exceeds limit of 90 days and was capped."}]
        return payload

    monkeypatch.setattr("finance.simplefin_services.fetch_accounts", fetch)


def undone_in_the_evening(bank, monkeypatch, age, *, cash=False):
    """A purchase `age` days old and one of 5 days, from a file and then SimpleFIN; the older one's import is undone at 20:00.

    `cash` adds an equal purchase by hand on that day, so importing the file would not be safe.
    """
    today = timezone.localdate()
    old, recent = today - timedelta(days=age), today - timedelta(days=5)
    file = ((old, *GROCER), (recent, *SHOP))

    def at(moment):
        monkeypatch.setattr(timezone, "now", lambda: moment)

    at(local(today - timedelta(days=30), 12))
    bank.sends(OLD)
    bank.link(OLD, today - timedelta(days=100))
    at(local(today, 6, 30))
    bank.import_file(*file)
    feed = [txn("a", old), txn("b", recent, "-20.00")]
    capped_bridge(monkeypatch, lambda: (OLD, feed))
    bank.sync()
    if cash:
        # Two of that day and amount, so one is still missing after the undo.
        feed.append(txn("c", old))
        bank.import_file(*file, (old, "-10.00", "MARKET"))
        bank.sync()
        add_by_hand(bank, [(old, "Cash", "10.00", "out")])
    at(local(today, 20))
    response = bank.undo(bank.rows().filter(transaction_date=old, import_batch__source=SF).first().import_batch)
    [text] = [text for text in response.context["import_result"]["hole_warnings"] if str(old) in text.split(" from ")[0]]
    return file, response, text, lambda days: at(local(today + timedelta(days=days), 6, 30))


@pytest.mark.parametrize("age, later", [(5, 7), (81, 0), (81, 1), (81, 7), (82, 7), (88, 1), (89, 0), (89, 1), (90, 1)])
def test_a_promised_sync_may_come_a_week_late(bank, monkeypatch, age, later):
    """The next sync runs at 06:30 the next day, or later when the computer is off or the bank is down."""
    file, _response, text, morning = undone_in_the_evening(bank, monkeypatch, age)
    assert (RETURNS in text) == (age <= 81)
    if later:
        morning(later)
    bank.sync()
    if RETURNS not in text:
        assert f"{AGAIN} to restore it, before you unlink the account or disconnect." in text
        bank.import_file(*file)
    assert bank.totals() == (2, -3000)


@pytest.mark.parametrize("age", [81, 82])
def test_a_promised_sync_late_in_the_evening_after_the_clock_change(bank, monkeypatch, age):
    """The window spans the end of summer time, so the 90 days end an hour later on the clock."""
    def at(moment):
        monkeypatch.setattr(timezone, "now", lambda: moment)

    today = date(2026, 12, 28)
    old, recent = today - timedelta(days=age), today - timedelta(days=5)
    at(local(today - timedelta(days=30), 12))
    bank.sends(OLD)
    bank.link(OLD, today - timedelta(days=100))
    at(local(today, 6, 30))
    bank.import_file((old, *GROCER), (recent, *SHOP))
    feed = [txn("a", old), txn("b", recent, "-20.00")]
    capped_bridge(monkeypatch, lambda: (OLD, feed))
    bank.sync()
    at(local(today, 23, 45))
    # Only this undo's text; the page also says what undoing the other import would do.
    [text] = bank.undo(bank.rows().get(transaction_date=old).import_batch).context["import_result"]["hole_warnings"]
    at(local(today + timedelta(days=7), 23, 30))  # 15 minutes less than 7 days later
    assert (RETURNS in text) == (age == 81)
    bank.sync()
    if RETURNS not in text:
        bank.import_file((old, *GROCER), (recent, *SHOP))
    assert bank.totals() == (2, -3000)


@pytest.mark.parametrize("age", range(80, 85))
@pytest.mark.parametrize("today", [
    pytest.param(date(2026, 10, 29), id="summer-time-ends"),
    pytest.param(date(2027, 3, 11), id="summer-time-starts"),
    pytest.param(date(2026, 9, 10), id="no-change"),
])
def test_every_promise_near_the_edge_is_kept(bank, monkeypatch, today, age):
    """A sync 0 to 7 days after the undo, just after midnight, at the scheduled time and late in the evening.

    The clocks change on the third day after the undo. Bridge counts its 90 days in
    hours, so the first of them is only partly sent, and an hour more or less of it.
    """
    def at(day, *clock_time):
        moment = local(day, *clock_time)
        monkeypatch.setattr(timezone, "now", lambda: moment)
        bank.client = signed_in(bank.owner)

    old, recent = today - timedelta(days=age), today - timedelta(days=5)
    file = ((old, *GROCER), (recent, *SHOP))
    at(today - timedelta(days=30), 12)
    bank.sends(OLD)
    bank.link(OLD, today - timedelta(days=100))
    at(today - timedelta(days=1), 6, 30)
    bank.import_file(*file)
    # Posted at the very start of its day, so a window that starts any later on that day misses it.
    feed = [{**txn("a", old), "posted": int(local(old, 0).timestamp())}, txn("b", recent, "-20.00")]
    capped_bridge(monkeypatch, lambda: (OLD, feed))
    bank.sync()
    assert bank.totals() == (2, -3000)
    at(today, 0, 5)
    response = bank.undo(bank.rows().get(transaction_date=old).import_batch)
    # Only this undo's text; the page also says what undoing the other import would do.
    [text] = response.context["import_result"]["hole_warnings"]
    assert named(1, age) in text and (RETURNS in text or f"{AGAIN} to restore it, before you unlink" in text)
    assert bank.totals() == (1, -2000)

    broken = []
    for later in range(8):
        for clock_time in ((0, 15), (6, 30), (23, 30)):
            with transaction.atomic():
                at(today + timedelta(days=later), *clock_time)
                bank.sync()
                if RETURNS not in text:
                    bank.import_file(*file)
                if bank.totals() != (2, -3000):
                    broken.append((later, clock_time, bank.totals()))
                transaction.set_rollback(True)
    assert not broken
    assert (RETURNS in text) == (age <= 81)


@pytest.mark.parametrize("file_first", [True, False], ids=["replaced", "skipped"])
def test_no_sync_is_promised_while_it_would_replace_another_file_row(bank, file_first):
    """Two purchases of one day and amount, of which SimpleFIN has sent one: the next sync's row replaces the other's file row."""
    file = ((ago(5), *GROCER), (ago(5), *GROCER))
    bank.linked()
    if file_first:
        bank.import_file(*file)
    # In the file's own words, so that a file that skipped it is known to hold it (#796).
    bank.sends(OLD, txn("a", ago(5), description="GROCER - Purchase"))
    bank.sync()
    if not file_first:
        bank.import_file(*file)
    assert bank.totals() == (2, -2000)

    text = _text(bank.undo())

    assert bank.totals() == (1, -1000)
    assert RETURNS not in text and f"{AGAIN} to restore it, before you unlink the account or disconnect." in text
    bank.import_file(*file)
    assert bank.totals() == (2, -2000)
    bank.sync()
    assert bank.totals() == (2, -2000)


@pytest.mark.parametrize("sync_first", [True, False])
def test_the_note_about_later_rows_holds_for_two_equal_purchases(bank, sync_first):
    """A synced row may replace the file row of the other purchase, so the member has to count and not only to look."""
    file = ((ago(5), *GROCER), (ago(5), *GROCER), (ago(4), *SHOP))
    bank.linked()
    bank.import_file(*file)
    sent = [txn("a", ago(5)), txn("b", ago(4), "-20.00")]
    bank.sends(OLD, *sent)
    bank.sync()
    # An entry equal to SHOP makes importing the file unsafe.
    add_by_hand(bank, [(ago(4), "Cash", "20.00", "out")])

    def shown():
        return bank.rows().filter(transaction_date=ago(5), amount_minor=-1000).count()

    response = bank.undo()
    assert shown() == 1
    assert BY_HAND in _text(response) and LATER in _text(response)
    [grocer] = listed(response)
    if sync_first:
        bank.sync()
        assert shown() == 1  # A row came, and still one purchase is missing.
        add_by_hand(bank, [grocer])
    else:
        add_by_hand(bank, [grocer])
        bank.sync()
    assert shown() == 2  # As often as it was made: nothing to add or delete.
    bank.sends(OLD, *sent, txn("c", ago(5)))
    bank.sync()
    assert shown() == 3  # Once too often: now the entry goes.


def test_a_row_near_the_edge_that_a_sync_brought_is_not_added_by_hand(bank, monkeypatch):
    """The page cannot promise the sync, but the sync may still come in time, before the member adds the row."""
    _file, response, text, morning = undone_in_the_evening(bank, monkeypatch, 85, cash=True)
    assert BY_HAND in text and RETURNS not in text
    assert LATER in _text(response)
    before = bank.totals()
    morning(1)
    bank.sync()
    assert bank.totals()[0] > before[0]


def test_days_before_a_later_start_date_say_to_import_the_file(bank):
    bank.linked()
    file_then_sync(bank)
    AccountLink.objects.update(cutover_date=ago(4))
    text = _text(bank.undo())
    assert f"{named(1, 4)}" in text and f"{RETURNS} it back" in text
    assert f"{named(1, 5)}" in text and f"{AGAIN} to restore it, before you unlink the account or disconnect." in text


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
    assert f"{AGAIN} to restore them, before you unlink the account or disconnect." in text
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


# The way back brings the named rows and counts no other row twice.

FILE = ((ago(5), *GROCER), (ago(4), *SHOP))
BY_HAND = "Do not import that file again, because it can count other rows twice."


def file_between_two_syncs(bank, monkeypatch, *later):
    """SimpleFIN sends the grocer; the file holds the grocer, skipped, and `later`, which the next sync replaces.

    `later` holds (day, amount, words) and is the shop when left out.
    """
    later = later or ((ago(4), *SHOP),)
    now = timezone.now

    def at(days_ago):
        monkeypatch.setattr(timezone, "now", lambda: now() - timedelta(days=days_ago))

    grocer, rows = txn("a", ago(5)), ((ago(5), *GROCER), *later)
    at(5)
    bank.sends(OLD, grocer)
    bank.link(OLD, ago(30))
    at(4)
    assert bank.import_file(*rows).duplicate_count == 1
    at(2)
    bank.sends(OLD, grocer, *(txn(f"b{number}", day, amount) for number, (day, amount, _words) in enumerate(later)))
    bank.sync()
    monkeypatch.setattr(timezone, "now", now)
    assert bank.totals()[0] == 1 + len(later)
    return bank.rows().exclude(transaction_date=ago(5)).first().import_batch


def make_importing_unsafe(bank):
    """Cash of the grocer's day and amount: an import cannot tell whether that entry is the grocer."""
    add_by_hand(bank, [(ago(5), "Cash", "10.00", "out")])


def listed(response):
    """The rows the page asks the member to add by hand."""
    return [row for entry in response.context["add_by_hand"] for row in entry["choices"]]


def add_by_hand(bank, rows):
    for day, description, amount, direction in rows:
        assert bank.client.post(reverse("transaction-add"), {
            "account": bank.account.pk, "transaction_date": day.isoformat(), "direction": direction,
            "amount": amount, "description": description, "category": "", "note": "",
        }).status_code == 302


@pytest.mark.parametrize("disconnect_first", [True, False])
def test_following_the_page_restores_only_the_missing_row(bank, monkeypatch, disconnect_first):
    """SimpleFIN still supplies the grocer, which an import leaves out with a link and without one (#1116)."""
    newer = file_between_two_syncs(bank, monkeypatch)
    if disconnect_first:
        bank.disconnect()
        assert f"{AGAIN} to restore it." in _text(bank.page())

    response = bank.undo(newer)

    text = _text(response)
    assert f"1 row dated {ago(4)} from the Huntington Bank import for {ago(5)} to {ago(4)} no longer counts" in text
    assert listed(response) == []
    if disconnect_first:
        assert f"{AGAIN} to restore it." in text
    else:
        assert "import that file again first, while the account is still linked." in text
    bank.import_file(*FILE)
    if not disconnect_first:
        bank.disconnect()
    assert bank.totals() == (2, -3000)


def test_a_file_that_may_repeat_a_hand_entry_is_not_imported_again(bank, monkeypatch):
    newer = file_between_two_syncs(bank, monkeypatch)
    make_importing_unsafe(bank)
    bank.disconnect()
    assert f"{BY_HAND} Add it by hand instead; the page after the undo lists it." in _text(bank.page())

    response = bank.undo(newer)

    text = _text(response)
    assert f"{BY_HAND} Add it by hand instead; this page lists it below." in text
    assert f"{ago(4)}, SHOP - Purchase, 20.00 out" in text
    add_by_hand(bank, listed(response))
    assert bank.totals() == (3, -4000)


def test_a_row_added_by_hand_is_not_imported_again_after_a_later_undo(bank):
    """Nothing SimpleFIN sent is left then, but the hand entry stands for a row of the file."""
    bank.linked()
    bank.import_file(*FILE)
    bank.sends(OLD, txn("a", ago(5)))
    bank.sync()
    older = bank.synced()
    ImportBatch.objects.filter(pk=older.pk).update(date_range_end=ago(5))
    bank.sends(OLD, txn("a", ago(5)), txn("b", ago(4), "-20.00"))
    bank.sync()
    newer = bank.rows().get(amount_minor=-2000).import_batch
    bank.disconnect()
    bank.undo(newer)
    add_by_hand(bank, [(ago(4), "SHOP - Purchase", "20.00", "out")])
    assert bank.totals() == (2, -3000)

    response = bank.undo(older)

    assert BY_HAND in _text(response)
    assert [row[1] for row in listed(response)] == ["GROCER - Purchase"]
    add_by_hand(bank, listed(response))
    assert bank.totals() == (2, -3000)


def test_a_start_date_moved_past_the_missing_day_keeps_the_file_safe(bank, monkeypatch):
    """Connections refuses a start after a row the link still supplies, so none is left to count twice."""
    file_between_two_syncs(bank, monkeypatch)
    bank.undo(bank.rows().get(amount_minor=-1000).import_batch)
    start = bank.cutover()
    bank.link(OLD, ago(3))
    assert bank.cutover() == start < ago(5)
    bank.link(OLD, ago(4))
    assert bank.cutover() == ago(4)
    bank.import_file(*FILE)
    assert bank.totals() == (2, -3000)


def test_an_old_link_that_starts_after_its_own_rows_does_not_say_to_import(bank, monkeypatch):
    """A link saved before that refusal existed can still leave such rows, which an import compares by description."""
    newer = file_between_two_syncs(bank, monkeypatch)
    AccountLink.objects.update(cutover_date=ago(3))
    response = bank.undo(newer)
    assert BY_HAND in _text(response)
    add_by_hand(bank, listed(response))
    assert bank.totals() == (2, -3000)


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "before-0112"])
def test_a_linked_account_with_hand_entries_waits_for_the_sync(bank, monkeypatch, recorded):
    """Before #1116 the skipped grocer has no known day, so it cannot be told from the hand entry: only the sync is sure."""
    newer = file_between_two_syncs(bank, monkeypatch)
    if not recorded:
        ImportBatch.objects.filter(source="huntington").update(simplefin_duplicates=None)
    older = bank.rows().get(amount_minor=-1000).import_batch
    add_by_hand(bank, [(ago(3), "Cash", "5.00", "out")])
    bank.undo(older)
    text = _text(bank.undo(newer))
    if recorded:
        assert f"{RETURNS} it back. To unlink the account or disconnect before that, import that file again first" in text
        bank.import_file(*FILE)
        assert bank.totals() == (3, -3500)
    else:
        assert f"{RETURNS} it back. Wait for it before you unlink the account or disconnect." in text
    bank.sync()
    assert bank.totals() == (3, -3500)


def two_imports_for_one_day(bank, amount="-10.00"):
    """Two purchases of one day and amount, the second supplied under a new SimpleFIN id; returns the older import.

    The kiosk is there twice, once as cash, so an import cannot tell whether that entry is the file's row.
    """
    bank.linked()
    bank.import_file((ago(5), amount, "GROCER"), (ago(5), amount, "BAKERY"), (ago(9), "-3.00", "KIOSK"))
    grocer, kiosk = txn("a", ago(5), amount, description="Sf grocer"), txn("k", ago(9), "-3.00", "Sf kiosk")
    bank.sends(OLD, grocer, kiosk)
    bank.sync()
    add_by_hand(bank, [(ago(9), "Cash", "3.00", "out")])
    old = bank.synced()
    AccountLink.objects.all().delete()
    bank.sends(NEW, {**grocer, "id": "c"}, {**kiosk, "id": "l"}, txn("d", ago(5), amount, description="Sf bakery"))
    bank.sync()
    bank.link(NEW, ago(30), overlap="again")
    assert bank.totals() == (4, 2 * int(Decimal(amount) * 100) - 600)
    bank.disconnect()
    return old


def test_two_purchases_of_one_day_and_amount_are_both_shown_when_one_is_missing(bank):
    """A new id sent the second one; SimpleFIN's words do not say which file row its other row stands for."""
    old = two_imports_for_one_day(bank)

    response = bank.undo(old)

    assert "1 of these, whichever Activity no longer shows" in _text(response)
    assert [description for _day, description, _amount, _direction in listed(response)] == [
        "BAKERY - Purchase", "GROCER - Purchase"]
    assert bank.totals() == (2, -1300)


def test_the_way_back_is_the_same_before_and_after_the_undo(bank):
    """The import also sent a row in the file's own words, which the file skipped; another import still counts."""
    bank.linked()
    bank.sends(OLD, txn("k", ago(9), "-3.00", "Kiosk"))
    bank.sync()
    ImportBatch.objects.filter(pk=bank.synced().pk).update(date_range_end=ago(8))
    same_words = txn("b", ago(4), "-20.00", "SHOP - Purchase")
    bank.sends(OLD, same_words)
    bank.sync()
    assert bank.import_file(*FILE).duplicate_count == 1
    bank.sends(OLD, same_words, txn("a", ago(5)))
    bank.sync()
    assert bank.totals() == (3, -3300)
    newer = bank.rows().get(amount_minor=-2000).import_batch
    bank.disconnect()

    [before] = [found for batch, found in bank.page().context["undoable_imports"] if batch.pk == newer.pk]
    after = bank.undo(newer).context["import_result"]["hole_warnings"]

    assert {BY_HAND in text for text in before + after} == {False}
    assert len(before) == len(after) == 1
    assert all(f"{AGAIN} to restore them." in text for text in before + after)
    bank.import_file(*FILE)
    assert bank.totals() == (3, -3300)


@pytest.mark.parametrize("words", ["Sf grocer", "GROCER"], ids=["replaced", "skipped"])
def test_a_row_added_by_hand_does_not_hide_another_card_row_of_its_day_and_amount(bank, words):
    """The first one was replaced by SimpleFIN's row, or skipped because SimpleFIN had sent it in the file's own words."""
    bank.account = make_account(bank.owner, name="Synthetic Card", account_type="credit_card")
    bank.linked()
    posted = 7 if words == "GROCER" else 6
    sent = [txn("a", ago(posted), description=words), txn("b", ago(4)), txn("c", ago(3), "-3.00")]
    if words == "GROCER":
        bank.sends(OLD, sent[0])
        bank.sync()
        bank.batches().filter(date_range_end=ago(0)).update(date_range_end=ago(posted))
    ledger.import_file(bank.owner, bank.account, (
        "Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
        f"{ago(7)},{ago(posted)},0000,GROCER,Merchandise,10.00,\n"
        f"{ago(7)},{ago(4)},0000,BAKERY,Merchandise,10.00,\n"
        f"{ago(3)},{ago(3)},0000,KIOSK,Merchandise,3.00,\n"
    ).encode(), profile="capital_one")
    for count, last in ((1, posted), (2, 4), (3, 3))[words == "GROCER":]:
        bank.sends(OLD, *sent[:count])
        bank.sync()
        bank.batches().filter(date_range_end=ago(0)).update(date_range_end=ago(last))
    first, second = (bank.rows().get(transaction_date=ago(day)).import_batch for day in (posted, 4))
    bank.disconnect()

    bank.undo(first)
    add_by_hand(bank, [(ago(7), "GROCER", "10.00", "out")])
    response = bank.undo(second)

    assert [description for _day, description, _amount, _direction in listed(response)] == ["BAKERY"]
    add_by_hand(bank, listed(response))
    assert bank.totals() == (3, -2300)


def test_a_hand_entry_in_simplefins_words_stands_for_one_of_the_file_rows(bank):
    """Added as Activity showed it before the undo; a later sync brings both purchases, and is undone too."""
    bank.linked()
    bank.import_file((ago(5), "-10.00", "GROCER"), (ago(5), "-10.00", "BAKERY"))
    grocer, bakery = (txn(id_, ago(5), description=words) for id_, words in (("a", "Sf grocer"), ("b", "Sf bakery")))
    bank.sends(OLD, grocer)
    bank.sync()
    bank.undo()
    add_by_hand(bank, [(ago(5), "Sf grocer", "10.00", "out")])
    bank.sends(OLD, grocer, bakery)
    bank.sync()
    assert bank.totals() == (3, -3000)
    again = bank.rows().get(description="Sf bakery").import_batch
    bank.disconnect()

    response = bank.undo(again)

    assert [entry["count"] for entry in response.context["add_by_hand"]] == [1]
    assert "1 of these, whichever Activity no longer shows" in _text(response)
    assert bank.totals() == (1, -1000)


# Rows the form does not take as they are: 0.00, a later date, no description.

FEE = ("0.00", "FEE WAIVED")
ONE_ZERO = "That row was imported as 0.00, so it changes no total and needs no entry."


@pytest.mark.parametrize("later, said, by_hand", [
    ([FEE], ONE_ZERO, 0),
    ([FEE, ("0.00", "FEE")], "Those rows were imported as 0.00, so they change no total and need no entry.", 0),
    ([FEE, SHOP], "1 of those rows was imported as 0.00, so it changes no total and needs no entry. "
                  "Add the other row by hand instead; {it}.", 1),
    ([FEE, SHOP, ("0.00", "FEE"), ("5.00", "REFUND")],
     "2 of those rows were imported as 0.00, so they change no total and need no entry. "
     "Add the other 2 rows by hand instead; {them}.", 2),
], ids=["only-one", "only-two", "one-and-another", "two-and-others"])
def test_a_missing_row_of_zero_needs_no_entry(bank, monkeypatch, later, said, by_hand):
    """Add transaction takes 0.01 and more, so a waived fee of 0.00 is never something to type."""
    newer = file_between_two_syncs(bank, monkeypatch, *((ago(4), *row) for row in later))
    make_importing_unsafe(bank)
    _count, total = bank.totals()
    bank.disconnect()

    before = _text(bank.page())
    response = bank.undo(newer)
    after = _text(response)

    for text, place in ((before, "the page after the undo lists {}"), (after, "this page lists {} below")):
        assert f"{BY_HAND} {said.format(it=place.format('it'), them=place.format('them'))}" in text
        assert ("by hand" in text) == bool(by_hand)
    assert named(len(later), 4) in after
    assert len(listed(response)) == by_hand
    for part in ("Rows to add by hand", "data-add-by-hand", "SimpleFIN or a file import may still bring"):
        assert (part in response.content.decode()) == bool(by_hand)
    add_by_hand(bank, listed(response))
    assert bank.totals() == (2 + by_hand, total)


@pytest.mark.parametrize("recorded", [True, False], ids=["replaced", "only-simplefin-had-it"])
def test_a_row_of_zero_corrected_since_is_listed_with_the_amount_it_counted(bank, monkeypatch, recorded):
    """Undoing its import does change the totals, by an amount Add transaction takes."""
    newer = file_between_two_syncs(bank, monkeypatch, (ago(4), *FEE), (ago(3), "0.00", "FEE"))
    if not recorded:
        Transaction.objects.filter(import_batch__source="huntington").update(retired_by=None)
        ImportBatch.objects.filter(source="huntington").update(skipped_duplicates=None)
    fee = bank.rows().get(transaction_date=ago(4))
    correct_transaction(bank.owner, fee, {
        "transaction_date": fee.transaction_date, "description": fee.description, "amount": Decimal("-5.00")})
    make_importing_unsafe(bank)
    assert bank.totals() == (4, -2500)
    bank.disconnect()

    before = _text(bank.page())
    response = bank.undo(newer)

    said = f"{BY_HAND} 1 of those rows was imported as 0.00, so it changes no total and needs no entry. Add the other row"
    assert said in _text(response)
    assert (said in before) == recorded
    [(day, _description, amount, direction)] = listed(response)
    assert (day, amount, direction) == (ago(4), "5.00", "out")
    add_by_hand(bank, listed(response))
    assert bank.totals() == (3, -2500)


def test_a_corrected_row_of_zero_added_by_hand_is_not_imported_again(bank):
    """The entry has the corrected amount, so only its day tells that the file's 0.00 row may be the same."""
    bank.linked()
    bank.import_file((ago(5), *GROCER), (ago(4), *FEE))
    sent = [txn("a", ago(5)), txn("b", ago(4), "0.00")]
    bank.sends(OLD, sent[0])
    bank.sync()
    older = bank.synced()
    ImportBatch.objects.filter(pk=older.pk).update(date_range_end=ago(5))
    bank.sends(OLD, *sent)
    bank.sync()
    fee = bank.rows().get(amount_minor=0)
    correct_transaction(bank.owner, fee, {
        "transaction_date": fee.transaction_date, "description": fee.description, "amount": Decimal("-5.00")})
    bank.disconnect()
    bank.undo(fee.import_batch)
    add_by_hand(bank, [(ago(4), "FEE WAIVED - Purchase", "5.00", "out")])
    assert bank.totals() == (2, -1500)

    response = bank.undo(older)

    assert f"{BY_HAND} Add it by hand instead" in _text(response)
    add_by_hand(bank, listed(response))
    assert bank.totals() == (2, -1500)


def test_a_choice_between_rows_of_zero_needs_no_entry(bank):
    old = two_imports_for_one_day(bank, "0.00")
    bank.disconnect()

    response = bank.undo(old)

    assert f"{BY_HAND} {ONE_ZERO}" in _text(response)
    assert "of these" not in _text(response) and not listed(response)


def test_a_row_of_zero_that_a_sync_or_the_file_brings_back_is_named_as_before(bank, monkeypatch):
    newer = file_between_two_syncs(bank, monkeypatch, (ago(4), *FEE))

    text = _text(bank.undo(newer))

    assert f"{RETURNS} it back" in text and "imported as 0.00" not in text
    bank.sync()
    assert bank.totals() == (2, -1000)
    bank.undo(bank.rows().get(amount_minor=0).import_batch)
    bank.import_file((ago(5), *GROCER), (ago(4), *FEE))
    assert bank.totals() == (2, -1000)


def test_an_import_without_skip_records_names_rows_of_zero_and_without_words_too(bank):
    """Such a file is named for every removed row on its days (#796), also one only SimpleFIN ever had."""
    bank.linked()
    grocer = txn("a", ago(5))
    bank.sends(OLD, grocer)
    bank.sync()
    ImportBatch.objects.filter(pk=bank.synced().pk).update(date_range_end=ago(5))
    bank.import_file((ago(5), *GROCER), (ago(3), *SHOP))
    ImportBatch.objects.filter(source="huntington").update(skipped_duplicates=None)
    bank.sends(OLD, grocer, txn("b", ago(4), "0.00"), txn("c", ago(4), "-7.00", "   "))
    bank.sync()
    newer = bank.rows().get(amount_minor=0).import_batch
    make_importing_unsafe(bank)
    bank.disconnect()

    response = bank.undo(newer)

    assert "2 removed rows" in _text(response)
    assert f"{BY_HAND} 1 of those rows was imported as 0.00" in _text(response)
    assert listed(response) == [(ago(4), "(no description)", "7.00", "out")]
    add_by_hand(bank, listed(response))
    assert bank.totals() == (4, -4700)


def test_a_row_dated_after_today_says_when_it_can_be_added(bank, monkeypatch):
    """Files and SimpleFIN may be a day or two ahead; Add transaction takes no later date than today."""
    newer = file_between_two_syncs(bank, monkeypatch, (ago(4), *SHOP), (ago(-1), "-3.00", "KIOSK"))
    make_importing_unsafe(bank)
    bank.disconnect()

    response = bank.undo(newer)

    text = _text(response)
    note = "(Add transaction takes it from that day on; write it down)"
    assert f"{ago(-1)}, KIOSK - Purchase, 3.00 out {note}" in text and text.count(note) == 1
    shop, kiosk = sorted(listed(response))
    add_by_hand(bank, [shop])
    now = timezone.now
    monkeypatch.setattr(timezone, "now", lambda: now() + timedelta(days=1))
    add_by_hand(bank, [kiosk])
    assert bank.totals() == (4, -4300)


def test_the_way_back_says_that_it_is_shown_once(bank):
    """A member told to import two files would lose the second one's name with the first upload on this page."""
    bank.linked()
    file_then_sync(bank)
    assert SHOWN_ONCE not in _text(bank.page())
    assert SHOWN_ONCE in _text(bank.undo())
    text = _text(bank.page())
    assert SHOWN_ONCE not in text and RETURNS not in text


def test_the_list_is_shown_once_and_keeps_only_row_ids(bank, monkeypatch):
    newer = file_between_two_syncs(bank, monkeypatch)
    make_importing_unsafe(bank)
    bank.disconnect()
    bank.client.post(reverse("csv-import-undo", args=[bank.account.pk, newer.pk]))
    kept = str(dict(bank.client.session))
    assert "SHOP" not in kept and "20.00" not in kept
    text = _text(bank.page())
    assert "Rows to add by hand" in text and SHOWN_ONCE not in text
    assert "Rows to add by hand" not in _text(bank.page())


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


@pytest.mark.parametrize("linked", [True, False])
def test_the_page_asks_no_more_queries_for_more_syncs(bank, linked):
    """An account has one SimpleFIN batch for each day that brought a gap to cover."""
    bank.linked()
    file_then_sync(bank)
    if not linked:
        bank.disconnect()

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
