"""Unlinking a refund together with pairs that come back, reversed rules and bulk undo (#1067, #1071, #1075, #1076).

A refund may be a leg of a marked pair that is un-paired and paired again, by the
app or by a member, before the refund is unlinked and the pair undone. The
category it copied from its purchase must stay gone then, and one chosen for the
refund itself must come back. Un-pairing changes no category (#1096). All rows
are synthetic.
"""

from datetime import date
from itertools import permutations

import pytest
from django.core.exceptions import ValidationError

from finance.bulk_edit_services import ACTION_CATEGORY, ACTION_UNMARK_UNTRACKED, apply_bulk_edit, undo_bulk_edit
from finance.category_services import assign_category, rename_category
from finance.models import (
    CategoryRule,
    DeletedRefundLink,
    RefundLink,
    RefundLinkDrop,
    Transaction,
    TransferPair,
)
from finance.refund_links import link_refund
from finance.refund_unlink import unlink_refund
from finance.rule_services import apply_rule, reverse_application, save_category_rule, set_rule_enabled
from finance.splits import split_transaction
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs, restore_transfer_pair, undo_transfer_pair
from tests import test_untracked_transfers as untracked
from tests.test_refund_totals import _totals
from tests.test_refund_unlink import _client, _linked, _mark_as_transfer, _named, _unlink_then_undo_the_pair
from tests.test_transaction_splits import make_transaction
from tests.test_transfer_decisions import _arrives, _bare_world
from tests.test_transfer_pair_guesses import RentWorld, _assert_settled, _between, _fix, _legs, _marked, _row, _typo
from tests.test_transfer_pair_returns import World

pytestmark = pytest.mark.django_db
world = untracked.world

UNDONE, CONFIRMED = TransferPair.Status.UNDONE, TransferPair.Status.CONFIRMED


def _edit_amount(person, row, amount):
    response = _client(person).post(f"/transactions/{row.pk}/edit/", {
        "transaction_date": row.transaction_date.isoformat(), "description": row.description, "amount": amount,
    })
    assert response.status_code == 302


def _app_un_pairs(owner, pair, deposit):
    counterpart = pair.leg_b if pair.leg_a_id == deposit.pk else pair.leg_a
    _edit_amount(owner, counterpart, "-5000.00")
    pair.refresh_from_db()
    assert (pair.status, pair.undone_at) == (UNDONE, None)
    return counterpart


def _round_trip(owner, pair, deposit, by="app"):
    """Un-pair the marked pair and pair it again: a typo and its correction, or a member's Undo and Restore."""
    if by == "app":
        counterpart = _app_un_pairs(owner, pair, deposit)
        _edit_amount(owner, counterpart, f"-{deposit.amount_minor / 100:.2f}")
    else:
        undo_transfer_pair(owner, pair.pk)
        pair.refresh_from_db()
        assert pair.status == UNDONE
        restore_transfer_pair(owner, pair.pk)
    pair.refresh_from_db()
    assert pair.status == CONFIRMED


def _held(row):
    row = Transaction.objects.select_related("category").get(pk=row.pk)
    return row.category and row.category.name, row.category_source


TRIPS = pytest.mark.parametrize("trip", ["before", "after", "both"])
BY = pytest.mark.parametrize("by", ["app", "member"])


# 1. Marked, un-paired and paired again; then the unlink; then the undo ------


