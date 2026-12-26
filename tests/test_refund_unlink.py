"""A member can undo a refund link, and the row then counts as if it had never been linked (#1071).

Everybody who may link a refund may unlink it, and nobody else. The three
messages that ask for an unlink lead to the place where the button is.
"""

import re
from contextvars import Context
from datetime import date
from io import StringIO

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance import recurring_services, refund_links
from finance.ai.tools import default_tools
from finance.bulk_edit_services import ACTION_MARK_UNTRACKED, apply_bulk_edit, undo_bulk_edit
from finance.cash_flow import income_by_category_report
from finance.category_services import assign_category, rename_category
from finance.export import collect_export_tables
from finance.lifecycle_services import share_account
from finance.models import (
    Account,
    AiProposal,
    AuditEvent,
    DeletedRefundLink,
    RecurringSeries,
    RefundLink,
    RefundLinkDrop,
    Transaction,
    TransactionCorrectionHistory,
    TransferPair,
)
from finance.monthly_review import has_changed_refund_links, review_for_viewer
from finance.recurring_services import confirm_recurring_series, refresh_recurring_series
from finance.refund_links import REFUND_NOT_LINKED, link_refund, unlink_refund
from finance.rule_services import apply_rule, save_category_rule
from finance.splits import SPLIT_REFUND_ERROR, assign_split_part_category, split_transaction, unsplit_transaction
from finance.transaction_services import REFUND_AMOUNT_ERROR
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs, undo_transfer_pair
from finance.untracked_transfers import LINKED_REFUND_REFUSED, mark_untracked_transfer
from tests import test_untracked_transfers as untracked
from tests.lock_races import race_two_transactions
from tests.test_budgets import add_budget
from tests.test_chat import add_txn, checking
from tests.test_chat import harness as harness_fixture  # noqa: F401 - registers the harness fixture
from tests.test_chat_proposals import _category, _propose, _setup
from tests.test_recurring import add_monthly_charges
from tests.test_refund_totals import _link_history, _private_refund_of_bobs_pair, _totals
from tests.test_transaction_splits import make_account, make_household, make_person, make_transaction
from tests.test_untracked_transfers import MONTH, TODAY

# The owner and a member share a household checking account (fixture from #642's tests).
world = untracked.world


def _client(person):
    client = Client()
    client.force_login(person.user)
    return client


def _page(person, txn):
    response = _client(person).get(reverse("transaction-edit", args=[txn.pk]))
    assert response.status_code == 200
    return response.content.decode()


def _post_unlink(person, refund):
    return _client(person).post(reverse("transaction-unlink-refund", args=[refund.pk]))


def _has_button(page):
    return re.search(r"<button[^>]*>\s*Unlink", page) is not None


def _linked(owner=None, *, category="Groceries"):
    """An owner's 520.00 purchase with a wrongly linked 500.00 deposit."""
    owner = owner or make_person("owner")
    household = make_household(owner)
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-52_000, description="Synthetic store")
    deposit = make_transaction(owner, account, amount_minor=50_000, description="Synthetic pay")
    if category:
        assign_category(owner, purchase.pk, household.categories.get(name=category).pk)
    link_refund(owner, deposit.pk, purchase.pk)
    return owner, purchase, deposit


def _two_categories(owner):
    categories = owner.memberships.get().household.categories
    return [categories.get(name=name).pk for name in ("Groceries", "Dining")]


@pytest.mark.django_db
def test_a_linked_refund_can_be_unlinked_on_its_page():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    purchase = make_transaction(owner, checking, amount_minor=-52000, description="Synthetic store")
    deposit = make_transaction(owner, checking, amount_minor=50000, description="Synthetic pay")
    link_refund(owner, deposit.pk, purchase.pk)
    client = Client()
    client.force_login(owner.user)
    page = client.get(reverse("transaction-edit", args=[deposit.pk])).content.decode()
    assert re.search(r"<button[^>]*>\s*Unlink", page)


