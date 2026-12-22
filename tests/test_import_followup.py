"""An import's follow-up (transfers, rules, suggestions, alerts) is completed later when it fails (#954).

A file import and a manual entry commit their rows first and then run
categorize_imported_batch as a separate step. These tests make that step raise
once and check that the next import into the account, or the daily pass,
finishes it. All data is synthetic.
"""
import logging
import threading
import time
from io import StringIO
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection, connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance import rule_services, transfer_pairing
from finance.csv_import import services as csv_services
from finance.csv_import.services import (
    FOLLOW_UP_GRACE,
    categorize_imported_batch,
    complete_follow_up,
    complete_import_follow_ups,
    complete_stale_follow_ups,
    undo_import_batch,
    unfinished_follow_up_batches,
)
from finance.manual_entry_services import add_manual_transaction
from finance.models import (
    AiJob,
    Alert,
    AlertSettings,
    Category,
    CategoryRule,
    ImportBatch,
    RuleApplication,
    RuleApplicationEntry,
    Transaction,
    TransactionCorrectionHistory,
    TransferPair,
)
from finance.rule_services import apply_rule, save_category_rule
from finance.simplefin_services import save_account_links, sync_connection
from finance.untracked_transfers import unmark_untracked_transfer
from tests.test_categorization import make_account, make_household, make_person, make_transaction
from tests.test_category_suggestions import connect_ai, harness, make_member  # noqa: F401 - fixture
from tests.test_simplefin import account_payload, connect_owner, posted_txn
from tests.test_csv_import_views import commit_data, staging_settings, upload  # noqa: F401 - fixture

CHECKING_CSV = (
    b"When,Memo,Amount,Currency\n"
    b"09/27/2026,SYNTHETIC GROCER,-25.00,USD\n"
    b"09/27/2026,SYNTHETIC TRANSFER TO SAVINGS,-1000.00,USD\n"
)


class FollowUpFailed(Exception):
    """Stands in for any failure after the import committed."""


