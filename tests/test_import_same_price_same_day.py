"""A file that comes after SimpleFIN leaves out the purchase SimpleFIN sent, not another at its price that day (#1129).

An import leaves out as many rows of one account, day and amount as SimpleFIN
sent. Each of SimpleFIN's rows takes one row with its name first, then one of its
merchant, and then the first that is left in the file, by the same steps as in a
sync that replaces file rows (#1101).
All data is synthetic.
"""

from collections import Counter
from datetime import date
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection as db_connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from finance.csv_import.services import undo_import_batch
from finance.models import AccountLink, ImportBatch, Transaction
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, CAPITAL_ONE, HUNTINGTON, Row
from tests.test_csv_import_after_unlink import LEFT_OUT
from tests.test_same_price_same_day import ONE_KEY
from tests.test_simplefin_relink import NEW, OLD, _text, txn
from tests.test_undo_replaced_file_rows import Undo, ago

GYM, POOL, CAFE = "SYN GYM", "SYN POOL", "SYN CAFE"

def purchases(*names):
    return [Row(ago(5), -4000, name, "", "") for name in names]


class SamePrice(Undo):
    """An account on which every purchase costs 40.00 and falls on one day."""

    def synced(self, *names, state="linked"):
        """SimpleFIN has sent `names`; then the link stays, goes, or makes way for one that starts later."""
        self.linked()
        self.sync_names(*names)
        if state != "linked":
            AccountLink.objects.all().delete()
        if state == "new link":
            self.sends(NEW)
            self.link(NEW, ago(2))
        return self

    def sync_names(self, *names):
        seen = Counter()
        items = []
        for name in names:
            seen[name] += 1
            items.append(txn(f"{name[:99]}-{seen[name]}", ago(5), "-40.00", name))
        self.sends(OLD, *items)
        self.sync()

    def file(self, *names):
        return ledger.import_rows(self.owner, self.account, HUNTINGTON, purchases(*names))

    def preview(self, *names):
        """{name: (status, whether for one of SimpleFIN's rows)} in the preview, and the page."""
        content = SimpleUploadedFile("activity.csv", HUNTINGTON.render(purchases(*names)), "text/csv")
        page = self.client.post(reverse("csv-import"), {
            "account_id": str(self.account.pk), "import_profile": "huntington", "csv_file": content}, follow=True)
        form = page.context["mapping_form"]
        data = {name: form[name].value() for name in form.fields if form[name].value() is not None}
        page = self.client.post(page.request["PATH_INFO"], {**data, "action": "preview"})
        return {row.description: (row.overlap_status, row.synced) for row in page.context["preview"].rows}, page

    def stored(self, *, by_file=None):
        """The names of the rows that count, all or only a file's or only SimpleFIN's."""
        rows = self.rows()
        if by_file is not None:
            source = {"import_batch__source": "simplefin"}
            rows = rows.exclude(**source) if by_file else rows.filter(**source)
        return sorted(rows.values_list("description", flat=True))


@pytest.fixture
def bank(db, monkeypatch, settings, tmp_path):
    settings.CSV_IMPORT_STAGING_DIR = tmp_path
    return SamePrice(monkeypatch, settings)


STATES = pytest.mark.parametrize("state", ["linked", "unlinked", "new link"])
ORDERS = pytest.mark.parametrize("order", [(GYM, POOL), (POOL, GYM)], ids=["gym first", "pool first"])


@STATES
@ORDERS
def test_the_row_simplefin_sent_is_the_one_left_out(bank, state, order):
    bank.synced(POOL, state=state)
    result = bank.file(*order)
    assert (result.new_count, result.duplicate_count) == (1, 1)
    assert (bank.stored(by_file=True), bank.stored(by_file=False)) == ([GYM], [POOL])


@STATES
@pytest.mark.parametrize("names", ONE_KEY)
@pytest.mark.parametrize("sent", [0, 1], ids=["first sent", "second sent"])
def test_the_row_with_the_identical_name_is_the_one_left_out(bank, state, names, sent):
    """Whichever of the two SimpleFIN sent, and so in both orders of the file."""
    bank.synced(names[sent], state=state)
    result = bank.file(*names)
    assert (result.new_count, result.duplicate_count) == (1, 1)
    assert (bank.stored(by_file=True), bank.stored(by_file=False)) == ([names[1 - sent]], [names[sent]])
    assert bank.file(*reversed(names)).new_count == 0


@STATES
def test_a_name_longer_than_a_description_can_be_is_compared_as_stored(bank, state):
    first, second = (f"CHECK {number} " + "SYN " * 200 for number in (1201, 1202))
    bank.synced(second, state=state)
    bank.file(first, second)
    assert [name[:10] for name in bank.stored(by_file=True)] == ["CHECK 1201"]


@STATES
@pytest.mark.parametrize("names", [(GYM, POOL), *ONE_KEY])
def test_the_preview_marks_the_row_that_is_really_left_out(bank, state, names):
    bank.synced(names[1], state=state)
    rows, page = bank.preview(*names)
    assert rows == {names[0]: ("new", False), names[1]: ("duplicate", True)}
    assert _text(page).count(LEFT_OUT) == 1


