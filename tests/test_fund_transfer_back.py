"""A recorded payment that turns out to be half of a transfer goes back into its fund by itself (#1111).

The daily pass puts the money back and draws it down again when the mark goes.
All data is synthetic.
"""

from datetime import date

import pytest

from finance.fund_draw_downs import apply_fund_draw_downs
from finance.fund_services import assign_to_fund
from finance.funds import assigned_minor, fund_due_date
from finance.models import Account, FundEntry, TransferPair
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs
from tests.test_sinking_funds import (
    add_balance,
    link_item,
    make_account,
    make_fund,
    make_item,
    make_person,
    make_transaction,
)

DUE = date(2026, 12, 10)
NEXT_DUE = date(2027, 12, 10)
TODAY = date(2026, 12, 12)
BILL = 120_000


class Paid:
    """A full 1,200.00 fund that recorded a payment from checking for its yearly bill, so it holds nothing."""

    def __init__(self, *, balance=300_000):
        self.owner = make_person("owner")
        self.savings = make_account(self.owner)
        self.checking = make_account(self.owner, name="Synthetic Checking", account_type=Account.Type.CHECKING)
        self.brokerage = make_account(self.owner, name="Synthetic Second Savings")
        add_balance(self.savings, balance)
        self.fund = make_fund(self.owner, self.savings, target=BILL, target_date=DUE)
        self.item = make_item(self.owner, amount=BILL, start=DUE)
        link_item(self.fund, self.item, linked_on=date(2026, 11, 1))
        assign_to_fund(self.owner, self.fund, BILL, today=date(2026, 11, 5))
        self.payment = make_transaction(self.owner, self.checking, on=DUE, amount_minor=-BILL,
                                        description="SYNTHETIC CAR INSURANCE")
        self.daily_pass()
        self.entry = FundEntry.objects.get(kind="draw_down")
        assert (self.held, self.due) == (0, NEXT_DUE)

    def daily_pass(self, *, today=TODAY):
        return apply_fund_draw_downs(today=today)

    @property
    def held(self):
        return assigned_minor(self.fund)

    @property
    def due(self):
        return fund_due_date(self.fund, TODAY)

    def other_half(self, description):
        return make_transaction(self.owner, self.brokerage, on=date(2026, 12, 11), amount_minor=BILL,
                                description=description)

    def marked_by_the_app(self):
        half = self.other_half("SYNTHETIC TRANSFER IN")
        refresh_transfer_pairs(self.owner, transaction_ids=[half.pk])
        pair = TransferPair.objects.get()
        assert pair.status == TransferPair.Status.AUTO_MARKED
        return pair

    def marked_by_a_member(self):
        half = self.other_half("SYNTHETIC MONEY IN")
        refresh_transfer_pairs(self.owner, transaction_ids=[half.pk])
        pair = TransferPair.objects.get()
        assert pair.status == TransferPair.Status.SUGGESTED
        return confirm_transfer_pair(self.owner, pair.pk)


@pytest.fixture
def paid(db):
    return Paid()


MARKS = [Paid.marked_by_the_app, Paid.marked_by_a_member]


@pytest.mark.parametrize("mark", MARKS)
def test_the_fund_holds_the_full_amount_again(paid, mark):
    mark(paid)
    paid.daily_pass()
    assert paid.held == BILL
    assert paid.due == DUE


@pytest.mark.parametrize("mark", MARKS)
def test_the_real_payment_then_draws_the_fund_down(paid, mark):
    mark(paid)
    paid.daily_pass()
    real = make_transaction(paid.owner, paid.checking, on=date(2026, 12, 12), amount_minor=-115_000,
                            description="SYNTHETIC CAR INSURANCE CO")
    created = paid.daily_pass()
    assert [(entry.transaction, entry.amount_minor, entry.occurrence_date) for entry in created] == [
        (real, -115_000, DUE)
    ]
    assert (paid.held, paid.due) == (5_000, NEXT_DUE)