@pytest.mark.django_db
def test_the_button_unlinks_and_the_page_offers_to_link_again():
    owner, purchase, deposit = _linked()
    assert _totals(owner) == (0, 2_000)
    assert not _has_button(_page(owner, purchase))

    client = _client(owner)
    response = client.post(reverse("transaction-unlink-refund", args=[deposit.pk]), follow=True)

    page = response.content.decode()
    assert response.redirect_chain == [(reverse("transaction-edit", args=[deposit.pk]), 302)]
    assert "Refund unlinked." in page
    assert not _has_button(page) and "Link a refund" in page
    assert not RefundLink.objects.exists()
    assert _totals(owner) == (50_000, 52_000)


def _reports(world, budget):
    """Every report, both exports and the chat tools, for both members."""
    tools = {tool.name: tool for tool in default_tools()}
    dates = {"date_from": MONTH[0].isoformat(), "date_to": MONTH[1].isoformat()}
    seen = {}
    for name in ("owner", "member"):
        person = world[name]
        seen[name] = {
            **untracked._views(person, budget),
            "export": collect_export_tables(person)["transactions"],
            "chat": [tools[tool].handler(person, dates).text for tool in ("cash_flow_totals", "spending_by_category")],
        }
    return seen


@pytest.mark.django_db
@pytest.mark.parametrize("who", ["owner", "member"])
def test_after_an_unlink_every_report_export_and_chat_answer_is_as_before_the_link(world, who):
    owner, shared, txn = world["owner"], world["shared"], world["txn"]
    purchase = txn(shared, -52_000, "SYNTHETIC STORE")
    deposit = txn(shared, 50_000, "SYNTHETIC PAY")
    kept = txn(shared, 700, "SYNTHETIC STORE RETURN")
    assign_category(owner, purchase.pk, world["shopping"].pk)
    link_refund(owner, kept.pk, purchase.pk)
    budget = add_budget(owner, category=world["shopping"], month=MONTH[0])
    before = _reports(world, budget)

    link_refund(owner, deposit.pk, purchase.pk)
    linked = _reports(world, budget)
    for name in ("owner", "member"):
        assert linked[name]["totals"] != before[name]["totals"]
    unlink_refund(world[who], deposit.pk)

    assert _reports(world, budget) == before
    # The purchase's other refund stays linked and keeps its category.
    assert list(RefundLink.objects.values_list("refund_id", "original_id")) == [(kept.pk, purchase.pk)]
    assert Transaction.objects.get(pk=kept.pk).category_id == world["shopping"].pk


@pytest.mark.django_db
def test_an_unlink_is_in_the_history_and_audit_trail_and_flags_the_months_review(world):
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "SYNTHETIC STORE")
    deposit = world["txn"](world["shared"], 50_000, "SYNTHETIC PAY")
    link_refund(owner, deposit.pk, purchase.pk)
    reviews = {person: review_for_viewer(person, MONTH[0], today=TODAY) for person in (owner, member)}
    events = set(AuditEvent.objects.values_list("pk", flat=True))

    unlink_refund(member, deposit.pk)

    entry = TransactionCorrectionHistory.objects.filter(transaction=deposit, field_name="refund_link").latest("pk")
    assert (entry.actor, entry.previous_description, entry.new_description) == (member, "linked", "unlinked")
    assert (entry.only_for_id, entry.refund_original_id) == (None, None)
    assert "Refund link: linked → unlinked" in _page(owner, deposit)
    event = AuditEvent.objects.exclude(pk__in=events).get(changed_fields=["refund"])
    assert (event.actor, event.target_id, event.metadata) == (member, deposit.pk, {"history_id": entry.pk})
    for person, review in reviews.items():
        assert has_changed_refund_links(person, review)


@pytest.mark.django_db
def test_the_unlinked_row_can_be_split():
    owner, _purchase, deposit = _linked()
    unlink_refund(owner, deposit.pk)
    categories = _two_categories(owner)
    split_transaction(owner, deposit.pk, [(categories[0], 30_000), (categories[1], 20_000)])
    assert deposit.splits.count() == 2


@pytest.mark.django_db
def test_the_unlinked_row_can_be_marked_as_an_untracked_transfer():
    owner, _purchase, deposit = _linked()
    unlink_refund(owner, deposit.pk)
    mark_untracked_transfer(owner, deposit.pk)
    assert _totals(owner) == (0, 52_000)


