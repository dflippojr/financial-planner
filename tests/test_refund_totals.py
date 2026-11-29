"""A refund link goes when its original stops counting (#570).

The original stops counting when its import is undone, when it is deleted as a
manual entry, or when it becomes a confirmed or auto-marked transfer or
card-payment leg. The link is deleted with correction history on the refund,
so a transfer refund is neutral; an archive refund remains ordinary income.
"""

import threading
from datetime import date
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, connections
from django.test import Client
from django.urls import reverse
from django.utils.html import escape

from finance import lifecycle_services, refund_links
from finance.cash_flow import selected_accounts
from finance.ledger_counting import income_and_spending_totals
from finance.refund_links import link_refund
from finance.transfer_pairing import (
    confirm_transfer_pair,
    downgrade_unevidenced_auto_marked_pairs,
    refresh_transfer_pairs,
    undo_transfer_pair,
)
from finance.csv_import.services import undo_import_batch
from finance.lifecycle_services import (
    archive_account,
    change_account_share_mode,
    delete_account,
    leave_household,
    share_account,
    unshare_account,
)
from finance.manual_entry_services import add_manual_transaction, delete_manual_transaction
from finance.models import (
    Account,
    AuditEvent,
    RefundLink,
    RefundLinkDrop,
    Transaction,
    TransactionCorrectionHistory,
    TransferPair,
)
from tests.lock_races import backend_pid, wait_until_blocked_by
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db


def _totals(person):
    totals = income_and_spending_totals(person)
    return totals.income_minor, totals.spending_minor


def _link_history(refund):
    return list(
        TransactionCorrectionHistory.objects.filter(
            transaction=refund, field_name=TransactionCorrectionHistory.Field.REFUND_LINK
        )
        .order_by("pk")
        .values_list("previous_description", "new_description")
    )


def _assert_unlinked_income(owner, refund, *, income=2000, spending=0, counting_changes=0):
    assert not RefundLink.objects.filter(refund=refund).exists()
    assert _totals(owner) == (income, spending)
    assert _link_history(refund) == [("unlinked", "linked"), ("linked", "unlinked")] + [
        ("linked", "unlinked")
    ] * counting_changes


def _checking_with_linked_refund(outflow_description):
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner, name="Synthetic Checking")
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    outflow = make_transaction(owner, checking, amount_minor=-5000, description=outflow_description)
    refund = make_transaction(owner, checking, amount_minor=2000, description="Synthetic return credit")
    link_refund(owner, refund.pk, outflow.pk)
    assert _totals(owner) == (0, 3000)
    return owner, savings, outflow, refund


def test_confirming_the_original_as_a_transfer_leg_drops_its_refund_link():
    owner, savings, _outflow, refund = _checking_with_linked_refund("Synthetic purchase")
    make_transaction(owner, savings, amount_minor=5000, description="Synthetic deposit")
    refresh_transfer_pairs(owner)
    pair = TransferPair.objects.get()
    assert pair.status == TransferPair.Status.SUGGESTED

    confirm_transfer_pair(owner, pair.pk)

    _assert_unlinked_income(owner, refund, income=0)


def test_an_auto_marked_original_drops_its_refund_link():
    owner, savings, _outflow, refund = _checking_with_linked_refund("Synthetic transfer to savings")
    make_transaction(owner, savings, amount_minor=5000, description="Synthetic transfer from checking")

    refresh_transfer_pairs(owner)

    assert TransferPair.objects.get().status == TransferPair.Status.AUTO_MARKED
    _assert_unlinked_income(owner, refund, income=0)


def test_undoing_the_pair_does_not_bring_the_link_back():
    owner, savings, _outflow, refund = _checking_with_linked_refund("Synthetic transfer to savings")
    make_transaction(owner, savings, amount_minor=5000, description="Synthetic transfer from checking")
    refresh_transfer_pairs(owner)

    undo_transfer_pair(owner, TransferPair.objects.get().pk)

    # Both legs count again, so the +50.00 deposit is income beside the refund.
    _assert_unlinked_income(owner, refund, income=7000, spending=5000, counting_changes=1)


def test_a_dropped_refund_keeps_its_category():
    owner, savings, _outflow, refund = _checking_with_linked_refund("Synthetic transfer to savings")
    refund.refresh_from_db()
    category, source = refund.category_id, refund.category_source
    make_transaction(owner, savings, amount_minor=5000, description="Synthetic transfer from checking")

    refresh_transfer_pairs(owner)

    refund.refresh_from_db()
    assert (refund.category_id, refund.category_source) == (category, source)


def test_undoing_the_originals_import_drops_its_refund_link():
    owner, _savings, outflow, refund = _checking_with_linked_refund("Synthetic purchase")

    undo_import_batch(owner, outflow.account_id, outflow.import_batch_id)

    _assert_unlinked_income(owner, refund)


def test_deleting_a_manual_original_drops_its_refund_link():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner, name="Synthetic Checking")
    outflow = add_manual_transaction(
        owner, checking.pk, transaction_date=date(2026, 1, 2), amount_minor=-5000, description="SYNTHETIC GROCER"
    )
    refund = make_transaction(owner, checking, amount_minor=2000, description="Synthetic return credit")
    link_refund(owner, refund.pk, outflow.pk)

    delete_manual_transaction(owner, outflow.pk)

    _assert_unlinked_income(owner, refund)


