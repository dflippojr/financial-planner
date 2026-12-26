"""Rule reversal over a mixed set of rows (#888).

One household rule's application covers every kind of row reversal treats
differently: plain rows, rows with earlier rule history (still in effect, or
reversed while this one was in place), a superseded row, a hand-set row, a
linked refund original, a marked transfer leg, and rows already reverted by an
earlier, partial reversal. A second application marks rows as untracked
transfers. The end state, history rows (in order) and audit events were pinned
here against the per-row reversal before it was batched, and the batched
reversal must still give them, as must the same code writing every row on
its own.
"""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from finance.category_services import assign_category
from finance.models import (
    Account,
    Category,
    AuditEvent,
    CategoryRule,
    RuleApplication,
    RuleApplicationEntry,
    Transaction,
    TransactionCorrectionHistory,
    TransferPair,
)
from finance import rule_services
from finance.refund_links import link_refund
from finance.rule_services import apply_rule, reverse_application, save_category_rule, set_rule_enabled
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.test_category_rules import dining, groceries, make_account, make_household, make_person, make_transaction


def _rule(person, contains, category=None, *, priority=0):
    """A household rule: it sets `category`, or marks untracked transfers when there is none."""
    action = CategoryRule.Action.CATEGORIZE if category is not None else CategoryRule.Action.UNTRACKED_TRANSFER
    return save_category_rule(
        person, owner_kind="household", description_contains=contains, account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=None if category is None else category.pk,
        priority=priority, action=action,
    )


def _applied(person, rule):
    application, _skipped = apply_rule(person, rule.pk)
    set_rule_enabled(person, rule.pk, False)
    return application