@pytest.mark.django_db
def test_the_unlinked_row_can_be_linked_to_another_purchase():
    owner, purchase, deposit = _linked()
    other = make_transaction(owner, purchase.account, amount_minor=-60_000, description="Synthetic other store")
    unlink_refund(owner, deposit.pk)
    link_refund(owner, deposit.pk, other.pk)
    assert RefundLink.objects.get().original_id == other.pk
    assert _totals(owner) == (0, 62_000)
    assert _link_history(deposit) == [("unlinked", "linked"), ("linked", "unlinked"), ("unlinked", "linked")]


@pytest.mark.django_db
def test_the_unlinked_rows_amount_can_change_sign():
    owner, _purchase, deposit = _linked()
    unlink_refund(owner, deposit.pk)
    response = _client(owner).post(reverse("transaction-edit", args=[deposit.pk]), {
        "transaction_date": "2026-01-02", "description": "Synthetic pay", "amount": "-500.00",
    })
    assert response.status_code == 302
    assert Transaction.objects.get(pk=deposit.pk).amount_minor == -50_000


# A link that a transfer mark deletes leaves its refund neutral (#620). A member's unlink must not.

@pytest.mark.django_db
@pytest.mark.parametrize("mark_kind", ["untracked", "pair"])
def test_marking_the_purchase_later_leaves_the_unlinked_row_counted(mark_kind):
    owner, purchase, deposit = _linked()
    unlink_refund(owner, deposit.pk)
    if mark_kind == "untracked":
        mark_untracked_transfer(owner, purchase.pk)
    else:
        savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
        make_transaction(owner, savings, amount_minor=52_000, description="Synthetic counterpart")
        refresh_transfer_pairs(owner)
        confirm_transfer_pair(owner, TransferPair.objects.get().pk)

    assert _totals(owner) == (50_000, 0)
    call_command("repair_refund_links", stdout=StringIO())
    assert _totals(owner) == (50_000, 0)
    assert not DeletedRefundLink.objects.exists()


@pytest.mark.django_db
def test_undoing_an_older_bulk_mark_does_not_bring_back_an_unlinked_refund():
    owner, purchase, deposit = _linked(category=None)
    _preview, undo = apply_bulk_edit(
        owner, matching=Transaction.objects.none(), transaction_ids=[purchase.pk], action=ACTION_MARK_UNTRACKED,
    )
    other = make_transaction(owner, purchase.account, amount_minor=-60_000, description="Synthetic other store")
    link_refund(owner, deposit.pk, other.pk)
    unlink_refund(owner, deposit.pk)

    undo_bulk_edit(owner, undo.pk)

    assert not RefundLink.objects.exists()
    assert _totals(owner) == (50_000, 112_000)


@pytest.mark.django_db
def test_the_category_copied_from_the_purchase_goes_and_a_rule_can_set_one_again():
    owner, _purchase, deposit = _linked()
    deposit.refresh_from_db()
    assert (deposit.category.name, deposit.category_source) == ("Groceries", "inherited")

    unlink_refund(owner, deposit.pk)

    deposit.refresh_from_db()
    assert (deposit.category_id, deposit.category_source) == (None, "")
    income = owner.memberships.get().household.categories.get(name="Income")
    rule = save_category_rule(
        owner, owner_kind="personal", description_contains="synthetic pay", account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=income.pk, priority=0,
    )
    apply_rule(owner, rule.pk)
    deposit.refresh_from_db()
    assert deposit.category_id == income.pk


@pytest.mark.django_db
def test_a_category_from_before_the_link_comes_back_with_the_totals():
    owner = make_person("owner")
    household = make_household(owner)
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-52_000)
    deposit = make_transaction(owner, account, amount_minor=50_000)
    assign_category(owner, deposit.pk, household.categories.get(name="Income").pk)
    link_refund(owner, deposit.pk, purchase.pk)
    unlink_refund(owner, deposit.pk)
    assert _totals(owner) == (50_000, 52_000)
    deposit.refresh_from_db()
    assert (deposit.category.name, deposit.category_source) == ("Income", "manual")


@pytest.mark.django_db
def test_a_category_set_by_hand_after_the_link_stays():
    owner, _purchase, deposit = _linked()
    income = owner.memberships.get().household.categories.get(name="Income")
    assign_category(owner, deposit.pk, income.pk)
    unlink_refund(owner, deposit.pk)
    deposit.refresh_from_db()
    assert (deposit.category_id, deposit.category_source) == (income.pk, "manual")


