"""Amount corrections preserve the signs of both ends of a refund link (#831)."""

from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction as database_transaction
from django.test import Client
from django.urls import reverse

from finance.account_locks import lock_account
from finance.lifecycle_services import lock_actor_household
from finance.ledger_counting import income_and_spending_by_window
from finance.models import Account, RefundLink, Transaction, TransactionCorrectionHistory
from finance.refund_links import link_refund
from finance.transaction_services import correct_transaction
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

AMOUNT_ERROR = "Unlink the refund before changing an amount to an incompatible sign or zero."
INVALID_AMOUNTS = [("original", "100.00"), ("original", "0"), ("refund", "-25.00"), ("refund", "0")]
JANUARY = {"date_from": date(2026, 1, 1), "date_to": date(2026, 1, 31)}


def _monthly_totals(person):
    # Exercise the same ledger sums without also calculating unused category
    # and split-category reports for every case in the correction matrix.
    return income_and_spending_by_window(person, [(JANUARY["date_from"], JANUARY["date_to"])])[0]


def _linked_transactions(side, private_counterpart):
    alice, bob = make_person("alice"), make_person("bob")
    household = make_household(alice, bob)
    joint = make_account(alice, scope=Account.Scope.HOUSEHOLD, household=household)
    counterpart = make_account(bob, name="SYN-HIDDEN-ACCOUNT") if private_counterpart else joint
    original = make_transaction(
        bob, counterpart if side == "refund" else joint,
        amount_minor=-10000,
        description="SYN-HIDDEN-PURCHASE" if private_counterpart and side == "refund" else "Synthetic purchase",
    )
    refund = make_transaction(
        bob, counterpart if side == "original" else joint,
        amount_minor=2500,
        description="SYN-HIDDEN-REFUND" if private_counterpart and side == "original" else "Synthetic refund",
    )
    link_refund(bob, refund.pk, original.pk)
    return alice, bob, original, refund, original if side == "original" else refund


def _correct(actor, txn, amount, *, new_date=date(2026, 2, 3)):
    with database_transaction.atomic():
        lock_actor_household(actor)
        lock_account(txn.account_id)
        locked = Transaction.objects.select_for_update().get(pk=txn.pk)
        return correct_transaction(actor, locked, {
            "transaction_date": new_date,
            "description": "Synthetic corrected description",
            "amount": Decimal(amount),
        })


@pytest.mark.parametrize("side,amount", INVALID_AMOUNTS)
@pytest.mark.parametrize("private_counterpart", [False, True])
@pytest.mark.parametrize("through_page", [False, True])
def test_incompatible_refund_amount_correction_is_rejected(side, amount, private_counterpart, through_page):
    alice, bob, original, refund, edited = _linked_transactions(side, private_counterpart)
    previous = (edited.transaction_date, edited.description, edited.amount_minor, edited.original_fields)
    history = list(TransactionCorrectionHistory.objects.order_by("pk").values())

    if through_page:
        client = Client()
        client.force_login(alice.user)
        response = client.post(reverse("transaction-edit", args=[edited.pk]), {
            "transaction_date": "2026-02-03", "description": "Synthetic corrected description", "amount": amount,
        })
        assert response.status_code == 200
        assert response.context["form"].errors["amount"] == [AMOUNT_ERROR]
        assert b"SYN-HIDDEN" not in response.content
    else:
        with pytest.raises(ValidationError) as error:
            _correct(alice, edited, amount)
        assert error.value.messages == [AMOUNT_ERROR]

    edited.refresh_from_db()
    assert (edited.transaction_date, edited.description, edited.amount_minor, edited.original_fields) == previous
    assert list(TransactionCorrectionHistory.objects.order_by("pk").values()) == history
    assert RefundLink.objects.filter(original=original, refund=refund).exists()
    original.refresh_from_db()
    refund.refresh_from_db()
    assert original.amount_minor < 0 < refund.amount_minor
    assert _monthly_totals(bob) == (0, 7500)


@pytest.mark.parametrize("side,amount,expected", [
    ("original", "-120.00", 9500), ("refund", "30.00", 7000),
    ("original", "-100.00", 7500), ("refund", "25.00", 7500),
])
def test_compatible_refund_correction_keeps_link_and_records_history(side, amount, expected):
    alice, bob, original, refund, edited = _linked_transactions(side, False)
    history_ids = set(TransactionCorrectionHistory.objects.values_list("pk", flat=True))
    previous_amount = edited.amount_minor
    # Keep both rows in the same report month while exercising all corrected fields.
    _correct(alice, edited, amount, new_date=date(2026, 1, 3))

    edited.refresh_from_db()
    assert edited.amount_minor == int(Decimal(amount) * 100)
    assert edited.transaction_date == date(2026, 1, 3)
    assert edited.description == "Synthetic corrected description"
    assert RefundLink.objects.filter(original=original, refund=refund).exists()
    history = TransactionCorrectionHistory.objects.exclude(pk__in=history_ids)
    fields = {"transaction_date", "description"}
    if previous_amount != edited.amount_minor:
        fields.add("amount_minor")
        amount_history = history.get(field_name="amount_minor")
        assert (amount_history.previous_amount_minor, amount_history.new_amount_minor) == (
            previous_amount, edited.amount_minor,
        )
    assert set(history.values_list("field_name", flat=True)) == fields
    assert set(history.values_list("actor_id", flat=True)) == {alice.pk}
    assert _monthly_totals(bob) == (0, expected)


@pytest.mark.parametrize("amount,expected", [("100.00", (10000, 0)), ("0", (0, 0)), ("-25.00", (0, 2500))])
def test_unlinked_amount_corrections_can_change_sign_or_become_zero(amount, expected):
    alice = make_person("alice")
    make_household(alice)
    txn = make_transaction(alice, make_account(alice), amount_minor=-10000)

    _correct(alice, txn, amount, new_date=date(2026, 1, 3))

    txn.refresh_from_db()
    assert txn.amount_minor == int(Decimal(amount) * 100)
    assert _monthly_totals(alice) == expected
