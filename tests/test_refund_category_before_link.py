"""An unlinked refund gets back its category from before the link (#1091), and undoing a transfer pair
never brings back the category it copied from its purchase (#1071).

The link stores where the category came from, and undoing a pair changes no
category (#1096). Nothing is worked out from equal values or from the history.
Synthetic data only.
"""

from datetime import date

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from finance.bulk_edit_services import ACTION_CATEGORY, ACTION_MARK_UNTRACKED, apply_bulk_edit, undo_bulk_edit
from finance.cash_flow import income_by_category_report
from finance.category_services import add_category, assign_category, rename_category
from finance.category_suggestion_services import accept_suggestion, snapshot_hash
from finance.export import collect_export_tables
from finance.lifecycle_services import leave_household
from finance.models import (
    Account,
    Category,
    CategorySuggestion,
    RefundLink,
    Transaction,
    TransactionCorrectionHistory,
    TransferPair,
)
from finance.refund_links import link_refund
from finance.refund_unlink import unlink_refund
from finance.rule_services import apply_rule, reverse_application, save_category_rule, set_rule_enabled
from finance.splits import split_transaction, unsplit_transaction
from finance.transfer_pairing import (
    confirm_transfer_pair,
    refresh_transfer_pairs,
    undo_transfer_pair,
)
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests import test_untracked_transfers as untracked
from tests.test_refund_unlink import _mark_as_transfer, _named
from tests.test_transaction_splits import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

# The owner and a member share a household checking account (fixture from #642's tests).
world = untracked.world


def _held(txn):
    """The row's category name and source as stored now."""
    row = Transaction.objects.select_related("category").get(pk=txn.pk)
    return row.category and row.category.name, row.category_source


def _give_by_rule(owner, category, text="synthetic pay"):
    rule = save_category_rule(
        owner, owner_kind="personal", description_contains=text, account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=category.pk, priority=0,
    )
    application, _skipped = apply_rule(owner, rule.pk)
    return application


def _give(owner, txn, category, how):
    """Give the row a category as a member would, and return the (name, source) it then has."""
    if how == "by hand":
        assign_category(owner, txn.pk, category.pk)
    elif how == "by a rule":
        _give_by_rule(owner, category)
    elif how == "by a suggestion":
        suggestion = CategorySuggestion.objects.create(
            member=owner, transaction=txn, category=category, provider="agent_harness", backend="local",
            snapshot_hash=snapshot_hash(txn),
        )
        accept_suggestion(owner, suggestion.pk)
    elif how == "cleared by hand":
        assign_category(owner, txn.pk, category.pk)
        assign_category(owner, txn.pk, None)
    held = _held(txn)
    assert held == {
        "none": (None, ""),
        "by hand": (category.name, "manual"),
        "by a rule": (category.name, "rule"),
        "by a suggestion": (category.name, "manual"),
        "cleared by hand": (None, "manual"),
    }[how]
    return held


def _rows(owner):
    """A purchase in Groceries and a deposit, both on the owner's own account."""
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-52_000, description="Synthetic store")
    deposit = make_transaction(owner, account, amount_minor=50_000, description="Synthetic pay")
    assign_category(owner, purchase.pk, _named(owner, "Groceries").pk)
    return purchase, deposit


def _owner_with_rows():
    owner = make_person("owner")
    make_household(owner)
    return owner, *_rows(owner)


def _income_categories(owner, deposit):
    report = income_by_category_report(owner, date_from=date(2020, 1, 1), date_to=date(2030, 1, 1))
    return [row.name for row in report.rows if row.income_minor == deposit.amount_minor]


# The two criteria together: which category a refund on a private account has after everything is undone.