# Undoing a marked pair changes no category (#1096), so the refund keeps what it has after the unlink.

def _mark_as_transfer(owner, deposit, savings=None):
    savings = savings or make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    make_transaction(
        owner, savings, transaction_date=deposit.transaction_date, amount_minor=-deposit.amount_minor,
        description="Synthetic counterpart",
    )
    refresh_transfer_pairs(owner)
    pair = TransferPair.objects.get()
    confirm_transfer_pair(owner, pair.pk)
    return pair


def _named(owner, name):
    return owner.memberships.get().household.categories.get(name=name)


def _unlink_then_undo_the_pair(owner, deposit, pair):
    """The deposit's category and source, and income by category, after the unlink and the pair's undo."""
    unlink_refund(owner, deposit.pk)
    undo_transfer_pair(owner, pair.pk)
    deposit = Transaction.objects.select_related("category").get(pk=deposit.pk)
    report = income_by_category_report(owner, date_from=date(2020, 1, 1), date_to=date(2030, 1, 1))
    assert [row.name for row in report.rows if row.income_minor == deposit.amount_minor] == [
        deposit.category.name if deposit.category else "Uncategorized"
    ]
    return deposit.category and deposit.category.name, deposit.category_source


@pytest.mark.django_db
@pytest.mark.parametrize(("changed", "expected"), [
    ("nothing", (None, "")),
    ("purchase", (None, "")),
    ("purchase, and the copied category is renamed", (None, "")),
    ("purchase split", (None, "")),
    ("refund by hand", ("Income", "manual")),
    ("purchase and then refund by hand", ("Income", "manual")),
])
def test_undoing_a_transfer_pair_does_not_bring_back_the_copied_category(changed, expected):
    owner, purchase, deposit = _linked()  # The deposit copies Groceries.
    pair = _mark_as_transfer(owner, deposit)
    if changed == "purchase split":
        split_transaction(owner, purchase.pk, [
            (_named(owner, "Dining").pk, -50_000), (_named(owner, "Shopping").pk, -2_000),
        ], refund_assignments={deposit.pk: 0})
    elif "purchase" in changed:
        assign_category(owner, purchase.pk, _named(owner, "Dining").pk)
    if "renamed" in changed:
        rename_category(owner, _named(owner, "Groceries").pk, "Synthetic food")
    if "by hand" in changed:
        assign_category(owner, deposit.pk, _named(owner, "Income").pk)

    assert _unlink_then_undo_the_pair(owner, deposit, pair) == expected


@pytest.mark.django_db
def test_undoing_a_transfer_pair_does_not_bring_back_a_category_a_rule_gave_the_purchase():
    owner, purchase, deposit = _linked(category=None)
    rule = save_category_rule(
        owner, owner_kind="personal", description_contains="synthetic store", account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=_named(owner, "Groceries").pk, priority=0,
    )
    apply_rule(owner, rule.pk)
    deposit.refresh_from_db()
    assert deposit.category.name == "Groceries"
    pair = _mark_as_transfer(owner, deposit)
    assign_category(owner, purchase.pk, _named(owner, "Dining").pk)

    assert _unlink_then_undo_the_pair(owner, deposit, pair) == (None, "")


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["another part", "the refund's part", "unsplit"])
def test_undoing_a_transfer_pair_does_not_bring_back_the_category_of_a_split_part(change):
    owner, purchase, deposit = _linked(category=None)
    unlink_refund(owner, deposit.pk)
    split_transaction(owner, purchase.pk, [
        (_named(owner, "Groceries").pk, -50_000), (_named(owner, "Shopping").pk, -2_000),
    ])
    linked_part, other_part = purchase.splits.order_by("position")
    link_refund(owner, deposit.pk, purchase.pk, linked_part.pk)
    pair = _mark_as_transfer(owner, deposit)
    dining = _named(owner, "Dining").pk
    if change == "unsplit":
        unsplit_transaction(owner, purchase.pk, dining)
    else:
        assign_split_part_category(owner, (other_part if change == "another part" else linked_part).pk, dining)

    assert _unlink_then_undo_the_pair(owner, deposit, pair) == (None, "")