@BY
@TRIPS
@pytest.mark.parametrize("changed", ["nothing", "purchase", "purchase renamed", "purchase split"])
def test_the_copied_category_stays_gone_after_the_pair_came_back(changed, trip, by):
    owner, purchase, deposit = _linked()
    pair = _mark_as_transfer(owner, deposit)
    if trip != "after":
        _round_trip(owner, pair, deposit, by)
    if changed == "purchase split":
        split_transaction(owner, purchase.pk, [
            (_named(owner, "Dining").pk, -50_000), (_named(owner, "Shopping").pk, -2_000),
        ], refund_assignments={deposit.pk: 0})
    elif "purchase" in changed:
        assign_category(owner, purchase.pk, _named(owner, "Dining").pk)
    if "renamed" in changed:
        rename_category(owner, _named(owner, "Groceries").pk, "Synthetic food")
    if trip != "before":
        _round_trip(owner, pair, deposit, by)

    assert _unlink_then_undo_the_pair(owner, deposit, pair) == (None, "")
    assert _totals(owner)[0] == 50_000


@BY
@TRIPS
@pytest.mark.parametrize("purchase_moves_to", [None, "Dining", "Income"])
def test_a_category_chosen_before_the_mark_comes_back_after_the_pair_came_back(purchase_moves_to, trip, by):
    owner, purchase, deposit = _linked()
    assign_category(owner, deposit.pk, _named(owner, "Income").pk)
    pair = _mark_as_transfer(owner, deposit)
    if trip != "after":
        _round_trip(owner, pair, deposit, by)
    if purchase_moves_to:
        assign_category(owner, purchase.pk, _named(owner, purchase_moves_to).pk)
    if trip != "before":
        _round_trip(owner, pair, deposit, by)

    assert _unlink_then_undo_the_pair(owner, deposit, pair) == ("Income", "manual")


@BY
@TRIPS
@pytest.mark.parametrize("purchase_moves", [False, True])
def test_a_category_chosen_while_the_pair_was_marked(purchase_moves, trip, by):
    owner, purchase, deposit = _linked()
    pair = _mark_as_transfer(owner, deposit)
    if trip != "after":
        _round_trip(owner, pair, deposit, by)
    if purchase_moves:
        assign_category(owner, purchase.pk, _named(owner, "Dining").pk)
    assign_category(owner, deposit.pk, _named(owner, "Income").pk)
    if trip != "before":
        _round_trip(owner, pair, deposit, by)

    # Newer wins, whoever un-pairs the rows (#1096).
    assert _held(deposit) == ("Income", "manual")
    assert _unlink_then_undo_the_pair(owner, deposit, pair) == ("Income", "manual")


@pytest.mark.parametrize("chosen", [False, True])
def test_an_unlink_while_the_app_has_the_pair_un_paired(chosen):
    owner, _purchase, deposit = _linked()
    if chosen:
        assign_category(owner, deposit.pk, _named(owner, "Income").pk)
    pair = _mark_as_transfer(owner, deposit)
    counterpart = _app_un_pairs(owner, pair, deposit)
    unlink_refund(owner, deposit.pk)
    _edit_amount(owner, counterpart, "-500.00")
    pair.refresh_from_db()
    assert pair.status == CONFIRMED
    undo_transfer_pair(owner, pair.pk)

    assert _held(deposit) == (("Income", "manual") if chosen else (None, ""))


@BY
@pytest.mark.parametrize("trip", [None, "before the link", "after the link"])
def test_a_category_from_before_a_later_link_comes_back(world, trip, by):
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    for row in (purchase, deposit):
        assign_category(owner, row.pk, world["income"].pk)
    pair = _mark_as_transfer(owner, deposit, world["private"])
    if trip == "before the link":
        _round_trip(owner, pair, deposit, by)
    link_refund(member, deposit.pk, purchase.pk)
    if trip == "after the link":
        _round_trip(owner, pair, deposit, by)
    unlink_refund(member, deposit.pk)
    undo_transfer_pair(owner, pair.pk)

    assert _held(deposit) == ("Income", "manual")


# 2. The same after a rule was reversed --------------------------------------


def _apply_rule(owner, words, category=None):
    rule = save_category_rule(
        owner, owner_kind="personal", description_contains=words, account_id=None,
        min_amount_minor=None, max_amount_minor=None, priority=0,
        category_id=None if category is None else _named(owner, category).pk,
        **({} if category else {"action": CategoryRule.Action.UNTRACKED_TRANSFER}),
    )
    application, _skipped = apply_rule(owner, rule.pk)
    assert application is not None
    set_rule_enabled(owner, rule.pk, False)
    return application