def test_a_note_added_before_simplefin_sends_the_other_purchase_stays_on_it(bank):
    bank.synced(POOL)
    bank.file(GYM, POOL)
    bank.rows().exclude(import_batch__source="simplefin").update(note="Synthetic gym note")
    bank.sync_names(POOL, GYM)
    assert bank.stored() == [GYM, POOL]
    assert bank.rows().get(note="Synthetic gym note").description == GYM


# The rest of the order ------------------------------------------------------


@STATES
@pytest.mark.parametrize(("sent", "filed", "left"), [
    ([POOL], [GYM, POOL, CAFE], [CAFE, GYM]),
    ([CAFE, GYM], [GYM, POOL, CAFE], [POOL]),
    # One name agrees; for the other row the first of the file that is left goes.
    (["SYNSWIM CLUB", CAFE], [GYM, POOL, CAFE], [POOL]),
    # No name agrees: the first of the file, as before.
    (["SYNSWIM CLUB"], [GYM, POOL], [POOL]),
    (["SYNSWIM CLUB"], [POOL, GYM], [GYM]),
    # Two identical purchases of one merchant match one for one.
    ([GYM], [POOL, GYM, GYM], [GYM, POOL]),
    ([GYM, GYM], [POOL, GYM, GYM], [POOL]),
    ([GYM, GYM], [GYM, POOL], []),
    # The file holds fewer rows than SimpleFIN sent.
    ([GYM, POOL, CAFE], [CAFE], []),
    # The identical name goes before the merchant, and the merchant before the first of the file.
    (["CHECK 1299", "CHECK 1203"], [GYM, "CHECK 1201", "CHECK 1202", "CHECK 1203"], ["CHECK 1202", GYM]),
    (["CHECK 1202"], ["CHECK 1201", "CHECK 1202", "CHECK 1202"], ["CHECK 1201", "CHECK 1202"]),
    # Upper and lower case and signs do not make another check.
    (["CHECK #1202"], ["CHECK 1201", "CHECK 1202"], ["CHECK 1201"]),
    (["Check 1202"], ["CHECK 1201", "CHECK 1202"], ["CHECK 1201"]),
    # The same letters and digits under another key come after the merchant and before the first of the file.
    (["SYN-MART"], ["SYNMART", "SYN MART 7"], ["SYNMART"]),
    (["SYN-MART 34"], ["SYNMART 12", "SYNMART 34"], ["SYNMART 12"]),
    # The known limit: SimpleFIN's name has other digits, and the key is that of both rows.
    (["CHECK 01202"], ["CHECK 1201", "CHECK 1202"], ["CHECK 1202"]),
])
def test_the_rows_an_import_leaves_out_go_by_the_same_steps_as_in_a_sync(bank, state, sent, filed, left):
    bank.synced(*sent, state=state)
    result = bank.file(*filed)
    assert bank.stored(by_file=True) == left
    # How many are left out depends only on how many rows each side has.
    assert result.duplicate_count == min(len(sent), len(filed))


def test_a_corrected_description_of_a_synced_row_does_not_change_the_match(bank):
    bank.synced(POOL)
    correct_transaction(bank.owner, bank.rows().get(), {
        "transaction_date": ago(5), "description": GYM, "amount": Decimal("-40.00")})
    bank.file(GYM, POOL)
    assert bank.stored(by_file=True) == [GYM]


# Files that come again, and undo --------------------------------------------


@STATES
@ORDERS
def test_the_same_file_again_adds_nothing(bank, state, order):
    bank.synced(POOL, state=state)
    bank.file(*order)
    for again in (order, tuple(reversed(order)), (POOL,), (GYM,)):
        assert bank.file(*again).new_count == 0
    assert bank.stored() == [GYM, POOL]


@ORDERS
def test_the_same_file_again_adds_nothing_after_the_next_sync(bank, order):
    bank.synced(POOL)
    bank.file(*order)
    bank.sync_names(POOL, GYM)
    assert bank.file(*order).new_count == 0
    assert (bank.stored(by_file=True), bank.stored(by_file=False)) == ([], [GYM, POOL])


def test_a_stored_file_row_stands_for_its_row_before_simplefins_does(bank):
    """SimpleFIN's pool row stands for another purchase as long as a stored file row stands for the pool (#999)."""
    bank.synced(POOL)
    bank.file(POOL, POOL)
    assert bank.stored(by_file=True) == [POOL]
    rows, _page = bank.preview(GYM, POOL)
    assert rows == {GYM: ("duplicate", True), POOL: ("duplicate", False)}


@STATES
@ORDERS
def test_undoing_the_file_and_importing_it_again_ends_the_same(bank, state, order):
    bank.synced(POOL, state=state)
    result = bank.file(*order)
    undo_import_batch(bank.owner, bank.account.pk, result.batch.pk)
    assert bank.stored() == [POOL]
    assert bank.file(*order).new_count == 1
    assert bank.stored() == [GYM, POOL]


