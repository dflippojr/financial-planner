"""Class-level check for #1032 and #1033 (escaped-defect): nothing tied to a transaction is forgotten when its row retires.

SimpleFIN's copy of a purchase replaces the provisional file row (#923). #986
decided what follows the purchase for receipts, tags, splits and links, and
missed the fund draw-downs and recurring choices that already pointed at transactions. This lists
every relation to a transaction and fails until each one is either carried by
`_carry_member_work` or left behind for a stated reason. A new model that
points at a transaction fails here until someone decides.
"""

import ast
import inspect

from finance import provisional_rows
from finance.models import Transaction

CARRIED = {
    "Receipt.transaction", "TransactionTag.transaction", "FundEntry.transaction",
    "RecurringSeriesMember.transaction", "RecurringExclusion.transaction",
}
LEFT_BEHIND = {
    "Transaction.retired_by": "set by the retirement itself",
    "TransactionCorrectionHistory.transaction": (
        "each row keeps its own history; carry_corrected_amount copies a carried amount's (#1031)"
    ),
    "TransferPair.leg_a": "the sync pairs the SimpleFIN row again",
    "TransferPair.leg_b": "the sync pairs the SimpleFIN row again",
    "TransactionSplit.transaction": "a split is not carried; the owner's question 1 on #1037",
    "RefundLink.refund": "links on a retired row are dropped as undo drops them; open question on #923",
    "RefundLink.original": "links on a retired row are dropped as undo drops them; open question on #923",
    "DeletedRefundLink.refund": "records links dropped from rows that were removed",
    "DeletedRefundLink.original": "records links dropped from rows that were removed",
    "RuleApplicationEntry.transaction": "rules run on the SimpleFIN row in the same sync",
    "CategorySuggestion.transaction": "the sync queues suggestions for the SimpleFIN row",
    "RecurringPriceAcknowledgement.transaction": (
        "the dismissal is found by its series, which stays; the match by charge, for a copy that left a household "
        "bill, still names the retired row (from reading the code, not reproduced)"
    ),
}


def relations_to_a_transaction():
    return {
        f"{relation.related_model.__name__}.{relation.field.name}"
        for relation in Transaction._meta.get_fields(include_hidden=True)
        if relation.auto_created and relation.is_relation and not relation.concrete
    }


def test_every_relation_to_a_transaction_is_carried_or_left_behind_for_a_reason():
    assert relations_to_a_transaction() == CARRIED | set(LEFT_BEHIND)
    assert not CARRIED & set(LEFT_BEHIND)


def test_the_retirement_code_handles_every_relation_listed_as_carried():
    tree = ast.parse(inspect.getsource(provisional_rows._carry_member_work))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert {entry.split(".")[0] for entry in CARRIED} <= names
