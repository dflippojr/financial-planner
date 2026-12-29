"""Build a member's data export zip. Do not log export contents."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path
from datetime import date, datetime
from decimal import Decimal
from django.apps import apps
from django.core.exceptions import PermissionDenied

from .ledger_counting import excluded_transfer_ids
from .spreadsheet import spreadsheet_text
from .models import (
    FORMER_MEMBER_LABEL,
    Account,
    AiConversation,
    AiConversationMessage,
    AiJob,
    AiProviderConnection,
    AiUsageEvent,
    Budget,
    BudgetAmount,
    BudgetRolloverReset,
    Category,
    CategoryRule,
    ImportBatch,
    PrivacyPolicyAcceptance,
    RecurringExclusion,
    RecurringPriceAcknowledgement,
    RecurringSeries,
    RefundLink,
    Tag,
    Transaction,
    TransactionSplit,
    TransactionTag,
    TransferPair,
    Receipt,
)

CENTS = Decimal("0.01")
ENTITY_FILES = (
    "accounts",
    "categories",
    "tags",
    "transactions",
    "import_batches",
    "transfer_pairs",
    "transaction_splits",
    "transaction_tags",
    "receipts",
    "recurring_series",
    "recurring_exclusions",
    "category_rules",
    "privacy_policy_acceptances",
    "ai_connections",
    "ai_jobs",
    "ai_usage",
    "ai_conversations",
    "ai_conversation_messages",
    "budgets",
    "budget_amounts",
    "budget_rollover_resets",
)
CSV_FIELDS = {
    "accounts": (
        "id",
        "name",
        "account_type",
        "owner_username",
        "scope",
        "share_mode",
        "household_id",
        "currency",
        "status",
        "archived_at",
        "created_at",
        "secured_asset_id",
    ),
    "categories": ("id", "household_id", "name", "code", "created_at"),
    "tags": ("id", "household_id", "name", "is_archived", "created_at", "updated_at"),
    "transactions": (
        "id",
        "account_id",
        "import_batch_id",
        "transaction_date",
        "amount_minor",
        "amount_decimal",
        "currency",
        "description",
        "note",
        "kind",
        "source_row_number",
        "source_transaction_id",
        "category_id",
        "category_name",
        "excluded_from_income_and_spending",
        "untracked_transfer",
        "refund_original_id",
        "refund_original_part_id",
        "category_id_before_refund_link",
        "category_name_before_refund_link",
        "category_source_before_refund_link",
        "status",
        "archived_at",
        "fingerprint",
        "import_source",
    ),
    "import_batches": (
        "id",
        "account_id",
        "source",
        "source_file_sha256",
        "date_range_start",
        "date_range_end",
        "status",
        "archived_at",
        "imported_at",
        "imported_by_username",
    ),
    "transfer_pairs": ("id", "leg_a_id", "leg_b_id", "status", "kind", "confidence", "reasons", "created_at"),
    "transaction_splits": (
        "id",
        "transaction_id",
        "position",
        "category_id",
        "category_name",
        "amount_minor",
        "amount_decimal",
    ),
    "transaction_tags": ("id", "transaction_id", "tag_id", "tag_name"),
    "receipts": (
        "id",
        "transaction_id",
        "original_name",
        "content_type",
        "size_bytes",
        "created_at",
        "export_path",
    ),
    "recurring_series": (
        "id",
        "merchant_key",
        "display_name",
        "cadence",
        "typical_amount_minor",
        "typical_amount_decimal",
        "currency",
        "status",
        "confidence",
        "is_active",
        "cancelled_at",
        "acknowledged_amount_minor",
        "member_transaction_ids",
        "member_sources",
        "fingerprint",
        "note",
        "note_updated_at",
        "kind",
        "kind_set_at",
        "cadence_answered_on",
        "cadence_chosen_on",
        "cadence_declined",
        "cadence_misfit_from",
    ),
    "recurring_exclusions": ("transaction_id",),
    "category_rules": (
        "id",
        "owner_kind",
        "description_contains",
        "account_id",
        "min_amount_minor",
        "max_amount_minor",
        "action",
        "category_id",
        "category_name",
        "priority",
        "enabled",
        "confirmed_at",
        "note",
        "created_at",
    ),
    "privacy_policy_acceptances": (
        "id",
        "policy_version",
        "is_material",
        "accepted_at",
    ),
    "ai_connections": (
        "id",
        "kind",
        "base_url",
        "chat_backend",
        "background_backend",
        "offer_local_to_household",
        "connected_at",
    ),
    "ai_jobs": (
        "id",
        "feature",
        "backend",
        "status",
        "attempts",
        "input_refs",
        "result_ref",
        "failure_code",
        "created_at",
        "finished_at",
    ),
    "ai_usage": (
        "id",
        "provider",
        "backend",
        "feature",
        "prompt_tokens",
        "completion_tokens",
        "outcome",
        "created_at",
    ),
    "ai_conversations": (
        "id",
        "backend",
        "title",
        "turn_count",
        "tool_call_count",
        "created_at",
        "updated_at",
        "expires_at",
    ),
    "ai_conversation_messages": (
        "id",
        "conversation_id",
        "role",
        "content",
        "backend",
        "figures",
        "charts",
        "notices",
        "page_context",
        "created_at",
    ),
    "budgets": (
        "id",
        "scope",
        "owner_username",
        "household_id",
        "category_id",
        "category_name",
        "rollover_enabled",
        "rollover_started_month",
        "status",
        "archived_at",
        "created_at",
    ),
    "budget_amounts": (
        "id",
        "budget_id",
        "effective_month",
        "amount_minor",
        "amount_decimal",
        "currency",
    ),
    "budget_rollover_resets": (
        "id",
        "budget_id",
        "month",
        "actor_username",
        "created_at",
    ),
    "balance_snapshots": (
        "id",
        "account_id",
        "snapshot_date",
        "amount_minor",
        "amount_decimal",
        "currency",
        "source",
        "note",
        "net_contribution_minor",
        "net_contribution_decimal",
    ),
}

README_TEXT = """Financial Planner data export
=============================