@pytest.mark.django_db
@pytest.mark.parametrize("purchase_moves_to", [None, "Dining", "Income"])
def test_a_category_chosen_before_the_mark_stays_unless_the_purchase_replaced_it(purchase_moves_to):
    owner, purchase, deposit = _linked()
    assign_category(owner, deposit.pk, _named(owner, "Income").pk)
    pair = _mark_as_transfer(owner, deposit)
    if purchase_moves_to:
        assign_category(owner, purchase.pk, _named(owner, purchase_moves_to).pk)
        deposit.refresh_from_db()
        assert (deposit.category.name, deposit.category_source) == (purchase_moves_to, "inherited")

    # The newer category is a copy, and the refund had none before the link.
    expected = (None, "") if purchase_moves_to else ("Income", "manual")
    assert _unlink_then_undo_the_pair(owner, deposit, pair) == expected


@pytest.mark.django_db
@pytest.mark.parametrize("purchase_moves", [False, True])
def test_the_purchases_own_category_chosen_by_hand_is_told_from_a_copy(purchase_moves):
    owner, purchase, deposit = _linked()
    for name in ("Income", "Groceries"):
        assign_category(owner, deposit.pk, _named(owner, name).pk)
    pair = _mark_as_transfer(owner, deposit)
    if purchase_moves:
        assign_category(owner, purchase.pk, _named(owner, "Dining").pk)

    expected = (None, "") if purchase_moves else ("Groceries", "manual")
    assert _unlink_then_undo_the_pair(owner, deposit, pair) == expected


@pytest.mark.django_db
def test_undoing_a_transfer_pair_keeps_a_category_from_before_a_later_link(world):
    # The member cannot see the other leg, so for them the marked row is an ordinary one to link.
    owner, member = world["owner"], world["member"]
    purchase = world["txn"](world["shared"], -52_000, "Synthetic store")
    deposit = world["txn"](world["shared"], 50_000, "Synthetic pay")
    for row in (purchase, deposit):
        assign_category(owner, row.pk, world["income"].pk)
    pair = _mark_as_transfer(owner, deposit, world["private"])
    link_refund(member, deposit.pk, purchase.pk)
    unlink_refund(member, deposit.pk)
    deposit.refresh_from_db()
    assert deposit.category_id == world["income"].pk

    undo_transfer_pair(owner, pair.pk)

    deposit.refresh_from_db()
    assert deposit.category_id == world["income"].pk


@pytest.mark.django_db(transaction=True)
def test_an_unlink_checks_the_budget_alerts_once_after_the_commit(monkeypatch):
    from finance import alert_services

    owner, _purchase, deposit = _linked()
    checked = []
    monkeypatch.setattr(alert_services, "after_category_change",
                        lambda ids, previous=None: checked.append((ids, previous, RefundLink.objects.exists())))
    unlink_refund(owner, deposit.pk)
    assert checked == [([deposit.pk], None, False)]


# Who may unlink: everybody who may link, and nobody else.

def _assert_refused(person, refund, error):
    history = TransactionCorrectionHistory.objects.count()
    with pytest.raises(error) as refused:
        unlink_refund(person, refund.pk)
    if error is ValidationError:
        assert refused.value.messages == [REFUND_NOT_LINKED]
    assert RefundLink.objects.filter(refund=refund).exists()
    assert TransactionCorrectionHistory.objects.count() == history


@pytest.mark.django_db
def test_another_household_cannot_unlink_a_refund():
    _owner, _purchase, deposit = _linked()
    stranger = make_person("stranger")
    make_household(stranger, name="Synthetic Other Household")
    _assert_refused(stranger, deposit, PermissionDenied)
    assert _post_unlink(stranger, deposit).status_code == 404
    assert RefundLink.objects.filter(refund=deposit).exists()


@pytest.mark.django_db
def test_a_household_member_cannot_unlink_a_refund_on_a_private_account():
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, scope=Account.Scope.HOUSEHOLD, household=household)
    purchase = make_transaction(alice, joint, amount_minor=-5_000)
    refund = make_transaction(alice, make_account(alice, name="Synthetic Private"), amount_minor=2_000)
    link_refund(alice, refund.pk, purchase.pk)
    _assert_refused(bob, refund, PermissionDenied)
    assert _post_unlink(bob, refund).status_code == 404


