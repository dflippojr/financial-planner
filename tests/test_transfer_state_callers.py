"""Every transfer-state producer/consumer has an explicit accounting or editing role."""

import ast
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APIS = {"exclusion_exists_for", "refund_exclusion_exists_for", "excluded_transfer_ids",
        "with_transfer_state", "editing_exclusion_exists_for", "mark_refusal", "marked_pair_leg"}
STATES = {"_excluded", "_edit_excluded", "is_excluded_transfer", "is_excluded_transfer_for_editing"}


class _Visitor(ast.NodeVisitor):
    def __init__(self, path, aliases, found):
        self.path = path
        self.aliases = aliases
        self.found = found
        self.stack = []

    def event(self, token):
        key = f"{self.path.relative_to(ROOT).as_posix()}:{'.'.join(self.stack)}"
        self.found.setdefault(key, Counter())[token] += 1

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        name = self.aliases.get(node.func.id, node.func.id) if isinstance(node.func, ast.Name) else (
            node.func.attr if isinstance(node.func, ast.Attribute) else ""
        )
        if name in APIS:
            editing = any(kw.arg == "include_refunds" and isinstance(kw.value, ast.Constant)
                          and kw.value.value is False for kw in node.keywords)
            configured = any(kw.arg == "include_refunds" for kw in node.keywords)
            self.event(f"call:{name}" + ("[editing]" if editing else "[configured]" if configured else ""))
        self.generic_visit(node)

    def visit_Attribute(self, node):
        if node.attr in STATES:
            self.event(f"attr:{node.attr}")
        self.generic_visit(node)

    def visit_keyword(self, node):
        if node.arg in STATES:
            self.event(f"kw:{node.arg}")
        self.generic_visit(node)

    def visit_Constant(self, node):
        if isinstance(node.value, str) and node.value in STATES:
            self.event(f"literal:{node.value}")



def caller_inventory():
    found = {}
    for path in sorted((ROOT / "finance").rglob("*.py")):
        tree = ast.parse(path.read_text())
        aliases = {alias.asname or alias.name: alias.name for node in ast.walk(tree)
                   if isinstance(node, ast.ImportFrom) for alias in node.names if alias.name in APIS}

        _Visitor(path, aliases, found).visit(tree)
    for path in sorted((ROOT / "templates").rglob("*.html")):
        for state in STATES:
            import re
            count = len(re.findall(r"\." + state + r"\b", path.read_text()))
            if count:
                found.setdefault(f"{path.relative_to(ROOT).as_posix()}:template", Counter())[f"attr:{state}"] = count
    return {key: "|".join(f"{token}={count}" for token, count in sorted(events.items()))
            for key, events in sorted(found.items())}