@STATES
@ORDERS
def test_undoing_the_first_of_two_imports_of_one_file_keeps_every_purchase(bank, state, order):
    """The second import still holds the gym; a stored twin of SimpleFIN's pool row used to be dropped."""
    bank.synced(POOL, state=state)
    first = bank.file(*order)
    bank.file(*order)
    undo_import_batch(bank.owner, bank.account.pk, first.batch.pk)
    assert bank.stored() == [GYM, POOL]


@STATES
@ORDERS
def test_the_row_an_undo_of_the_sync_takes_away_is_the_one_the_file_brings_back(bank, state, order):
    bank.synced(POOL, state=state)
    bank.file(*order)
    sync = Transaction.objects.get(import_batch__source="simplefin").import_batch
    text = _text(bank.undo(sync))
    assert f"1 row dated {ago(5)} from the Huntington Bank import" in text
    assert bank.stored() == [GYM]
    assert bank.file(*order).new_count == 1
    assert bank.stored() == [GYM, POOL]


def test_a_sync_that_comes_again_after_an_undo_takes_the_only_row_left(bank):
    """The known limit: after the undo only the gym's row is there for SimpleFIN's pool to replace."""
    bank.synced(POOL)
    bank.file(GYM, POOL)
    bank.rows().exclude(import_batch__source="simplefin").update(note="Synthetic gym note")
    bank.undo(Transaction.objects.get(import_batch__source="simplefin").import_batch)
    bank.sync_names(POOL)
    assert bank.stored() == [POOL]
    assert bank.rows().get(note="Synthetic gym note").description == POOL


class Card:
    """A card with purchases of 40.00, all made on one day, that post on the 5th or the 6th."""

    def __init__(self, shape=APPLE_CARD):
        self.shape = shape
        self.owner = ledger.make_member()
        self.account = ledger.make_account(self.owner, "credit_card", household=ledger.make_household(self.owner))
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 6, 1))

    def synced(self, purchase, state):
        ledger.sync(self.owner, self.connection, [("SYN-1", purchase)])
        if state == "unlinked":
            AccountLink.objects.all().delete()
        elif state == "new link":
            ImportBatch.objects.filter(source="simplefin").update(simplefin_account_id="CON-1:sf-old")
            AccountLink.objects.update(cutover_date=date(2026, 9, 1))

    def new_rows(self, *purchases):
        return ledger.import_rows(self.owner, self.account, self.shape, list(purchases)).new_count

    def count(self):
        return Transaction.objects.filter(account=self.account, status="active").count()


def posted(name, day):
    return Row(date(2026, 7, 5), -4000, name, "", "", date(2026, 7, day))


@pytest.mark.django_db
@pytest.mark.parametrize("shape", [APPLE_CARD, CAPITAL_ONE], ids=["Apple Card", "Capital One"])
@STATES
@pytest.mark.parametrize("order", [(0, 1, 2), (1, 0, 2), (2, 1, 0), (2, 0, 1)])
def test_the_same_card_file_again_adds_nothing_when_two_visits_of_one_day_post_apart(shape, state, order):
    """SimpleFIN sent the pool visit that posted on the 5th, so the stored one is that of the 6th."""
    card = Card(shape)
    purchases = [posted(GYM, 5), posted(POOL, 5), posted(POOL, 6)]
    card.synced(purchases[1], state)
    file = [purchases[nth] for nth in order]
    assert [card.new_rows(*file) for _ in range(3)] == [2, 0, 0]
    assert card.count() == 3


@pytest.mark.django_db
def test_a_stored_row_of_another_posted_day_stands_for_the_same_row_each_time():
    """It stands for the file's first visit; the one of the 6th is SimpleFIN's, and the last is stored."""
    card = Card()
    card.synced(posted(POOL, 6), "unlinked")
    assert card.new_rows(posted(POOL, 7)) == 1
    file = posted(POOL, 5), posted(POOL, 6), posted(POOL, 5)
    assert [card.new_rows(*file) for _ in range(2)] == [1, 0]


@pytest.mark.django_db
def test_how_many_rows_stored_ones_stand_for_goes_by_the_fingerprint():
    """A stored row of the 6th still stands for one of two visits that post on other days, as before."""
    card = Card()
    card.synced(posted(GYM, 5), "unlinked")
    assert card.new_rows(posted(POOL, 6)) == 1
    assert card.new_rows(posted(POOL, 7), posted(POOL, 8)) == 1
    assert card.new_rows(posted(POOL, 7), posted(POOL, 8)) == 0


@pytest.mark.parametrize("state", ["linked", "unlinked"])
def test_a_longer_file_asks_no_more_queries(bank, state):
    bank.synced(POOL, GYM, state=state)

    def count(rows):
        with CaptureQueriesContext(db_connection) as queries:
            _rows, page = bank.preview(*[f"SYN SHOP {'ABCDEFGH'[nth % 8]}" for nth in range(rows)])
        assert page.context["preview"].duplicate_count == 2
        return len(queries)

    assert count(3) == count(60)
