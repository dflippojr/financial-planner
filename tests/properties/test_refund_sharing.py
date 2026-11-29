"""Sharing any endpoint must not let a refund reduce an excluded purchase (#620)."""

import pytest
from hypothesis import example, given, strategies as st

from finance.ledger_counting import income_and_spending_totals
from finance.lifecycle_services import share_account
from finance.models import Account, RefundLink, TransferPair
from finance.refund_links import link_refund
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs
from finance.untracked_transfers import mark_untracked_transfer
from tests.test_categorization import make_account, make_household, make_person, make_transaction

from .harness import isolated

pytestmark = [pytest.mark.property, pytest.mark.django_db]


@given(
    refund_size=st.integers(1, 1_000_000),
    gap=st.integers(1, 1_000_000),
    refund_first=st.booleans(),
    lent=st.booleans(),
    auto=st.booleans(),
    mark_kind=st.sampled_from(("transfer", "card_payment", "untracked")),
)
@example(refund_size=2000, gap=3000, refund_first=True, lent=False, auto=True, mark_kind="transfer")
@example(refund_size=2000, gap=3000, refund_first=False, lent=True, auto=False, mark_kind="card_payment")
@example(refund_size=2000, gap=3000, refund_first=True, lent=False, auto=True, mark_kind="untracked")
def test_refunds_never_reduce_excluded_spending_after_each_account_share(
    refund_size, gap, refund_first, lent, auto, mark_kind,
):
    """Vary the endpoint, order, amounts, mode and paired or untracked mark.

    Check both personal and household totals after each share, so the final
    repair cannot hide a stale link at an intermediate visibility change.
    """
    with isolated():
        alice, bob = make_person("alice"), make_person("bob")
        household = make_household(alice, bob)
        joint = make_account(bob, scope=Account.Scope.HOUSEHOLD, household=household)
        card = make_account(alice, account_type=Account.Type.CREDIT_CARD)
        savings = make_account(
            bob, account_type=Account.Type.CREDIT_CARD if mark_kind == "card_payment" else Account.Type.SAVINGS,
        )
        transfer_size = refund_size + gap
        out_name, in_name = (
            ("SYN CARD PAYMENT", "SYN THANK YOU") if mark_kind == "card_payment"
            else ("Synthetic transfer to savings", "Synthetic transfer from checking")
        )
        purchase = make_transaction(
            bob, joint, amount_minor=-transfer_size,
            description=out_name if auto else "Synthetic purchase",
        )
        refund = make_transaction(alice, card, amount_minor=refund_size)
        link_refund(alice, refund.pk, purchase.pk)
        if mark_kind == "untracked":
            mark_untracked_transfer(bob, purchase.pk)
            assert not TransferPair.objects.exists()
        else:
            make_transaction(bob, savings, amount_minor=transfer_size,
                             description=in_name if auto else "Synthetic deposit")
            refresh_transfer_pairs(bob)
            pair = TransferPair.objects.get()
            if not auto:
                confirm_transfer_pair(bob, pair.pk)
        shared = set()
        for actor, account in ((alice, card), (bob, savings)) if refund_first else ((bob, savings), (alice, card)):
            share_account(actor, account.pk, Account.ShareMode.LENT if lent else Account.ShareMode.CO_OWNED)
            shared.add(account.pk)
            refund_shared = card.pk in shared
            savings_shared = savings.pk in shared
            # Bob sees both pair legs; Alice does after the counterpart is shared.
            # An untracked mark is global, including before either account share.
            for person, expected in (
                (bob, (0, 0)),
                (alice, (0, 0) if savings_shared or mark_kind == "untracked" else (0, transfer_size - refund_size)),
            ):
                totals = income_and_spending_totals(person)
                assert (totals.income_minor, totals.spending_minor) == expected
                accounts = Account.objects.filter(scope=Account.Scope.HOUSEHOLD, household=household)
                totals = income_and_spending_totals(person, accounts=accounts)
                expected_household = (
                    (0, 0) if savings_shared or mark_kind == "untracked"
                    else (0, transfer_size - (refund_size if refund_shared else 0))
                )
                assert (totals.income_minor, totals.spending_minor) == expected_household
        assert not RefundLink.objects.filter(refund=refund).exists()