@pytest.mark.parametrize("chosen", [False, True])
@pytest.mark.parametrize("marked", ["purchase", "refund"])
def test_after_a_rules_mark_was_reversed(marked, chosen):
    owner, purchase, deposit = _linked()
    if marked == "refund":
        unlink_refund(owner, deposit.pk)
    application = _apply_rule(owner, "synthetic store" if marked == "purchase" else "synthetic pay")
    assert not RefundLink.objects.exists()
    reverse_application(owner, application.pk)
    assert not Transaction.objects.filter(untracked_transfer=True).exists()
    link_refund(owner, deposit.pk, purchase.pk)
    if chosen:
        assign_category(owner, deposit.pk, _named(owner, "Income").pk)
    pair = _mark_as_transfer(owner, deposit)
    _round_trip(owner, pair, deposit)

    expected = ("Income", "manual") if chosen else (None, "")
    assert _unlink_then_undo_the_pair(owner, deposit, pair) == expected
    assert _totals(owner)[0] == 50_000


def test_after_a_rules_mark_was_reversed_on_the_row_simplefin_put_in_place_of_the_marked_one():
    from tests import test_rule_mark_after_retirement as retirement
    from tests.properties.strategies import Row

    pay = Row(date(2026, 10, 5), 50_000, "SYN BROKERAGE MOVE", "", "SYN-00001")
    marked = retirement.World(pay)
    marked.sync(("move", pay))
    deposit, owner = marked.live(), marked.owner
    assert deposit.untracked_transfer and deposit.pk != marked.application.entries.get().transaction_id
    reverse_application(owner, marked.application.pk)
    purchase = make_transaction(owner, marked.account, transaction_date=date(2026, 10, 2), amount_minor=-52_000)
    assign_category(owner, purchase.pk, _named(owner, "Groceries").pk)
    link_refund(owner, deposit.pk, purchase.pk)
    pair = _mark_as_transfer(owner, deposit)
    _round_trip(owner, pair, deposit)

    assert _unlink_then_undo_the_pair(owner, deposit, pair) == (None, "")


@pytest.mark.parametrize("when", ["before the mark", "while marked", "while un-paired", "after it came back"])
def test_after_the_rule_that_gave_the_purchase_its_category_was_reversed(when):
    owner, purchase, deposit = _linked(category=None)
    application = _apply_rule(owner, "synthetic store", "Groceries")
    assert _held(deposit)[0] == "Groceries"
    if when == "before the mark":
        reverse_application(owner, application.pk)
    pair = _mark_as_transfer(owner, deposit)
    if when == "while marked":
        reverse_application(owner, application.pk)
    counterpart = _app_un_pairs(owner, pair, deposit)
    if when == "while un-paired":
        reverse_application(owner, application.pk)
    _edit_amount(owner, counterpart, "-500.00")
    pair.refresh_from_db()
    assert pair.status == CONFIRMED
    if when == "after it came back":
        reverse_application(owner, application.pk)

    assert _held(purchase)[0] is None
    assert _unlink_then_undo_the_pair(owner, deposit, pair) == (None, "")


# 3. Undoing a bulk edit whose rule was reversed, together with an unlink ----


def _bulk(owner, row, action, **kwargs):
    _preview, undo = apply_bulk_edit(
        owner, matching=Transaction.objects.none(), transaction_ids=[row.pk], action=action, **kwargs,
    )
    return undo


