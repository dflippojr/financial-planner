"""A split refund is split again after its unlink only while its parts still fit the row (#1071, #1091).

While it is linked its source is `inherited`, so its amount may be corrected and
it may become a transfer leg, which a split row may not. What the unlink writes
back must hold for the row as it is then. Synthetic data only.
"""

import pytest
from django.contrib.messages import get_messages
from django.db.models import Sum
from django.urls import reverse

from finance.account_locks import lock_refund_dependency_accounts
from finance.cash_flow import income_by_category_report
from finance.category_services import assign_category
from finance.ledger_counting import income_and_spending_totals
from finance.lifecycle_services import leave_household
from finance.models import Account, Transaction, TransactionCorrectionHistory, TransactionSplit, TransferPair
from finance.refund_links import link_refund
from finance.refund_unlink import unlink_refund
from finance.splits import split_transaction
from finance.transfer_pairing import refresh_transfer_pairs, undo_transfer_pair
from tests import test_untracked_transfers as untracked
from tests.test_refund_category_before_link import _give, _held, _names_told, _owner_with_rows
from tests.test_refund_unlink import _client, _mark_as_transfer, _named
from tests.test_transaction_splits import make_account, make_transaction

pytestmark = pytest.mark.django_db
world = untracked.world
RANGE = {"date_from": untracked.AUGUST.replace(year=2020), "date_to": untracked.AUGUST.replace(year=2030)}
LOST, KEPT = "no longer fit", "counts as if it had never been linked"
SPLIT_LABEL = "Split: Income $300.00, Dining $200.00"


def _split(person, deposit):
    split_transaction(person, deposit.pk, [
        (_named(person, "Income").pk, 30_000), (_named(person, "Dining").pk, 20_000),
    ])


def _linked_split():
    owner, purchase, deposit = _owner_with_rows()
    _split(owner, deposit)
    link_refund(owner, deposit.pk, purchase.pk)
    return owner, purchase, deposit


def _shared_linked_split(world):
    """A split refund and its purchase on the shared account, which owner and member both see."""
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    _split(world["owner"], deposit)
    link_refund(world["owner"], deposit.pk, purchase.pk)
    return purchase, deposit


def _correct(person, row, amount):
    """Correct the amount on the edit page; the row then has it."""
    response = _client(person).post(reverse("transaction-edit", args=[row.pk]), {
        "transaction_date": row.transaction_date.isoformat(), "description": row.description, "amount": amount,
    })
    assert response.status_code == 302
    assert Transaction.objects.get(pk=row.pk).amount_minor == int(amount.replace(".", ""))


def _unlink_on_the_page(person, deposit):
    response = _client(person).post(reverse("transaction-unlink-refund", args=[deposit.pk]))
    assert response.status_code == 302
    return " ".join(str(message) for message in get_messages(response.wsgi_request))


def _parts(deposit):
    return list(TransactionSplit.objects.filter(transaction=deposit).values_list("category__name", "amount_minor"))


def _assert_reports_add_up(person):
    totals = income_and_spending_totals(person, by_category=True, **RANGE)
    assert sum(totals.income_by_category_id.values()) == totals.income_minor
    assert sum(totals.spending_by_category_id.values()) == totals.spending_minor
    report = income_by_category_report(person, **RANGE)
    assert sum(row.income_minor for row in report.rows) == totals.income_minor


def test_a_split_whose_amount_was_corrected_while_linked_is_uncategorized_without_parts():
    owner, _purchase, deposit = _linked_split()
    _correct(owner, deposit, "400.00")
    assert LOST in _unlink_on_the_page(owner, deposit)
    assert _held(deposit) == (None, "")
    assert _parts(deposit) == []
    _assert_reports_add_up(owner)
    # The lost parts can still be read in the row's history, and the row can be split again.
    assert SPLIT_LABEL in _names_told(owner, deposit)
    split_transaction(owner, deposit.pk, [
        (_named(owner, "Income").pk, 30_000), (_named(owner, "Dining").pk, 10_000),
    ])
    _assert_reports_add_up(owner)


@pytest.mark.parametrize("amounts", [(), ("400.00", "500.00")], ids=["not corrected", "corrected and put back"])
def test_a_split_whose_parts_still_add_up_comes_back(amounts):
    owner, _purchase, deposit = _linked_split()
    for amount in amounts:
        _correct(owner, deposit, amount)
    message = _unlink_on_the_page(owner, deposit)
    assert KEPT in message and LOST not in message
    assert _held(deposit) == (None, "split")
    assert _parts(deposit) == [("Income", 30_000), ("Dining", 20_000)]
    assert Transaction.objects.get(pk=deposit.pk).splits.aggregate(total=Sum("amount_minor"))["total"] == 50_000
    _assert_reports_add_up(owner)
    newest = TransactionCorrectionHistory.objects.filter(
        transaction=deposit, field_name=TransactionCorrectionHistory.Field.CATEGORY,
    ).latest("pk")
    assert newest.new_description == SPLIT_LABEL


def test_a_split_refund_confirmed_as_a_transfer_leg_while_linked_is_not_split_again():
    owner, _purchase, deposit = _linked_split()
    pair = _mark_as_transfer(owner, deposit)
    assert LOST in _unlink_on_the_page(owner, deposit)
    assert _held(deposit) == (None, "")
    assert _parts(deposit) == []
    # The member's newer decision, the pair, stays; undoing it splits nothing.
    refresh_transfer_pairs(owner)
    assert TransferPair.objects.get(pk=pair.pk).status == TransferPair.Status.CONFIRMED
    undo_transfer_pair(owner, pair.pk)
    assert _held(deposit) == (None, "")
    _assert_reports_add_up(owner)