Sign convention: a negative amount means money out of the account; a positive
amount means money in. Amounts appear as integer minor units (cents for USD)
and as a decimal string, together with the ISO currency code, on every money
field.

This zip holds one CSV and one JSON file per entity that is visible to the
member who requested the export: their private accounts plus household-shared
accounts. Another member's private accounts, their transactions, and any pair
or link that touches those private records are omitted.

Archived (undone) transactions and import batches are included. The status
column is "archived" when the row is not active.

privacy_policy_acceptances.csv records each time this member accepted a
privacy-policy version, including the version number and whether that version
was material.

Files
-----
accounts.csv / accounts.json
  id, name, account_type, owner_username, scope, share_mode (co_owned or lent
  for household accounts, empty for private), household_id, currency,
  status, archived_at, created_at, secured_asset_id (loan accounts may name the
  asset that secures them; empty otherwise)

categories.csv / categories.json
  Household categories visible to the member.
  id, household_id, name, code, created_at

tags.csv / tags.json
  Household tags visible to the member.
  id, household_id, name, is_archived, created_at, updated_at

transactions.csv / transactions.json
  id, account_id, import_batch_id, transaction_date, amount_minor,
  amount_decimal, currency, description, note, kind, source_row_number,
  source_transaction_id, category_id, category_name,
  excluded_from_income_and_spending, untracked_transfer, refund_original_id, refund_original_part_id,
  category_id_before_refund_link, category_name_before_refund_link, category_source_before_refund_link,
  status, archived_at, fingerprint, import_source
  excluded_from_income_and_spending is true when the row is marked as a
  transfer to or from an untracked account, or when both legs of an
  excluding transfer pair are visible. untracked_transfer is true when a member
  or a rule marked the row as a transfer to or from an account the planner
  doesn't track. refund_original_id is set only when the
  original transaction is also visible. refund_original_part_id is set when that
  original is split and the chosen part is on a visible transaction.
  category_id_before_refund_link, its name and its source (manual, rule, split,
  or blank for a refund that had no category) are what a linked refund had
  before the link, or was given since, before its purchase's category replaced it.
  It gets that back if it is unlinked. In JSON the source is null
  when the row has no link here, or a link from before this was stored. note is the
  member-entered free-text note. import_source is the source of the row's
  import batch; "manual" marks a transaction a member entered by hand.
  category_name here, and in transaction_splits, transaction_tags (tag_name)
  and budgets, is blank when the category or tag belongs to a household the
  member no longer belongs to.