def test_linking_after_pairing_ends_the_same_way():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner, name="Synthetic Checking")
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    outflow = make_transaction(owner, checking, amount_minor=-5000, description="Synthetic transfer to savings")
    refund = make_transaction(owner, checking, amount_minor=2000, description="Synthetic return credit")
    make_transaction(owner, savings, amount_minor=5000, description="Synthetic transfer from checking")
    refresh_transfer_pairs(owner)

    with pytest.raises(ValidationError):
        link_refund(owner, refund.pk, outflow.pk)

    assert not RefundLink.objects.filter(refund=refund).exists()
    assert _totals(owner) == (2000, 0)


def test_a_hidden_private_refund_loses_its_link_without_the_actor_learning_of_it():
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    hidden = make_account(bob, name="SYN-HIDDEN-PRIVATE")
    purchase = make_transaction(alice, joint, amount_minor=-5000, description="Synthetic shared purchase")
    refund = make_transaction(bob, hidden, amount_minor=2000, description="SYN-HIDDEN-REFUND")
    link_refund(bob, refund.pk, purchase.pk)
    assert _totals(bob) == (0, 3000)
    events_before = set(AuditEvent.objects.values_list("pk", flat=True))

    client = Client()
    client.force_login(alice.user)
    response = client.post(
        reverse("csv-import-undo", args=[joint.pk, purchase.import_batch_id]), follow=True
    )

    assert not RefundLink.objects.filter(refund=refund).exists()
    assert _totals(bob) == (2000, 0)
    history = TransactionCorrectionHistory.objects.filter(
        transaction=refund, field_name=TransactionCorrectionHistory.Field.REFUND_LINK
    ).latest("pk")
    assert (history.previous_description, history.new_description, history.actor_id) == ("linked", "unlinked", alice.pk)
    new_events = AuditEvent.objects.exclude(pk__in=events_before)
    assert list(new_events.values_list("action", flat=True)) == [AuditEvent.Action.IMPORT_UNDONE]
    for event in new_events:
        assert event.account_id == joint.pk
        assert str(refund.pk) not in str(event.metadata)
        assert "SYN-HIDDEN" not in str(event.metadata)
    assert response.status_code == 200
    page = response.content.decode()
    assert "SYN-HIDDEN" not in page
    assert "20.00" not in page


def test_archiving_the_originals_account_drops_its_refund_link():
    owner = make_person("owner")
    make_household(owner)
    card = make_account(owner, name="Synthetic Card", account_type=Account.Type.CREDIT_CARD)
    checking = make_account(owner, name="Synthetic Checking")
    outflow = make_transaction(owner, card, amount_minor=-5000, description="Synthetic purchase")
    refund = make_transaction(owner, checking, amount_minor=2000, description="Synthetic return credit")
    link_refund(owner, refund.pk, outflow.pk)

    archive_account(owner, card.pk)

    _assert_unlinked_income(owner, refund)


# A pair with a leg in one member's private account is excluded only for that
# member, so the link goes only for them (#570, owner decision 2026-10-23,
# option a). Bob and the household scope keep the link, totals and history.


def _household_refund_linked_by_bob(outflow_description, deposit_description):
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    savings = make_account(alice, name="Synthetic Private Savings", account_type=Account.Type.SAVINGS)
    purchase = make_transaction(alice, joint, amount_minor=-5000, description=outflow_description)
    refund = make_transaction(alice, joint, amount_minor=2000, description="Synthetic return credit")
    link_refund(bob, refund.pk, purchase.pk)
    make_transaction(alice, savings, amount_minor=5000, description=deposit_description)
    assert _totals(bob) == (0, 3000)
    assert _totals(alice) == (5000, 3000)
    return alice, bob, joint, refund


def _visible_link_history(person, refund):
    return list(
        TransactionCorrectionHistory.objects.visible_to(person)
        .filter(transaction=refund, field_name=TransactionCorrectionHistory.Field.REFUND_LINK)
        .order_by("pk")
        .values_list("previous_description", "new_description")
    )


def _assert_dropped_only_for_alice(alice, bob, joint, refund, events_before):
    assert _totals(alice) == (0, 0)
    assert _totals(bob) == (0, 3000)
    for person in (alice, bob):
        household_scope = income_and_spending_totals(person, accounts=[joint])
        assert (household_scope.income_minor, household_scope.spending_minor) == (0, 3000)
    assert RefundLink.objects.visible_to(bob).filter(refund=refund).exists()
    assert not RefundLink.objects.visible_to(alice).filter(refund=refund).exists()
    assert _visible_link_history(bob, refund) == [("unlinked", "linked")]
    assert _visible_link_history(alice, refund) == [("unlinked", "linked"), ("linked", "unlinked")]
    new_events = AuditEvent.objects.exclude(pk__in=events_before)
    assert not new_events.filter(target_type=AuditEvent.TargetType.TRANSACTION, target_id=refund.pk).exists()


def test_confirming_a_private_leg_pair_drops_the_link_only_for_the_member_who_sees_both_legs():
    alice, bob, joint, refund = _household_refund_linked_by_bob("Synthetic purchase", "Synthetic deposit")
    refresh_transfer_pairs(alice)
    pair = TransferPair.objects.get()
    assert pair.status == TransferPair.Status.SUGGESTED
    events_before = set(AuditEvent.objects.values_list("pk", flat=True))

    confirm_transfer_pair(alice, pair.pk)

    _assert_dropped_only_for_alice(alice, bob, joint, refund, events_before)