@pytest.mark.parametrize("before", ["none", "by hand", "by a rule"])
@pytest.mark.parametrize("who", ["owner", "member"])
@pytest.mark.parametrize("when", ["before the mark", "after the mark"])
@pytest.mark.parametrize("renamed", [False, True])
def test_after_the_unlink_and_the_pairs_undo_a_refund_has_its_own_category(before, who, when, renamed):
    owner, member = make_person("owner"), make_person("member")
    household = make_household(owner, member)
    shared = make_account(owner, name="Synthetic Shared", scope=Account.Scope.HOUSEHOLD, household=household)
    private = make_account(owner, name="Synthetic Private")
    purchase = make_transaction(owner, shared, amount_minor=-52_000, description="Synthetic store")
    deposit = make_transaction(owner, private, amount_minor=50_000, description="Synthetic pay")
    assign_category(owner, purchase.pk, _named(owner, "Groceries").pk)
    own = _give(owner, deposit, _named(owner, "Income"), before)
    link_refund(owner, deposit.pk, purchase.pk)
    assert _held(deposit) == ("Groceries", "inherited")

    # The purchase moves on. The member can't see the deposit, so for them it keeps its copy.
    def purchase_moves():
        assign_category({"owner": owner, "member": member}[who], purchase.pk, _named(owner, "Dining").pk)
        assert _held(deposit) == ("Dining" if who == "owner" else "Groceries", "inherited")

    if when == "before the mark":
        purchase_moves()
    pair = _mark_as_transfer(owner, deposit)
    if when == "after the mark":
        purchase_moves()
    if renamed:
        rename_category(owner, _named(owner, "Groceries").pk, "Synthetic food")

    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == own
    undo_transfer_pair(owner, pair.pk)

    assert _held(deposit) == own
    assert _income_categories(owner, deposit) == [own[0] or "Uncategorized"]


@pytest.mark.parametrize("before", ["none", "by hand", "by a rule", "by a suggestion", "cleared by hand"])
def test_an_unlinked_refund_has_its_category_and_source_from_before_the_link(before):
    owner, purchase, deposit = _owner_with_rows()
    own = _give(owner, deposit, _named(owner, "Income"), before)
    link_refund(owner, deposit.pk, purchase.pk)
    assert _held(deposit) == ("Groceries", "inherited")
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == own


def test_a_category_given_after_the_link_stays_whatever_the_refund_had_before():
    owner, purchase, deposit = _owner_with_rows()
    _give(owner, deposit, _named(owner, "Income"), "by hand")
    link_refund(owner, deposit.pk, purchase.pk)
    assign_category(owner, deposit.pk, _named(owner, "Shopping").pk)
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == ("Shopping", "manual")


# What can happen to the earlier category while the link stands.

@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize(("change", "expected"), [
    ("renamed", ("Synthetic wages", "manual")),
    ("deleted", (None, "")),
])
def test_an_earlier_category_renamed_or_deleted_while_linked(change, expected, marked):
    owner, purchase, deposit = _owner_with_rows()
    own = add_category(owner, "Synthetic pay category")
    _give(owner, deposit, own, "by hand")
    link_refund(owner, deposit.pk, purchase.pk)
    pair = _mark_as_transfer(owner, deposit) if marked else None
    if change == "renamed":
        rename_category(owner, own.pk, "Synthetic wages")
    else:
        Category.objects.get(pk=own.pk).delete()

    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == expected
    if pair:
        undo_transfer_pair(owner, pair.pk)
        assert _held(deposit) == expected


@pytest.mark.parametrize("marked", [False, True])
def test_an_earlier_category_of_a_household_the_member_left_does_not_come_back(marked):
    owner, member = make_person("owner"), make_person("member")
    make_household(owner, member)
    purchase, deposit = _rows(owner)
    secret = add_category(owner, "Synthetic old household category")
    _give(owner, deposit, secret, "by hand")
    link_refund(owner, deposit.pk, purchase.pk)
    pair = _mark_as_transfer(owner, deposit) if marked else None
    leave_household(owner)
    rename_category(member, secret.pk, "Synthetic name after leaving")
    entries = set(TransactionCorrectionHistory.objects.values_list("pk", flat=True))

    unlink_refund(owner, deposit.pk)
    if pair:
        undo_transfer_pair(owner, pair.pk)

    assert _held(deposit) == (None, "")
    written = TransactionCorrectionHistory.objects.exclude(pk__in=entries)
    assert not [
        text for row in written.values_list("previous_description", "new_description") for text in row
        if "Synthetic" in text or "Groceries" in text
    ]