transaction_tags.csv / transaction_tags.json
  Tag links for visible transactions.
  id, transaction_id, tag_id, tag_name

receipts.csv / receipts.json
  Receipts attached to visible transactions. Binary files are under
  receipts/<id>/ using the original filename, with its extension corrected
  to match the file's content type. Another member's private receipts are
  omitted.
  id, transaction_id, original_name, content_type, size_bytes, created_at,
  export_path

import_batches.csv / import_batches.json
  Provenance for imports on visible accounts.
  id, account_id, source, source_file_sha256, date_range_start, date_range_end,
  status, archived_at, imported_at, imported_by_username
  A manual entry is its own one-row batch with source "manual" and a random
  source_file_sha256; imported_at is when it was entered.

transfer_pairs.csv / transfer_pairs.json
  Pairs whose legs are both visible.
  id, leg_a_id, leg_b_id, status, kind, confidence, reasons, created_at

transaction_splits.csv / transaction_splits.json
  Parts of visible split transactions.
  id, transaction_id, position, category_id, category_name, amount_minor, amount_decimal

recurring_series.csv / recurring_series.json
  Series belonging to the exporting member that do not include hidden
  transactions.
  id, merchant_key, display_name, cadence, typical_amount_minor,
  typical_amount_decimal, currency, status, confidence, is_active,
  cancelled_at, acknowledged_amount_minor, member_transaction_ids,
  member_sources, fingerprint, note, note_updated_at, kind, kind_set_at,
  cadence_answered_on, cadence_chosen_on, cadence_declined, cadence_misfit_from
  member_sources is a JSON object mapping each member transaction id to
  detected or manual. note is the line added to each new charge that joins
  the series; note_updated_at is when it was last set. kind is subscription
  or bill as stored on this series; kind_set_at is when a member chose it,
  empty while it is the default. The Recurring page shows one kind for all
  the copies of a household bill, which can differ from this stored value.
  cadence_answered_on is the date of the newest charge that was looked at
  when a member last chose the cadence or said that it stays, also when that
  charge then went beside the bill. It is empty when nobody did.
  cadence_chosen_on is that date for the last time a member chose one.
  cadence_declined is a JSON object with an entry for each other cadence at
  which the charges came at such an answer, or as the member made the
  series. In it, since is the date of the first charge that did, beside lists
  the dates of the charges that the answer put beside the bill, and
  own_dates_stay says whether those on the bill's own dates stayed in it.
  When charges leave this member's sight because an account is made private,
  archived or deleted or a member leaves, these dates go or move to a charge
  that is still seen. After an undone import they stay until the next answer.
  cadence_misfit_from is the date from which the charges did not come at the
  cadence then, empty when they did.

recurring_exclusions.csv / recurring_exclusions.json
  Transaction ids this member excluded from recurring detection.
  transaction_id

category_rules.csv / category_rules.json
  This member's personal rules and their current household's rules.
  id, owner_kind (personal or household), description_contains, account_id,
  min_amount_minor, max_amount_minor, action (categorize or
  untracked_transfer), category_id, category_name, priority, enabled,
  confirmed_at, note, created_at
  account_id and category_name are empty when the member can no longer see
  that account or category. note is the line added to each new transaction
  the rule applies to.

balance_snapshots.csv / balance_snapshots.json
  Dated account balances (SimpleFIN, manual or calculated from transactions) for visible accounts:
  id, account_id, snapshot_date, amount_minor, amount_decimal, currency, source, note,
  net_contribution_minor, net_contribution_decimal.
  net_contribution_minor is null except on manual statement entries.
  A credit-card or loan amount keeps the SimpleFIN sign (owed is negative) on simplefin and
  calculated rows; a manual row stores the amount owed as a positive number.
  Present only when the balance snapshot model exists in this installation.

