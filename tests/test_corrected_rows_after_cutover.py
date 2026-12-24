"""A corrected transaction is never counted twice after a bank sync or import (#1031).

A correction rewrites a row's date and amount. Matching a file with SimpleFIN
must keep comparing the day and amount each row was imported with. Every order
of events ends with each purchase counted once, and with a real second
purchase kept. All data is synthetic.
"""

from datetime import date
from decimal import Decimal

import pytest

from finance.csv_import.services import undo_import_batch
from finance.models import AccountLink, ImportBatch, Transaction, TransactionCorrectionHistory
from finance.simplefin_services import default_cutover_date
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, HUNTINGTON, Row

pytestmark = pytest.mark.django_db

CUTOVER = date(2026, 10, 1)
DAY = date(2026, 10, 5)
CAFE = Row(DAY, -1500, "SYN CAFE", "", "")
SF = ImportBatch.Source.SIMPLEFIN

AMOUNT = {"amount": Decimal("-12.00")}
DATE = {"transaction_date": date(2026, 10, 4)}
CHANGES = pytest.mark.parametrize("change", [AMOUNT, DATE, AMOUNT | DATE], ids=["amount", "date", "both"])


class World:
    def __init__(self, account_type, shape):
        self.shape = shape
        self.owner = ledger.make_member()
        self.account = ledger.make_account(
            self.owner, account_type, household=ledger.make_household(self.owner)
        )
        self.connection = None

    def link(self, cutover=CUTOVER):
        self.connection = ledger.link_simplefin(self.owner, self.account, cutover)
        return self

    def file(self, *rows):
        return ledger.import_rows(self.owner, self.account, self.shape, list(rows))

    def sync(self, *rows):
        """SimpleFIN sends `rows`; a row keeps its id from one sync to the next by its position."""
        ledger.sync(self.owner, self.connection, [(f"sf-{index}", row) for index, row in enumerate(rows)])

    def undo(self, batch):
        undo_import_batch(self.owner, self.account.pk, batch.pk)

    def rows(self):
        return Transaction.objects.filter(account=self.account, status=Transaction.Status.ACTIVE).order_by("pk")

    def correct(self, change, row=None):
        row = row or self.rows().get()
        fields = {"transaction_date": row.transaction_date, "description": row.description,
                  "amount": Decimal(row.amount_minor) / 100}
        correct_transaction(self.owner, row, fields | change)

    def active_pairs(self):
        return sorted(self.rows().values_list("transaction_date", "amount_minor"))


@pytest.fixture(params=[("credit_card", APPLE_CARD), ("checking", HUNTINGTON)], ids=["card", "checking"])
def unlinked(request):
    return World(*request.param)


@pytest.fixture
def world(unlinked):
    return unlinked.link()


def corrected(change):
    """What the ledger shows for the cafe purchase after `change`."""
    return change.get("transaction_date", DAY), int(change.get("amount", Decimal("-15.00")) * 100)


# The purchase came from SimpleFIN first --------------------------------------


@CHANGES
def test_a_file_after_a_corrected_simplefin_row_adds_nothing(world, change):
    world.sync(CAFE)
    world.correct(change)

    result = world.file(CAFE)

    assert (result.new_count, result.duplicate_count) == (0, 1)
    assert world.active_pairs() == [corrected(change)]


@CHANGES
def test_a_sync_after_a_corrected_simplefin_row_adds_nothing(world, change):
    world.sync(CAFE)
    world.correct(change)
    world.sync(CAFE)
    assert world.active_pairs() == [corrected(change)]


def test_the_first_import_counts_after_several_corrections(world):
    world.sync(CAFE)
    for change in (AMOUNT, DATE, {"amount": Decimal("-9.00")}, {"transaction_date": date(2026, 9, 28)}):
        world.correct(change)
    world.file(CAFE)
    assert world.active_pairs() == [(date(2026, 9, 28), -900)]


