"""A fund's money does not move when SimpleFIN replaces the provisional payment that drew it down (#1032).

The SimpleFIN row is the same payment, so the draw-down follows it, counted or
undone, whatever happened to the fund since. All data is synthetic.
"""

from datetime import date

import pytest

from finance import fund_draw_downs
from finance.csv_import.services import undo_import_batch
from finance.fund_draw_downs import apply_fund_draw_downs
from finance.fund_services import fund_history, undo_draw_down
from finance.funds import assigned_minor
from finance.models import BalanceSnapshot, FundEntry, ImportBatch, PlannedItem, SavingsGoal, Transaction
from finance.savings_goal_services import set_savings_goal_archived, set_savings_goal_completed
from tests.properties import harness as ledger
from tests.properties.strategies import HUNTINGTON, Row
from tests.sync_races import run_during_sync, run_sync_during

DAY = date(2026, 10, 5)
PAYMENT = Row(DAY, -5000, "SYN INSURANCE", "", "")


class PaidFund:
    """A 50.00 fund whose bill was paid by a provisional file row, so it holds 0.00 once the daily pass has run."""

    def __init__(self, *, alone=False, drawn=True):
        self.owner = ledger.make_member()
        self.household = None if alone else ledger.make_household(self.owner)
        self.account = ledger.make_account(self.owner, "checking", household=self.household)
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 10, 1))
        BalanceSnapshot.objects.create(account=self.account, snapshot_date=date(2026, 10, 1), amount_minor=100_000,
                                       currency="USD", source="manual")
        self.item = self.new_item("SYN INSURANCE")
        self.fund = SavingsGoal.objects.create(
            name="Insurance", target_amount_minor=5000, linked_account=self.account, share_of_account=True,
            funds_planned_item=self.item, planned_item_linked_on=date(2026, 10, 1), **self.shared,
        )
        FundEntry.objects.create(goal=self.fund, kind="assign", reason="manual", amount_minor=5000,
                                 entry_date=date(2026, 10, 1), actor=self.owner)
        self.batch = ledger.import_rows(self.owner, self.account, HUNTINGTON, [PAYMENT]).batch
        if drawn:
            self.daily_pass()
            assert assigned_minor(self.fund) == 0

    @property
    def shared(self):
        if self.household is None:
            return {"owner": self.owner, "scope": "private"}
        return {"owner": self.owner, "scope": "household", "household": self.household}

    def new_item(self, name):
        return PlannedItem.objects.create(name=name, kind="expense", amount_minor=5000, start_date=DAY,
                                          cadence="one_time", **self.shared)

    def daily_pass(self):
        apply_fund_draw_downs(today=date(2026, 10, 8))

    def sync(self):
        ledger.sync(self.owner, self.connection, [("payment", PAYMENT)])

    def sync_and_daily_pass(self):
        self.sync()
        apply_fund_draw_downs(today=date(2026, 10, 9))


@pytest.fixture
def paid(db):
    return PaidFund()


def _nothing(paid):
    pass


def _archive(paid):
    set_savings_goal_archived(paid.owner, paid.fund, True)


def _complete(paid):
    set_savings_goal_completed(paid.owner, paid.fund, True)


def _switch_item_off(paid):
    paid.item.enabled = False
    paid.item.save()


def _unlink(paid):
    SavingsGoal.objects.filter(pk=paid.fund.pk).update(funds_planned_item=None, planned_item_linked_on=None)


def _relink(paid):
    SavingsGoal.objects.filter(pk=paid.fund.pk).update(
        funds_planned_item=paid.new_item("SYN OTHER BILL"), planned_item_linked_on=date(2026, 10, 6)
    )