@pytest.mark.django_db
def test_a_member_who_cannot_see_the_purchase_cannot_unlink_or_tell_it_from_an_unlinked_row():
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, scope=Account.Scope.HOUSEHOLD, household=household)
    purchase = make_transaction(alice, make_account(alice, name="Synthetic Private"), amount_minor=-5_000,
                                description="SYN-HIDDEN-PURCHASE")
    refund = make_transaction(alice, joint, amount_minor=2_000)
    plain = make_transaction(alice, joint, amount_minor=2_000)
    link_refund(alice, refund.pk, purchase.pk)

    _assert_refused(bob, refund, ValidationError)
    with pytest.raises(ValidationError, match=REFUND_NOT_LINKED):
        unlink_refund(bob, plain.pk)
    page = _page(bob, refund)
    assert not _has_button(page) and "SYN-HIDDEN" not in page
    assert _has_button(_page(alice, refund))


@pytest.mark.django_db
def test_a_member_whose_link_was_dropped_for_them_alone_cannot_unlink_it():
    alice, bob, card, _savings, refund = _private_refund_of_bobs_pair()
    share_account(alice, card.pk, Account.ShareMode.CO_OWNED)
    assert list(RefundLinkDrop.objects.values_list("person_id", flat=True)) == [bob.pk]
    _assert_refused(bob, refund, ValidationError)
    assert not _has_button(_page(bob, refund))

    # Alice's link stands, so she may undo it, and then nothing of it is left for Bob either.
    unlink_refund(alice, refund.pk)
    assert not RefundLinkDrop.objects.exists()
    assert _totals(bob) == (2_000, 0)
    assert _totals(alice) == (2_000, 5_000)


# The three messages that ask for an unlink lead to the button.

def _unlink_links(page):
    start = page.index("data-unlink-first")
    return re.findall(r'href="([^"]+)"', page[start:page.index("</div>", start)])


def _place(refund):
    return f"{reverse('transaction-edit', args=[refund.pk])}#linked-refund"


@pytest.mark.django_db
@pytest.mark.parametrize("message", [SPLIT_REFUND_ERROR, REFUND_AMOUNT_ERROR, LINKED_REFUND_REFUSED])
def test_a_refusal_on_the_refunds_page_links_to_its_unlink_button(message):
    owner, _purchase, deposit = _linked()
    categories = _two_categories(owner)
    # Forms from a page opened before the refund was linked.
    name, data = {
        SPLIT_REFUND_ERROR: ("transaction-split", {
            "part_count": "2", "part_0_category": categories[0], "part_0_amount": "300.00",
            "part_1_category": categories[1], "part_1_amount": "200.00",
        }),
        REFUND_AMOUNT_ERROR: ("transaction-edit", {
            "transaction_date": "2026-01-02", "description": "Synthetic pay", "amount": "-500.00",
        }),
        LINKED_REFUND_REFUSED: ("transaction-untracked-transfer", {"action": "mark"}),
    }[message]
    response = _client(owner).post(reverse(name, args=[deposit.pk]), data)

    page = response.content.decode()
    assert response.status_code == 200
    assert response.context["unlink_first"] == message
    assert _unlink_links(page) == [_place(deposit)]
    assert 'id="linked-refund"' in page and _has_button(page)
    assert response.context["nav_current"] == "transaction-list"
    # The page now sits at the refused form's address, and its own form must still save a correction.
    correction = re.search(r'<form method="post"([^>]*)data-unsaved-section="Correction"', page)
    assert f'action="{reverse("transaction-edit", args=[deposit.pk])}"' in correction.group(1)


def _correct_to_income(person, purchase):
    response = _client(person).post(reverse("transaction-edit", args=[purchase.pk]), {
        "transaction_date": "2026-01-02", "description": "Synthetic store", "amount": "520.00",
    })
    assert response.context["unlink_first"] == REFUND_AMOUNT_ERROR
    return response.content.decode()


@pytest.mark.django_db
def test_a_refusal_on_the_purchases_page_links_to_each_refund():
    owner, purchase, deposit = _linked()
    second = make_transaction(owner, purchase.account, amount_minor=700, description="Synthetic return")
    link_refund(owner, second.pk, purchase.pk)
    page = _correct_to_income(owner, purchase)
    assert sorted(_unlink_links(page)) == sorted([_place(deposit), _place(second)])