def test_auto_marking_a_private_leg_pair_drops_the_link_only_for_the_member_who_sees_both_legs():
    alice, bob, joint, refund = _household_refund_linked_by_bob(
        "Synthetic transfer to savings", "Synthetic transfer from checking"
    )
    events_before = set(AuditEvent.objects.values_list("pk", flat=True))

    refresh_transfer_pairs(alice)

    assert TransferPair.objects.get().status == TransferPair.Status.AUTO_MARKED
    _assert_dropped_only_for_alice(alice, bob, joint, refund, events_before)


def _unmark_by_undo(alice, savings, deposit):
    undo_transfer_pair(alice, TransferPair.objects.get().pk)


def _unmark_by_downgrade(alice, savings, deposit):
    # A description edit takes away the transfer wording the auto-mark relied on.
    Transaction.objects.filter(transfer_pairs_as_a__isnull=False).update(description="Synthetic purchase")
    Transaction.objects.filter(pk=deposit.pk).update(description="Synthetic deposit")
    downgrade_unevidenced_auto_marked_pairs()


def _unmark_by_undoing_the_deposit_import(alice, savings, deposit):
    undo_import_batch(alice, savings.pk, deposit.import_batch_id)


def _unmark_by_archiving_the_savings(alice, savings, deposit):
    archive_account(alice, savings.pk)


def _unmark_by_deleting_the_savings(alice, savings, deposit):
    delete_account(alice, savings.pk)


@pytest.mark.parametrize(
    ("unmark", "alice_after"),
    [
        (_unmark_by_undo, (5000, 3000)),
        (_unmark_by_downgrade, (5000, 3000)),
        (_unmark_by_undoing_the_deposit_import, (0, 3000)),
        (_unmark_by_archiving_the_savings, (0, 3000)),
        (_unmark_by_deleting_the_savings, (0, 3000)),
    ],
)
def test_unmarking_a_private_leg_pair_brings_the_link_back_for_its_owner(unmark, alice_after):
    """Owner decision 2026-10-23, option (a): a drop never outlives the pair that caused it."""
    alice, bob, joint, refund = _household_refund_linked_by_bob(
        "Synthetic transfer to savings", "Synthetic transfer from checking"
    )
    savings = Account.objects.get(name="Synthetic Private Savings")
    deposit = savings.transactions.get()
    refresh_transfer_pairs(alice)
    assert _totals(alice) == (0, 0)
    events_before = set(AuditEvent.objects.values_list("pk", flat=True))

    unmark(alice, savings, deposit)

    assert not RefundLinkDrop.objects.exists()
    # Alice is back where she was before the mark, less any deposit that stopped counting.
    assert _totals(alice) == alice_after
    assert RefundLink.objects.visible_to(alice).filter(refund=refund).exists()
    assert _visible_link_history(alice, refund) == [
        ("unlinked", "linked"),
        ("linked", "unlinked"),
        ("unlinked", "linked"),
    ]
    # Bob saw nothing of the pair: his link, totals and history never moved.
    assert _totals(bob) == (0, 3000)
    assert RefundLink.objects.visible_to(bob).filter(refund=refund).exists()
    assert _visible_link_history(bob, refund) == [("unlinked", "linked")]
    new_events = AuditEvent.objects.exclude(pk__in=events_before)
    assert not new_events.filter(target_type=AuditEvent.TargetType.TRANSACTION, target_id=refund.pk).exists()


def test_unmarking_one_of_two_marked_pairs_keeps_the_link_dropped_for_the_other():
    """The database allows two marked pairs on one original; each holds its own drop."""
    alice, bob, joint, refund = _household_refund_linked_by_bob("Synthetic purchase", "Synthetic deposit")
    purchase = RefundLink.objects.get(refund=refund).original
    first_savings = Account.objects.get(name="Synthetic Private Savings")
    second_savings = make_account(alice, name="Synthetic Second Savings", account_type=Account.Type.SAVINGS)
    second_deposit = make_transaction(alice, second_savings, amount_minor=5000, description="Synthetic deposit")
    first = TransferPair.objects.create(
        leg_a=purchase,
        leg_b=first_savings.transactions.get(),
        status=TransferPair.Status.SUGGESTED,
        kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.LOW,
        reasons=[],
    )
    second = TransferPair.objects.create(
        leg_a=purchase,
        leg_b=second_deposit,
        status=TransferPair.Status.SUGGESTED,
        kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.LOW,
        reasons=[],
    )
    confirm_transfer_pair(alice, first.pk)
    confirm_transfer_pair(alice, second.pk)
    assert _totals(alice) == (0, 0)

    undo_transfer_pair(alice, first.pk)

    # The second pair still excludes the purchase and its refund for Alice.
    assert _totals(alice) == (5000, 0)
    assert not RefundLink.objects.visible_to(alice).filter(refund=refund).exists()
    assert _visible_link_history(alice, refund) == [("unlinked", "linked"), ("linked", "unlinked")]

    undo_transfer_pair(alice, second.pk)

    assert _totals(alice) == (10000, 3000)
    assert RefundLink.objects.visible_to(alice).filter(refund=refund).exists()
    assert _visible_link_history(alice, refund) == [
        ("unlinked", "linked"),
        ("linked", "unlinked"),
        ("unlinked", "linked"),
    ]
    assert _totals(bob) == (0, 3000)
    assert _visible_link_history(bob, refund) == [("unlinked", "linked")]