@pytest.mark.parametrize("change", [_nothing, _archive, _complete, _switch_item_off, _unlink, _relink])
def test_a_fund_stays_drawn_down_whatever_happened_to_it_since_the_payment(paid, change):
    change(paid)
    paid.fund.refresh_from_db()

    paid.sync_and_daily_pass()

    assert assigned_minor(paid.fund) == 0
    # One draw-down for the one payment, on the row that is active now.
    entry = FundEntry.objects.get(kind="draw_down")
    active = Transaction.objects.get(account=paid.account, status="active")
    assert active.import_batch.source == ImportBatch.Source.SIMPLEFIN
    assert (entry.transaction, entry.undone_at) == (active, None)
    (shown,) = [line for line in fund_history(paid.owner, paid.fund) if line.entry.kind == "draw_down"]
    assert (shown.entry.pk, shown.can_undo) == (entry.pk, True)


def test_an_undone_draw_down_stays_undone(paid):
    undo_draw_down(paid.owner, FundEntry.objects.get(kind="draw_down"))
    paid.sync_and_daily_pass()
    assert assigned_minor(paid.fund) == 5000
    entry = FundEntry.objects.get(kind="draw_down")
    assert entry.undone_by == paid.owner
    assert entry.transaction.status == "active"


def test_undoing_the_file_import_still_stops_its_draw_down_from_counting(paid):
    undo_import_batch(paid.owner, paid.account.pk, paid.batch.pk)
    assert assigned_minor(paid.fund) == 5000


def test_undoing_the_file_after_simplefin_replaced_its_payment_leaves_the_fund_drawn_down(paid):
    paid.sync()
    undo_import_batch(paid.owner, paid.account.pk, paid.batch.pk)
    assert assigned_minor(paid.fund) == 0


def test_undoing_the_sync_stops_the_draw_down_and_the_next_copy_draws_once(paid):
    paid.sync()
    synced = Transaction.objects.get(account=paid.account, status="active").import_batch
    undo_import_batch(paid.owner, paid.account.pk, synced.pk)
    assert assigned_minor(paid.fund) == 5000

    paid.sync_and_daily_pass()

    assert assigned_minor(paid.fund) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("alone", [True, False], ids=["no-household", "household"])
def test_undoing_a_draw_down_waits_for_a_sync_that_is_moving_it(alone):
    """A member with no household has no membership lock to queue on, so the two deadlocked."""
    paid = PaidFund(alone=alone)
    entry = FundEntry.objects.get(kind="draw_down")

    assert run_during_sync(lambda: undo_draw_down(paid.owner, entry), paid.sync) == {"action": "ok", "sync": "ok"}

    entry.refresh_from_db()
    assert entry.undone_by == paid.owner
    assert entry.transaction == Transaction.objects.get(account=paid.account, status="active")
    assert assigned_minor(paid.fund) == 5000


def _pass_starts_during_the_sync(paid):
    return run_during_sync(paid.daily_pass, paid.sync)


def _sync_starts_during_the_pass(paid):
    # The pass has chosen the payment's file row and has not written the draw-down.
    return run_sync_during(paid.daily_pass, paid.sync, module=fund_draw_downs, pause_at="_retire_stale")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("race", [_pass_starts_during_the_sync, _sync_starts_during_the_pass])
@pytest.mark.parametrize("change", [_nothing, _archive, _unlink])
@pytest.mark.parametrize("alone", [True, False], ids=["no-household", "household"])
def test_a_daily_draw_down_during_a_sync_lands_on_the_active_row(alone, change, race):
    """The draw-down landed on the row the sync was retiring, so the fund held money it had paid out (#1047)."""
    paid = PaidFund(alone=alone, drawn=False)

    assert race(paid) == {"action": "ok", "sync": "ok"}
    change(paid)
    apply_fund_draw_downs(today=date(2026, 10, 9))

    active = Transaction.objects.get(account=paid.account, status="active")
    assert active.import_batch.source == ImportBatch.Source.SIMPLEFIN
    entry = FundEntry.objects.get(kind="draw_down")
    assert (entry.transaction, entry.undone_at, entry.amount_minor) == (active, None, -5000)
    assert assigned_minor(paid.fund) == 0