def test_a_member_unlinks_a_split_refund_in_a_pair_they_cant_see(world):
    # As when they split the row themselves: it is split, the pair gives way, and they learn nothing of it (#580).
    owner, member = world["owner"], world["member"]
    _purchase, deposit = _shared_linked_split(world)
    pair = _mark_as_transfer(owner, deposit, world["private"])
    message = _unlink_on_the_page(member, deposit)
    assert KEPT in message and LOST not in message
    assert _held(deposit) == (None, "split")
    assert TransferPair.objects.get(pk=pair.pk).status == TransferPair.Status.UNDONE
    page = _client(member).get(reverse("transaction-edit", args=[deposit.pk])).content.decode()
    assert "Synthetic counterpart" not in page and "Owner Private" not in page
    for person in (owner, member):
        _assert_reports_add_up(person)


def test_a_suggested_pair_ends_when_its_leg_is_split_again(world):
    owner = world["owner"]
    _purchase, deposit = _shared_linked_split(world)
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    make_transaction(
        owner, savings, transaction_date=deposit.transaction_date, amount_minor=-50_000, description="Unlike it",
    )
    refresh_transfer_pairs(owner)
    pair = TransferPair.objects.get()
    assert pair.status == TransferPair.Status.SUGGESTED
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == (None, "split")
    assert not TransferPair.objects.filter(status=TransferPair.Status.SUGGESTED).exists()


@pytest.mark.parametrize("amount", ["500.00", "400.00"])
def test_a_category_chosen_while_linked_leaves_no_parts_behind(amount):
    # Left-over parts would still find the row under Dining in the transaction list's category filter.
    owner, _purchase, deposit = _linked_split()
    assign_category(owner, deposit.pk, _named(owner, "Shopping").pk)
    _correct(owner, deposit, amount)
    assert LOST not in _unlink_on_the_page(owner, deposit)
    assert _held(deposit) == ("Shopping", "manual")
    assert _parts(deposit) == []
    page = _client(owner).get(reverse("transaction-list"), {"category": _named(owner, "Dining").pk})
    assert "Synthetic pay" not in page.content.decode()


def test_parts_in_categories_of_a_household_the_member_left_do_not_come_back(world):
    member = world["member"]
    account = make_account(member, name="Member Private")
    purchase = make_transaction(member, account, amount_minor=-52_000, description="Synthetic store")
    deposit = make_transaction(member, account, amount_minor=50_000, description="Synthetic pay")
    _split(member, deposit)
    link_refund(member, deposit.pk, purchase.pk)
    leave_household(member)
    assert LOST in _unlink_on_the_page(member, deposit)
    assert _held(deposit) == (None, "")
    assert _parts(deposit) == []
    _assert_reports_add_up(member)


def test_a_refund_that_stayed_split_while_linked_keeps_its_parts(world):
    # The member can't see the purchase's category any more, so the link copied none and the row stayed split.
    member = world["member"]
    account = make_account(member, name="Member Private")
    purchase = make_transaction(member, account, amount_minor=-52_000, description="Synthetic store")
    deposit = make_transaction(member, account, amount_minor=50_000, description="Synthetic pay")
    assign_category(member, purchase.pk, _named(member, "Groceries").pk)
    _split(member, deposit)
    leave_household(member)
    link_refund(member, deposit.pk, purchase.pk)
    assert _held(deposit) == (None, "split")
    assert LOST not in _unlink_on_the_page(member, deposit)
    assert _held(deposit) == (None, "split")
    assert _parts(deposit) == [("Income", 30_000), ("Dining", 20_000)]
    _assert_reports_add_up(member)


@pytest.mark.parametrize("before", ["none", "by hand", "by a rule", "by a suggestion"])
@pytest.mark.parametrize("change", ["amount", "transfer"])
def test_a_whole_category_comes_back_also_after_a_correction_or_a_pair(before, change):
    # A row that was never linked keeps its category through both, so these need no check.
    owner, purchase, deposit = _owner_with_rows()
    own = _give(owner, deposit, _named(owner, "Income"), before)
    link_refund(owner, deposit.pk, purchase.pk)
    if change == "amount":
        _correct(owner, deposit, "400.00")
    else:
        _mark_as_transfer(owner, deposit)
    assert LOST not in _unlink_on_the_page(owner, deposit)
    assert _held(deposit) == own
    _assert_reports_add_up(owner)


def test_a_split_unlink_locks_every_account_the_pair_refresh_reads_before_the_rows(world, monkeypatch):
    from finance import refund_unlink

    _purchase, deposit = _shared_linked_split(world)
    calls = []
    real_rows = refund_unlink.lock_accounts_and_transactions
    monkeypatch.setattr(refund_unlink, "lock_refund_dependency_accounts", lambda ids: (
        calls.append(set(ids)), lock_refund_dependency_accounts(ids))[1])
    monkeypatch.setattr(refund_unlink, "lock_accounts_and_transactions", lambda *args: (
        calls.append("rows"), real_rows(*args))[1])
    unlink_refund(world["member"], deposit.pk)
    # Once: without the first call the refresh would find a new account and start the unlink again.
    assert calls == [{world[name].pk for name in ("shared", "private", "investment")}, "rows"]