def failing_refresh(times):
    """Patch refresh_transfer_pairs to raise the first `times` calls, then behave normally."""
    original = transfer_pairing.refresh_transfer_pairs
    calls = {"n": 0}

    def refresh(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= times:
            raise FollowUpFailed("synthetic follow-up failure")
        return original(*args, **kwargs)

    return patch.object(transfer_pairing, "refresh_transfer_pairs", side_effect=refresh)


def household_with_rule(person):
    household = make_household(person)
    groceries = Category.objects.get(household=household, name="Groceries")
    rule = save_category_rule(
        person, owner_kind="personal", description_contains="grocer", account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=groceries.pk, priority=0,
    )
    apply_rule(person, rule.pk)
    return household, groceries


def savings_leg(person, savings, transaction_date):
    """The other leg, already imported and settled: its batch's follow-up finished."""
    leg = make_transaction(
        person, savings, transaction_date=transaction_date, amount_minor=100000,
        description="Synthetic transfer from checking",
    )
    ImportBatch.objects.filter(pk=leg.import_batch_id).update(followup_finished_at=timezone.now())
    return leg


def pair_for(row):
    """The marked pair that excludes this row as a transfer, or None."""
    marked = TransferPair.objects.filter(status__in=(TransferPair.Status.AUTO_MARKED, TransferPair.Status.CONFIRMED))
    return marked.filter(leg_a=row).first() or marked.filter(leg_b=row).first()


@pytest.mark.django_db
def test_reimport_after_a_failed_follow_up_pairs_transfers_and_applies_rules(staging_settings):  # noqa: F811
    person = make_person("owner")
    _household, groceries = household_with_rule(person)
    checking = make_account(person, name="Synthetic Checking")
    savings = make_account(person, name="Synthetic Savings", account_type="savings")
    savings_leg(person, savings, date(2026, 9, 27))
    client = Client()
    client.force_login(person.user)
    preview_url = reverse("csv-import-preview", args=(checking.pk,))

    token = upload(client, checking, CHECKING_CSV).context["mapping_form"].initial["token"]
    with failing_refresh(1), pytest.raises(FollowUpFailed):
        client.post(preview_url, commit_data(token))
    # The rows committed, but nothing after them ran.
    grocer = Transaction.objects.get(account=checking, description="SYNTHETIC GROCER")
    leg = Transaction.objects.get(account=checking, amount_minor=-100000)
    assert grocer.category_id is None
    assert pair_for(leg) is None

    # The same file again: every row is a duplicate, so it stores nothing new.
    token = upload(client, checking, CHECKING_CSV).context["mapping_form"].initial["token"]
    client.post(preview_url, commit_data(token))
    assert Transaction.objects.filter(account=checking, status="active").count() == 2

    grocer.refresh_from_db()
    assert (grocer.category_id, grocer.category_source) == (groceries.pk, Transaction.CategorySource.RULE)
    assert pair_for(leg) is not None


@pytest.mark.django_db
def test_daily_pass_completes_a_manual_entry_whose_follow_up_failed():
    person = make_person("owner")
    _household, groceries = household_with_rule(person)
    checking = make_account(person, name="Synthetic Checking")
    savings = make_account(person, name="Synthetic Savings", account_type="savings")
    day = date(2026, 9, 27)
    savings_leg(person, savings, day)

    # Every follow-up fails while both entries are made: the second entry's
    # attempt to finish the first also fails.
    with failing_refresh(99):
        with pytest.raises(FollowUpFailed):
            add_manual_transaction(
                person, checking.pk, transaction_date=day, amount_minor=-100000,
                description="Synthetic transfer to savings",
            )
        with pytest.raises(FollowUpFailed):
            add_manual_transaction(
                person, checking.pk, transaction_date=day, amount_minor=-2500, description="Synthetic grocer",
            )
    leg = Transaction.objects.get(account=checking, amount_minor=-100000)
    grocer = Transaction.objects.get(account=checking, amount_minor=-2500)
    assert pair_for(leg) is None
    assert grocer.category_id is None

    # The daily command, as the background process runs it, once the grace period passed.
    ImportBatch.objects.filter(account=checking).update(imported_at=timezone.now() - FOLLOW_UP_GRACE * 2)
    call_command("sync_simplefin", stdout=StringIO(), stderr=StringIO())

    grocer.refresh_from_db()
    assert (grocer.category_id, grocer.category_source) == (groceries.pk, Transaction.CategorySource.RULE)
    assert pair_for(leg) is not None


def batch_with_rows(person, account, rows, *, source=ImportBatch.Source.HUNTINGTON, imported_by=None):
    """An unfinished batch holding (amount_minor, description) rows on 2026-09-27, as a commit leaves it."""
    batch = ImportBatch.objects.create(
        account=account, imported_by=imported_by or person, source=source, source_file_sha256="c" * 64,
        date_range_start=date(2026, 9, 1), date_range_end=date(2026, 9, 30),
    )
    for number, (amount_minor, description) in enumerate(rows, start=2):
        Transaction.objects.create(
            account=account, import_batch=batch, transaction_date=date(2026, 9, 27), amount_minor=amount_minor,
            description=description, kind=Transaction.Kind.CASH_FLOW, source_row_number=number,
            fingerprint=f"{batch.pk}-{number}".encode().hex().ljust(64, "d")[:64], original_fields={},
        )
    return batch


def follow_up_counts():
    return {
        "pairs": TransferPair.objects.count(),
        "rule_applications": RuleApplication.objects.count(),
        "rule_entries": RuleApplicationEntry.objects.count(),
        "history": TransactionCorrectionHistory.objects.count(),
        "ai_jobs": AiJob.objects.count(),
        "suggestion_ids": sorted(
            pk for job in AiJob.objects.all() for pk in (job.input_refs or {}).get("transaction_ids", [])
        ),
        "alerts": Alert.objects.count(),
    }


@pytest.mark.django_db
def test_running_the_follow_up_twice_adds_no_pairs_rule_history_suggestions_or_alerts(
    harness, django_capture_on_commit_callbacks  # noqa: F811 - the fixture imported above
):
    _state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    groceries = Category.objects.get(household=household, name="Groceries")
    rule = save_category_rule(
        person, owner_kind="personal", description_contains="grocer", account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=groceries.pk, priority=0,
    )
    apply_rule(person, rule.pk)
    AlertSettings.objects.update_or_create(person=person, defaults={"large_transaction_minor": 50000})
    checking = make_account(person, name="Synthetic Checking")
    savings = make_account(person, name="Synthetic Savings", account_type="savings")
    savings_leg(person, savings, date(2026, 9, 27))
    batch = batch_with_rows(person, checking, [
        (-2500, "Synthetic grocer"), (-100000, "Synthetic transfer to savings"), (-500, "Synthetic cafe"),
    ])

    with django_capture_on_commit_callbacks(execute=True):
        categorize_imported_batch(person, batch)
    first = follow_up_counts()
    # Each part of the follow-up did something, so a rerun has something to repeat.
    assert first["pairs"] == 1
    assert first["rule_applications"] == 1 and first["rule_entries"] == 1
    assert first["suggestion_ids"]
    assert first["alerts"] >= 1
    batch.refresh_from_db()
    finished_at = batch.followup_finished_at
    assert finished_at is not None

    with django_capture_on_commit_callbacks(execute=True):
        assert categorize_imported_batch(person, batch) == []
        # The completers find nothing left to do either.
        complete_import_follow_ups(person, batch, logger=logging.getLogger(__name__))
        complete_stale_follow_ups(now=timezone.now() + timedelta(days=1), logger=logging.getLogger(__name__))
    assert follow_up_counts() == first
    batch.refresh_from_db()
    assert batch.followup_finished_at == finished_at


@pytest.mark.django_db
def test_a_run_that_loses_the_finish_to_another_rolls_back_its_own_work():
    person = make_person("owner")
    household_with_rule(person)
    checking = make_account(person, name="Synthetic Checking")
    batch = batch_with_rows(person, checking, [(-2500, "Synthetic grocer")])
    elsewhere = timezone.now() - timedelta(minutes=1)
    original = rule_services.apply_enabled_rules_to_transactions

    def apply_then_another_run_finishes(*args, **kwargs):
        applied = original(*args, **kwargs)
        # Another import's run marks the batch while this one is still working.
        ImportBatch.objects.filter(pk=batch.pk).update(followup_finished_at=elsewhere)
        return applied

    with patch.object(rule_services, "apply_enabled_rules_to_transactions", apply_then_another_run_finishes):
        assert categorize_imported_batch(person, batch) == []

    # One connection cannot hold a second run's commit, so the stand-in mark
    # rolls back with this run; what matters is that this run kept nothing.
    # This run's rule application was rolled back with its lost claim.
    assert not RuleApplication.objects.filter(entries__transaction__import_batch=batch).exists()
    assert Transaction.objects.get(import_batch=batch).category_id is None


@pytest.mark.django_db
def test_daily_pass_leaves_a_batch_alone_during_the_grace_period():
    person = make_person("owner")
    checking = make_account(person, name="Synthetic Checking")
    batch = batch_with_rows(person, checking, [(-2500, "Synthetic grocer")])
    log = logging.getLogger(__name__)

    complete_stale_follow_ups(now=batch.imported_at + FOLLOW_UP_GRACE - timedelta(seconds=1), logger=log)
    batch.refresh_from_db()
    assert batch.followup_finished_at is None

    complete_stale_follow_ups(now=batch.imported_at + FOLLOW_UP_GRACE + timedelta(seconds=1), logger=log)
    batch.refresh_from_db()
    assert batch.followup_finished_at is not None


@pytest.mark.django_db
def test_daily_pass_skips_archived_and_simplefin_batches():
    person = make_person("owner")
    checking = make_account(person, name="Synthetic Checking")
    archived = batch_with_rows(person, checking, [(-2500, "Synthetic grocer")])
    ImportBatch.objects.filter(pk=archived.pk).update(status=ImportBatch.Status.ARCHIVED, archived_at=timezone.now())
    simplefin = batch_with_rows(person, checking, [(-700, "Synthetic stream")], source=ImportBatch.Source.SIMPLEFIN)

    assert not unfinished_follow_up_batches().filter(pk__in=[archived.pk, simplefin.pk]).exists()


@pytest.mark.django_db
def test_follow_up_runs_as_the_account_owner_when_the_importer_lost_access(caplog):
    owner = make_person("owner")
    former = make_person("former")
    _household, groceries = household_with_rule(owner)
    checking = make_account(owner, name="Synthetic Checking")
    # The importer can no longer see this private account.
    batch = batch_with_rows(owner, checking, [(-2500, "Synthetic grocer")], imported_by=former)

    complete_stale_follow_ups(now=batch.imported_at + timedelta(days=1), logger=logging.getLogger(__name__))

    batch.refresh_from_db()
    assert batch.followup_finished_at is not None
    assert Transaction.objects.get(import_batch=batch).category_id == groceries.pk


@pytest.mark.django_db
def test_a_batch_no_member_can_run_waits_and_is_logged_by_id_only(caplog):
    owner = make_person("owner")
    checking = make_account(owner, name="Synthetic Checking")
    batch = batch_with_rows(owner, checking, [(-2500, "Synthetic grocer")])
    ImportBatch.objects.filter(pk=batch.pk).update(imported_by=None)
    batch.refresh_from_db()

    with caplog.at_level(logging.WARNING):
        assert complete_follow_up(batch, fallback=None, logger=logging.getLogger(__name__)) is None
    batch.refresh_from_db()
    assert batch.followup_finished_at is None
    assert f"batch {batch.pk}" in caplog.text
    assert "grocer" not in caplog.text.lower()


@pytest.mark.django_db
def test_a_failing_earlier_batch_does_not_stop_the_next_import(staging_settings, caplog):  # noqa: F811
    person = make_person("owner")
    checking = make_account(person, name="Synthetic Checking")
    client = Client()
    client.force_login(person.user)
    preview_url = reverse("csv-import-preview", args=(checking.pk,))
    token = upload(client, checking, CHECKING_CSV).context["mapping_form"].initial["token"]
    with failing_refresh(1), pytest.raises(FollowUpFailed):
        client.post(preview_url, commit_data(token))
    first = ImportBatch.objects.get(account=checking)

    later_csv = b"When,Memo,Amount,Currency\n09/28/2026,SYNTHETIC CAFE,-5.00,USD\n"
    token = upload(client, checking, later_csv).context["mapping_form"].initial["token"]
    # The earlier batch fails again; the new one still imports and finishes.
    with failing_refresh(1), caplog.at_level(logging.ERROR):
        response = client.post(preview_url, commit_data(token, date_range_start="2026-09-28",
                                                         date_range_end="2026-09-28"))
    assert response.status_code == 302
    later = ImportBatch.objects.exclude(pk=first.pk).get(account=checking)
    first.refresh_from_db()
    later.refresh_from_db()
    assert first.followup_finished_at is None
    assert later.followup_finished_at is not None
    assert f"batch {first.pk} failed (FollowUpFailed)" in caplog.text


@pytest.mark.django_db
def test_simplefin_batches_are_finished_when_the_sync_creates_them(monkeypatch):
    person = make_person("owner")
    make_household(person)
    checking = make_account(person, name="Synthetic Checking")
    payload = account_payload(transactions=[posted_txn(txn_id="new-1", day=16, amount="-3.00")])
    connection = connect_owner(person, monkeypatch, payload)
    save_account_links(person, connection.pk, [{
        "simplefin_account_id": "CON-1:sf-checking", "action": "link", "account_id": checking.pk,
        "cutover_date": date(2026, 3, 11),
    }])
    sync_connection(person, connection.pk, ignore_rate_limit=True)

    batches = ImportBatch.objects.filter(account=checking, source=ImportBatch.Source.SIMPLEFIN)
    assert batches.exists()
    assert not batches.filter(followup_finished_at__isnull=True).exists()


def edit(client, txn, amount):
    return client.post(reverse("transaction-edit", args=[txn.pk]), {
        "transaction_date": txn.transaction_date.isoformat(), "description": txn.description, "amount": amount,
    })


@pytest.mark.django_db
@pytest.mark.parametrize(("start", "corrected"), [(-99900, "-1000.00"), (-100000, "-999.00")],
                         ids=["edit-makes-a-pair", "edit-breaks-a-pair"])
def test_transaction_edit_whose_pair_refresh_failed_is_repaired_by_saving_it_again(start, corrected):
    """The edit page commits, then refreshes pairs (#954). It has no batch to mark,
    so a failed refresh is repaired when the row is saved again."""
    person = make_person("owner")
    make_household(person)
    checking = make_account(person, name="Synthetic Checking")
    savings = make_account(person, name="Synthetic Savings", account_type="savings")
    savings_leg(person, savings, date(2026, 9, 27))
    leg = batch_with_rows(person, checking, [(start, "Synthetic transfer to savings")])
    categorize_imported_batch(person, leg)
    row = Transaction.objects.get(import_batch=leg)
    paired_before = pair_for(row) is not None
    assert paired_before == (start == -100000)
    client = Client()
    client.force_login(person.user)

    with patch("finance.transaction_views.refresh_transfer_pairs", side_effect=FollowUpFailed), \
            pytest.raises(FollowUpFailed):
        edit(client, row, corrected)
    row.refresh_from_db()
    assert row.amount_minor == int(float(corrected) * 100)
    # The correction committed, but the pairs still describe the old amount.
    assert (pair_for(row) is not None) == paired_before

    assert edit(client, row, corrected).status_code == 302
    assert (pair_for(row) is not None) == (not paired_before)


@pytest.mark.django_db
def test_undo_of_an_unfinished_batch_leaves_its_moved_rows_for_the_follow_up(staging_settings):  # noqa: F811
    """Undo moves rows another batch skipped to that batch (#796). Rows moved out of a
    batch whose follow-up never finished must still get it, though the receiving
    batch had finished its own (#954, verifier finding on PR #976)."""
    person = make_person("owner")
    _household, groceries = household_with_rule(person)
    checking = make_account(person, name="Synthetic Checking")
    savings = make_account(person, name="Synthetic Savings", account_type="savings")
    savings_leg(person, savings, date(2026, 9, 27))
    client = Client()
    client.force_login(person.user)
    url = reverse("csv-import-preview", args=(checking.pk,))
    token = upload(client, checking, CHECKING_CSV).context["mapping_form"].initial["token"]
    with failing_refresh(1), pytest.raises(FollowUpFailed):
        client.post(url, commit_data(token))
    first = ImportBatch.objects.get(account=checking)
    token = upload(client, checking, CHECKING_CSV).context["mapping_form"].initial["token"]
    # The retry of the first batch fails again and is only logged; the second
    # batch stores no rows and finishes.
    with failing_refresh(99):
        client.post(url, commit_data(token))
    second = ImportBatch.objects.exclude(pk=first.pk).get(account=checking)
    assert second.followup_finished_at is not None

    # Undoing the failed import moves its rows to the second batch, which skipped them.
    undo_import_batch(person, checking.pk, first.pk)
    assert Transaction.objects.filter(import_batch=second, status="active").count() == 2

    ImportBatch.objects.filter(account=checking).update(imported_at=timezone.now() - FOLLOW_UP_GRACE * 2)
    call_command("sync_simplefin", stdout=StringIO(), stderr=StringIO())
    grocer = Transaction.objects.get(account=checking, description="SYNTHETIC GROCER", status="active")
    leg = Transaction.objects.get(account=checking, amount_minor=-100000, status="active")
    assert (grocer.category_id, pair_for(leg) is not None) == (groceries.pk, True)



FILE_A = b"When,Memo,Amount,Currency\n09/27/2026,SYNTHETIC GROCER,-25.00,USD\n"
FILE_B = FILE_A + b"09/28/2026,SYN PAYMENT APP MOVE,-70.00,USD\n"


def personal_rule(person, text, *, category=None, untracked=False, confirmed=True):
    rule = save_category_rule(
        person, owner_kind="personal", description_contains=text, account_id=None, min_amount_minor=None,
        max_amount_minor=None, category_id=category.pk if category else None, priority=0,
        action=CategoryRule.Action.UNTRACKED_TRANSFER if untracked else CategoryRule.Action.CATEGORIZE,
    )
    CategoryRule.objects.filter(pk=rule.pk).update(confirmed_at=timezone.now() if confirmed else None)
    return rule


def import_a_then_b_with_a_left_unfinished(client, checking):
    """File A's follow-up fails twice; file B (A's row plus one new row) finishes."""
    url = reverse("csv-import-preview", args=(checking.pk,))
    token = upload(client, checking, FILE_A).context["mapping_form"].initial["token"]
    with failing_refresh(1), pytest.raises(FollowUpFailed):
        client.post(url, commit_data(token))
    first = ImportBatch.objects.get(account=checking)
    token = upload(client, checking, FILE_B).context["mapping_form"].initial["token"]
    with failing_refresh(1):  # only the retry of the first batch fails
        client.post(url, commit_data(token))
    second = ImportBatch.objects.exclude(pk=first.pk).get(account=checking)
    assert second.followup_finished_at is not None
    return first, second


def run_daily_pass(checking):
    ImportBatch.objects.filter(account=checking).update(imported_at=timezone.now() - FOLLOW_UP_GRACE * 2)
    call_command("sync_simplefin", stdout=StringIO(), stderr=StringIO())


@pytest.mark.django_db
def test_undo_repair_does_not_remark_a_row_the_member_unmarked(staging_settings):  # noqa: F811
    """Verifier finding on PR #976 at a9599df: only the moved rows get the follow-up."""
    person = make_person("owner")
    make_household(person)
    checking = make_account(person, name="Synthetic Checking")
    personal_rule(person, "payment app", untracked=True)
    client = Client()
    client.force_login(person.user)
    first, second = import_a_then_b_with_a_left_unfinished(client, checking)
    app = Transaction.objects.get(account=checking, description="SYN PAYMENT APP MOVE")
    assert (app.import_batch_id, app.untracked_transfer) == (second.pk, True)
    unmark_untracked_transfer(person, app.pk)
    before = (RuleApplication.objects.count(), RuleApplicationEntry.objects.count())

    undo_import_batch(person, checking.pk, first.pk)
    run_daily_pass(checking)

    app.refresh_from_db()
    assert app.untracked_transfer is False
    assert (RuleApplication.objects.count(), RuleApplicationEntry.objects.count()) == before


@pytest.mark.django_db
def test_undo_repair_runs_a_rule_confirmed_later_only_on_the_moved_rows(staging_settings):  # noqa: F811
    person = make_person("owner")
    household = make_household(person)
    groceries = Category.objects.get(household=household, name="Groceries")
    checking = make_account(person, name="Synthetic Checking")
    client = Client()
    client.force_login(person.user)
    first, second = import_a_then_b_with_a_left_unfinished(client, checking)
    # Confirmed after the second batch was processed: automatic application
    # reaches only rows that never had their follow-up.
    personal_rule(person, "syn", category=groceries)  # matches both rows

    undo_import_batch(person, checking.pk, first.pk)
    run_daily_pass(checking)

    moved = Transaction.objects.get(account=checking, description="SYNTHETIC GROCER", status="active")
    processed = Transaction.objects.get(account=checking, description="SYN PAYMENT APP MOVE")
    assert moved.import_batch_id == second.pk
    assert moved.category_id == groceries.pk
    assert processed.category_id is None
    assert not RuleApplicationEntry.objects.filter(transaction=processed).exists()
    second.refresh_from_db()
    assert second.followup_finished_at is not None


@pytest.mark.django_db
@pytest.mark.parametrize("untracked", [False, True], ids=["categorize-rule", "untracked-transfer-rule"])
def test_running_the_follow_up_twice_adds_no_rule_history_for_either_rule_kind(untracked):
    person = make_person("owner")
    household = make_household(person)
    groceries = Category.objects.get(household=household, name="Groceries")
    checking = make_account(person, name="Synthetic Checking")
    personal_rule(person, "payment app", category=None if untracked else groceries, untracked=untracked)
    batch = batch_with_rows(person, checking, [(-7000, "Synthetic payment app move")])
    categorize_imported_batch(person, batch)
    row = Transaction.objects.get(import_batch=batch)
    assert (row.untracked_transfer if untracked else row.category_id == groceries.pk) is True
    if untracked:
        unmark_untracked_transfer(person, row.pk)
    counts = (RuleApplication.objects.count(), RuleApplicationEntry.objects.count(),
              TransactionCorrectionHistory.objects.count())

    stale = ImportBatch.objects.get(pk=batch.pk)
    stale.followup_finished_at = None  # a second run that read the batch before the first finished
    categorize_imported_batch(person, stale)
    complete_stale_follow_ups(now=timezone.now() + timedelta(days=1), logger=logging.getLogger(__name__))

    row.refresh_from_db()
    assert (RuleApplication.objects.count(), RuleApplicationEntry.objects.count(),
            TransactionCorrectionHistory.objects.count()) == counts
    if untracked:
        assert row.untracked_transfer is False


# Two connections race a follow-up against an undo or a second follow-up
# (review round r7 on PR #976). The follow-up thread stops after reading its
# rows and before taking any account lock, the window the review named. The
# undo cases bypass the follow-up lock that now refuses such an undo, so they
# keep proving the second guard, the finish claim (ruling A).
WITHOUT_FOLLOW_UP_LOCK = patch.object(csv_services, "_follow_up_lock", return_value=True)
RACE_NOTE = "Synthetic rule note"


def race_setup(harness, untracked):  # noqa: F811 - the fixture value, passed on
    _state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    groceries = Category.objects.get(household=household, name="Groceries")
    rule = personal_rule(person, "grocer", category=None if untracked else groceries, untracked=untracked)
    CategoryRule.objects.filter(pk=rule.pk).update(note=RACE_NOTE)
    AlertSettings.objects.update_or_create(person=person, defaults={"large_transaction_minor": 2000})
    return person, make_account(person, name="Synthetic Checking")


def skip_into(taker, rows):
    """`taker` skipped these rows as duplicates when its file was imported (#796)."""
    taker.skipped_duplicates = {row.fingerprint: 1 for row in rows}
    taker.save(update_fields=("skipped_duplicates",))


def wait_until_blocked_on_follow_up_lock(batch_id, timeout=20):
    """Return whether another connection came to wait for this batch's follow-up lock within `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            # objsubid 2 marks an advisory lock taken with two keys, classid and objid.
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND objsubid = 2"
                " AND classid = %s AND objid = %s"
                " AND database = (SELECT oid FROM pg_database WHERE datname = current_database()))",
                [csv_services.FOLLOW_UP_LOCK_CLASS, batch_id],
            )
            if cursor.fetchone()[0]:
                return True
        time.sleep(0.02)
    return False


def race(follow_up, other, *, other_blocks_on=None):
    """Run follow_up() and other() on two connections; other() runs while follow_up() waits after its row read.

    follow_up() goes on once other() returns. With other_blocks_on, a batch
    id, other() cannot return before follow_up() commits, so follow_up() goes on
    once other() waits for that batch's follow-up lock, and the race fails if it
    never does.
    """
    read, released = threading.Event(), threading.Event()
    blocked = []
    racing = threading.current_thread
    follower = {}
    original = transfer_pairing.refresh_transfer_pairs

    def gated(*args, **kwargs):
        if follower.get("thread") is racing() and not read.is_set():
            read.set()
            if other_blocks_on is not None:
                blocked.append(wait_until_blocked_on_follow_up_lock(other_blocks_on))
            else:
                released.wait(timeout=20)
        return original(*args, **kwargs)

    errors = []

    def first():
        follower["thread"] = racing()
        try:
            follow_up()
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            read.set()
            connections.close_all()

    def second():
        try:
            if not read.wait(timeout=20):
                raise TimeoutError("the follow-up never reached its row read")
            other()
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            released.set()
            connections.close_all()

    with patch.object(transfer_pairing, "refresh_transfer_pairs", side_effect=gated):
        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    assert errors == []
    assert not any(thread.is_alive() for thread in threads)
    assert other_blocks_on is None or blocked == [True], "the second run never waited for the follow-up lock"


def assert_processed_once(person, rule_rows, plain_rows, untracked):
    complete_stale_follow_ups(now=timezone.now() + timedelta(days=1), logger=logging.getLogger(__name__))
    for row in rule_rows:
        row.refresh_from_db()
        assert RuleApplicationEntry.objects.filter(transaction=row).count() == 1, row.description
        field = TransactionCorrectionHistory.Field.UNTRACKED if untracked else TransactionCorrectionHistory.Field.CATEGORY
        assert TransactionCorrectionHistory.objects.filter(transaction=row, field_name=field).count() == 1
        assert TransactionCorrectionHistory.objects.filter(
            transaction=row, field_name=TransactionCorrectionHistory.Field.NOTE).count() == 1
        assert row.note.count(RACE_NOTE) == 1
    queued = [pk for job in AiJob.objects.filter(member=person) for pk in job.input_refs["transaction_ids"]]
    for row in plain_rows:
        assert queued.count(row.pk) == 1, row.description
    for row in [*rule_rows, *plain_rows]:
        assert Alert.objects.filter(recipient=person, dedupe_key=f"large:{row.pk}").count() == 1
    assert RuleApplication.objects.filter(reversed_at__isnull=True).count() == len(
        {entry.application_id for entry in RuleApplicationEntry.objects.all()})


RULE_KINDS = pytest.mark.parametrize("untracked", [False, True], ids=["categorize-rule", "untracked-transfer-rule"])


@RULE_KINDS
@pytest.mark.django_db(transaction=True)
def test_race_undo_archives_the_batch_whose_follow_up_is_running(harness, untracked):  # noqa: F811
    if connection.vendor != "postgresql":
        pytest.skip("needs row locks on two PostgreSQL connections")
    person, checking = race_setup(harness, untracked)
    unfinished = batch_with_rows(person, checking, [(-2500, "Synthetic grocer"), (-2600, "Synthetic cafe")])
    taker = batch_with_rows(person, checking, [])
    ImportBatch.objects.filter(pk=taker.pk).update(followup_finished_at=timezone.now())
    rows = list(Transaction.objects.filter(import_batch=unfinished).order_by("pk"))
    skip_into(taker, rows)

    with WITHOUT_FOLLOW_UP_LOCK:
        race(lambda: categorize_imported_batch(person, ImportBatch.objects.get(pk=unfinished.pk)),
             lambda: undo_import_batch(person, checking.pk, unfinished.pk))

    assert Transaction.objects.filter(import_batch=taker, status="active").count() == 2
    assert_processed_once(person, rows[:1], rows[1:], untracked)


@RULE_KINDS
@pytest.mark.django_db(transaction=True)
def test_race_undo_adds_owed_rows_to_the_batch_whose_follow_up_is_running(harness, untracked):  # noqa: F811
    if connection.vendor != "postgresql":
        pytest.skip("needs row locks on two PostgreSQL connections")
    person, checking = race_setup(harness, untracked)
    taker = batch_with_rows(person, checking, [(-2500, "Synthetic grocer one"), (-2600, "Synthetic cafe one")])
    owed = list(Transaction.objects.filter(import_batch=taker).order_by("pk"))
    ImportBatch.objects.filter(pk=taker.pk).update(followup_pending_ids=[row.pk for row in owed])
    unfinished = batch_with_rows(person, checking, [(-2700, "Synthetic grocer two"), (-2800, "Synthetic cafe two")])
    moved = list(Transaction.objects.filter(import_batch=unfinished).order_by("pk"))
    skip_into(ImportBatch.objects.get(pk=taker.pk), moved)

    with WITHOUT_FOLLOW_UP_LOCK:
        race(lambda: categorize_imported_batch(person, ImportBatch.objects.get(pk=taker.pk)),
             lambda: undo_import_batch(person, checking.pk, unfinished.pk))

    assert_processed_once(person, [owed[0], moved[0]], [owed[1], moved[1]], untracked)


@RULE_KINDS
@pytest.mark.django_db(transaction=True)
def test_race_two_follow_ups_on_one_batch(harness, untracked):  # noqa: F811
    if connection.vendor != "postgresql":
        pytest.skip("needs row locks on two PostgreSQL connections")
    person, checking = race_setup(harness, untracked)
    batch = batch_with_rows(person, checking, [(-2500, "Synthetic grocer"), (-2600, "Synthetic cafe")])
    rows = list(Transaction.objects.filter(import_batch=batch).order_by("pk"))

    race(lambda: categorize_imported_batch(person, ImportBatch.objects.get(pk=batch.pk)),
         lambda: categorize_imported_batch(person, ImportBatch.objects.get(pk=batch.pk)), other_blocks_on=batch.pk)

    assert_processed_once(person, rows[:1], rows[1:], untracked)


# Owner decision 2026-12-15 (#954): undo is refused while a follow-up that could
# take or hold the rows it moves is running, and the same undo works after that
# follow-up finished. Review rounds r4, r6, r7 and r8 on PR #976 each become a
# case. The follow-up runs on a second connection and stops inside its run, after
# reading its rows; undo runs on this connection.
STILL_FINISHING = "This import is still finishing; try again in a moment."


def undo_state(account):
    """What an undo changes: each row's batch and status, each batch's status and records."""
    return (
        sorted(Transaction.objects.filter(account=account).values_list("pk", "import_batch_id", "status")),
        sorted(
            ImportBatch.objects.filter(account=account).values_list("pk", "status", "archived_at")
        ),
        {batch.pk: batch.skipped_duplicates for batch in ImportBatch.objects.filter(account=account)},
    )


def during_follow_up(follow_up, action, *, fail=False):
    """Call action() on this connection while follow_up() is inside its run on another; return action's error.

    The follow-up stops after reading its rows and before refreshing transfers.
    With fail=True it then raises FollowUpFailed, as a follow-up that fails does.
    """
    inside, released = threading.Event(), threading.Event()
    original = transfer_pairing.refresh_transfer_pairs
    follower = {}
    errors = []

    def gated(*args, **kwargs):
        if follower.get("thread") is threading.current_thread() and not inside.is_set():
            inside.set()
            released.wait(timeout=20)
            if fail:
                raise FollowUpFailed("synthetic")
        return original(*args, **kwargs)

    def run():
        follower["thread"] = threading.current_thread()
        try:
            follow_up()
        except FollowUpFailed:
            pass
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            inside.set()
            connections.close_all()

    refused = None
    with patch.object(transfer_pairing, "refresh_transfer_pairs", side_effect=gated):
        thread = threading.Thread(target=run)
        thread.start()
        try:
            reached = inside.wait(timeout=20)
            try:
                action()
            except Exception as exc:  # noqa: BLE001 - the caller checks it
                refused = exc
        finally:
            released.set()
            thread.join(timeout=60)
    assert reached
    assert errors == []
    assert not thread.is_alive()
    return refused


def assert_refused(refused):
    assert refused is not None, "undo ran while the follow-up was running"
    assert STILL_FINISHING in getattr(refused, "messages", [str(refused)])


def undo_case_r4(person, checking):
    """r4: undo moves rows out of a batch whose follow-up failed into a batch that had finished."""
    unfinished = batch_with_rows(person, checking, [(-2500, "Synthetic grocer"), (-2600, "Synthetic cafe")])
    taker = batch_with_rows(person, checking, [])
    ImportBatch.objects.filter(pk=taker.pk).update(followup_finished_at=timezone.now())
    rows = list(Transaction.objects.filter(import_batch=unfinished).order_by("pk"))
    skip_into(taker, rows)
    return unfinished, unfinished, {"fail": True}, rows[:1], rows[1:], []


def undo_case_r6(person, checking):
    """r6: the receiving batch is running its row-scoped repair for rows an earlier undo moved in."""
    taker = batch_with_rows(person, checking, [(-2500, "Synthetic grocer own")])
    categorize_imported_batch(person, ImportBatch.objects.get(pk=taker.pk))
    own = Transaction.objects.get(import_batch=taker)
    earlier = batch_with_rows(person, checking, [(-2700, "Synthetic grocer earlier")])
    earlier_rows = list(Transaction.objects.filter(import_batch=earlier))
    unfinished = batch_with_rows(person, checking, [(-2800, "Synthetic grocer two"), (-2900, "Synthetic cafe two")])
    moved = list(Transaction.objects.filter(import_batch=unfinished).order_by("pk"))
    skip_into(ImportBatch.objects.get(pk=taker.pk), [*earlier_rows, *moved])
    undo_import_batch(person, checking.pk, earlier.pk)
    assert ImportBatch.objects.get(pk=taker.pk).followup_pending_ids == [earlier_rows[0].pk]
    return unfinished, taker, {}, [*earlier_rows, moved[0]], moved[1:], [own]


def undo_case_r7(person, checking):
    """r7: undo archives the batch whose own follow-up is running."""
    unfinished = batch_with_rows(person, checking, [(-2500, "Synthetic grocer"), (-2600, "Synthetic cafe")])
    taker = batch_with_rows(person, checking, [])
    ImportBatch.objects.filter(pk=taker.pk).update(followup_finished_at=timezone.now())
    rows = list(Transaction.objects.filter(import_batch=unfinished).order_by("pk"))
    skip_into(taker, rows)
    return unfinished, unfinished, {}, rows[:1], rows[1:], []


def undo_case_r8(person, checking):
    """r8: undo moves owed rows into a batch whose whole follow-up is running (followup_pending_ids null)."""
    taker = batch_with_rows(person, checking, [(-2500, "Synthetic grocer one"), (-2600, "Synthetic cafe one")])
    own = list(Transaction.objects.filter(import_batch=taker).order_by("pk"))
    unfinished = batch_with_rows(person, checking, [(-2700, "Synthetic grocer two"), (-2800, "Synthetic cafe two")])
    moved = list(Transaction.objects.filter(import_batch=unfinished).order_by("pk"))
    skip_into(ImportBatch.objects.get(pk=taker.pk), moved)
    return unfinished, taker, {}, [own[0], moved[0]], [own[1], moved[1]], []


@RULE_KINDS
@pytest.mark.parametrize("case", [undo_case_r4, undo_case_r6, undo_case_r7, undo_case_r8],
                         ids=["r4", "r6", "r7", "r8"])
@pytest.mark.django_db(transaction=True)
def test_undo_is_refused_while_a_follow_up_it_touches_runs_and_works_after(harness, untracked, case):  # noqa: F811
    if connection.vendor != "postgresql":
        pytest.skip("needs two PostgreSQL connections")
    person, checking = race_setup(harness, untracked)
    undone, running, options, rule_rows, plain_rows, own_rows = case(person, checking)
    own_entries = {row.pk: RuleApplicationEntry.objects.filter(transaction=row).count() for row in own_rows}
    before = undo_state(checking)

    refused = during_follow_up(lambda: categorize_imported_batch(person, ImportBatch.objects.get(pk=running.pk)),
                               lambda: undo_import_batch(person, checking.pk, undone.pk), **options)

    assert_refused(refused)
    assert undo_state(checking) == before
    # The same undo after the follow-up finished (or failed) works.
    undo_import_batch(person, checking.pk, undone.pk)
    assert ImportBatch.objects.get(pk=undone.pk).status == ImportBatch.Status.ARCHIVED
    assert_processed_once(person, rule_rows, plain_rows, untracked)
    for row in own_rows:
        assert RuleApplicationEntry.objects.filter(transaction=row).count() == own_entries[row.pk]


@pytest.mark.django_db(transaction=True)
def test_undo_page_says_the_import_is_still_finishing_and_changes_nothing(harness):  # noqa: F811
    if connection.vendor != "postgresql":
        pytest.skip("needs two PostgreSQL connections")
    person, checking = race_setup(harness, False)
    unfinished, *_rest = undo_case_r7(person, checking)
    client = Client()
    client.force_login(person.user)
    before = undo_state(checking)
    pages = []

    def undo_through_the_page():
        pages.append(client.post(reverse("csv-import-undo", args=(checking.pk, unfinished.pk)), follow=True))

    assert during_follow_up(lambda: categorize_imported_batch(person, ImportBatch.objects.get(pk=unfinished.pk)),
                            undo_through_the_page) is None
    assert pages[0].status_code == 200
    assert STILL_FINISHING in pages[0].content.decode()
    assert undo_state(checking) == before


@pytest.mark.django_db(transaction=True)
def test_a_follow_up_started_during_an_undo_waits_for_it_and_reads_what_it_left(harness):  # noqa: F811
    """The other order: undo passed its check first, so the follow-up's start waits until the undo commits."""
    if connection.vendor != "postgresql":
        pytest.skip("needs two PostgreSQL connections")
    person, checking = race_setup(harness, False)
    unfinished, *_rest, rule_rows, plain_rows, _own = undo_case_r7(person, checking)
    undo_holding, undo_released, follow_up_read = threading.Event(), threading.Event(), threading.Event()
    errors = []
    original_balances = csv_services.refresh_calculated_balances
    original_follow_up = csv_services._follow_up

    def held_balances(*args, **kwargs):
        if threading.current_thread() is undoer:
            undo_holding.set()
            undo_released.wait(timeout=20)
        return original_balances(*args, **kwargs)

    def watched_follow_up(*args, **kwargs):
        follow_up_read.set()
        return original_follow_up(*args, **kwargs)

    def in_thread(function):
        def run():
            try:
                function()
            except Exception as exc:  # noqa: BLE001 - reported to the main thread
                errors.append(exc)
            finally:
                connections.close_all()
        return threading.Thread(target=run)

    undoer = in_thread(lambda: undo_import_batch(person, checking.pk, unfinished.pk))
    follower = in_thread(lambda: categorize_imported_batch(person, ImportBatch.objects.get(pk=unfinished.pk)))
    with patch.object(csv_services, "refresh_calculated_balances", side_effect=held_balances), \
            patch.object(csv_services, "_follow_up", side_effect=watched_follow_up):
        undoer.start()
        try:
            assert undo_holding.wait(timeout=20)
            follower.start()
            waited = not follow_up_read.wait(timeout=2)
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                    " AND classid = %s AND objid = %s AND objsubid = 2",
                    [954, unfinished.pk],
                )
                waiting_on_advisory = cursor.fetchone()[0]
        finally:
            undo_released.set()
            undoer.join(timeout=60)
            follower.join(timeout=60)
    assert errors == []
    assert waited, "the follow-up started while the undo held its check"
    assert waiting_on_advisory == 1
    # The undo archived the batch before the follow-up read it: the follow-up did
    # nothing, and the moved rows wait for the receiving batch's run.
    assert ImportBatch.objects.get(pk=unfinished.pk).status == ImportBatch.Status.ARCHIVED
    assert_processed_once(person, rule_rows, plain_rows, False)