@pytest.mark.parametrize("trip", [False, True])
@pytest.mark.parametrize("marked", ["before the bulk edit", "after the bulk edit"])
@pytest.mark.parametrize("order", list(permutations(("bulk undo", "unlink", "pair undo"))), ids="-".join)
def test_a_bulk_category_undone_with_an_unlink_in_any_order(order, marked, trip):
    owner, purchase, deposit = _linked(category=None)
    application = _apply_rule(owner, "synthetic store", "Groceries")
    pair = _mark_as_transfer(owner, deposit) if marked == "before the bulk edit" else None
    undo = _bulk(owner, purchase, ACTION_CATEGORY, category_id=_named(owner, "Dining").pk)
    pair = pair or _mark_as_transfer(owner, deposit)
    assert _held(deposit) == ("Dining", "inherited")
    reverse_application(owner, application.pk)
    if trip:
        _round_trip(owner, pair, deposit)
    for step in order:
        if step == "bulk undo":
            # Never refused: the refund kept following its purchase, as un-pairing changed no category (#1096).
            undo_bulk_edit(owner, undo.pk)
        elif step == "unlink":
            unlink_refund(owner, deposit.pk)
        else:
            undo_transfer_pair(owner, pair.pk)

    assert _held(purchase) == (None, "")
    assert _held(deposit) == (None, "")
    # The counterpart of the undone pair counts as spending again.
    assert _totals(owner) == (50_000, 102_000)


@pytest.mark.parametrize("bulk_on", ["purchase", "refund"])
def test_a_bulk_unmark_undone_after_the_rule_was_reversed_and_a_refund_unlinked(bulk_on):
    owner, purchase, deposit = _linked()
    unlink_refund(owner, deposit.pk)
    row, words = (purchase, "synthetic store") if bulk_on == "purchase" else (deposit, "synthetic pay")
    application = _apply_rule(owner, words)
    undo = _bulk(owner, row, ACTION_UNMARK_UNTRACKED)
    link_refund(owner, deposit.pk, purchase.pk)
    reverse_application(owner, application.pk)
    unlink_refund(owner, deposit.pk)
    if bulk_on == "purchase":
        undo_bulk_edit(owner, undo.pk)
    else:
        # The link and the unlink changed the row since.
        with pytest.raises(ValidationError):
            undo_bulk_edit(owner, undo.pk)

    assert not Transaction.objects.filter(untracked_transfer=True).exists()
    assert not RefundLink.objects.exists()
    assert _held(deposit) == (None, "")
    assert _totals(owner) == (50_000, 52_000)


# 4. A pair that gives way to another one and comes back (docs/requirements.md, "Which transfer pair holds a row") ---


def _confirmed_pair_that_waits(chosen):
    """The refund's confirmed pair waits while its other row is mistyped; the app pairs the refund with a rent cheque."""
    world = RentWorld()
    undo_transfer_pair(world.owner, world.pair.pk)
    purchase = _wrongly_linked(world, world.into, chosen)
    restore_transfer_pair(world.owner, world.pair.pk)
    return world, purchase, world.into, world.out, _legs(world.out, world.into), _legs(world.into, world.rent)


def _app_pair_that_gives_way(chosen):
    """The app's pair d-e gives way to its older a-d while the row a was confirmed with is mistyped."""
    world = _bare_world()
    a, b = _arrives(world, "a", -50000), _arrives(world, "b", 50000)
    confirm_transfer_pair(world.owner, _between(a, b).pk)
    _typo(world, b)
    d = _row(world, "d", date(2026, 1, 5), 50000, "Synthetic online transfer")
    purchase = _wrongly_linked(world, d, chosen)
    refresh_transfer_pairs(world.owner, transaction_ids=[d.pk])
    _typo(world, a, times=7)
    e = _arrives(world, "e", -50000)
    _fix(world, b)
    _fix(world, a, times=7)
    return world, purchase, d, b, _legs(d, e), _legs(a, d)


