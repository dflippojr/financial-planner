"""Undoing a transfer pair changes no category: one chosen after the pairing stays (#1096).

Owner decision, 2026-12-26: "newer wins". Marking a pair never changes a leg's
category, so a row that nobody changed still has its own. Synthetic data only.
"""

from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse

from finance.bulk_edit_services import ACTION_CATEGORY, apply_bulk_edit, undo_bulk_edit
from finance.category_services import assign_category
from finance.models import AuditEvent, RefundLink, Transaction, TransactionCorrectionHistory, TransferPair
from finance.refund_links import link_refund
from finance.refund_unlink import unlink_refund
from finance.rule_services import apply_rule, reverse_application, save_category_rule
from finance.transfer_pairing import (
    refresh_transfer_pairs,
    restore_transfer_pair,
    set_transfer_window_days,
    undo_transfer_pair,
)
from tests import test_untracked_transfers as untracked
from tests.test_budgets import add_budget
from tests.test_refund_unlink import _named, _reports
from tests.test_transaction_splits import make_account, make_transaction
from tests.test_untracked_transfers import MONTH

pytestmark = pytest.mark.django_db

# The owner and a member share a household checking account; the owner also has a private one.
world = untracked.world


def _held(txn):
    row = Transaction.objects.select_related("category").get(pk=txn.pk)
    return row.category and row.category.name, row.category_source


def _pair(world, txn, *, days=0):
    """The row's pair with a counterpart on the owner's private account, marked for its transfer wording."""
    make_transaction(
        world["owner"], world["private"], transaction_date=txn.transaction_date + timedelta(days=days),
        amount_minor=-txn.amount_minor, description="Synthetic transfer counterpart",
    )
    refresh_transfer_pairs(world["owner"])
    pair = TransferPair.objects.get()
    assert pair.status == TransferPair.Status.AUTO_MARKED
    return pair


def _rule(person, text, category, *, priority=0):
    rule = save_category_rule(
        person, owner_kind="personal", description_contains=text, account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=category.pk, priority=priority,
    )
    application, _skipped = apply_rule(person, rule.pk)
    assert application is not None
    return application


def _bulk(person, txn, category):
    _preview, undo = apply_bulk_edit(
        person, matching=Transaction.objects.none(), transaction_ids=[txn.pk], action=ACTION_CATEGORY,
        category_id=category.pk,
    )
    return undo


def _change(world, txn, how):
    """Give the paired row Dining. The member, who can't see the pair, may use a rule or a bulk edit on it."""
    dining = _named(world["owner"], "Dining")
    if how == "by hand":
        assign_category(world["owner"], txn.pk, dining.pk)
    elif how == "by a rule":
        _rule(world["member"], "synthetic pay", dining)
    else:
        _bulk(world["member"], txn, dining)
    held = _held(txn)
    assert held == ("Dining", "rule" if how == "by a rule" else "manual")
    return held


def _unpaired_by_undo(world, pair):
    undo_transfer_pair(world["owner"], pair.pk)


def _unpaired_by_the_window(world, _pair_):
    set_transfer_window_days(world["owner"], 0)


def _unpaired_by_an_amount(world, pair):
    leg = pair.leg_a if pair.leg_a.account_id == world["private"].pk else pair.leg_b
    Transaction.objects.filter(pk=leg.pk).update(amount_minor=leg.amount_minor - 100)
    refresh_transfer_pairs(world["owner"])


UNPAIRINGS = {
    "a member undoes it": _unpaired_by_undo,
    "the match window": _unpaired_by_the_window,
    "a corrected amount": _unpaired_by_an_amount,
}