# The purchase came from a file first -----------------------------------------


@CHANGES
def test_a_sync_retires_a_corrected_provisional_row(world, change):
    world.file(CAFE)
    world.correct(change)

    world.sync(CAFE)

    # The corrected amount is kept. The day is SimpleFIN's: carrying a corrected date over is
    # still an open question for the owner (#1037), so the replacement keeps its own, as before.
    assert world.active_pairs() == [(DAY, corrected(change)[1])]
    assert world.rows().get().import_batch.source == SF


def test_the_carried_amount_keeps_its_correction_history(world):
    world.file(CAFE)
    world.correct({"amount": Decimal("-13.00")})
    world.correct(AMOUNT)
    fields = ("actor", "recorded_at", "field_name", "previous_amount_minor", "new_amount_minor")
    before = list(world.rows().get().correction_history.order_by("pk").values_list(*fields))

    world.sync(CAFE)

    assert list(world.rows().get().correction_history.order_by("pk").values_list(*fields)) == before
    assert TransactionCorrectionHistory.objects.count() == 4


@CHANGES
def test_a_reimport_after_a_corrected_provisional_row_adds_nothing(world, change):
    world.file(CAFE)
    world.correct(change)
    assert world.file(CAFE).new_count == 0
    assert world.active_pairs() == [corrected(change)]


@CHANGES
def test_a_reimport_after_a_corrected_provisional_row_retired_adds_nothing(world, change):
    world.file(CAFE)
    world.correct(change)
    world.sync(CAFE)
    assert world.file(CAFE).new_count == 0
    assert len(world.active_pairs()) == 1


@CHANGES
def test_a_reimport_after_the_surviving_row_was_corrected_adds_nothing(world, change):
    world.file(CAFE)
    world.sync(CAFE)
    world.correct(change)
    assert world.file(CAFE).new_count == 0
    assert world.active_pairs() == [corrected(change)]


# A real second purchase is never swallowed -----------------------------------


@CHANGES
def test_a_different_purchase_that_equals_the_corrected_values_still_imports(world, change):
    world.sync(CAFE)
    world.correct(change)
    day, amount = corrected(change)
    other = Row(day, amount, "SYN BAKERY", "", "")

    assert world.file(CAFE, other).new_count == 1

    assert world.active_pairs() == [(day, amount), (day, amount)]


def test_a_simplefin_purchase_that_equals_a_corrected_amount_does_not_retire_the_corrected_row(world):
    world.file(CAFE)
    world.correct(AMOUNT)
    bakery = Row(DAY, -1200, "SYN SF BAKERY", "", "")

    world.sync(bakery)
    assert world.active_pairs() == [(DAY, -1200), (DAY, -1200)]

    # SimpleFIN's own copy of the corrected purchase then takes its place.
    world.sync(bakery, CAFE)
    assert world.active_pairs() == [(DAY, -1200), (DAY, -1200)]
    assert set(world.rows().values_list("import_batch__source", flat=True)) == {SF}


@CHANGES
@pytest.mark.parametrize("which", [0, 1])
def test_two_equal_purchases_match_one_for_one_when_one_simplefin_row_was_corrected(world, change, which):
    world.sync(CAFE, CAFE)
    world.correct(change, world.rows()[which])

    assert world.file(CAFE, CAFE).new_count == 0
    assert world.active_pairs() == sorted([corrected(change), (DAY, -1500)])

    # A third purchase in the file is a real one.
    assert world.file(CAFE, CAFE, CAFE).new_count == 1


@pytest.mark.parametrize("which", [0, 1])
def test_two_equal_provisional_purchases_retire_one_for_one_when_one_was_corrected(world, which):
    world.file(CAFE, CAFE)
    world.correct(AMOUNT, world.rows()[which])

    world.sync(CAFE)
    assert world.active_pairs() == [(DAY, -1500), (DAY, -1200)]
    assert world.rows().filter(provisional_day__isnull=False).count() == 1

    world.sync(CAFE, CAFE)
    assert world.active_pairs() == [(DAY, -1500), (DAY, -1200)]
    assert not world.rows().filter(provisional_day__isnull=False).exists()


