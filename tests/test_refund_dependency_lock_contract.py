"""Every refund-observer account acquisition has one reviewed graph-lock entry."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CALLERS = {
    "finance/bulk_edit_services.py:_lock_rows": "Bulk apply/undo, including invisible saved refunds",
    "finance/chat/proposals.py:_apply_pending_proposal": "All selected ledger rows before multi-row proposal writes",
    "finance/ledger_edits.py:lock_accounts_and_transactions": "Refund link, manual correction, pair confirmation and explicit marks",
    "finance/ledger_edits.py:lock_owned_transactions": "Category/split edits after the caller's membership lock",
    "finance/lifecycle_services.py:_lock_accounts_in_pk_order": "Member deletion first pass, guarded against new households/accounts",
    "finance/lifecycle_services.py:_lock_visible_account_with_counterparts": "Share/unshare, archive/delete and import undo",
    "finance/lifecycle_services.py:end_current_membership": "Household exit and consequent pair revalidation",
    "finance/refund_links.py:repair_shared_account_refund_links": "Operator maintenance over all accounts",
    "finance/refund_unlink.py:unlink_refund": "Household-wide pairing inputs when the unlink splits the refund again",
    "finance/rule_services.py:_lock_transactions": "Manual/automatic rule application and reversal",
    "finance/simplefin_services.py:_apply_sync": "Sync inputs locked before inserts or capped cut-over changes; new pairing seeds restart the action",
    "finance/splits.py:split_transaction": "Potential household-wide pairing inputs before editing a split",
    "finance/splits.py:unsplit_transaction": "Potential household-wide pairing inputs before removing a split",
    "finance/transfer_pairing.py:_lock_affected_transactions": "Incremental pairing and downgrade",
    "finance/transfer_pairing.py:_lock_visible_transactions": "Whole-view pair rebuild",
    "finance/transfer_pairing.py:revalidate_pairs_for_leg_ids": "Pair revalidation after lifecycle changes",
    "finance/transfer_pairing.py:set_transfer_window_days": "All household members' candidate accounts before changing the match window",
}
BATCH_CALLERS = {"finance/csv_import/services.py:categorize_imported_batch"}
TRANSACTION_CALLERS = {
    "finance/bulk_edit_services.py:apply_bulk_edit", "finance/bulk_edit_services.py:undo_bulk_edit",
    "finance/chat/proposals.py:_apply_pending_proposal", "finance/csv_import/services.py:archive_batch",
    "finance/lifecycle_services.py:share_account", "finance/lifecycle_services.py:change_account_share_mode",
    "finance/lifecycle_services.py:unshare_account", "finance/lifecycle_services.py:archive_account",
    "finance/lifecycle_services.py:end_current_membership", "finance/lifecycle_services.py:delete_account",
    "finance/refund_links.py:repair_shared_account_refund_links", "finance/refund_links.py:link_refund",
    "finance/refund_unlink.py:unlink_refund",
    "finance/rule_services.py:apply_rule", "finance/rule_services.py:apply_enabled_rules_to_transactions",
    "finance/rule_services.py:reverse_application", "finance/simplefin_services.py:_apply_sync",
    "finance/splits.py:split_transaction", "finance/splits.py:unsplit_transaction",
    "finance/transfer_pairing.py:set_transfer_window_days", "finance/transfer_pairing.py:revalidate_pairs_touching_account",
    "finance/transfer_pairing.py:revalidate_pairs_touching_import_batch", "finance/transfer_pairing.py:refresh_transfer_pairs",
    "finance/transfer_pairing.py:confirm_transfer_pair", "finance/transfer_pairing.py:dismiss_transfer_pair",
    "finance/transfer_pairing.py:undo_transfer_pair", "finance/transfer_pairing.py:restore_transfer_pair",
    "finance/untracked_transfers.py:mark_untracked_transfer", "finance/untracked_transfers.py:unmark_untracked_transfer",
}


def test_every_refund_dependency_acquisition_uses_the_pinned_helper():
    calls, batches, actions, bypasses = {}, set(), set(), set()
    guarded = {key.split(":")[0] for key in CALLERS} | {key.split(":")[0] for key in BATCH_CALLERS}
    for path in sorted((ROOT / "finance").rglob("*.py")):
        module = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text())
        aliases = {alias.asname or alias.name: alias.name for node in ast.walk(tree)
                   if isinstance(node, ast.ImportFrom) for alias in node.names}
        for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
            key = f"{module}:{function.name}"
            for decorator in function.decorator_list:
                if isinstance(decorator, ast.Name) and aliases.get(decorator.id, decorator.id) == "refund_dependency_batch":
                    batches.add(key)
                if isinstance(decorator, ast.Name) and aliases.get(decorator.id, decorator.id) == "refund_dependency_transaction":
                    actions.add(key)
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                name = (aliases.get(node.func.id, node.func.id) if isinstance(node.func, ast.Name)
                        else node.func.attr if isinstance(node.func, ast.Attribute) else "")
                if name == "lock_refund_dependency_accounts":
                    calls[key] = calls.get(key, 0) + 1
                if module in guarded and name in {"lock_account", "lock_accounts"}:
                    bypasses.add((key, name))
    assert calls == dict.fromkeys(CALLERS, 1)
    assert batches == BATCH_CALLERS
    assert actions == TRANSACTION_CALLERS
    # Metadata-only account edits also use this reload; observer callers first
    # acquire their complete graph, so this never introduces a new lower lock.
    assert bypasses == {
        ("finance/lifecycle_services.py:_visible_account_for_update", "lock_account"),
        ("finance/simplefin_services.py:_save_link", "lock_accounts"),
        ("finance/simplefin_services.py:_refresh_calculated", "lock_accounts"),
    }