def build_mixed_world():
    owner = make_person("owner-batch")
    member = make_person("member-batch")
    household = make_household(owner, member)
    shared = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    later_private = make_account(
        owner, name="Synthetic Savings", scope=Account.Scope.HOUSEHOLD, household=household,
    )
    elsewhere = make_account(owner, name="Synthetic Elsewhere")
    rows = {}
    for name, account, amount, description in (
        ("plain_1", shared, -1000, "SYNTHETIC KROGER ONE"),
        ("plain_2", shared, -1100, "SYNTHETIC KROGER TWO"),
        ("history", shared, -1200, "SYNTHETIC KROGER HIST"),
        ("chain", shared, -1300, "SYNTHETIC KROGER CHAIN"),
        ("manual", shared, -1400, "SYNTHETIC KROGER HAND"),
        ("superseded", shared, -1500, "SYNTHETIC KROGER LATE"),
        ("original", shared, -5000, "SYNTHETIC KROGER ORIG"),
        ("refund", shared, 2000, "SYNTHETIC KROGER RETURN"),
        ("leg", shared, -1600, "SYNTHETIC KROGER LEG"),
        ("leg_hist", shared, -1650, "SYNTHETIC KROGER HIST LEG"),
        ("two_refunds", shared, -6000, "SYNTHETIC KROGER PAIR ORIG"),
        ("refund_a", shared, 1000, "SYNTHETIC RETURN A"),
        ("refund_b", shared, 1100, "SYNTHETIC RETURN B"),
        ("hist_original", shared, -7000, "SYNTHETIC KROGER HIST ORIG"),
        ("settled_refund", shared, 1200, "SYNTHETIC RETURN SETTLED"),
        ("hidden_1", later_private, -1700, "SYNTHETIC KROGER SAVE ONE"),
        ("hidden_2", later_private, -1800, "SYNTHETIC KROGER SAVE TWO"),
        ("leg_other", elsewhere, 1600, "SYNTHETIC INFLOW"),
        ("leg_hist_other", elsewhere, 1650, "SYNTHETIC INFLOW HIST"),
        ("marked", shared, -2000, "SYNTHETIC BROKERAGE ONE"),
        ("remarked", shared, -2100, "SYNTHETIC BROKERAGE TWO"),
        ("marked_refunded", shared, -2200, "SYNTHETIC BROKERAGE THREE"),
        ("marked_refund", shared, 700, "SYNTHETIC RETURN THREE"),
        ("marked_last", shared, -2300, "SYNTHETIC BROKERAGE FOUR"),
    ):
        rows[name] = make_transaction(owner, account, amount_minor=amount, description=description)

    # Earlier history: one rule still in effect, one reversed while the target was in place.
    _applied(owner, _rule(owner, "kroger hist", groceries(household)))
    chain_application = _applied(owner, _rule(owner, "kroger chain", groceries(household)))
    target = _applied(owner, _rule(owner, "kroger", dining(household), priority=1))
    reverse_application(owner, chain_application.pk)
    # Later changes the reversal must leave alone.
    assign_category(owner, rows["manual"].pk, groceries(household).pk)
    _applied(owner, _rule(owner, "kroger late", groceries(household), priority=2))
    link_refund(owner, rows["refund"].pk, rows["original"].pk)
    link_refund(owner, rows["refund_a"].pk, rows["two_refunds"].pk)
    link_refund(owner, rows["refund_b"].pk, rows["two_refunds"].pk)
    # A refund already where its original goes back to (Groceries) gets no history row.
    link_refund(owner, rows["settled_refund"].pk, rows["hist_original"].pk)
    Transaction.objects.filter(pk=rows["settled_refund"].pk).update(category=groceries(household))
    for leg, other in (("leg", "leg_other"), ("leg_hist", "leg_hist_other")):
        first, second = sorted((rows[leg], rows[other]), key=lambda item: item.pk)
        TransferPair.objects.create(
            leg_a=first, leg_b=second, status=TransferPair.Status.CONFIRMED, kind=TransferPair.Kind.TRANSFER,
            confidence=TransferPair.Confidence.HIGH, reasons=["synthetic"],
            leg_a_category_id_at_mark=dining(household).pk if first == rows[leg] else None,
            leg_b_category_id_at_mark=dining(household).pk if second == rows[leg] else None,
        )
    # Marking a purchase drops its refund link; unmarking it signals refund counting again.
    link_refund(owner, rows["marked_refund"].pk, rows["marked_refunded"].pk)
    marking = _applied(owner, _rule(owner, "brokerage"))
    unmark_untracked_transfer(owner, rows["remarked"].pk)
    mark_untracked_transfer(owner, rows["remarked"].pk)
    # The account goes private after the target ran: its rows wait for their owner.
    Account.objects.filter(pk=later_private.pk).update(scope=Account.Scope.PRIVATE, household=None, share_mode="")
    return {"owner": owner, "member": member, "household": household, "rows": rows,
            "target": target, "marking": marking}


def run_reversals(world):
    """A member reverses what they can see, then the owner the rest and the marks."""
    owner, member = world["owner"], world["member"]
    floor = {
        "history": TransactionCorrectionHistory.objects.order_by("-pk").values_list("pk", flat=True).first(),
        # Audit events have UUID keys, so remember the ones already there.
        "audit": set(AuditEvent.objects.values_list("pk", flat=True)),
    }
    results = [
        reverse_application(member, world["target"].pk),
        reverse_application(owner, world["target"].pk),
        reverse_application(owner, world["target"].pk),
        reverse_application(owner, world["marking"].pk),
    ]
    return floor, results


