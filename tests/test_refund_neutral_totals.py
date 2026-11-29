"""Owner decision 2026-11-29: refunds of excluded pair legs are neutral (#620)."""

from io import StringIO

import pytest
from django.core.management import call_command

from finance.ledger_counting import income_and_spending_totals
from finance.models import Account, RefundLink, RefundLinkDrop, TransferPair
from finance.refund_links import link_refund
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs
from finance.untracked_transfers import mark_untracked_transfer
from tests.test_categorization import make_account, make_household, make_person, make_transaction
from tests.test_refund_totals import _household_totals, _link_state, _private_refund_of_bobs_pair, _totals

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("global_delete", [False, True], ids=["member_drop", "deleted_link"])
@pytest.mark.parametrize("auto", [False, True], ids=["confirmed", "auto_marked"])
@pytest.mark.parametrize("card_payment", [False, True], ids=["transfer", "card_payment"])
def test_a_refund_of_a_later_marked_pair_is_neither_income_nor_spending(global_delete, auto, card_payment):
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    shared = {} if global_delete else {"scope": Account.Scope.HOUSEHOLD, "household": household}
    checking = make_account(alice, name="Synthetic Checking", **shared)
    refund_account = make_account(alice, name="Synthetic Refund Account", **shared)
    counterpart = make_account(
        alice, name="Synthetic Counterpart",
        account_type=Account.Type.CREDIT_CARD if card_payment else Account.Type.SAVINGS,
    )
    out_description = "SYN CARD PAYMENT" if card_payment else "SYN TRANSFER TO SAVINGS"
    in_description = "SYN THANK YOU" if card_payment else "SYN TRANSFER FROM CHECKING"
    original = make_transaction(
        alice, checking, amount_minor=-5000, description=out_description if auto else "Synthetic purchase",
    )
    refund = make_transaction(alice, refund_account, amount_minor=2000)
    link_refund(alice, refund.pk, original.pk)
    make_transaction(alice, counterpart, amount_minor=5000,
                     description=in_description if auto else "Synthetic deposit")
    bob_before = _totals(bob)
    household_before = [_household_totals(person) for person in (alice, bob)]

    refresh_transfer_pairs(alice)
    pair = TransferPair.objects.get()
    if not auto:
        confirm_transfer_pair(alice, pair.pk)
    pair.refresh_from_db()

    assert pair.status == (TransferPair.Status.AUTO_MARKED if auto else TransferPair.Status.CONFIRMED)
    assert pair.kind == (TransferPair.Kind.CARD_PAYMENT if card_payment else TransferPair.Kind.TRANSFER)
    assert _totals(bob) == bob_before
    assert [_household_totals(person) for person in (alice, bob)] == household_before
    assert _totals(alice) == (0, 0)
    # Selecting the refund alone must use the same neutral rule as the whole ledger.
    totals = income_and_spending_totals(alice, accounts=[refund_account])
    if global_delete:
        assert not RefundLink.objects.filter(refund=refund).exists()
        assert not RefundLinkDrop.objects.exists()
        assert (totals.income_minor, totals.spending_minor) == (0, 0)
    else:
        assert RefundLink.objects.filter(refund=refund).exists()
        assert list(RefundLinkDrop.objects.values_list("person_id", flat=True)) == [alice.pk]
        # This selection is household-only, so Alice and Bob retain the linked refund.
        assert (totals.income_minor, totals.spending_minor) == (0, -2000)


@pytest.mark.parametrize("private_original", [False, True], ids=["shared_original", "private_original"])
def test_a_refund_of_an_untracked_transfer_is_neither_income_nor_spending(private_original):
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    shared = {"scope": Account.Scope.HOUSEHOLD, "household": household}
    checking = make_account(alice, name="Synthetic Purchase Account", **({} if private_original else shared))
    card = make_account(alice, name="Synthetic Refund Account", **shared)
    original = make_transaction(alice, checking, amount_minor=-5000)
    refund = make_transaction(alice, card, amount_minor=2000)
    link_refund(alice, refund.pk, original.pk)

    mark_untracked_transfer(alice, original.pk)

    original.refresh_from_db()
    assert original.untracked_transfer
    assert not TransferPair.objects.exists()
    assert not RefundLink.objects.filter(refund=refund).exists()
    for person in (alice, bob):
        assert _totals(person) == (0, 0)
        assert _household_totals(person) == (0, 0)


@pytest.mark.parametrize("global_delete", [False, True], ids=["member_drop", "deleted_link"])
def test_the_repair_command_makes_a_stale_refund_neutral(global_delete):
    alice, bob, card, savings, refund = _private_refund_of_bobs_pair()
    household = refund.refund_link.original.account.household
    accounts = [card.pk, savings.pk] if global_delete else [card.pk]
    Account.objects.filter(pk__in=accounts).update(
        scope=Account.Scope.HOUSEHOLD, household=household, share_mode=Account.ShareMode.CO_OWNED,
    )
    assert _totals(bob) == (0, -2000)
    alice_before = _totals(alice)
    household_before = _household_totals(bob)

    call_command("repair_refund_links", stdout=StringIO())

    assert _totals(bob) == (0, 0)
    if global_delete:
        assert _totals(alice) == (0, 0)
        assert _household_totals(bob) == (0, 0)
        assert not RefundLink.objects.filter(refund=refund).exists()
    else:
        assert _totals(alice) == alice_before
        assert _household_totals(bob) == household_before
        assert RefundLinkDrop.objects.filter(person=bob).exists()
    state = _link_state(refund)
    call_command("repair_refund_links", stdout=StringIO())
    assert _link_state(refund) == state
    assert _totals(bob) == (0, 0)
