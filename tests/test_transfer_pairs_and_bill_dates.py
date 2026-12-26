"""A payment that becomes half of a transfer frees the bill date it settled, and one that stops being half settles it (#1067, #1090).

A fund and the bills calendar read a payment as the figures do: half of a marked pair is no spending, so it pays no
bill. Synthetic data only.
"""

from datetime import date

import pytest
from django.urls import reverse

from finance.fund_draw_downs import apply_fund_draw_downs
from finance.funds import linked_item, matched_payments
from finance.ledger_counting import income_and_spending_totals
from finance.models import PlannedItem, SavingsGoal, Transaction, TransferPair
from finance.savings_goal_services import goal_progress
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs
from tests.test_fund_pays_bill import BILL, COMING, GONE, LINKED, SOON, TODAY, _expected, home, set_today  # noqa: F401 - the last two are fixtures
from tests.test_sinking_funds import make_transaction, signed_in

PAID_ON = date(2026, 11, 4)


@pytest.fixture
def bill(home):  # noqa: F811 - the imported fixture
    """A bill due on 8 November, its payment on the 4th, and an equal credit elsewhere on the same day."""
    home.paid = home.payment(PAID_ON, account=home.account("Synthetic Other"))
    home.credit = make_transaction(home.owner, home.account("Synthetic Third"), on=PAID_ON, amount_minor=BILL,
                                   description="SYN DEPOSIT")
    refresh_transfer_pairs(home.owner)
    return home


def _pair():
    return TransferPair.objects.get()


def _edit(home, row, amount):  # noqa: F811 - no fixture here
    response = signed_in(home.owner).post(reverse("transaction-edit", args=(row.pk,)), {
        "transaction_date": row.transaction_date.isoformat(), "description": row.description, "amount": amount,
    })
    assert response.status_code == 302


def _undo_on_the_page(home):  # noqa: F811 - no fixture here
    response = signed_in(home.owner).post(reverse("transfer-review"), {"action": "undo", "pair_id": _pair().pk})
    assert response.status_code == 302


def _assert_paid(home, fund, paid):  # noqa: F811 - no fixture here
    """The figures, the fund, Savings goals and the calendar all count the payment, or none does."""
    settled, _draws = matched_payments(fund, linked_item(fund))
    assert settled == ({SOON: home.paid} if paid else {})
    for person in home.people:
        spent = income_and_spending_totals(person, date_from=PAID_ON, date_to=PAID_ON).spending_minor
        assert spent == (BILL if paid else 0)
        assert goal_progress(person, fund, today=TODAY).due_date == (date(2027, 11, 8) if paid else SOON)
        assert _expected(person, home.checking) == (GONE if paid else COMING)


def _fund(home):  # noqa: F811 - no fixture here
    """Linked after the payment, so the payment settles the date and draws nothing."""
    fund = home.fund(home.item(due=SOON, cadence=PlannedItem.Cadence.ANNUAL), 0, linked_on=LINKED)
    return SavingsGoal.objects.get(pk=fund.pk)


def test_a_payment_that_becomes_half_of_a_transfer_frees_the_bills_date(bill):
    fund = _fund(bill)
    _assert_paid(bill, fund, True)

    confirm_transfer_pair(bill.owner, _pair().pk)
    _assert_paid(bill, fund, False)

    # And again when the pair comes back by itself, after a typo in its other row is corrected.
    _edit(bill, bill.credit, "12.00")
    _assert_paid(bill, fund, True)
    _edit(bill, bill.credit, f"{BILL / 100:.2f}")
    assert _pair().status == TransferPair.Status.CONFIRMED
    _assert_paid(bill, fund, False)


def test_a_payment_that_stops_being_half_of_a_transfer_settles_the_bills_date(bill):
    confirm_transfer_pair(bill.owner, _pair().pk)
    fund = _fund(bill)
    _assert_paid(bill, fund, False)

    _undo_on_the_page(bill)
    _assert_paid(bill, fund, True)
    refresh_transfer_pairs(bill.owner)
    _assert_paid(bill, fund, True)


def test_a_payment_draws_its_fund_down_only_once_it_is_no_longer_half_of_a_transfer(bill):
    confirm_transfer_pair(bill.owner, _pair().pk)
    fund = bill.fund(bill.item(due=SOON, cadence=PlannedItem.Cadence.ANNUAL), BILL)
    assert apply_fund_draw_downs(today=TODAY) == []
    assert _expected(bill.owner, bill.checking) == COMING

    _undo_on_the_page(bill)
    (entry,) = apply_fund_draw_downs(today=TODAY)

    assert (entry.goal_id, entry.transaction_id, entry.amount_minor) == (fund.pk, bill.paid.pk, -BILL)
    for person in bill.people:
        assert _expected(person, bill.checking) == GONE
    assert Transaction.objects.get(pk=bill.paid.pk).status == Transaction.Status.ACTIVE