def test_a_refund_follows_its_purchase_after_its_wrong_pair_is_undone(world):
    """Finding 18 of #1064."""
    owner = world["owner"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    refund = world["txn"](world["shared"], 50_000, "Synthetic return")
    assign_category(owner, purchase.pk, world["shopping"].pk)
    link_refund(owner, refund.pk, purchase.pk)
    pair = _pair(world, refund)
    assign_category(owner, purchase.pk, _named(owner, "Dining").pk)

    undo_transfer_pair(owner, pair.pk)

    assert _held(refund) == ("Dining", "inherited")


def test_an_undone_bulk_category_does_not_come_back_with_the_pairs_undo(world):
    """Finding 23 of #1064."""
    owner = world["owner"]
    txn = world["txn"](world["shared"], 50_000, "Synthetic pay")
    undo = _bulk(owner, txn, _named(owner, "Dining"))
    pair = _pair(world, txn)
    undo_bulk_edit(owner, undo.pk)
    assert _held(txn) == (None, "")

    undo_transfer_pair(owner, pair.pk)

    assert _held(txn) == (None, "")


@pytest.mark.parametrize("unpaired", UNPAIRINGS)
@pytest.mark.parametrize("before", [None, "Income"])
@pytest.mark.parametrize("how", ["by hand", "by a rule", "by a bulk edit"])
def test_a_category_given_while_paired_stays(world, unpaired, before, how):
    txn = world["txn"](world["shared"], 50_000, "Synthetic pay")
    if before and how == "by a rule":
        # A rule replaces no category chosen by hand, and only one of a rule that comes after it.
        _rule(world["owner"], "synthetic pay", world["income"], priority=5)
    elif before:
        assign_category(world["owner"], txn.pk, world["income"].pk)
    pair = _pair(world, txn, days=1)
    newer = _change(world, txn, how)

    UNPAIRINGS[unpaired](world, pair)

    pair.refresh_from_db()
    assert pair.status == TransferPair.Status.UNDONE
    assert _held(txn) == newer


@pytest.mark.parametrize("unpaired", UNPAIRINGS)
@pytest.mark.parametrize("before", ["none", "by hand", "by a rule"])
def test_a_category_nobody_changed_while_paired_is_still_there(world, unpaired, before):
    txn = world["txn"](world["shared"], 50_000, "Synthetic pay")
    if before == "by hand":
        assign_category(world["owner"], txn.pk, world["income"].pk)
    elif before == "by a rule":
        _rule(world["owner"], "synthetic pay", world["income"])
    own = _held(txn)
    pair = _pair(world, txn, days=1)
    assert _held(txn) == own

    UNPAIRINGS[unpaired](world, pair)

    assert _held(txn) == own


def test_a_reversed_rules_category_stays_gone_after_the_undo(world):
    txn = world["txn"](world["shared"], 50_000, "Synthetic pay")
    application = _rule(world["member"], "synthetic pay", world["income"])
    pair = _pair(world, txn)
    reverse_application(world["member"], application.pk)
    assert _held(txn) == (None, "")
    undo_transfer_pair(world["owner"], pair.pk)
    assert _held(txn) == (None, "")


def test_a_pair_that_comes_back_and_is_undone_again_keeps_the_newest_category(world):
    owner = world["owner"]
    txn = world["txn"](world["shared"], 50_000, "Synthetic pay")
    assign_category(owner, txn.pk, world["income"].pk)
    pair = _pair(world, txn)
    assign_category(owner, txn.pk, _named(owner, "Dining").pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(txn) == ("Dining", "manual")
    restore_transfer_pair(owner, pair.pk)
    assign_category(owner, txn.pk, world["shopping"].pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(txn) == ("Shopping", "manual")


def test_a_category_chosen_for_a_refund_stays_when_its_purchases_pair_is_undone(world):
    """The refund is no leg, but the undo used to copy the purchase's restored category on to it."""
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    refund = world["txn"](world["shared"], 5_000, "Synthetic return")
    assign_category(owner, purchase.pk, world["shopping"].pk)
    link_refund(owner, refund.pk, purchase.pk)
    pair = _pair(world, purchase)  # Dropped for the owner alone: the member can't see the other leg.
    assign_category(member, refund.pk, _named(owner, "Dining").pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(refund) == ("Dining", "manual")


def test_a_legs_refund_follows_its_purchase_after_the_undo(world):
    owner = world["owner"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    refund = world["txn"](world["shared"], 5_000, "Synthetic return")
    assign_category(owner, purchase.pk, world["shopping"].pk)
    link_refund(owner, refund.pk, purchase.pk)
    pair = _pair(world, purchase)
    assert RefundLink.objects.exists()  # Dropped for the owner alone: the member can't see the other leg.
    assign_category(owner, purchase.pk, _named(owner, "Dining").pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(purchase) == ("Dining", "manual")
    assert _held(refund) == ("Dining", "inherited")


@pytest.mark.parametrize("chosen", [None, "Income", "Shopping"])
def test_a_private_refund_catches_up_with_its_purchase_unless_it_has_its_own_category(world, chosen):
    """The purchase was changed by a member who can't see the refund, so the refund missed it until the undo.

    Shopping is also what the refund copied. Chosen by hand on its page, it is the
    refund's own: the stored source decides, not that the two are equal.
    """
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    refund = world["txn"](world["private"], 5_000, "Synthetic return")
    assign_category(owner, purchase.pk, world["shopping"].pk)
    link_refund(owner, refund.pk, purchase.pk)
    assert _held(refund) == ("Shopping", "inherited")
    if chosen:
        client = Client()
        client.force_login(owner.user)
        client.post(reverse("transaction-categorize", args=[refund.pk]), {"category": _named(owner, chosen).pk})
    make_transaction(
        member, make_account(member, name="Synthetic Member Private"), amount_minor=52_000,
        transaction_date=purchase.transaction_date + timedelta(days=1), description="Synthetic transfer counterpart",
    )
    refresh_transfer_pairs(member)
    pair = TransferPair.objects.get()
    assert pair.status == TransferPair.Status.AUTO_MARKED
    assign_category(member, purchase.pk, _named(owner, "Dining").pk)
    held = (chosen, "manual") if chosen else ("Shopping", "inherited")
    assert _held(refund) == held

    set_transfer_window_days(owner, 0)

    pair.refresh_from_db()
    assert pair.status == TransferPair.Status.UNDONE
    assert _held(refund) == (held if chosen else ("Dining", "inherited"))


def test_a_category_chosen_before_the_pairing_stays_when_the_mark_deleted_the_link(world):
    owner = world["owner"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    refund = world["txn"](world["private"], 5_000, "Synthetic return")
    assign_category(owner, purchase.pk, world["shopping"].pk)
    link_refund(owner, refund.pk, purchase.pk)
    assign_category(owner, refund.pk, world["income"].pk)
    pair = _pair(world, purchase)
    assert not RefundLink.objects.exists()  # The refund's only viewer sees both rows of the pair.
    assign_category(owner, purchase.pk, _named(owner, "Dining").pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(refund) == ("Income", "manual")


def test_recategorizing_a_purchase_reaches_a_refund_the_member_sees_and_the_undo_adds_nothing(world):
    """Paired or not, that change copies on to the linked refund at once, over its own category too (#567)."""
    owner = world["owner"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    refund = world["txn"](world["shared"], 5_000, "Synthetic return")
    assign_category(owner, purchase.pk, world["shopping"].pk)
    link_refund(owner, refund.pk, purchase.pk)
    assign_category(owner, refund.pk, world["income"].pk)
    pair = _pair(world, purchase)
    assign_category(owner, purchase.pk, _named(owner, "Dining").pk)
    assert _held(refund) == ("Dining", "inherited")
    undo_transfer_pair(owner, pair.pk)
    assert _held(refund) == ("Dining", "inherited")


@pytest.mark.parametrize("unpaired", UNPAIRINGS)
def test_a_category_stored_by_an_old_mark_is_never_put_back(world, unpaired):
    """Pairs marked before #1096 keep the ids they stored; here they differ from what the rows have."""
    owner = world["owner"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    refund = world["txn"](world["shared"], 50_000, "Synthetic pay")
    assign_category(owner, purchase.pk, world["shopping"].pk)
    link_refund(owner, refund.pk, purchase.pk)
    pair = _pair(world, refund, days=1)
    old = {"leg_a_category_id_at_mark": world["income"].pk, "leg_b_category_id_at_mark": world["income"].pk}
    TransferPair.objects.filter(pk=pair.pk).update(**old)
    unlink_refund(owner, refund.pk)
    assert _held(refund) == (None, "")

    UNPAIRINGS[unpaired](world, pair)

    assert not Transaction.objects.filter(pk__in=(pair.leg_a_id, pair.leg_b_id), category__isnull=False).exists()
    assert TransferPair.objects.filter(pk=pair.pk, **old).exists()


def test_the_undo_adds_no_category_to_any_history_and_tells_the_member_nothing(world):
    owner, member = world["owner"], world["member"]
    txn = world["txn"](world["shared"], 50_000, "Synthetic pay")
    assign_category(owner, txn.pk, world["income"].pk)
    pair = _pair(world, txn)
    assign_category(member, txn.pk, _named(owner, "Dining").pk)

    def category_history():
        rows = TransactionCorrectionHistory.objects.filter(field_name=TransactionCorrectionHistory.Field.CATEGORY)
        return list(rows.order_by("pk").values_list("pk", flat=True))

    def corrections():
        return AuditEvent.objects.filter(
            action=AuditEvent.Action.TRANSACTION_CORRECTED, target_id=txn.pk, metadata__field="category",
        ).count()

    before = category_history(), corrections()
    undo_transfer_pair(owner, pair.pk)
    assert (category_history(), corrections()) == before


def test_pages_chat_and_exports_agree_with_the_newer_category(world):
    owner = world["owner"]
    dining = _named(owner, "Dining")
    purchase = world["txn"](world["shared"], -52_000, "SYNTHETIC STORE")
    counterpart = make_transaction(
        owner, world["private"], transaction_date=purchase.transaction_date, amount_minor=52_000,
        description="Synthetic transfer counterpart",
    )
    budget = add_budget(owner, category=dining, month=MONTH[0])
    assign_category(owner, purchase.pk, dining.pk)
    never_paired = _reports(world, budget)
    assert never_paired["owner"]["spending_by_category"]["Dining"] == 52_000
    assign_category(owner, purchase.pk, world["shopping"].pk)

    refresh_transfer_pairs(owner)
    pair = TransferPair.objects.get(leg_b=counterpart)
    assert pair.status == TransferPair.Status.AUTO_MARKED
    assign_category(owner, purchase.pk, dining.pk)
    assert _reports(world, budget) != never_paired
    undo_transfer_pair(owner, pair.pk)

    assert _reports(world, budget) == never_paired