# Deliberately explicit: a new caller or changed state read needs a role review.
CALLERS = {
    'finance/bill_grouping.py:eligible_bill_charges': ('COUNTING',
        'call:exclusion_exists_for=1|kw:_excluded=2'),
    'finance/bulk_edit_services.py:_candidate_rows': ('ELIGIBILITY',
        'call:editing_exclusion_exists_for=2|kw:_edit_excluded=2'),
    'finance/bulk_edit_services.py:_lock_rows': ('ELIGIBILITY',
        'attr:_edit_excluded=1|call:editing_exclusion_exists_for=1|kw:_edit_excluded=1|literal:_edit_excluded=1'),
    'finance/bulk_edit_services.py:_skip_reason': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1'),
    'finance/bulk_edit_services.py:_untracked_skip_reason': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1'),
    'finance/bulk_edit_views.py:_matching_transactions': ('COUNTING',
        'call:exclusion_exists_for=1|kw:_excluded=1'),
    'finance/category_suggestion_services.py:_may_apply': ('ELIGIBILITY',
        'call:editing_exclusion_exists_for=1|kw:_edit_excluded=1|literal:_edit_excluded=1'),
    'finance/category_suggestion_services.py:eligible_uncategorized': ('COUNTING + ELIGIBILITY',
        'call:editing_exclusion_exists_for=1|call:exclusion_exists_for=1|kw:_edit_excluded=2|kw:_excluded=1'),
    'finance/chat/cleanup_cards.py:_mark_problem': ('ELIGIBILITY',
        'call:mark_refusal=1'),
    'finance/chat/cleanup_cards.py:_split_target_problem': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1|call:with_transfer_state=1'),
    'finance/chat/cleanup_cards.py:_transfer_row': ('ELIGIBILITY',
        'call:with_transfer_state=1'),
    'finance/chat/proposals.py:_card_rows': ('COUNTING',
        'call:exclusion_exists_for=1|kw:_excluded=1'),
    'finance/export.py:_transaction_rows': ('COUNTING',
        'call:excluded_transfer_ids=1'),
    'finance/forms/refunds_and_splits.py:refund_candidates': ('ELIGIBILITY',
        'call:editing_exclusion_exists_for=1'),
    'finance/funds.py:countable_outflows': ('COUNTING',
        'call:exclusion_exists_for=1|kw:_excluded=2'),
    'finance/funds.py:_half_of_transfer': ('COUNTING',
        'call:marked_pair_leg=1'),
    'finance/funds.py:funds_with_transfers': ('COUNTING',
        'call:marked_pair_leg=1'),
    'finance/funds.py:paid_by_transfer': ('COUNTING',
        'call:marked_pair_leg=2'),
    'finance/ledger_counting.py:_totals_base': ('COUNTING',
        'call:exclusion_exists_for=2'),
    'finance/ledger_counting.py:editing_exclusion_exists_for': ('ELIGIBILITY',
        'call:exclusion_exists_for[editing]=1'),
    'finance/ledger_counting.py:excluded_transfer_ids': ('COUNTING',
        'call:exclusion_exists_for=1'),
    'finance/ledger_counting.py:exclusion_exists_for': ('COUNTING',
        'call:marked_pair_leg=1|call:refund_exclusion_exists_for=1'),
    'finance/ledger_counting.py:with_transfer_state': ('COUNTING + ELIGIBILITY',
        'attr:_edit_excluded=1|attr:_excluded=1|call:editing_exclusion_exists_for=1|call:exclusion_exists_for=1|kw:_edit_excluded=1|kw:_excluded=1|literal:_edit_excluded=2|literal:_excluded=2'),
    'finance/models/ledger.py:Transaction.category_display': ('COUNTING',
        'attr:is_excluded_transfer=1'),
    'finance/models/ledger.py:Transaction.is_excluded_transfer': ('COUNTING',
        'literal:_excluded=1'),
    'finance/models/ledger.py:Transaction.is_excluded_transfer_for_editing': ('ELIGIBILITY',
        'literal:_edit_excluded=1'),
    'finance/monthly_review.py:_large_transaction_facts': ('COUNTING',
        'call:excluded_transfer_ids=1'),
    'finance/recurring_services.py:_candidate_queryset': ('COUNTING',
        'call:exclusion_exists_for=1|kw:_excluded=2'),
    'finance/recurring_services.py:_grouping_queryset': ('COUNTING',
        'call:exclusion_exists_for=1|kw:_excluded=2'),
    'finance/refund_links.py:link_refund': ('ELIGIBILITY',
        'call:editing_exclusion_exists_for=1'),
    'finance/refund_links.py:track_deleted_refund_counting': ('COUNTING',
        'call:refund_exclusion_exists_for=2'),
    'finance/rule_services.py:_candidate_base': ('COUNTING + ELIGIBILITY',
        'call:editing_exclusion_exists_for=1|call:exclusion_exists_for=1|kw:_edit_excluded=3|kw:_excluded=1'),
    'finance/rule_services.py:_offer_text': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1'),
    'finance/splits.py:earlier_split_label': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1|call:with_transfer_state=1'),
    'finance/splits.py:split_page_values': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1|call:with_transfer_state=1'),
    'finance/splits.py:split_transaction': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1|call:with_transfer_state=1'),
    'finance/transaction_export.py:iter_transaction_csv': ('COUNTING',
        'attr:_excluded=1'),
    'finance/transaction_filters.py:apply_transaction_filters': ('COUNTING',
        'kw:_excluded=3'),
    'finance/transaction_filters.py:visible_transaction_queryset': ('COUNTING',
        'call:exclusion_exists_for=1|kw:_excluded=1'),
    'finance/transaction_views.py:render_transaction_edit': ('COUNTING + ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1|call:mark_refusal=1|call:with_transfer_state=1|literal:_edit_excluded=1'),
    'finance/transaction_views.py:visible_active_transaction': ('COUNTING + ELIGIBILITY',
        'call:editing_exclusion_exists_for=1|call:exclusion_exists_for=1|kw:_edit_excluded=1|kw:_excluded=1'),
    'finance/untracked_transfers.py:_locked_row': ('ELIGIBILITY',
        'call:with_transfer_state=1'),
    'finance/untracked_transfers.py:mark_refusal': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1'),
    'finance/untracked_transfers.py:mark_untracked_transfer': ('ELIGIBILITY',
        'call:mark_refusal=1'),
    'finance/unusual_spending.py:compute_unusual_flags': ('COUNTING',
        'call:excluded_transfer_ids=1'),
    'finance/weekly_digest.py:_large_transactions': ('COUNTING',
        'call:exclusion_exists_for=1'),
    'templates/finance/transaction_edit.html:template': ('ELIGIBILITY',
        'attr:is_excluded_transfer_for_editing=1'),
}


def test_every_transfer_state_caller_has_a_pinned_counting_or_eligibility_classification():
    actual = caller_inventory()
    assert set(actual) == set(CALLERS)
    for key, (role, fingerprint) in CALLERS.items():
        assert role in {"COUNTING", "ELIGIBILITY", "COUNTING + ELIGIBILITY"}
        assert actual[key] == fingerprint, key
        if role == "COUNTING":
            assert "edit_excluded" not in fingerprint and "editing_exclusion_exists_for" not in fingerprint
        if role == "ELIGIBILITY":
            assert "attr:is_excluded_transfer=" not in fingerprint
            assert "kw:_excluded=" not in fingerprint and "literal:_excluded=" not in fingerprint
            assert "call:exclusion_exists_for=" not in fingerprint
    # Only the canonical helper may switch the accounting predicate to editing.
    switched = [key for key, fingerprint in actual.items() if "exclusion_exists_for[editing]" in fingerprint]
    assert switched == ["finance/ledger_counting.py:editing_exclusion_exists_for"]
