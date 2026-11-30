"""Counting a neutral refund must not make it a transfer leg for editing."""

import pytest
from django.test import Client
from django.urls import reverse

from finance.bulk_edit_services import ACTION_MARK_UNTRACKED, apply_bulk_edit, preview_bulk_edit
from finance.ledger_counting import with_transfer_state
from finance.models import Account, Transaction, TransferPair
from finance.refund_links import link_refund
from finance.transaction_filters import visible_transaction_queryset
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs
from finance.untracked_transfers import mark_refusal, mark_untracked_transfer
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db


@pytest.fixture(params=["untracked", "pair"])
def neutral_refund(request):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    original = make_transaction(owner, account, amount_minor=-5000)
    refund = make_transaction(owner, account, amount_minor=2000)
    link_refund(owner, refund.pk, original.pk)
    if request.param == "untracked":
        mark_untracked_transfer(owner, original.pk)
    else:
        savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
        make_transaction(owner, savings, amount_minor=5000)
        refresh_transfer_pairs(owner)
        confirm_transfer_pair(owner, TransferPair.objects.get().pk)
    return owner, refund


def test_mark_refusal_and_edit_page_agree_with_the_service_for_a_neutral_refund(neutral_refund):
    owner, refund = neutral_refund
    row = with_transfer_state(owner, refund)
    assert row.is_excluded_transfer  # Counting stays neutral.
    assert mark_refusal(row) is None
    client = Client()
    client.force_login(owner.user)
    page = client.get(reverse("transaction-edit", args=[refund.pk]))
    assert page.status_code == 200
    assert page.context["can_mark_untracked"]
    assert "Mark as transfer to or from an account I don't track" in page.content.decode()
    mark_untracked_transfer(owner, refund.pk)
    refund.refresh_from_db()
    assert refund.untracked_transfer


@pytest.mark.parametrize("select_matching", [False, True], ids=["selected", "matching"])
def test_bulk_mark_preview_and_apply_allow_a_neutral_deleted_refund(neutral_refund, select_matching):
    owner, refund = neutral_refund
    matching = visible_transaction_queryset(owner).filter(pk=refund.pk)
    kwargs = dict(matching=matching, transaction_ids=[refund.pk], select_matching=select_matching,
                  action=ACTION_MARK_UNTRACKED)
    preview = preview_bulk_edit(owner, **kwargs)
    assert preview.eligible_ids == [refund.pk]
    assert preview.skip_counts == {}
    apply_bulk_edit(owner, matching=matching, transaction_ids=preview.selected_ids,
                    action=ACTION_MARK_UNTRACKED, expected_eligible_ids=preview.eligible_ids)
    assert Transaction.objects.get(pk=refund.pk).untracked_transfer


def test_chat_mark_and_split_eligibility_use_the_same_editing_state(neutral_refund):
    from finance.chat.cleanup_cards import _mark_problem, _split_target_problem

    owner, refund = neutral_refund
    row = with_transfer_state(owner, refund)
    assert row.is_excluded_transfer
    assert _mark_problem(row, "mark") is None
    assert _split_target_problem(owner, row) is None