def outcome(world, floor):
    """The end state with names in place of primary keys and without timestamps."""
    names = {txn.pk: name for name, txn in world["rows"].items()}
    transactions = {
        names[row["pk"]]: (row["category__name"], row["category_source"], row["untracked_transfer"])
        for row in Transaction.objects.filter(pk__in=names).values(
            "pk", "category__name", "category_source", "untracked_transfer",
        )
    }
    history = [
        (names[row["transaction_id"]], row["actor__display_name"], row["field_name"],
         row["previous_description"], row["new_description"], names.get(row["refund_original_id"]))
        for row in TransactionCorrectionHistory.objects.filter(pk__gt=floor["history"] or 0).order_by("pk").values(
            "transaction_id", "actor__display_name", "field_name", "previous_description", "new_description",
            "refund_original_id",
        )
    ]
    rules = {world["target"].rule_id: "target", world["marking"].rule_id: "marking"}
    applications = {world["target"].pk: "target", world["marking"].pk: "marking"}
    audit = [
        (row["action"], row["target_type"], rules[row["target_id"]], row["source"], row["actor__display_name"],
         row["household__name"], row["private_owner__display_name"], row["changed_fields"],
         applications[row["metadata"]["rule_application_id"]], row["metadata"]["row_count"])
        for row in AuditEvent.objects.exclude(pk__in=floor["audit"]).order_by("occurred_at", "pk").values(
            "action", "target_type", "target_id", "source", "actor__display_name", "household__name",
            "private_owner__display_name", "changed_fields", "metadata",
        )
    ]
    pending = {
        application_id: sorted(names[pk] for pk in RuleApplicationEntry.objects.filter(
            application_id=application_id, reversed_at__isnull=True,
        ).values_list("transaction_id", flat=True))
        for application_id in (world["target"].pk, world["marking"].pk)
    }
    reversed_applications = sorted(
        pk for pk in RuleApplication.objects.filter(reversed_at__isnull=False).values_list("pk", flat=True)
        if pk in (world["target"].pk, world["marking"].pk)
    )
    snapshots = {}
    for pair in TransferPair.objects.all():
        for leg_id, category_id in ((pair.leg_a_id, pair.leg_a_category_id_at_mark),
                                    (pair.leg_b_id, pair.leg_b_category_id_at_mark)):
            snapshots[names[leg_id]] = category_id
    return {
        "transactions": transactions,
        "history": history,
        "audit": audit,
        "pending": pending,
        "reversed": [applications[pk] for pk in reversed_applications],
        "leg_snapshots": snapshots,
    }


OWNER, MEMBER = "Owner-Batch Example", "Member-Batch Example"
CATEGORY = TransactionCorrectionHistory.Field.CATEGORY
UNTRACKED = TransactionCorrectionHistory.Field.UNTRACKED
REFUND_LINK = TransactionCorrectionHistory.Field.REFUND_LINK
RULE, UNSET = Transaction.CategorySource.RULE, Transaction.CategorySource.UNSET


def _write_now(write):
    def write_and_flush(self, *args, **kwargs):
        write(self, *args, **kwargs)
        self.flush()
    return write_and_flush


@pytest.fixture(params=["batched", "per_row"])
def writes(request, monkeypatch):
    """Batched writes, or each restored row written (and its history added) before the next."""
    if request.param == "per_row":
        pending = rule_services._PendingReversal
        for name in ("restore", "unmark"):
            monkeypatch.setattr(pending, name, _write_now(getattr(pending, name)))
    return request.param


