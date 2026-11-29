"""Every live neutral-refund transition signals the refund month's saved review."""

from datetime import date
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from finance.access import visible_rows
from finance.csv_import.services import archive_batch, undo_import_batch
from finance.ledger_counting import income_and_spending_totals
from finance.lifecycle_services import archive_account, change_account_share_mode, delete_account, share_account
from finance.manual_entry_services import delete_manual_transaction
from finance.models import Account, ImportBatch, TransactionCorrectionHistory, TransferPair
from finance.monthly_review import has_changed_refund_links, review_for_viewer
from finance.refund_links import link_refund
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs, undo_transfer_pair
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db
MONTH = date(2026, 8, 1)
TODAY = date(2026, 10, 15)
TRANSITIONS = (
    "pair_mark", "pair_unmark", "untracked_mark", "untracked_clear",
    "original_archive", "import_undo", "manual_delete", "account_archive", "permanent_delete",
    "share", "share_mode", "repair",
)
ARCHIVES = {"original_archive", "import_undo", "manual_delete", "account_archive", "permanent_delete"}


@pytest.mark.parametrize("transition", TRANSITIONS)
def test_every_neutral_refund_transition_writes_visible_refund_history_and_stales_review(transition):
    owner, member = make_person("owner"), make_person("member")
    household = make_household(owner, member)
    shared = dict(scope=Account.Scope.HOUSEHOLD, household=household)
    paired = transition.startswith("pair_") or transition in {"share", "share_mode", "repair"}
    original_account = make_account(owner, name="Synthetic Private Original Account", **(shared if paired else {}))
    refund_account = make_account(owner, name="Synthetic Shared Refunds", **shared)
    original = make_transaction(owner, original_account, amount_minor=-5000,
                                transaction_date=date(2026, 7, 20), description="SYNTHETIC PRIVATE ORIGINAL")
    refund = make_transaction(owner, refund_account, amount_minor=2000,
                              transaction_date=date(2026, 8, 5), description="SYNTHETIC REFUND")
    link_refund(owner, refund.pk, original.pk)
    if transition == "manual_delete":
        ImportBatch.objects.filter(pk=original.import_batch_id).update(source=ImportBatch.Source.MANUAL)
    if paired:
        counterpart = make_account(owner, name="Synthetic Counterpart", account_type=Account.Type.SAVINGS,
                                   **({} if transition in {"share", "share_mode", "repair"} else shared))
        make_transaction(owner, counterpart, amount_minor=5000, transaction_date=date(2026, 7, 20))
        refresh_transfer_pairs(owner)
        pair = TransferPair.objects.get()
        if transition != "pair_mark":
            confirm_transfer_pair(owner, pair.pk)
        if transition in {"share_mode", "repair"}:
            # An earlier share without its rule reapplication leaves a stale link.
            Account.objects.filter(pk=counterpart.pk).update(
                scope=Account.Scope.HOUSEHOLD, household=household, share_mode=Account.ShareMode.CO_OWNED,
            )
    elif transition != "untracked_mark":
        mark_untracked_transfer(owner, original.pk)
    saved = review_for_viewer(member, MONTH, today=TODAY, force=True)
    before = (saved.facts["income_minor"], saved.facts["spending_minor"])
    assert not has_changed_refund_links(member, saved)

    if transition == "pair_mark":
        confirm_transfer_pair(owner, pair.pk)
    elif transition == "pair_unmark":
        undo_transfer_pair(owner, pair.pk)
    elif transition == "untracked_mark":
        mark_untracked_transfer(owner, original.pk)
    elif transition == "untracked_clear":
        unmark_untracked_transfer(owner, original.pk)
    elif transition == "original_archive":
        archive_batch(owner, original_account.pk, original.import_batch_id, manual=False)
    elif transition == "import_undo":
        undo_import_batch(owner, original_account.pk, original.import_batch_id)
    elif transition == "manual_delete":
        delete_manual_transaction(owner, original.pk)
    elif transition == "account_archive":
        archive_account(owner, original_account.pk)
    elif transition == "permanent_delete":
        delete_account(owner, original_account.pk)
    elif transition == "share":
        share_account(owner, counterpart.pk, household.pk, Account.ShareMode.CO_OWNED)
    elif transition == "share_mode":
        change_account_share_mode(owner, counterpart.pk, Account.ShareMode.LENT)
    else:
        call_command("repair_refund_links", stdout=StringIO())

    current = income_and_spending_totals(member, date_from=MONTH, date_to=date(2026, 8, 31))
    assert (current.income_minor, current.spending_minor) != before
    if transition in ARCHIVES or transition in {"untracked_clear", "pair_unmark"}:
        assert (current.income_minor, current.spending_minor) == (2000, 0)
    assert visible_rows(TransactionCorrectionHistory, member).filter(
        transaction=refund, field_name=TransactionCorrectionHistory.Field.REFUND_LINK,
        recorded_at__gt=saved.generated_at,
    ).exists(), f"{transition} did not write the existing refund-history signal"
    assert has_changed_refund_links(member, saved)
    client = Client()
    client.force_login(member.user)
    page = client.get(reverse("monthly-review") + "?month=2026-08")
    assert page.status_code == 200
    if transition != "share":  # Share's visibility-key change already regenerates the review.
        assert "may not match cash flow until you regenerate it" in page.content.decode().lower()
    if not paired:
        assert original.description not in page.content.decode()
        assert original_account.name not in page.content.decode()
    review_for_viewer(member, MONTH, today=TODAY, force=True)
    assert not has_changed_refund_links(member, review_for_viewer(member, MONTH, today=TODAY))
    if transition == "repair":
        history = list(TransactionCorrectionHistory.objects.order_by("pk").values())
        call_command("repair_refund_links", stdout=StringIO())
        assert list(TransactionCorrectionHistory.objects.order_by("pk").values()) == history
        assert not has_changed_refund_links(member, review_for_viewer(member, MONTH, today=TODAY))