def test_a_reversed_rules_category_does_not_come_back_with_the_unlink():
    owner, purchase, deposit = _owner_with_rows()
    application = _give_by_rule(owner, _named(owner, "Income"))
    link_refund(owner, deposit.pk, purchase.pk)
    reverse_application(owner, application.pk)
    assert _held(deposit) == ("Groceries", "inherited")
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == (None, "")


def test_a_reversed_rules_category_does_not_come_back_with_a_pair_marked_before_the_link(world):
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    application = _give_by_rule(owner, world["income"])
    pair = _mark_as_transfer(owner, deposit, world["private"])
    link_refund(member, deposit.pk, purchase.pk)
    reverse_application(owner, application.pk)
    unlink_refund(member, deposit.pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(deposit) == (None, "")


def test_a_reversed_rule_leaves_the_same_category_chosen_by_hand_in_a_pair():
    owner, purchase, deposit = _owner_with_rows()
    application = _give_by_rule(owner, _named(owner, "Income"))
    link_refund(owner, deposit.pk, purchase.pk)
    assign_category(owner, deposit.pk, _named(owner, "Income").pk)
    pair = _mark_as_transfer(owner, deposit)
    reverse_application(owner, application.pk)
    undo_transfer_pair(owner, pair.pk)
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == ("Income", "manual")


def test_a_split_refund_is_split_again_after_the_unlink():
    owner, purchase, deposit = _owner_with_rows()
    split_transaction(owner, deposit.pk, [
        (_named(owner, "Income").pk, 30_000), (_named(owner, "Dining").pk, 20_000),
    ])
    link_refund(owner, deposit.pk, purchase.pk)
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == (None, "split")
    assert deposit.splits.count() == 2


def test_undoing_a_pair_never_splits_a_row_whose_parts_the_unlink_dropped():
    owner, purchase, deposit = _owner_with_rows()
    split_transaction(owner, deposit.pk, [
        (_named(owner, "Income").pk, 30_000), (_named(owner, "Dining").pk, 20_000),
    ])
    link_refund(owner, deposit.pk, purchase.pk)
    pair = _mark_as_transfer(owner, deposit)
    unlink_refund(owner, deposit.pk)
    # A leg of a marked pair is not split again, so there is nothing to unsplit.
    with pytest.raises(PermissionDenied):
        unsplit_transaction(owner, deposit.pk, _named(owner, "Income").pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(deposit) == (None, "")
    assert deposit.splits.count() == 0


# Other orders of linking, marking and undoing.

@pytest.mark.parametrize("before", ["none", "by hand", "by a rule"])
def test_a_pair_marked_before_the_refund_was_linked(world, before):
    # The member can't see the other leg, so for them the marked row is an ordinary one to link.
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    assign_category(owner, purchase.pk, _named(owner, "Groceries").pk)
    own = _give(owner, deposit, world["income"], before)
    pair = _mark_as_transfer(owner, deposit, world["private"])
    link_refund(member, deposit.pk, purchase.pk)
    unlink_refund(member, deposit.pk)
    assert _held(deposit) == own
    undo_transfer_pair(owner, pair.pk)
    assert _held(deposit) == own


def test_a_pair_whose_leg_had_a_category_that_was_deleted_can_be_undone(world):
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    own = add_category(owner, "Synthetic pay category")
    _give(owner, deposit, own, "by hand")
    pair = _mark_as_transfer(owner, deposit, world["private"])
    link_refund(member, deposit.pk, purchase.pk)
    Category.objects.get(pk=own.pk).delete()
    unlink_refund(member, deposit.pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(deposit) == (None, "")


def test_a_pair_undone_and_marked_again():
    owner, purchase, deposit = _owner_with_rows()
    own = _give(owner, deposit, _named(owner, "Income"), "by hand")
    first = _mark_as_transfer(owner, deposit)
    undo_transfer_pair(owner, first.pk)
    link_refund(owner, deposit.pk, purchase.pk)
    TransferPair.objects.filter(pk=first.pk).delete()
    refresh_transfer_pairs(owner)
    pair = TransferPair.objects.get()
    confirm_transfer_pair(owner, pair.pk)
    unlink_refund(owner, deposit.pk)
    undo_transfer_pair(owner, pair.pk)
    assert _held(deposit) == own


def test_a_leg_linked_to_another_purchase_before_the_undo(world):
    owner, member = world["owner"], world["member"]
    first = world["txn"](world["shared"], -52_000, "Synthetic store")
    second = world["txn"](world["shared"], -51_000, "Synthetic other store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    assign_category(owner, first.pk, _named(owner, "Groceries").pk)
    assign_category(owner, second.pk, _named(owner, "Dining").pk)
    own = _give(owner, deposit, world["income"], "by a rule")
    link_refund(owner, deposit.pk, first.pk)
    pair = _mark_as_transfer(owner, deposit, world["private"])
    unlink_refund(owner, deposit.pk)
    link_refund(member, deposit.pk, second.pk)
    assert _held(deposit) == ("Dining", "inherited")

    undo_transfer_pair(owner, pair.pk)
    unlink_refund(owner, deposit.pk)

    assert _held(deposit) == own


def test_a_category_chosen_while_linked_comes_back_after_the_purchase_replaced_it_while_paired():
    owner, purchase, deposit = _owner_with_rows()
    _give(owner, deposit, _named(owner, "Income"), "by a rule")
    link_refund(owner, deposit.pk, purchase.pk)
    assign_category(owner, deposit.pk, _named(owner, "Shopping").pk)
    pair = _mark_as_transfer(owner, deposit)
    assign_category(owner, purchase.pk, _named(owner, "Dining").pk)
    assert _held(deposit) == ("Dining", "inherited")
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == ("Shopping", "manual")

    undo_transfer_pair(owner, pair.pk)

    assert _held(deposit) == ("Shopping", "manual")


# A category given while linked that a later copy replaced. The refund follows its purchase (#567), and
# the unlink gives the refund's own back.

def _bulk(owner, row, action, **kwargs):
    _preview, undo = apply_bulk_edit(
        owner, matching=Transaction.objects.none(), transaction_ids=[row.pk], action=action, **kwargs,
    )
    return undo


def _purchase_moves(owner, purchase, how):
    """Change the purchase's category in one of the ways that copy it on to the refund."""
    dining = _named(owner, "Dining")
    if how == "by hand":
        assign_category(owner, purchase.pk, dining.pk)
    elif how == "in bulk":
        _bulk(owner, purchase, ACTION_CATEGORY, category_id=dining.pk)
    elif how == "in bulk, undone":
        undo_bulk_edit(owner, _bulk(owner, purchase, ACTION_CATEGORY, category_id=dining.pk).pk)
    elif how == "by a rule":
        _give_by_rule(owner, dining, "synthetic store")
    elif how == "by a split":
        split_transaction(owner, purchase.pk, [
            (dining.pk, -50_000), (_named(owner, "Shopping").pk, -2_000),
        ], refund_assignments={purchase.refunds.get().refund_id: 0})


@pytest.mark.parametrize("chosen", ["Income", None])
@pytest.mark.parametrize("old_link", [False, True])
@pytest.mark.parametrize("how", ["by hand", "in bulk", "in bulk, undone", "by a rule", "by a split", "a rule reversed"])
def test_a_category_chosen_while_linked_comes_back_after_the_purchase_moved(how, old_link, chosen):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-52_000, description="Synthetic store")
    deposit = make_transaction(owner, account, amount_minor=50_000, description="Synthetic pay")
    application = _give_by_rule(owner, _named(owner, "Groceries"), "synthetic store") if "revers" in how else None
    link_refund(owner, deposit.pk, purchase.pk)
    if old_link:
        _forget_the_link(deposit)
    assign_category(owner, deposit.pk, _named(owner, "Income").pk)
    if chosen is None:
        assign_category(owner, deposit.pk, None)
    own = (chosen, "manual")
    assert _held(deposit) == own
    if application:
        # Groceries goes and the refund, if it holds another category, follows its purchase.
        reverse_application(owner, application.pk)
    else:
        _purchase_moves(owner, purchase, how)

    unlink_refund(owner, deposit.pk)

    assert _held(deposit) == own


def test_a_category_chosen_while_linked_wins_over_a_reversed_rules_from_before_the_link():
    owner, purchase, deposit = _owner_with_rows()
    application = _give_by_rule(owner, _named(owner, "Income"))
    link_refund(owner, deposit.pk, purchase.pk)
    assign_category(owner, deposit.pk, _named(owner, "Shopping").pk)
    assign_category(owner, purchase.pk, _named(owner, "Dining").pk)
    reverse_application(owner, application.pk)
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == ("Shopping", "manual")


# A rule reversed while a bulk mark on the purchase had taken the link away.

@pytest.mark.parametrize("stacked", [False, True])
def test_a_rule_reversed_while_a_bulk_mark_had_the_link_does_not_come_back(stacked):
    owner, purchase, deposit = _owner_with_rows()
    application = _give_by_rule(owner, _named(owner, "Shopping" if stacked else "Income"))
    if stacked:
        set_rule_enabled(owner, application.rule_id, False)
        application = _give_by_rule(owner, _named(owner, "Income"))
    assert _held(deposit) == ("Income", "rule")
    link_refund(owner, deposit.pk, purchase.pk)
    undo = _bulk(owner, purchase, ACTION_MARK_UNTRACKED)
    assert not RefundLink.objects.exists()
    reverse_application(owner, application.pk)
    undo_bulk_edit(owner, undo.pk)
    assert RefundLink.objects.exists()
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == (("Shopping", "rule") if stacked else (None, ""))


# Links that end or start in another way.

def test_undoing_a_bulk_mark_brings_back_the_link_with_the_earlier_category():
    owner, purchase, deposit = _owner_with_rows()
    own = _give(owner, deposit, _named(owner, "Income"), "by a rule")
    link_refund(owner, deposit.pk, purchase.pk)
    _preview, undo = apply_bulk_edit(
        owner, matching=Transaction.objects.none(), transaction_ids=[purchase.pk], action=ACTION_MARK_UNTRACKED,
    )
    assert not RefundLink.objects.exists()
    undo_bulk_edit(owner, undo.pk)
    assert RefundLink.objects.exists()
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == own


def test_a_copy_left_by_a_link_that_ended_another_way_is_not_the_refunds_own_category():
    owner, purchase, deposit = _owner_with_rows()
    link_refund(owner, deposit.pk, purchase.pk)
    mark_untracked_transfer(owner, purchase.pk)
    unmark_untracked_transfer(owner, purchase.pk)
    assert not RefundLink.objects.exists()
    assert _held(deposit) == ("Groceries", "inherited")
    link_refund(owner, deposit.pk, purchase.pk)
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == (None, "")


# Links from before the earlier category was stored: unknown, so nothing is worked out for them.

def _forget_the_link(deposit):
    RefundLink.objects.filter(refund=deposit).update(category_id_before_link=None, category_source_before_link=None)


def test_an_old_links_refund_becomes_uncategorized_as_before():
    owner, purchase, deposit = _owner_with_rows()
    _give(owner, deposit, _named(owner, "Income"), "by hand")
    link_refund(owner, deposit.pk, purchase.pk)
    _forget_the_link(deposit)
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == (None, "")


def test_a_bulk_mark_saved_before_the_earlier_category_was_stored_can_still_be_undone():
    owner, purchase, deposit = _owner_with_rows()
    _give(owner, deposit, _named(owner, "Income"), "by hand")
    link_refund(owner, deposit.pk, purchase.pk)
    _preview, undo = apply_bulk_edit(
        owner, matching=Transaction.objects.none(), transaction_ids=[purchase.pk], action=ACTION_MARK_UNTRACKED,
    )
    for link in undo.snapshot["rows"][0]["dropped_refund_links"]:
        del link["category_id_before_link"], link["category_source_before_link"]
    undo.save()
    undo_bulk_edit(owner, undo.pk)
    unlink_refund(owner, deposit.pk)
    assert _held(deposit) == (None, "")


def test_the_export_tells_the_earlier_category_and_no_name_the_member_may_not_see():
    owner, member = make_person("owner"), make_person("member")
    make_household(owner, member)
    purchase, deposit = _rows(owner)
    own = add_category(owner, "Synthetic pay category")
    _give(owner, deposit, own, "by hand")

    def exported(person=owner):
        rows = {row["id"]: row for row in collect_export_tables(person)["transactions"]}
        return tuple(rows[deposit.pk][f"category_{part}_before_refund_link"] for part in ("id", "name", "source"))

    assert exported() == (None, "", None)
    link_refund(owner, deposit.pk, purchase.pk)
    assert exported() == (own.pk, "Synthetic pay category", "manual")
    leave_household(owner)
    assert exported() == (own.pk, "", "manual")
    _forget_the_link(deposit)
    assert exported() == (None, "", None)


# Members who can't see everything.

def _names_told(person, txn):
    history = TransactionCorrectionHistory.objects.visible_to(person).filter(transaction=txn)
    return {text for row in history.values_list("previous_description", "new_description") for text in row}


def test_a_member_who_cant_see_the_other_leg_may_unlink_and_learns_nothing_of_the_pair(world):
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    assign_category(owner, purchase.pk, _named(owner, "Groceries").pk)
    own = _give(owner, deposit, world["income"], "by a rule")
    link_refund(member, deposit.pk, purchase.pk)
    pair = _mark_as_transfer(owner, deposit, world["private"])
    for action in (confirm_transfer_pair, undo_transfer_pair):
        with pytest.raises(PermissionDenied):
            action(member, pair.pk)

    unlink_refund(member, deposit.pk)
    assert _held(deposit) == own
    told = _names_told(member, deposit)
    undo_transfer_pair(owner, pair.pk)

    assert _held(deposit) == own
    assert _names_told(member, deposit) == told


def test_a_member_who_cant_see_the_refund_can_do_nothing_and_reads_nothing(world):
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    deposit = world["txn"](world["private"], 50_000, "Synthetic pay")
    assign_category(owner, purchase.pk, _named(owner, "Groceries").pk)
    own = _give(owner, deposit, world["income"], "by hand")
    link_refund(owner, deposit.pk, purchase.pk)
    pair = _mark_as_transfer(owner, deposit)
    for action, target in ((unlink_refund, deposit), (confirm_transfer_pair, pair), (undo_transfer_pair, pair)):
        with pytest.raises(PermissionDenied):
            action(member, target.pk)
    assert _held(deposit) == ("Groceries", "inherited")

    unlink_refund(owner, deposit.pk)
    undo_transfer_pair(owner, pair.pk)

    assert _held(deposit) == own
    assert _names_told(member, deposit) == set()


def test_a_member_who_cant_see_the_purchase_still_cant_unlink(world):
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["private"], -52_000, "Synthetic store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    link_refund(owner, deposit.pk, purchase.pk)
    with pytest.raises(ValidationError):
        unlink_refund(member, deposit.pk)
    assert RefundLink.objects.exists()