privacy_policy_acceptances.csv / privacy_policy_acceptances.json
  This member's policy-acceptance rows: id, policy_version, is_material,
  accepted_at.

ai_connections.csv / ai_connections.json
  This member's AI provider connections: kind, base URL, chosen backends.
  Tokens and other secrets are omitted.

ai_jobs.csv / ai_jobs.json
  Background AI jobs for this member. Inputs are references (ids), never
  copies of financial rows. Prompts and model answers are omitted.

ai_usage.csv / ai_usage.json
  This member's AI usage: provider, backend, feature, token counts, outcome.
  Prompts and responses are omitted.

ai_conversations.csv / ai_conversations.json
  Chat conversations this member started: backend, title, turn counts, expiry.
  Another member's conversations are omitted.

ai_conversation_messages.csv / ai_conversation_messages.json
  Messages, cited figures (amounts and page links), charts (the chart request
  and the amounts drawn), notices, and page context (route and query only) for
  those conversations.
  Files attached to a chat, and their text, are not included (#644).

budgets.csv / budgets.json
  Monthly spending budgets visible to this member: private budgets they own
  and household budgets for a household they currently belong to. Another
  member's private budgets are omitted.

budget_amounts.csv / budget_amounts.json
  Amount history for those budgets. The amount for a month is the latest
  effective_month on or before that month.

budget_rollover_resets.csv / budget_rollover_resets.json
  Manual rollover resets for those budgets.

JSON files are arrays of objects. CSV uses UTF-8. Nested lists in CSV are JSON
arrays. Date and datetime values are ISO-8601.

CSV text cells beginning with =, +, -, @, TAB or CR are prefixed with an
apostrophe so spreadsheets do not interpret them as formulas. Numeric money
columns keep their signs. JSON files preserve the original text unchanged.
"""


def money_decimal(minor: int) -> str:
    return str((Decimal(minor) / Decimal(100)).quantize(CENTS))


def export_filename(when: date) -> str:
    return f"financial-planner-export-{when.strftime('%Y%m%d')}.zip"


def _json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _csv_value(value, *, is_money=False):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, separators=(",", ":"))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and not is_money:
        return spreadsheet_text(value)
    return value


def _write_csv(buf: io.StringIO, rows: list[dict], fieldnames: tuple[str, ...]) -> None:
    # Default CRLF endings ensure csv also quotes carriage returns in text.
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        # Decimal money is serialized as strings; all other strings are text.
        writer.writerow({key: _csv_value(row.get(key), is_money=key.endswith("_decimal")) for key in fieldnames})


def _write_json(buf: io.StringIO, rows: list[dict]) -> None:
    payload = [{key: _json_value(value) for key, value in row.items()} for row in rows]
    json.dump(payload, buf, indent=2, ensure_ascii=False)
    buf.write("\n")


def _account_rows(person):
    rows = []
    accounts = Account.objects.visible_to(person).select_related("owner__user").order_by("pk")
    for account in accounts:
        rows.append(
            {
                "id": account.pk,
                "name": account.name,
                "account_type": account.account_type,
                "owner_username": account.owner.user.username,
                "scope": account.scope,
                "share_mode": account.share_mode,
                "household_id": account.household_id,
                "currency": account.currency,
                "status": account.status,
                "archived_at": account.archived_at,
                "created_at": account.created_at,
                "secured_asset_id": account.secured_asset_id,
            }
        )
    return rows


def _category_rows(person):
    rows = []
    categories = Category.objects.visible_to(person).order_by("pk")
    for category in categories:
        rows.append(
            {
                "id": category.pk,
                "household_id": category.household_id,
                "name": category.name,
                "code": category.code,
                "created_at": category.created_at,
            }
        )
    return rows


def _tag_rows(person):
    rows = []
    tags = Tag.objects.visible_to(person).order_by("pk")
    for tag in tags:
        rows.append(
            {
                "id": tag.pk,
                "household_id": tag.household_id,
                "name": tag.name,
                "is_archived": tag.is_archived,
                "created_at": tag.created_at,
                "updated_at": tag.updated_at,
            }
        )
    return rows


def _visible_category_names(person):
    # A former member keeps their own rows but must not see the household's
    # current names, so names come only from categories still visible (#301).
    return dict(Category.objects.visible_to(person).values_list("pk", "name"))


def _visible_tag_names(person):
    return dict(Tag.objects.visible_to(person).values_list("pk", "name"))


def _visible_refund_originals(person, visible_txn_ids):
    # A link dropped for this person only (#570) is not theirs to export.
    links = RefundLink.objects.visible_to(person).filter(  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for every RefundLink.objects.visible_to in the baseline
        refund_id__in=visible_txn_ids,
        original_id__in=visible_txn_ids,
    )
    return {link.refund_id: link for link in links}


def _transaction_rows(person, visible_txn_ids):
    # The same exclusion rule as every report: marked transfer pairs whose legs
    # are both visible, and rows marked as untracked transfers (#642).
    excluded = excluded_transfer_ids(person)
    refunds = _visible_refund_originals(person, visible_txn_ids)
    category_names = _visible_category_names(person)
    rows = []
    transactions = (
        Transaction.objects.visible_to(person)
        .select_related("import_batch")
        .order_by("pk")
    )
    for txn in transactions:
        link = refunds.get(txn.pk)
        category_id_before_link = link and link.category_id_before_link
        rows.append(
            {
                "id": txn.pk,
                "account_id": txn.account_id,
                "import_batch_id": txn.import_batch_id,
                "transaction_date": txn.transaction_date,
                "amount_minor": txn.amount_minor,
                "amount_decimal": money_decimal(txn.amount_minor),
                "currency": txn.currency,
                "description": txn.description,
                "note": txn.note,
                "kind": txn.kind,
                "source_row_number": txn.source_row_number,
                "source_transaction_id": txn.source_transaction_id,
                "category_id": txn.category_id,
                "category_name": category_names.get(txn.category_id, ""),
                "excluded_from_income_and_spending": txn.pk in excluded,
                "untracked_transfer": txn.untracked_transfer,
                "refund_original_id": link and link.original_id,
                "refund_original_part_id": link and link.original_part_id,
                "category_id_before_refund_link": category_id_before_link,
                "category_name_before_refund_link": category_names.get(category_id_before_link, ""),
                "category_source_before_refund_link": link and link.category_source_before_link,
                "status": txn.status,
                "archived_at": txn.archived_at,
                "fingerprint": txn.fingerprint,
                "import_source": txn.import_batch.source,
            }
        )
    return rows


def _import_batch_rows(person):
    rows = []
    batches = ImportBatch.objects.visible_to(person).select_related("imported_by__user").order_by("pk")
    for batch in batches:
        rows.append(
            {
                "id": batch.pk,
                "account_id": batch.account_id,
                "source": batch.source,
                "source_file_sha256": batch.source_file_sha256,
                "date_range_start": batch.date_range_start,
                "date_range_end": batch.date_range_end,
                "status": batch.status,
                "archived_at": batch.archived_at,
                "imported_at": batch.imported_at,
                "imported_by_username": (
                    batch.imported_by.user.username if batch.imported_by_id else FORMER_MEMBER_LABEL
                ),
            }
        )
    return rows


def _transfer_pair_rows(person):
    rows = []
    pairs = TransferPair.objects.visible_to(person).order_by("pk")
    for pair in pairs:
        rows.append(
            {
                "id": pair.pk,
                "leg_a_id": pair.leg_a_id,
                "leg_b_id": pair.leg_b_id,
                "status": pair.status,
                "kind": pair.kind,
                "confidence": pair.confidence,
                "reasons": list(pair.reasons),
                "created_at": pair.created_at,
            }
        )
    return rows


def _split_rows(person):
    category_names = _visible_category_names(person)
    rows = []
    parts = (
        TransactionSplit.objects.filter(transaction__in=Transaction.objects.visible_to(person))
        .order_by("transaction_id", "position", "pk")
    )
    for part in parts:
        rows.append(
            {
                "id": part.pk,
                "transaction_id": part.transaction_id,
                "position": part.position,
                "category_id": part.category_id,
                "category_name": category_names.get(part.category_id, ""),
                "amount_minor": part.amount_minor,
                "amount_decimal": money_decimal(part.amount_minor),
            }
        )
    return rows


def _transaction_tag_rows(person, visible_txn_ids):
    tag_names = _visible_tag_names(person)
    rows = []
    links = TransactionTag.objects.filter(transaction_id__in=visible_txn_ids).order_by("pk")
    for link in links:
        rows.append(
            {
                "id": link.pk,
                "transaction_id": link.transaction_id,
                "tag_id": link.tag_id,
                "tag_name": tag_names.get(link.tag_id, ""),
            }
        )
    return rows


def _safe_zip_name(name):
    cleaned = Path(str(name).replace("\\", "/")).name
    if not cleaned or cleaned in {".", ".."}:
        return "receipt"
    return cleaned


def _receipt_export_path(receipt):
    from .receipt_services import receipt_download_name

    return f"receipts/{receipt.pk}/{_safe_zip_name(receipt_download_name(receipt))}"


def _receipt_rows(person):
    rows = []
    for receipt in Receipt.objects.visible_to(person).order_by("pk"):
        rows.append(
            {
                "id": receipt.pk,
                "transaction_id": receipt.transaction_id,
                "original_name": receipt.original_name,
                "content_type": receipt.content_type,
                "size_bytes": receipt.size_bytes,
                "created_at": receipt.created_at,
                "export_path": _receipt_export_path(receipt),
            }
        )
    return rows


def _recurring_series_rows(person):
    rows = []
    series_qs = RecurringSeries.objects.visible_to(person).prefetch_related("members").order_by("pk")
    # A member exports their own dismissals; another member's never appear (#523).
    acknowledged = dict(
        RecurringPriceAcknowledgement.objects.filter(person=person).values_list("series_id", "amount_minor")
    )
    for series in series_qs:
        member_ids = sorted(member.transaction_id for member in series.members.all())
        rows.append(
            {
                "id": series.pk,
                "merchant_key": series.merchant_key,
                "display_name": series.display_name,
                "cadence": series.cadence,
                "typical_amount_minor": series.typical_amount_minor,
                "typical_amount_decimal": money_decimal(series.typical_amount_minor),
                "currency": series.currency,
                "status": series.status,
                "confidence": series.confidence,
                "is_active": series.is_active,
                "cancelled_at": series.cancelled_at,
                "acknowledged_amount_minor": acknowledged.get(series.pk),
                "member_transaction_ids": member_ids,
                "member_sources": {
                    str(member.transaction_id): member.source for member in series.members.all()
                },
                "fingerprint": series.fingerprint,
                "note": series.note,
                "note_updated_at": series.note_updated_at,
                "kind": series.kind,
                "kind_set_at": series.kind_set_at,
                "cadence_answered_on": series.cadence_answered_on,
                "cadence_chosen_on": series.cadence_chosen_on,
                "cadence_declined": series.cadence_declined,
                "cadence_misfit_from": series.cadence_misfit_from,
            }
        )
    return rows


def _category_rule_rows(person):
    visible_accounts = set(Account.objects.visible_to(person).values_list("pk", flat=True))  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for every Account.objects.visible_to in the baseline
    categories = dict(Category.objects.visible_to(person).values_list("pk", "name"))  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for every Category.objects.visible_to in the baseline
    rows = []
    for rule in CategoryRule.objects.visible_to(person).order_by("pk"):  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for every CategoryRule.objects.visible_to in the baseline
        rows.append(
            {
                "id": rule.pk,
                "owner_kind": "household" if rule.owner_household_id else "personal",
                "description_contains": rule.description_contains,
                "account_id": rule.account_id if rule.account_id in visible_accounts else None,
                "min_amount_minor": rule.min_amount_minor,
                "max_amount_minor": rule.max_amount_minor,
                "action": rule.action,
                "category_id": rule.category_id if rule.category_id in categories else None,
                "category_name": categories.get(rule.category_id, ""),
                "priority": rule.priority,
                "enabled": rule.enabled,
                "confirmed_at": rule.confirmed_at,
                "note": rule.note,
                "created_at": rule.created_at,
            }
        )
    return rows


def _recurring_exclusion_rows(person):
    ids = RecurringExclusion.objects.filter(person=person).order_by("transaction_id").values_list(
        "transaction_id", flat=True
    )
    return [{"transaction_id": pk} for pk in ids]


def _privacy_acceptance_rows(person):
    rows = []
    query = (
        PrivacyPolicyAcceptance.objects.filter(person=person)
        .select_related("policy_version")
        .order_by("pk")
    )
    for row in query:
        rows.append(
            {
                "id": row.pk,
                "policy_version": row.policy_version.version,
                "is_material": row.policy_version.is_material,
                "accepted_at": row.accepted_at,
            }
        )
    return rows


def _ai_connection_rows(person):
    rows = []
    query = AiProviderConnection.objects.owned_by(person).order_by("pk")
    for row in query:
        rows.append(
            {
                "id": row.pk,
                "kind": row.kind,
                "base_url": row.base_url,
                "chat_backend": row.chat_backend,
                "background_backend": row.background_backend,
                "offer_local_to_household": row.offer_local_to_household,
                "connected_at": row.connected_at,
            }
        )
    return rows


def _ai_job_rows(person):
    rows = []
    for row in AiJob.objects.visible_to(person).order_by("pk"):
        rows.append(
            {
                "id": row.pk,
                "feature": row.feature,
                "backend": row.backend,
                "status": row.status,
                "attempts": row.attempts,
                "input_refs": row.input_refs,
                "result_ref": row.result_ref,
                "failure_code": row.failure_code,
                "created_at": row.created_at,
                "finished_at": row.finished_at,
            }
        )
    return rows


def _ai_usage_rows(person):
    rows = []
    for row in AiUsageEvent.objects.visible_to(person).order_by("pk"):
        rows.append(
            {
                "id": row.pk,
                "provider": row.provider,
                "backend": row.backend,
                "feature": row.feature,
                "prompt_tokens": row.prompt_tokens,
                "completion_tokens": row.completion_tokens,
                "outcome": row.outcome,
                "created_at": row.created_at,
            }
        )
    return rows


def _ai_conversation_rows(person):
    rows = []
    for row in AiConversation.objects.owned_by(person).order_by("pk"):
        rows.append(
            {
                "id": row.pk,
                "backend": row.backend,
                "title": row.title,
                "turn_count": row.turn_count,
                "tool_call_count": row.tool_call_count,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "expires_at": row.expires_at,
            }
        )
    return rows


def _ai_conversation_message_rows(person):
    rows = []
    visible = AiConversation.objects.owned_by(person).values("pk")
    query = AiConversationMessage.objects.filter(conversation_id__in=visible).order_by("pk")
    for row in query:
        rows.append(
            {
                "id": row.pk,
                "conversation_id": row.conversation_id,
                "role": row.role,
                "content": row.content,
                "backend": row.backend,
                "figures": row.figures,
                "charts": row.charts,
                "notices": row.notices,
                "page_context": row.page_context,
                "created_at": row.created_at,
            }
        )
    return rows


def _budget_rows(person):
    category_names = _visible_category_names(person)
    rows = []
    budgets = Budget.objects.visible_to(person).select_related("owner__user").order_by("pk")
    for budget in budgets:
        rows.append(
            {
                "id": budget.pk,
                "scope": budget.scope,
                "owner_username": budget.owner.user.username,
                "household_id": budget.household_id,
                "category_id": budget.category_id,
                "category_name": category_names.get(budget.category_id, ""),
                "rollover_enabled": budget.rollover_enabled,
                "rollover_started_month": budget.rollover_started_month,
                "status": budget.status,
                "archived_at": budget.archived_at,
                "created_at": budget.created_at,
            }
        )
    return rows


def _budget_amount_rows(person):
    visible = Budget.objects.visible_to(person).values("pk")
    rows = []
    for amount in BudgetAmount.objects.filter(budget_id__in=visible).order_by("pk"):
        rows.append(
            {
                "id": amount.pk,
                "budget_id": amount.budget_id,
                "effective_month": amount.effective_month,
                "amount_minor": amount.amount_minor,
                "amount_decimal": money_decimal(amount.amount_minor),
                "currency": amount.currency,
            }
        )
    return rows


def _budget_reset_rows(person):
    visible = Budget.objects.visible_to(person).values("pk")
    rows = []
    for reset in BudgetRolloverReset.objects.filter(budget_id__in=visible).select_related("actor__user").order_by("pk"):
        rows.append(
            {
                "id": reset.pk,
                "budget_id": reset.budget_id,
                "month": reset.month,
                "actor_username": (
                    reset.actor.user.username if reset.actor_id else FORMER_MEMBER_LABEL
                ),
                "created_at": reset.created_at,
            }
        )
    return rows


def _balance_snapshot_model():
    try:
        return apps.get_model("finance", "BalanceSnapshot")
    except LookupError:
        return None


def collect_export_tables(person) -> dict[str, list[dict]]:
    visible_txn_ids = set(Transaction.objects.visible_to(person).values_list("pk", flat=True))
    tables = {
        "accounts": _account_rows(person),
        "categories": _category_rows(person),
        "tags": _tag_rows(person),
        "transactions": _transaction_rows(person, visible_txn_ids),
        "import_batches": _import_batch_rows(person),
        "transfer_pairs": _transfer_pair_rows(person),
        "transaction_splits": _split_rows(person),
        "transaction_tags": _transaction_tag_rows(person, visible_txn_ids),
        "receipts": _receipt_rows(person),
        "recurring_series": _recurring_series_rows(person),
        "recurring_exclusions": _recurring_exclusion_rows(person),
        "category_rules": _category_rule_rows(person),
        "privacy_policy_acceptances": _privacy_acceptance_rows(person),
        "ai_connections": _ai_connection_rows(person),
        "ai_jobs": _ai_job_rows(person),
        "ai_usage": _ai_usage_rows(person),
        "ai_conversations": _ai_conversation_rows(person),
        "ai_conversation_messages": _ai_conversation_message_rows(person),
        "budgets": _budget_rows(person),
        "budget_amounts": _budget_amount_rows(person),
        "budget_rollover_resets": _budget_reset_rows(person),
    }
    snapshot_model = _balance_snapshot_model()
    if snapshot_model is not None:
        tables["balance_snapshots"] = _snapshot_rows(person, snapshot_model)
    return tables


def _snapshot_rows(person, model):
    visible_accounts = Account.objects.visible_to(person).values("pk")
    query = model.objects.filter(account_id__in=visible_accounts).order_by("pk")
    rows = []
    for snap in query:
        minor = snap.amount_minor
        contribution_minor = getattr(snap, "net_contribution_minor", None)
        rows.append(
            {
                "id": snap.pk,
                "account_id": snap.account_id,
                "snapshot_date": snap.snapshot_date,
                "amount_minor": minor,
                "amount_decimal": money_decimal(minor),
                "currency": snap.currency,
                "source": getattr(snap, "source", ""),
                "note": getattr(snap, "note", ""),
                "net_contribution_minor": contribution_minor,
                "net_contribution_decimal": money_decimal(contribution_minor) if contribution_minor is not None else None,
            }
        )
    return rows


def write_export_zip(person) -> bytes:
    tables = collect_export_tables(person)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.txt", README_TEXT)
        for name, rows in tables.items():
            csv_buf = io.StringIO()
            _write_csv(csv_buf, rows, CSV_FIELDS[name])
            archive.writestr(f"{name}.csv", csv_buf.getvalue())
            json_buf = io.StringIO()
            _write_json(json_buf, rows)
            archive.writestr(f"{name}.json", json_buf.getvalue())
        from .receipt_services import stored_receipt_path

        for receipt in Receipt.objects.visible_to(person).order_by("pk"):
            try:
                disk = stored_receipt_path(receipt.stored_name)
            except PermissionDenied:
                continue
            if disk.is_file():
                archive.write(str(disk), _receipt_export_path(receipt))
    return buffer.getvalue()