def test_a_link_made_after_a_private_leg_pairing_is_dropped_for_the_member_who_sees_both_legs():
    """F2 in the review: Bob cannot see the pair, so his link succeeds; it must not count for Alice."""
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    savings = make_account(alice, name="Synthetic Private Savings", account_type=Account.Type.SAVINGS)
    purchase = make_transaction(alice, joint, amount_minor=-5000, description="Synthetic transfer to savings")
    refund = make_transaction(alice, joint, amount_minor=2000, description="Synthetic return credit")
    make_transaction(alice, savings, amount_minor=5000, description="Synthetic transfer from checking")
    refresh_transfer_pairs(alice)
    assert TransferPair.objects.get().status == TransferPair.Status.AUTO_MARKED
    with pytest.raises(ValidationError):
        link_refund(alice, refund.pk, purchase.pk)
    events_before = set(AuditEvent.objects.values_list("pk", flat=True))

    link_refund(bob, refund.pk, purchase.pk)

    assert _totals(alice) == (0, 0)
    assert _totals(bob) == (0, 3000)
    assert not RefundLink.objects.visible_to(alice).filter(refund=refund).exists()
    assert _visible_link_history(bob, refund) == [("unlinked", "linked")]
    assert _visible_link_history(alice, refund) == [("unlinked", "linked"), ("linked", "unlinked")]
    dropped = TransactionCorrectionHistory.objects.filter(
        transaction=refund, field_name=TransactionCorrectionHistory.Field.REFUND_LINK, new_description="unlinked"
    )
    new_events = AuditEvent.objects.exclude(pk__in=events_before)
    assert not new_events.filter(metadata__history_id__in=list(dropped.values_list("pk", flat=True))).exists()


def test_a_private_refund_is_untouched_by_a_pair_its_owner_cannot_see():
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    savings = make_account(alice, name="Synthetic Private Savings", account_type=Account.Type.SAVINGS)
    bobs = make_account(bob, name="Synthetic Bob Checking")
    purchase = make_transaction(alice, joint, amount_minor=-5000, description="Synthetic transfer to savings")
    refund = make_transaction(bob, bobs, amount_minor=2000, description="Synthetic return credit")
    link_refund(bob, refund.pk, purchase.pk)
    make_transaction(alice, savings, amount_minor=5000, description="Synthetic transfer from checking")

    refresh_transfer_pairs(alice)

    assert TransferPair.objects.get().status == TransferPair.Status.AUTO_MARKED
    assert _totals(bob) == (0, 3000)
    assert RefundLink.objects.visible_to(bob).filter(refund=refund).exists()
    assert _link_history(refund) == [("unlinked", "linked")]


# Owner decision 2026-10-23, option (c): a member whose link was dropped for
# them alone cannot relink while another member's link stands. There is no
# per-member link and no relink that replaces the shared one.


def _dropped_for_alice_with_another_purchase():
    alice, bob, joint, refund = _household_refund_linked_by_bob(
        "Synthetic transfer to savings", "Synthetic transfer from checking"
    )
    refresh_transfer_pairs(alice)
    assert RefundLinkDrop.objects.filter(person=alice).exists()
    other = make_transaction(
        alice, joint, amount_minor=-4000, transaction_date=date(2026, 1, 3), description="Synthetic other purchase"
    )
    return alice, bob, refund, other


def test_a_member_whose_link_was_dropped_for_them_alone_cannot_relink_while_another_link_stands():
    alice, bob, refund, other = _dropped_for_alice_with_another_purchase()
    original_id = RefundLink.objects.get(refund=refund).original_id
    history_before = list(TransactionCorrectionHistory.objects.filter(transaction=refund).values_list("pk", flat=True))
    totals_before = _totals(alice), _totals(bob)

    with pytest.raises(ValidationError) as refused:
        link_refund(alice, refund.pk, other.pk)

    assert refused.value.messages == [refund_links.REFUND_LINK_STANDS]
    assert RefundLink.objects.get(refund=refund).original_id == original_id
    assert list(RefundLinkDrop.objects.values_list("person_id", flat=True)) == [alice.pk]
    assert list(TransactionCorrectionHistory.objects.filter(transaction=refund).values_list("pk", flat=True)) == (
        history_before
    )
    assert (_totals(alice), _totals(bob)) == totals_before


def test_the_refund_page_shows_the_standing_link_note_instead_of_the_link_form():
    alice, bob, refund, other = _dropped_for_alice_with_another_purchase()
    note = escape(refund_links.REFUND_LINK_STANDS)
    client = Client()
    client.force_login(alice.user)
    edit_url = reverse("transaction-edit", args=[refund.pk])

    page = client.get(edit_url, {"original": other.pk}).content.decode()
    posted = client.post(reverse("transaction-link-refund", args=[refund.pk]), {"original": other.pk})

    assert note in page
    assert "Link a refund" not in page
    assert posted.status_code == 200
    assert note in posted.content.decode()
    assert "Link a refund" not in posted.content.decode()
    assert not RefundLink.objects.filter(original=other).exists()
    client.force_login(bob.user)
    bobs_page = client.get(edit_url).content.decode()
    assert "This refund is linked" in bobs_page
    assert note not in bobs_page


def test_a_member_relinks_by_hand_where_the_link_was_deleted_for_everyone():
    owner, savings, outflow, refund = _checking_with_linked_refund("Synthetic transfer to savings")
    make_transaction(owner, savings, amount_minor=5000, description="Synthetic transfer from checking")
    refresh_transfer_pairs(owner)
    undo_transfer_pair(owner, TransferPair.objects.get().pk)
    client = Client()
    client.force_login(owner.user)

    page = client.get(reverse("transaction-edit", args=[refund.pk])).content.decode()
    response = client.post(reverse("transaction-link-refund", args=[refund.pk]), {"original": outflow.pk})

    assert "Link a refund" in page
    assert escape(refund_links.REFUND_LINK_STANDS) not in page
    assert response.status_code == 302
    assert RefundLink.objects.get(refund=refund).original_id == outflow.pk
    assert _totals(owner) == (5000, 3000)
    assert _link_history(refund) == [
        ("unlinked", "linked"), ("linked", "unlinked"), ("linked", "unlinked"), ("unlinked", "linked")
    ]