@pytest.mark.django_db
def test_reversal_of_a_mixed_application_keeps_rows_history_and_audit(writes):
    world = build_mixed_world()
    floor, results = run_reversals(world)
    result = outcome(world, floor)

    # The member restores plain_1, plain_2, history, chain, original, leg, leg_hist, two_refunds
    # and hist_original, and skips manual, superseded and the refund (which already follows its original).
    assert [(item.restored, item.skipped_manual) for item in results] == [(9, 3), (2, 0), (0, 0), (3, 1)]
    assert result["transactions"] == {
        "plain_1": (None, UNSET, False),
        "plain_2": (None, UNSET, False),
        # Back to the earlier rule still in effect.
        "history": ("Groceries", RULE, False),
        # Past the earlier rule reversed while the target was in place.
        "chain": (None, UNSET, False),
        "manual": ("Groceries", Transaction.CategorySource.MANUAL, False),
        "superseded": ("Groceries", RULE, False),
        "original": (None, UNSET, False),
        # The refund follows its original back.
        "refund": (None, Transaction.CategorySource.INHERITED, False),
        "leg": (None, UNSET, False),
        "leg_hist": ("Groceries", RULE, False),
        "two_refunds": (None, UNSET, False),
        "refund_a": (None, Transaction.CategorySource.INHERITED, False),
        "refund_b": (None, Transaction.CategorySource.INHERITED, False),
        "hist_original": ("Groceries", RULE, False),
        # Already in its original's restored category: left alone.
        "settled_refund": ("Groceries", Transaction.CategorySource.INHERITED, False),
        "leg_hist_other": (None, UNSET, False),
        "hidden_1": (None, UNSET, False),
        "hidden_2": (None, UNSET, False),
        "leg_other": (None, UNSET, False),
        "marked": (None, UNSET, False),
        "marked_refunded": (None, UNSET, False),
        "marked_refund": (None, Transaction.CategorySource.INHERITED, False),
        "marked_last": (None, UNSET, False),
        # Marked again by hand since the rule ran: the mark stays.
        "remarked": (None, UNSET, True),
    }
    assert result["history"] == [
        ("plain_1", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("plain_2", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("history", MEMBER, CATEGORY, "Dining", "Groceries", None),
        ("chain", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("original", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("refund", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("leg", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("leg_hist", MEMBER, CATEGORY, "Dining", "Groceries", None),
        # Each refund's history row follows its original's.
        ("two_refunds", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("refund_a", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("refund_b", MEMBER, CATEGORY, "Dining", "Uncategorized", None),
        ("hist_original", MEMBER, CATEGORY, "Dining", "Groceries", None),
        ("hidden_1", OWNER, CATEGORY, "Dining", "Uncategorized", None),
        ("hidden_2", OWNER, CATEGORY, "Dining", "Uncategorized", None),
        ("marked", OWNER, UNTRACKED, "Transfer (untracked account)", "Counted in income and spending", None),
        ("marked_refunded", OWNER, UNTRACKED, "Transfer (untracked account)", "Counted in income and spending", None),
        # Its refund's dropped link counts again, signalled right after the original's unmark.
        ("marked_refund", OWNER, REFUND_LINK, "linked", "unlinked", "marked_refunded"),
        ("marked_last", OWNER, UNTRACKED, "Transfer (untracked account)", "Counted in income and spending", None),
    ]
    reversed_, rule, ui = AuditEvent.Action.RULE_REVERSED, AuditEvent.TargetType.RULE, AuditEvent.Source.UI
    # One bounded event per reversal that had rows; no per-row correction events.
    assert result["audit"] == [
        (reversed_, rule, "target", ui, MEMBER, "Synthetic Household", None, [], "target", 9),
        (reversed_, rule, "target", ui, OWNER, "Synthetic Household", None, [], "target", 2),
        (reversed_, rule, "marking", ui, OWNER, "Synthetic Household", None, [], "marking", 3),
    ]
    assert result["pending"] == {world["target"].pk: [], world["marking"].pk: []}
    assert result["reversed"] == ["target", "marking"]
    # What an old mark stored stays as it is: nothing reads it, so undoing a transfer cannot bring Dining back (#1096).
    assert result["leg_snapshots"] == {
        "leg": dining(world["household"]).pk, "leg_other": None,
        "leg_hist": dining(world["household"]).pk, "leg_hist_other": None,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["categories", "marks", "refunds", "transfer_legs", "counting_signals"])
def test_reversal_queries_do_not_grow_with_rows(kind):
    """Ten times the rows, the same queries, for each kind of row a reversal writes.

    refunds: each row is an original with a linked refund that follows it back.
    transfer_legs: each row is a marked transfer leg.
    counting_signals: each marked row had its refund link dropped by the mark, so
    unmarking it signals refund counting again.
    """
    owner = make_person("owner-scale")
    household = make_household(owner)
    # The rules are household rules, so the rows sit on a household-shared account.
    account = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    elsewhere = make_account(owner, name="Synthetic Elsewhere")
    marks = kind in ("marks", "counting_signals")
    counts = []
    for size, word in ((3, "SMALL"), (30, "LARGE")):
        rows = [make_transaction(owner, account, amount_minor=-100 - index, description=f"SYNTHETIC {word} {index}")
                for index in range(size)]
        if kind == "transfer_legs":
            # Each leg goes back to its own prior category, so no two rows change alike.
            for index, row in enumerate(rows):
                prior = Category.objects.create(household=household, name=f"Synthetic prior {size} {index}")
                Transaction.objects.filter(pk=row.pk).update(category=prior, category_source=Transaction.CategorySource.RULE)
        rule = _rule(owner, f"synthetic {word.lower()}", None if marks else dining(household))
        if kind == "counting_signals":
            for index, row in enumerate(rows):
                refund = make_transaction(owner, account, amount_minor=50 + index, description=f"RETURN {word} {index}")
                link_refund(owner, refund.pk, row.pk)
        application = _applied(owner, rule)
        if kind == "refunds":
            for index, row in enumerate(rows):
                refund = make_transaction(owner, account, amount_minor=50 + index, description=f"RETURN {word} {index}")
                link_refund(owner, refund.pk, row.pk)
        if kind == "transfer_legs":
            for index, row in enumerate(rows):
                other = make_transaction(owner, elsewhere, amount_minor=100 + index, description=f"INFLOW {word} {index}")
                TransferPair.objects.create(
                    leg_a=row, leg_b=other, status=TransferPair.Status.CONFIRMED, kind=TransferPair.Kind.TRANSFER,
                    confidence=TransferPair.Confidence.HIGH, reasons=["synthetic"],
                    leg_a_category_id_at_mark=dining(household).pk,
                )
        with CaptureQueriesContext(connection) as queries:
            result = reverse_application(owner, application.pk)
        assert result.restored == size
        counts.append(len(queries))
    assert counts[1] == counts[0]
    if kind == "refunds":
        assert not Transaction.objects.filter(description__startswith="RETURN", category__isnull=False).exists()
    if kind == "transfer_legs":
        # Each leg is back at its own prior category, and what an old mark stored is left alone (#1096).
        assert all(
            pair.leg_a.category_id not in (None, pair.leg_a_category_id_at_mark)
            and pair.leg_a_category_id_at_mark == dining(household).pk
            for pair in TransferPair.objects.select_related("leg_a")
        )
    if kind == "counting_signals":
        assert TransactionCorrectionHistory.objects.filter(
            field_name=REFUND_LINK, transaction__description__startswith="RETURN", new_description="unlinked",
        ).count() == 2 * 33  # the mark dropped each link, and each unmark signals it again


@pytest.mark.django_db
def test_a_refund_counting_signal_reads_before_the_refunds_own_unmark():
    """A purchase and its formerly linked refund, recategorized by hand after the link was
    dropped, are both marked by one rule. Reversing it unmarks the purchase, which signals
    the refund counting again, then unmarks the refund: history reads in that order by
    time, as the transaction page sorts it, and as the per-row reversal recorded it."""
    owner = make_person("owner-signal")
    household = make_household(owner)
    account = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    purchase = make_transaction(owner, account, amount_minor=-4000, description="SYNTHETIC BROKERAGE BUY")
    refund = make_transaction(owner, account, amount_minor=1500, description="SYNTHETIC BROKERAGE CREDIT")
    link_refund(owner, refund.pk, purchase.pk)
    # Marking the purchase drops the link; the refund is then recategorized by hand.
    mark_untracked_transfer(owner, purchase.pk)
    unmark_untracked_transfer(owner, purchase.pk)
    assign_category(owner, refund.pk, dining(household).pk)
    application = _applied(owner, _rule(owner, "synthetic brokerage"))
    floor = TransactionCorrectionHistory.objects.order_by("-pk").values_list("pk", flat=True).first()

    reverse_application(owner, application.pk)

    names = {purchase.pk: "purchase", refund.pk: "refund"}
    by_time = [
        (names[row["transaction_id"]], row["field_name"], row["new_description"])
        for row in TransactionCorrectionHistory.objects.filter(pk__gt=floor).order_by("recorded_at", "pk").values(
            "transaction_id", "field_name", "new_description",
        )
    ]
    assert by_time == [
        ("purchase", UNTRACKED, "Counted in income and spending"),
        ("refund", REFUND_LINK, "unlinked"),
        ("refund", UNTRACKED, "Counted in income and spending"),
    ]
    by_key = list(TransactionCorrectionHistory.objects.filter(pk__gt=floor).order_by("pk").values_list("pk", flat=True))
    assert by_key == list(
        TransactionCorrectionHistory.objects.filter(pk__gt=floor).order_by("recorded_at", "pk").values_list("pk", flat=True)
    )