@pytest.mark.django_db
def test_a_refusal_links_to_no_archived_refund():
    owner, purchase, deposit = _linked()
    Transaction.objects.filter(pk=deposit.pk).update(status=Transaction.Status.ARCHIVED, archived_at=timezone.now())
    assert _unlink_links(_correct_to_income(owner, purchase)) == []


@pytest.mark.django_db
def test_a_refusal_never_names_a_refund_the_member_cannot_see():
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, scope=Account.Scope.HOUSEHOLD, household=household)
    purchase = make_transaction(alice, joint, amount_minor=-52_000)
    refund = make_transaction(alice, make_account(alice, name="Synthetic Private"), amount_minor=2_000,
                              description="SYN-HIDDEN-REFUND")
    link_refund(alice, refund.pk, purchase.pk)
    page = _correct_to_income(bob, purchase)
    assert _unlink_links(page) == [] and "SYN-HIDDEN" not in page
    assert _unlink_links(_correct_to_income(alice, purchase)) == [_place(refund)]


@pytest.mark.django_db
def test_a_refused_chat_split_and_mark_link_to_the_refunds_unlink_button(harness):
    state, client, person, household = _setup(harness)
    _category(household, "Groceries")
    account = checking(person, household, "Shared Checking")
    day = date(2026, 3, 3)
    purchase = add_txn(account, person, day, -6_000, "SYN store")
    deposit = add_txn(account, person, day, 5_000, "SYN pay")
    second = add_txn(account, person, day, 500, "SYN return")
    link_refund(person, deposit.pk, purchase.pk)
    link_refund(person, second.pk, purchase.pk)
    free = add_txn(account, person, day, -900, "SYN corner shop")
    _propose(state, person, "propose_splits", {"items": [{"transaction_id": deposit.pk, "parts": [
        {"category": "Groceries", "amount_minor": 3_000}, {"category": "Dining", "amount_minor": 2_000},
    ]}]})
    _propose(state, person, "propose_transfers", {"items": [
        {"action": "mark", "transaction_id": second.pk}, {"action": "mark", "transaction_id": free.pk},
    ]})
    assert AiProposal.objects.count() == 2
    page = client.get(reverse("chat")).content.decode()
    assert SPLIT_REFUND_ERROR in page and _place(deposit) in page and _place(second) in page
    assert _place(free) not in page

    unlink_refund(person, deposit.pk)
    assert _place(deposit) not in client.get(reverse("chat")).content.decode()


# Two requests at once. link_refund's locks and their order: household, accounts, rows, link.

@pytest.mark.django_db
def test_an_unlink_locks_what_link_refund_locks_in_the_same_order(monkeypatch):
    owner, purchase, deposit = _linked()
    calls = []
    for name in ("lock_accounts_and_transactions", "locked_refund_links"):
        original = getattr(refund_links, name)
        monkeypatch.setattr(refund_links, name, lambda *args, _name=name, _original=original: (
            calls.append((_name, args[-1])), _original(*args))[1])
    unlink_refund(owner, deposit.pk)
    assert calls == [("lock_accounts_and_transactions", [deposit, purchase]), ("locked_refund_links", [purchase.pk])]


@pytest.mark.django_db
def test_an_unlink_changes_no_charge_the_recurring_detection_reads(world, monkeypatch):
    # Since #958 a page view detects again only when those charges changed.
    detect = recurring_services.detect_recurring_series_with_skips
    runs = []
    monkeypatch.setattr(
        recurring_services, "detect_recurring_series_with_skips", lambda rows: (runs.append(1), detect(rows))[1]
    )
    charges = add_monthly_charges(world["owner"], world["shared"], description="Synthetic Gym", amount_minor=-4_000, count=4)
    refund = make_transaction(world["owner"], world["shared"], amount_minor=4_000, description="Synthetic Gym refund")
    link_refund(world["owner"], refund.pk, charges[-1].pk)
    people = (world["owner"], world["member"])
    for person in people:
        refresh_recurring_series(person)
        confirm_recurring_series(person, RecurringSeries.objects.get(person=person, display_name="Synthetic Gym").pk)

    def detects_on_the_next_page_view(person):
        runs.clear()
        assert _client(person).get(reverse("recurring-review")).status_code == 200
        return bool(runs)

    assert [detects_on_the_next_page_view(person) for person in people] == [False, False]
    stored = list(RecurringSeries.objects.order_by("pk").values())
    unlink_refund(world["owner"], refund.pk)
    assert [detects_on_the_next_page_view(person) for person in people] == [False, False]
    assert list(RecurringSeries.objects.order_by("pk").values()) == stored
    # The same view does detect again once an action takes a charge out.
    mark_untracked_transfer(world["owner"], charges[-1].pk)
    assert [detects_on_the_next_page_view(person) for person in people] == [True, True]