def _wrongly_linked(world, refund, chosen):
    purchase = make_transaction(world.owner, world.checking, amount_minor=-52_000, description="SYN STORE")
    assign_category(world.owner, purchase.pk, _named(world.owner, "Groceries").pk)
    income = _named(world.owner, "Income").pk
    if chosen == "before the link":
        assign_category(world.owner, refund.pk, income)
    link_refund(world.owner, refund.pk, purchase.pk)
    if chosen == "while linked":
        assign_category(world.owner, refund.pk, income)
    return purchase


@pytest.mark.parametrize("build", [_confirmed_pair_that_waits, _app_pair_that_gives_way])
@pytest.mark.parametrize("chosen", [None, "before the link", "while linked"])
@pytest.mark.parametrize("unlinked", ["before the typo", "while it waits", "after it came back"])
@pytest.mark.parametrize("purchase_moves", [None, "before the typo", "while it waits", "after it came back"])
def test_a_refund_whose_pair_gives_way_and_comes_back(build, chosen, unlinked, purchase_moves):
    world, purchase, refund, mistyped, pair, instead = build(chosen)
    marked = _marked()
    assert pair in marked

    def at(moment):
        if purchase_moves == moment:
            assign_category(world.owner, purchase.pk, _named(world.owner, "Dining").pk)
        if unlinked == moment:
            unlink_refund(world.owner, refund.pk)

    at("before the typo")
    _typo(world, mistyped)
    assert instead in _marked() and pair not in _marked()
    at("while it waits")
    _fix(world, mistyped)
    assert _marked() == marked
    at("after it came back")
    _assert_settled(world)

    own = (None, "") if chosen is None else ("Income", "manual")
    assert _held(refund) == own
    before = world.totals()[0]
    undo_transfer_pair(world.owner, next(p.pk for p in TransferPair.objects.all() if {p.leg_a_id, p.leg_b_id} == pair))
    assert _held(refund) == own
    assert world.totals()[0] == before + 50_000
    assert not RefundLink.objects.exists() and not DeletedRefundLink.objects.exists()


@pytest.mark.parametrize("who", ["owner", "member"])
@pytest.mark.parametrize("unlinked", ["while marked", "while it waits", "after it came back"])
def test_a_refund_whose_purchases_pair_waits_and_comes_back(unlinked, who):
    """The pair drops the link for the owner, who sees both its rows, and leaves the member's."""
    world = World(wording=False)
    shared = untracked.make_account(
        world.owner, name="Synthetic Joint", scope="household", household=world.household, share_mode="co_owned",
    )
    Transaction.objects.filter(pk=world.out.pk).update(account=shared)
    refund = make_transaction(world.owner, shared, amount_minor=5_000, description="SYN RETURN")
    assign_category(world.owner, world.out.pk, _named(world.owner, "Groceries").pk)
    assign_category(world.owner, refund.pk, _named(world.owner, "Income").pk)
    link_refund(world.member, refund.pk, world.out.pk)
    refresh_transfer_pairs(world.owner)
    confirm_transfer_pair(world.owner, world.pair.pk)
    assert RefundLinkDrop.objects.count() == 1
    person = {"owner": world.owner, "member": world.member}[who]

    def at(moment):
        if unlinked == moment:
            if who == "owner" and moment != "while it waits":
                with pytest.raises(ValidationError):
                    unlink_refund(person, refund.pk)  # The link does not count for the owner now.
                unlink_refund(world.member, refund.pk)
            else:
                unlink_refund(person, refund.pk)

    at("while marked")
    _typo(world, world.into)
    assert not RefundLinkDrop.objects.exists()
    at("while it waits")
    _fix(world, world.into)
    assert _marked() == {_legs(world.out, world.into)}
    at("after it came back")
    _assert_settled(world)
    undo_transfer_pair(world.owner, world.pair.pk)

    assert _held(refund) == ("Income", "manual")
    assert _held(world.out) == ("Groceries", "manual")
    for left in (RefundLink, RefundLinkDrop, DeletedRefundLink):
        assert not left.objects.exists()