# An undone import ------------------------------------------------------------


@CHANGES
def test_undoing_the_file_of_a_corrected_row_leaves_one_row_after_the_sync(world, change):
    batch = world.file(CAFE).batch
    world.correct(change)
    world.undo(batch)
    world.sync(CAFE)
    world.file(CAFE)
    assert world.active_pairs() == [(DAY, -1500)]


@CHANGES
def test_undoing_the_file_after_its_corrected_row_retired_removes_nothing(world, change):
    batch = world.file(CAFE).batch
    world.correct(change)
    world.sync(CAFE)
    world.undo(batch)
    assert world.active_pairs() == [(DAY, corrected(change)[1])]
    assert world.file(CAFE).new_count == 0


@CHANGES
def test_undoing_the_sync_of_a_corrected_row_brings_it_back_once(world, change):
    world.sync(CAFE)
    world.correct(change)
    world.undo(world.rows().get().import_batch)
    world.file(CAFE)
    world.sync(CAFE)
    assert world.active_pairs() == [(DAY, -1500)]


@CHANGES
def test_a_corrected_row_that_moved_to_another_import_still_retires(world, change):
    first = world.file(CAFE).batch
    second = world.file(CAFE).batch
    world.correct(change)
    world.undo(first)
    assert world.rows().get().import_batch == second

    world.sync(CAFE)

    assert world.active_pairs() == [(DAY, corrected(change)[1])]


# The cut-over is chosen after the correction ---------------------------------

OLD = Row(date(2026, 9, 28), -1500, "SYN CAFE", "", "")


@pytest.mark.parametrize("moved_to", [date(2026, 9, 20), date(2026, 10, 9)])
def test_a_default_cutover_after_a_corrected_file_row_follows_its_imported_day(unlinked, moved_to):
    unlinked.file(OLD)
    unlinked.correct({"transaction_date": moved_to})

    assert default_cutover_date(unlinked.account) == date(2026, 9, 29)
    unlinked.link(None)
    unlinked.sync(OLD, CAFE)

    assert unlinked.active_pairs() == sorted([(moved_to, -1500), (DAY, -1500)])


def test_a_cutover_is_refused_on_a_day_a_corrected_file_row_was_imported_with(unlinked):
    unlinked.file(OLD)
    unlinked.correct({"transaction_date": date(2026, 9, 20)})
    unlinked.connection = ledger.claim_simplefin(unlinked.owner)
    assert not ledger.save_link(unlinked.owner, unlinked.connection, unlinked.account, date(2026, 9, 25))
    assert ledger.save_link(unlinked.owner, unlinked.connection, unlinked.account, date(2026, 9, 29))


def test_a_cutover_cannot_move_past_the_day_a_corrected_simplefin_row_was_imported_with(world):
    world.sync(CAFE)
    world.correct({"transaction_date": date(2026, 10, 20)})

    assert not ledger.save_link(world.owner, world.connection, world.account, date(2026, 10, 10))

    assert AccountLink.objects.get().cutover_date == CUTOVER
    assert world.file(CAFE).new_count == 0


# A file row stored after the cut-over before #923, with no provisional day ----


@pytest.mark.parametrize("moved_to", [date(2026, 10, 4), date(2026, 9, 20), date(2026, 6, 1)])
def test_a_reimport_after_an_older_file_row_was_redated_adds_nothing(world, moved_to):
    world.file(CAFE)
    world.rows().update(provisional_day=None)
    world.correct({"transaction_date": moved_to})
    assert world.file(CAFE).new_count == 0
    assert world.active_pairs() == [(moved_to, -1500)]