@pytest.mark.django_db
def test_a_second_unlink_is_refused_and_writes_nothing():
    owner, _purchase, deposit = _linked()
    unlink_refund(owner, deposit.pk)
    history = _link_history(deposit)
    with pytest.raises(ValidationError, match=REFUND_NOT_LINKED):
        unlink_refund(owner, deposit.pk)
    assert _link_history(deposit) == history == [("unlinked", "linked"), ("linked", "unlinked")]
    page = _client(owner).post(reverse("transaction-unlink-refund", args=[deposit.pk]), follow=True).content.decode()
    assert REFUND_NOT_LINKED in page


@pytest.mark.django_db
@pytest.mark.parametrize("competing", ["unlink", "relink_same", "relink_other"])
def test_an_unlink_that_waited_checks_the_link_again_under_the_locks(monkeypatch, competing):
    owner, purchase, deposit = _linked()
    other = make_transaction(owner, purchase.account, amount_minor=-60_000, description="Synthetic other store")
    lock = refund_links.lock_accounts_and_transactions

    def commit_first():
        unlink_refund(owner, deposit.pk)
        if competing != "unlink":
            link_refund(owner, deposit.pk, (purchase if competing == "relink_same" else other).pk)

    def lock_after_the_other_request(*args):
        monkeypatch.setattr(refund_links, "lock_accounts_and_transactions", lock)
        Context().run(commit_first)
        return lock(*args)

    monkeypatch.setattr(refund_links, "lock_accounts_and_transactions", lock_after_the_other_request)
    with pytest.raises(ValidationError, match=REFUND_NOT_LINKED):
        # Without its own savepoint: on one connection, a refusal would roll the other request back too.
        unlink_refund.__wrapped__(owner, deposit.pk)

    # Only the other request's result stands: this member never saw the link it made.
    links = {"unlink": [], "relink_same": [purchase.pk], "relink_other": [other.pk]}[competing]
    assert list(RefundLink.objects.values_list("original_id", flat=True)) == links
    assert _link_history(deposit).count(("linked", "unlinked")) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("competing", ["unlink", "mark", "link", "recategorize"])
def test_postgres_two_requests_on_one_refund_wait_for_each_other(competing):
    if connection.vendor != "postgresql":
        pytest.skip("two committed transactions racing for the same locks require PostgreSQL")
    owner, purchase, deposit = _linked()
    other = make_transaction(owner, purchase.account, amount_minor=-60_000, description="Synthetic other store")
    housing = owner.memberships.get().household.categories.get(name="Housing")
    action, refusal = {
        "unlink": (lambda: unlink_refund(owner, deposit.pk), ValidationError),
        "mark": (lambda: mark_untracked_transfer(owner, deposit.pk), type(None)),
        "link": (lambda: link_refund(owner, deposit.pk, other.pk), type(None)),
        "recategorize": (lambda: assign_category(owner, purchase.pk, housing.pk), type(None)),
    }[competing]

    errors = race_two_transactions(
        lambda: unlink_refund(owner, deposit.pk), action, refund_links, "lock_accounts_and_transactions",
    )

    assert errors["first"] is None
    assert isinstance(errors["competing"], refusal)
    assert _link_history(deposit).count(("linked", "unlinked")) == 1
    deposit.refresh_from_db()
    assert deposit.untracked_transfer is (competing == "mark")
    assert deposit.category_id is None
    assert list(RefundLink.objects.values_list("original_id", flat=True)) == ([other.pk] if competing == "link" else [])