def test_a_members_dropped_link_history_stays_hidden_after_the_link_is_deleted():
    """The member-only history row outlives the link: an undo later must not show Bob Alice's pairing."""
    alice, bob, joint, refund = _household_refund_linked_by_bob(
        "Synthetic transfer to savings", "Synthetic transfer from checking"
    )
    refresh_transfer_pairs(alice)
    purchase = RefundLink.objects.get(refund=refund).original

    undo_import_batch(bob, joint.pk, purchase.import_batch_id)

    assert not RefundLink.objects.filter(refund=refund).exists()
    assert _visible_link_history(bob, refund) == [("unlinked", "linked"), ("linked", "unlinked")]
    assert _visible_link_history(alice, refund) == [
        ("unlinked", "linked"),
        ("linked", "unlinked"),
        ("linked", "unlinked"),
    ]


# Sharing a pair's private leg (#579, owner decision 2026-11-02): the pair is now
# excluded for more members, so the drop rule runs again when an account is
# shared or its share mode changes. Unsharing and leaving never run it.


def _household_totals(person):
    totals = income_and_spending_totals(
        person, accounts=selected_accounts(person, scope=Account.Scope.HOUSEHOLD, cash_flow_only=True)
    )
    return totals.income_minor, totals.spending_minor


def _private_refund_of_bobs_pair():
    """#620: Alice links her private refund before Bob marks his private savings pair."""
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(bob, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    card = make_account(alice, name="Synthetic Alice Card", account_type=Account.Type.CREDIT_CARD)
    savings = make_account(bob, name="Synthetic Bob Savings", account_type=Account.Type.SAVINGS)
    purchase = make_transaction(bob, joint, amount_minor=-5000, description="Synthetic transfer to savings")
    refund = make_transaction(alice, card, amount_minor=2000, description="Synthetic return credit")
    link_refund(alice, refund.pk, purchase.pk)
    make_transaction(bob, savings, amount_minor=5000, description="Synthetic transfer from checking")
    refresh_transfer_pairs(bob)
    assert TransferPair.objects.get().status == TransferPair.Status.AUTO_MARKED
    assert _totals(bob) == (0, 0)
    assert not RefundLinkDrop.objects.exists()
    return alice, bob, card, savings, refund


@pytest.mark.parametrize("mode", [Account.ShareMode.CO_OWNED, Account.ShareMode.LENT])
def test_sharing_the_refunds_account_drops_the_link_for_the_new_viewer(mode):
    alice, bob, card, _savings, refund = _private_refund_of_bobs_pair()

    share_account(alice, card.pk, mode)

    # Bob's excluded purchase must not acquire negative spending from the new refund.
    assert _totals(bob) == (0, 0)
    assert _totals(alice) == (0, 3000)
    assert _household_totals(bob) == (0, 3000)
    assert RefundLink.objects.filter(refund=refund).exists()
    assert list(RefundLinkDrop.objects.values_list("person_id", flat=True)) == [bob.pk]
    assert _visible_link_history(alice, refund) == [("unlinked", "linked")]
    assert _visible_link_history(bob, refund) == [("unlinked", "linked"), ("linked", "unlinked")]


def test_changing_the_refunds_share_mode_repairs_its_stale_link():
    alice, bob, card, _savings, refund = _private_refund_of_bobs_pair()
    Account.objects.filter(pk=card.pk).update(
        scope=Account.Scope.HOUSEHOLD, household=refund.refund_link.original.account.household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    assert _totals(bob) == (0, -2000)

    change_account_share_mode(alice, card.pk, Account.ShareMode.LENT)

    assert _totals(bob) == (0, 0)
    before = _link_state(refund)
    change_account_share_mode(alice, card.pk, Account.ShareMode.CO_OWNED, confirm_give_up_ownership=True)
    assert _link_state(refund) == before


def test_sharing_a_refund_locks_both_pair_accounts_and_other_refunds(monkeypatch):
    alice, _bob, card, savings, refund = _private_refund_of_bobs_pair()
    original = refund.refund_link.original
    other_card = make_account(alice, name="Synthetic Other Card")
    other_refund = make_transaction(alice, other_card, amount_minor=1000)
    link_refund(alice, other_refund.pk, original.pk)
    locked = _spy_on_account_locks(monkeypatch)

    share_account(alice, card.pk, Account.ShareMode.CO_OWNED)

    assert {original.account_id, savings.pk, other_card.pk} <= set(locked)
    assert RefundLink.objects.filter(refund=other_refund).exists()


@pytest.mark.parametrize("shared_role", ["refund", "pair_leg"])
def test_repair_refund_links_fixes_earlier_shares_and_is_idempotent(shared_role, monkeypatch, tmp_path):
    from ops.backup.audit_journal import query

    monkeypatch.setenv("OPERATOR_AUDIT_DIR", str(tmp_path / "journal"))
    if shared_role == "refund":
        alice, bob, account, _savings, refund = _private_refund_of_bobs_pair()
        household = refund.refund_link.original.account.household
    else:
        alice, bob, refund, account = _marked_private_leg_pair()
        household = refund.account.household
    Account.objects.filter(pk=account.pk).update(
        scope=Account.Scope.HOUSEHOLD, household=household, share_mode=Account.ShareMode.CO_OWNED
    )
    assert _totals(bob) == (0, -2000)
    out = StringIO()

    call_command("repair_refund_links", stdout=out)

    assert out.getvalue().splitlines() == [
        "Shared-account refund links repaired.", "Ambiguous historical refunds left as income: 0.",
    ]
    assert _totals(bob) == (0, 0)
    if shared_role == "refund":
        assert _totals(alice) == (0, 3000)
        drop = RefundLinkDrop.objects.get()
        assert drop.person_id == bob.pk
        history = TransactionCorrectionHistory.objects.filter(transaction=refund).latest("pk")
        assert history.only_for_id == bob.pk
        assert history.actor_id is None
        assert _visible_link_history(alice, refund) == [("unlinked", "linked")]
    else:
        assert not RefundLink.objects.filter(refund=refund).exists()
        assert _totals(alice) == (0, 0)
    before = _link_state(refund)
    events = list(AuditEvent.objects.order_by("pk").values_list("pk", flat=True))

    call_command("repair_refund_links", stdout=StringIO())

    assert _link_state(refund) == before
    assert list(AuditEvent.objects.order_by("pk").values_list("pk", flat=True)) == events
    rows = list(query(tmp_path / "journal"))
    assert [row["outcome"] for row in rows] == ["started", "succeeded", "started", "succeeded"]
    assert all(row["operation"] == "repair_refund_links" and row["actor_kind"] == "operator" for row in rows)


def test_repair_preserves_private_refunds_and_rolls_back_on_failure(monkeypatch):
    _alice, _bob, _card, savings, refund = _private_refund_of_bobs_pair()
    before = _link_state(refund)
    call_command("repair_refund_links", stdout=StringIO())
    assert _link_state(refund) == before

    # The savings share deletes the now-invalid private link; failure must undo that deletion.
    original = refund.refund_link.original
    Account.objects.filter(pk=savings.pk).update(
        scope=Account.Scope.HOUSEHOLD, household=original.account.household, share_mode=Account.ShareMode.CO_OWNED
    )
    apply_rule = refund_links.reapply_refund_link_drops_for_account

    def fail_after_rule(*args):
        apply_rule(*args)
        assert not RefundLink.objects.filter(refund=refund).exists()
        raise RuntimeError("Synthetic repair failure")

    monkeypatch.setattr(refund_links, "reapply_refund_link_drops_for_account", fail_after_rule)
    with pytest.raises(RuntimeError, match="Synthetic repair failure"):
        call_command("repair_refund_links", stdout=StringIO())
    assert _link_state(refund) == before


def _marked_private_leg_pair():
    """The scenario in #579: Bob links the refund, then Alice's private deposit marks the pair."""
    alice, bob, joint, refund = _household_refund_linked_by_bob(
        "Synthetic transfer to savings", "Synthetic transfer from checking"
    )
    refresh_transfer_pairs(alice)
    assert TransferPair.objects.get().status == TransferPair.Status.AUTO_MARKED
    assert _totals(alice) == (0, 0)
    assert _totals(bob) == (0, 3000)
    return alice, bob, refund, Account.objects.get(name="Synthetic Private Savings")


def _assert_link_deleted_for_everyone(alice, bob, refund):
    for person in (alice, bob):
        assert _totals(person) == (0, 0)
        assert _household_totals(person) == (0, 0)
    assert not RefundLink.objects.filter(refund=refund).exists()
    assert not RefundLinkDrop.objects.exists()
    # Bob sees only the shared row. Alice also keeps the row she alone saw when the pair was marked.
    assert _visible_link_history(bob, refund) == [("unlinked", "linked"), ("linked", "unlinked")]
    assert _visible_link_history(alice, refund) == [
        ("unlinked", "linked"),
        ("linked", "unlinked"),
        ("linked", "unlinked"),
    ]


@pytest.mark.parametrize("mode", [Account.ShareMode.CO_OWNED, Account.ShareMode.LENT])
def test_sharing_a_pairs_private_leg_deletes_the_link_for_every_viewer(mode):
    alice, bob, refund, savings = _marked_private_leg_pair()

    share_account(alice, savings.pk, mode)

    _assert_link_deleted_for_everyone(alice, bob, refund)


def test_changing_the_share_mode_of_a_pairs_leg_runs_the_rule_again():
    """An account shared before this rule existed has a stale link; the mode change repairs it."""
    alice, bob, refund, savings = _marked_private_leg_pair()
    household = refund.account.household
    Account.objects.filter(pk=savings.pk).update(
        scope=Account.Scope.HOUSEHOLD, household=household, share_mode=Account.ShareMode.CO_OWNED
    )
    assert _totals(bob) == (0, -2000)

    change_account_share_mode(alice, savings.pk, Account.ShareMode.LENT)

    _assert_link_deleted_for_everyone(alice, bob, refund)


def test_changing_the_share_mode_after_the_share_changes_nothing_more():
    alice, bob, refund, savings = _marked_private_leg_pair()
    share_account(alice, savings.pk, Account.ShareMode.CO_OWNED)

    change_account_share_mode(alice, savings.pk, Account.ShareMode.LENT)

    _assert_link_deleted_for_everyone(alice, bob, refund)


def test_the_share_tells_the_actor_nothing_about_a_private_refund_they_cannot_see():
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    savings = make_account(alice, name="Synthetic Private Savings", account_type=Account.Type.SAVINGS)
    bob_card = make_account(bob, name="Synthetic Bob Card")
    purchase = make_transaction(alice, joint, amount_minor=-5000, description="Synthetic transfer to savings")
    refund = make_transaction(bob, bob_card, amount_minor=2000, description="Synthetic return credit")
    link_refund(bob, refund.pk, purchase.pk)
    make_transaction(alice, savings, amount_minor=5000, description="Synthetic transfer from checking")
    refresh_transfer_pairs(alice)
    assert RefundLink.objects.filter(refund=refund).exists()
    assert _totals(bob) == (0, 3000)
    events_before = set(AuditEvent.objects.values_list("pk", flat=True))

    share_account(alice, savings.pk, Account.ShareMode.CO_OWNED)

    assert not RefundLink.objects.filter(refund=refund).exists()
    assert _totals(bob) == (0, 0)
    assert _totals(alice) == (0, 0)
    assert _visible_link_history(bob, refund) == [("unlinked", "linked"), ("linked", "unlinked")]
    assert _visible_link_history(alice, refund) == []
    new_events = AuditEvent.objects.exclude(pk__in=events_before)
    assert not new_events.filter(target_type=AuditEvent.TargetType.TRANSACTION, target_id=refund.pk).exists()


def _household_refund_of_a_pair_with_two_private_legs():
    """Alice sees both private legs, so the link stops counting for her alone."""
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    checking = make_account(alice, name="Synthetic Private Checking")
    savings = make_account(alice, name="Synthetic Private Savings", account_type=Account.Type.SAVINGS)
    purchase = make_transaction(alice, checking, amount_minor=-5000, description="Synthetic transfer to savings")
    refund = make_transaction(alice, joint, amount_minor=2000, description="Synthetic return credit")
    link_refund(alice, refund.pk, purchase.pk)
    make_transaction(alice, savings, amount_minor=5000, description="Synthetic transfer from checking")
    refresh_transfer_pairs(alice)
    assert RefundLinkDrop.objects.filter(person=alice).count() == 1
    assert _totals(alice) == (0, 0)
    return alice, bob, joint, savings, refund


def _link_state(refund):
    return (
        list(RefundLink.objects.filter(refund=refund).values_list("pk", "original_id")),
        list(RefundLinkDrop.objects.order_by("pk").values_list("pk", "link_id", "person_id", "pair_id")),
        list(TransactionCorrectionHistory.objects.filter(transaction=refund).order_by("pk").values_list("pk", flat=True)),
    )


def test_sharing_one_leg_keeps_the_link_while_another_viewer_still_cannot_see_the_other():
    alice, bob, _joint, savings, refund = _household_refund_of_a_pair_with_two_private_legs()
    before = _link_state(refund)
    bob_spending = _totals(bob)[1]

    share_account(alice, savings.pk, Account.ShareMode.CO_OWNED)

    assert _link_state(refund) == before
    assert _totals(alice) == (0, 0)
    assert _totals(bob)[1] == bob_spending


def test_unsharing_the_refunds_account_leaves_an_existing_drop_in_place():
    """Owner decision 2026-11-02: Alice alone sees the refund now, yet the rule does not run again."""
    alice, _bob, joint, _savings, refund = _household_refund_of_a_pair_with_two_private_legs()
    before = _link_state(refund)

    unshare_account(alice, joint.pk)

    assert _link_state(refund) == before
    assert _totals(alice) == (0, 0)


def test_unsharing_a_pairs_leg_leaves_an_existing_drop_in_place():
    alice, _bob, _joint, savings, refund = _household_refund_of_a_pair_with_two_private_legs()
    share_account(alice, savings.pk, Account.ShareMode.CO_OWNED)
    before = _link_state(refund)

    unshare_account(alice, savings.pk)

    assert _link_state(refund) == before
    assert _totals(alice) == (0, 0)


@pytest.mark.parametrize("leaver", ["alice", "bob"])
def test_leaving_the_household_leaves_an_existing_drop_in_place(leaver):
    """Owner decision 2026-11-02, for the member who holds the drop and for another."""
    alice, bob, _joint, _savings, refund = _household_refund_of_a_pair_with_two_private_legs()
    before = _link_state(refund)

    leave_household(alice if leaver == "alice" else bob)

    assert _link_state(refund) == before
    assert _totals(alice)[1] == 0


def test_a_link_deleted_by_a_share_does_not_come_back_on_unshare():
    alice, bob, refund, savings = _marked_private_leg_pair()
    share_account(alice, savings.pk, Account.ShareMode.CO_OWNED)
    before = _link_state(refund)

    unshare_account(alice, savings.pk)

    assert _link_state(refund) == before
    assert not RefundLink.objects.filter(refund=refund).exists()
    assert _totals(bob) == (0, 5000)


def _refund_in_a_third_account_of_a_private_leg_pair():
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    shared = {"scope": Account.Scope.HOUSEHOLD, "household": household}
    joint = make_account(alice, name="Synthetic Joint", **shared)
    card = make_account(bob, name="Synthetic Card", **shared)
    savings = make_account(alice, name="Synthetic Private Savings", account_type=Account.Type.SAVINGS)
    purchase = make_transaction(alice, joint, amount_minor=-5000, description="Synthetic transfer to savings")
    refund = make_transaction(bob, card, amount_minor=2000, description="Synthetic return credit")
    link_refund(bob, refund.pk, purchase.pk)
    make_transaction(alice, savings, amount_minor=5000, description="Synthetic transfer from checking")
    refresh_transfer_pairs(alice)
    return alice, joint, card, savings, refund


@pytest.mark.parametrize("change", ["share", "share_mode"])
def test_changing_a_legs_sharing_locks_the_counterpart_and_refund_accounts_first(monkeypatch, change):
    """The rule writes history on a refund reached only through the pair's other leg."""
    alice, joint, card, savings, refund = _refund_in_a_third_account_of_a_private_leg_pair()
    if change == "share_mode":
        Account.objects.filter(pk=savings.pk).update(
            scope=Account.Scope.HOUSEHOLD, household=joint.household, share_mode=Account.ShareMode.CO_OWNED
        )
    locked = _spy_on_account_locks(monkeypatch)

    if change == "share":
        share_account(alice, savings.pk, Account.ShareMode.CO_OWNED)
    else:
        change_account_share_mode(alice, savings.pk, Account.ShareMode.LENT)

    assert {joint.pk, card.pk} <= set(locked)
    assert not RefundLink.objects.filter(refund=refund).exists()


# Archiving writes history on the refunds of its originals, which may sit in
# other accounts, so it locks those accounts up front, in pk order, as account
# delete does. Without that, two former household members whose private
# accounts still hold refunds linked across them could each lock their own rows
# and then wait on the other's refund.


def _cross_linked_accounts_of_former_members():
    alice = make_person("alice")
    bob = make_person("bob")
    household = make_household(alice, bob)
    lent = {"scope": Account.Scope.HOUSEHOLD, "household": household, "share_mode": Account.ShareMode.LENT}
    alice_card = make_account(alice, name="Synthetic Alice Card", **lent)
    bob_card = make_account(bob, name="Synthetic Bob Card", **lent)
    alice_purchase = make_transaction(alice, alice_card, amount_minor=-5000, description="Synthetic purchase")
    alice_refund = make_transaction(alice, alice_card, amount_minor=1500, description="Synthetic return credit")
    bob_purchase = make_transaction(bob, bob_card, amount_minor=-4000, description="Synthetic purchase")
    bob_refund = make_transaction(bob, bob_card, amount_minor=2000, description="Synthetic return credit")
    link_refund(alice, alice_refund.pk, bob_purchase.pk)
    link_refund(bob, bob_refund.pk, alice_purchase.pk)
    leave_household(alice)
    assert not Account.objects.visible_to(bob).filter(pk=alice_card.pk).exists()
    assert not Account.objects.visible_to(alice).filter(pk=bob_card.pk).exists()
    return alice, bob, alice_card, bob_card, alice_purchase


def _spy_on_account_locks(monkeypatch):
    locked = []
    lock_in_pk_order = lifecycle_services._lock_accounts_in_pk_order

    def spy(account_ids):
        account_ids = list(account_ids)
        locked.extend(account_ids)
        return lock_in_pk_order(account_ids)

    monkeypatch.setattr(lifecycle_services, "_lock_accounts_in_pk_order", spy)
    return locked


def test_archiving_an_account_locks_the_accounts_of_its_originals_refunds(monkeypatch):
    alice, _bob, alice_card, bob_card, _purchase = _cross_linked_accounts_of_former_members()
    locked = _spy_on_account_locks(monkeypatch)

    archive_account(alice, alice_card.pk)

    assert bob_card.pk in locked


def test_undoing_an_import_locks_the_accounts_of_its_originals_refunds(monkeypatch):
    alice, _bob, alice_card, bob_card, purchase = _cross_linked_accounts_of_former_members()
    locked = _spy_on_account_locks(monkeypatch)

    undo_import_batch(alice, alice_card.pk, purchase.import_batch_id)

    assert bob_card.pk in locked
    assert not RefundLink.objects.filter(original=purchase).exists()


@pytest.mark.django_db(transaction=True)
def test_former_members_archiving_cross_linked_accounts_concurrently_do_not_deadlock():
    if connection.vendor != "postgresql":
        pytest.skip("row-lock ordering can only be exercised on PostgreSQL")

    alice, bob, alice_card, bob_card, _purchase = _cross_linked_accounts_of_former_members()
    alice_paused = threading.Event()
    release_alice = threading.Event()
    bob_started = threading.Event()
    bob_done = threading.Event()
    pids = {}
    errors = []
    drop_links = refund_links.drop_refund_links_to_originals

    def pause_alice_before_dropping(original_ids, actor):
        # Alice holds her account's rows here, about to write history on Bob's refund.
        if actor.pk == alice.pk:
            alice_paused.set()
            assert release_alice.wait(timeout=30)
        return drop_links(original_ids, actor)

    def archive(person, account, role, started=None, done=None):
        try:
            pids[role] = backend_pid()
            if started is not None:
                started.set()
            archive_account(person, account.pk)
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            if done is not None:
                done.set()
            connections.close_all()

    with patch.object(refund_links, "drop_refund_links_to_originals", pause_alice_before_dropping):
        alice_archiving = threading.Thread(target=archive, args=(alice, alice_card, "alice"))
        alice_archiving.start()
        bob_archiving = threading.Thread(target=archive, args=(bob, bob_card, "bob", bob_started, bob_done))
        try:
            assert alice_paused.wait(timeout=10)
            bob_archiving.start()
            assert bob_started.wait(timeout=10)
            wait_until_blocked_by(pids["bob"], pids["alice"], bob_done, errors)
        finally:
            release_alice.set()
            alice_archiving.join(timeout=30)
            bob_archiving.join(timeout=30)

    assert errors == []
    assert not RefundLink.objects.exists()
    assert set(Account.objects.values_list("status", flat=True)) == {Account.Status.ARCHIVED}
