"""Owner decision 2026-11-29: refunds of excluded pair legs are neutral (#620)."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from finance.ledger_counting import income_and_spending_totals
from finance.lifecycle_services import archive_account, delete_account
from finance.csv_import.services import undo_import_batch
from finance.models import Account, DeletedRefundLink, RefundLink, RefundLinkDrop, TransactionCorrectionHistory, TransferPair
from finance.refund_links import link_refund
from finance.transfer_pairing import confirm_transfer_pair, refresh_transfer_pairs
from finance.untracked_transfers import mark_untracked_transfer
from tests.test_categorization import make_account, make_household, make_person, make_transaction
from tests.test_refund_totals import _household_totals, _link_state, _private_refund_of_bobs_pair, _totals

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("mark_kind", ["untracked", "transfer", "card_payment"])
def test_a_neutral_deleted_refund_can_be_relinked_from_the_edit_view(mark_kind):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    original = make_transaction(owner, account, amount_minor=-5000)
    refund = make_transaction(owner, account, amount_minor=2000)
    other = make_transaction(owner, account, amount_minor=-7000)
    link_refund(owner, refund.pk, original.pk)
    if mark_kind == "untracked":
        mark_untracked_transfer(owner, original.pk)
    else:
        counterpart = make_account(
            owner, name="Synthetic Counterpart",
            account_type=Account.Type.CREDIT_CARD if mark_kind == "card_payment" else Account.Type.SAVINGS,
        )
        make_transaction(owner, counterpart, amount_minor=5000)
        refresh_transfer_pairs(owner)
        confirm_transfer_pair(owner, TransferPair.objects.get().pk)
    assert DeletedRefundLink.objects.filter(refund=refund).exists()
    assert not RefundLink.objects.filter(refund=refund).exists()
    client = Client()
    client.force_login(owner.user)

    page = client.get(reverse("transaction-edit", args=[refund.pk]), {"original": other.pk})

    assert page.status_code == 200
    assert page.context["can_link_refund"]
    assert "Link a refund" in page.content.decode()
    assert page.context["selected_original"].pk == other.pk
    # A failed POST must preserve eligibility when it renders the edit page again.
    refused = client.post(reverse("transaction-link-refund", args=[refund.pk]), {"original": original.pk})
    assert refused.status_code == 200
    assert "Link a refund" in refused.content.decode()
    response = client.post(reverse("transaction-link-refund", args=[refund.pk]), {"original": other.pk})
    assert response.status_code == 302
    assert RefundLink.objects.get(refund=refund).original_id == other.pk
    assert not DeletedRefundLink.objects.filter(refund=refund).exists()


@pytest.mark.parametrize("global_delete", [False, True], ids=["member_drop", "deleted_link"])
@pytest.mark.parametrize("auto", [False, True], ids=["confirmed", "auto_marked"])
@pytest.mark.parametrize("card_payment", [False, True], ids=["transfer", "card_payment"])
def test_a_refund_of_a_later_marked_pair_is_neither_income_nor_spending(global_delete, auto, card_payment):
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    shared = {} if global_delete else {"scope": Account.Scope.HOUSEHOLD, "household": household}
    checking = make_account(alice, name="Synthetic Checking", **shared)
    refund_account = make_account(alice, name="Synthetic Refund Account", **shared)
    counterpart = make_account(
        alice, name="Synthetic Counterpart",
        account_type=Account.Type.CREDIT_CARD if card_payment else Account.Type.SAVINGS,
    )
    out_description = "SYN CARD PAYMENT" if card_payment else "SYN TRANSFER TO SAVINGS"
    in_description = "SYN THANK YOU" if card_payment else "SYN TRANSFER FROM CHECKING"
    original = make_transaction(
        alice, checking, amount_minor=-5000, description=out_description if auto else "Synthetic purchase",
    )
    refund = make_transaction(alice, refund_account, amount_minor=2000)
    link_refund(alice, refund.pk, original.pk)
    make_transaction(alice, counterpart, amount_minor=5000,
                     description=in_description if auto else "Synthetic deposit")
    bob_before = _totals(bob)
    household_before = [_household_totals(person) for person in (alice, bob)]

    refresh_transfer_pairs(alice)
    pair = TransferPair.objects.get()
    if not auto:
        confirm_transfer_pair(alice, pair.pk)
    pair.refresh_from_db()

    assert pair.status == (TransferPair.Status.AUTO_MARKED if auto else TransferPair.Status.CONFIRMED)
    assert pair.kind == (TransferPair.Kind.CARD_PAYMENT if card_payment else TransferPair.Kind.TRANSFER)
    assert _totals(bob) == bob_before
    assert [_household_totals(person) for person in (alice, bob)] == household_before
    assert _totals(alice) == (0, 0)
    # Selecting the refund alone must use the same neutral rule as the whole ledger.
    totals = income_and_spending_totals(alice, accounts=[refund_account])
    if global_delete:
        assert not RefundLink.objects.filter(refund=refund).exists()
        assert not RefundLinkDrop.objects.exists()
        assert (totals.income_minor, totals.spending_minor) == (0, 0)
    else:
        assert RefundLink.objects.filter(refund=refund).exists()
        assert list(RefundLinkDrop.objects.values_list("person_id", flat=True)) == [alice.pk]
        # This selection is household-only, so Alice and Bob retain the linked refund.
        assert (totals.income_minor, totals.spending_minor) == (0, -2000)


@pytest.mark.parametrize("private_original", [False, True], ids=["shared_original", "private_original"])
def test_a_refund_of_an_untracked_transfer_is_neither_income_nor_spending(private_original):
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    shared = {"scope": Account.Scope.HOUSEHOLD, "household": household}
    checking = make_account(alice, name="Synthetic Purchase Account", **({} if private_original else shared))
    card = make_account(alice, name="Synthetic Refund Account", **shared)
    original = make_transaction(alice, checking, amount_minor=-5000)
    refund = make_transaction(alice, card, amount_minor=2000)
    link_refund(alice, refund.pk, original.pk)

    mark_untracked_transfer(alice, original.pk)

    original.refresh_from_db()
    assert original.untracked_transfer
    assert not TransferPair.objects.exists()
    assert not RefundLink.objects.filter(refund=refund).exists()
    for person in (alice, bob):
        assert _totals(person) == (0, 0)
        assert _household_totals(person) == (0, 0)


@pytest.mark.parametrize("global_delete", [False, True], ids=["member_drop", "deleted_link"])
def test_the_repair_command_makes_a_stale_refund_neutral(global_delete):
    alice, bob, card, savings, refund = _private_refund_of_bobs_pair()
    household = refund.refund_link.original.account.household
    accounts = [card.pk, savings.pk] if global_delete else [card.pk]
    Account.objects.filter(pk__in=accounts).update(
        scope=Account.Scope.HOUSEHOLD, household=household, share_mode=Account.ShareMode.CO_OWNED,
    )
    assert _totals(bob) == (0, -2000)
    alice_before = _totals(alice)
    household_before = _household_totals(bob)

    call_command("repair_refund_links", stdout=StringIO())

    assert _totals(bob) == (0, 0)
    if global_delete:
        assert _totals(alice) == (0, 0)
        assert _household_totals(bob) == (0, 0)
        assert not RefundLink.objects.filter(refund=refund).exists()
    else:
        assert _totals(alice) == alice_before
        assert _household_totals(bob) == household_before
        assert RefundLinkDrop.objects.filter(person=bob).exists()
    state = _link_state(refund)
    call_command("repair_refund_links", stdout=StringIO())
    assert _link_state(refund) == state
    assert _totals(bob) == (0, 0)


@pytest.mark.parametrize(
    ("kind", "identity", "neutral", "ambiguous"),
    [
        ("pair", "column", True, 0),
        ("pair", "label", True, 0),
        ("untracked", "column", True, 0),
        ("edited_transfer", "column", True, 0),
        ("untracked", "label", True, 0),
        ("archive", "column", False, 0),
        ("archive_marked", "column", False, 0),
        ("import_undo", "column", False, 0),
        ("delete", "column", False, 0),
        ("untracked", "unnamed", False, 1),
        ("untracked", "conflict", False, 1),
        ("untracked", "overflow", False, 1),
        ("untracked", "negative", False, 1),
        ("untracked", "zero", False, 1),
        ("untracked", "member_only", False, 1),
        ("untracked", "later_link", False, 1),
        ("unmarked", "column", False, 1),
    ],
)
def test_historical_repair_uses_only_named_unambiguous_originals(kind, identity, neutral, ambiguous):
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    shared = {"scope": Account.Scope.HOUSEHOLD, "household": household}
    original_account = make_account(alice, name="Synthetic Original", **shared)
    card = make_account(alice, name="Synthetic Refund", **shared)
    original = make_transaction(alice, original_account, amount_minor=-5000, description="SYN TRANSFER TO SAVINGS")
    refund = make_transaction(alice, card, amount_minor=2000)
    link_refund(alice, refund.pk, original.pk)
    if kind == "pair":
        savings = make_account(alice, name="Synthetic Savings", account_type=Account.Type.SAVINGS, **shared)
        make_transaction(alice, savings, amount_minor=5000, description="SYN TRANSFER FROM CHECKING")
        refresh_transfer_pairs(alice)
    elif kind in ("untracked", "edited_transfer"):
        mark_untracked_transfer(alice, original.pk)
        if kind == "edited_transfer":
            # The explicit identity and current transfer mark settle the case;
            # a later amount correction does not erase that fact.
            type(original).objects.filter(pk=original.pk).update(amount_minor=5000)
    elif kind in ("archive", "archive_marked"):
        if kind == "archive_marked":
            mark_untracked_transfer(alice, original.pk)
        archive_account(alice, original_account.pk)
    elif kind == "import_undo":
        undo_import_batch(alice, original_account.pk, original.import_batch_id)
    elif kind == "delete":
        TransactionCorrectionHistory.objects.create(
            transaction=refund, actor=alice, field_name="refund_link",
            previous_description="linked", new_description="unlinked", refund_original_id=original.pk,
        )
        delete_account(alice, original_account.pk)
    else:
        RefundLink.objects.filter(refund=refund).delete()
        TransactionCorrectionHistory.objects.create(
            transaction=refund, actor=alice, field_name="refund_link",
            previous_description="linked", new_description="unlinked", refund_original_id=original.pk,
        )
    # Restore the facts of a historical deletion, without the new provenance table.
    DeletedRefundLink.objects.filter(refund=refund).delete()
    history = TransactionCorrectionHistory.objects.filter(
        transaction=refund, field_name="refund_link", new_description="unlinked",
    ).latest("pk")
    if identity in ("label", "conflict"):
        history.previous_description = f"linked (original transaction #{original.pk})"
        history.refund_original_id = None if identity == "label" else original.pk + 100000
    elif identity == "unnamed":
        history.refund_original_id = None
    elif identity == "overflow":
        history.previous_description = "linked (original transaction #9999999999999999999)"
        history.refund_original_id = None
    elif identity in ("negative", "zero"):
        history.refund_original_id = -1 if identity == "negative" else 0
    elif identity == "member_only":
        history.only_for = alice
    history.save()
    if identity == "later_link":
        TransactionCorrectionHistory.objects.create(
            transaction=refund, actor=alice, field_name="refund_link",
            previous_description="unlinked", new_description="linked", refund_original_id=original.pk,
        )
    assert not RefundLink.objects.filter(refund=refund).exists()
    income_before = _totals(bob)[0]
    assert income_before == 2000
    output = StringIO()

    call_command("repair_refund_links", stdout=output)

    assert output.getvalue().splitlines()[-1] == f"Ambiguous historical refunds left as income: {ambiguous}."
    assert DeletedRefundLink.objects.filter(refund=refund).exists() == neutral
    assert _totals(bob)[0] == (0 if neutral else income_before)
    before = _link_state(refund), list(DeletedRefundLink.objects.values_list("pk", "refund_id", "original_id"))
    second = StringIO()
    call_command("repair_refund_links", stdout=second)
    assert second.getvalue() == output.getvalue()
    assert (_link_state(refund), list(DeletedRefundLink.objects.values_list("pk", "refund_id", "original_id"))) == before


def test_neutral_refund_uses_the_same_rule_in_reports_and_exports():
    import csv
    import io
    from datetime import date

    from finance.ledger_counting import excluded_transfer_ids, income_and_spending_by_account, income_and_spending_by_window
    from finance.transaction_export import iter_transaction_csv
    from finance.transaction_filters import visible_transaction_queryset

    alice = make_person("alice")
    make_household(alice)
    original_account = make_account(alice, name="Synthetic Original")
    card = make_account(alice, name="Synthetic Refund")
    original = make_transaction(alice, original_account, amount_minor=-5000)
    refund = make_transaction(alice, card, amount_minor=2000)
    link_refund(alice, refund.pk, original.pk)
    mark_untracked_transfer(alice, original.pk)

    assert refund.pk in excluded_transfer_ids(alice)
    assert income_and_spending_by_account(alice, [card])[card.pk] == (0, 0)
    window = income_and_spending_by_window(alice, [(date(2026, 1, 1), date(2026, 1, 31))])[0]
    assert window == (0, 0)
    exported = b"".join(iter_transaction_csv(visible_transaction_queryset(alice).filter(pk=refund.pk), alice))
    row = next(csv.DictReader(io.StringIO(exported.decode())))
    assert row["excluded_from_income_and_spending"] == "true"
