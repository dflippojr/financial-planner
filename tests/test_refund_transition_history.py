"""Every live neutral-refund transition signals the refund month's saved review."""

from datetime import date
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from finance.access import visible_rows
from finance.csv_import.services import archive_batch, undo_import_batch
from finance.ledger_counting import income_and_spending_totals
from finance.lifecycle_services import archive_account, change_account_share_mode, delete_account, share_account
from finance.manual_entry_services import delete_manual_transaction
from finance.models import Account, CategoryRule, ImportBatch, Transaction, TransactionCorrectionHistory, TransferPair
from finance.monthly_review import has_changed_refund_links, review_for_viewer
from finance.refund_links import link_refund
from finance.rule_services import apply_rule, save_category_rule
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs, restore_transfer_pair, undo_transfer_pair
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db
MONTH = date(2026, 8, 1)
TODAY = date(2026, 10, 15)
TRANSITIONS = (
    "pair_mark", "pair_unmark", "pair_remark", "untracked_mark", "untracked_clear", "untracked_remark", "rule_remark",
    "original_archive", "import_undo", "manual_delete", "account_archive", "permanent_delete",
    "counterpart_archive", "share", "share_mode", "repair",
)
ARCHIVES = {"original_archive", "import_undo", "manual_delete", "account_archive", "permanent_delete"}


@pytest.mark.parametrize("transition", TRANSITIONS)
def test_every_neutral_refund_transition_writes_visible_refund_history_and_stales_review(transition):
    owner, member = make_person("owner"), make_person("member")
    household = make_household(owner, member)
    shared = dict(scope=Account.Scope.HOUSEHOLD, household=household)
    paired = transition.startswith("pair_") or transition in {"counterpart_archive", "share", "share_mode", "repair"}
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
        if transition == "pair_remark":
            undo_transfer_pair(owner, pair.pk)
        if transition in {"share_mode", "repair"}:
            # An earlier share without its rule reapplication leaves a stale link.
            Account.objects.filter(pk=counterpart.pk).update(
                scope=Account.Scope.HOUSEHOLD, household=household, share_mode=Account.ShareMode.CO_OWNED,
            )
    elif transition != "untracked_mark":
        mark_untracked_transfer(owner, original.pk)
        if transition in {"untracked_remark", "rule_remark"}:
            unmark_untracked_transfer(owner, original.pk)
    saved = review_for_viewer(member, MONTH, today=TODAY, force=True)
    before = (saved.facts["income_minor"], saved.facts["spending_minor"])
    assert not has_changed_refund_links(member, saved)

    if transition == "pair_mark":
        confirm_transfer_pair(owner, pair.pk)
    elif transition == "pair_unmark":
        undo_transfer_pair(owner, pair.pk)
    elif transition == "pair_remark":
        restore_transfer_pair(owner, pair.pk)
    elif transition in {"untracked_mark", "untracked_remark"}:
        mark_untracked_transfer(owner, original.pk)
    elif transition == "rule_remark":
        rule = save_category_rule(
            owner, owner_kind="personal", description_contains=original.description.lower(),
            account_id=original_account.pk, min_amount_minor=None, max_amount_minor=None,
            category_id=None, priority=0, action=CategoryRule.Action.UNTRACKED_TRANSFER,
        )
        apply_rule(owner, rule.pk)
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
    elif transition == "counterpart_archive":
        archive_account(owner, counterpart.pk)
    elif transition == "share":
        share_account(owner, counterpart.pk, Account.ShareMode.CO_OWNED)
    elif transition == "share_mode":
        change_account_share_mode(owner, counterpart.pk, Account.ShareMode.LENT)
    else:
        call_command("repair_refund_links", stdout=StringIO())

    current = income_and_spending_totals(member, date_from=MONTH, date_to=date(2026, 8, 31))
    assert (current.income_minor, current.spending_minor) != before
    if transition in ARCHIVES or transition in {"untracked_clear", "pair_unmark", "counterpart_archive"}:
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
    if transition not in {"share", "counterpart_archive"}:  # These visibility-key changes regenerate the review.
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


@pytest.mark.parametrize("dependencies", [1, 5])
def test_legacy_original_history_lookup_is_correlated_and_uses_the_dependency_index(dependencies):
    owner, member = make_person("owner"), make_person("member")
    household = make_household(owner, member)
    original_account = make_account(owner)
    card = make_account(owner, name="Synthetic Refunds", scope=Account.Scope.HOUSEHOLD, household=household)
    originals = []
    for offset in range(dependencies):
        original = make_transaction(owner, original_account, amount_minor=-5000-offset,
                                    transaction_date=date(2026, 7, 20))
        refund = make_transaction(owner, card, amount_minor=2000+offset, transaction_date=date(2026, 8, 5))
        link_refund(owner, refund.pk, original.pk)
        mark_untracked_transfer(owner, original.pk)
        originals.append(original)
    review = review_for_viewer(member, MONTH, today=TODAY, force=True)
    # A legacy unmark predates refund-side signalling: retain the fallback,
    # bounded to the dependency original rather than all households' history.
    Transaction.objects.filter(pk=originals[0].pk).update(untracked_transfer=False)
    TransactionCorrectionHistory.objects.create(
        transaction=originals[0], actor=owner, field_name=TransactionCorrectionHistory.Field.UNTRACKED,
        previous_description="Transfer", new_description="Counted in income and spending",
    )
    with CaptureQueriesContext(connection) as queries:
        assert has_changed_refund_links(member, review)
    assert len(queries) == 2
    dependency_sql = queries[1]["sql"]
    assert '"transaction_id" = ("finance_deletedrefundlink"."original_id")' in dependency_sql
    assert "EXISTS(SELECT" in dependency_sql
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            plan = list(cursor.execute("EXPLAIN QUERY PLAN " + dependency_sql))
        assert any("txn_corr_hist_txn_time_idx" in str(row) for row in plan)
