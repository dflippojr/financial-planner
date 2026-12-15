"""Refund linking, category edits and split labels use only categories the member can see.

A member who leaves a household keeps their private rows, but the household's
categories (and any later renames) stay hidden from them. Linking a refund,
clearing or setting a category, and the split part choices all go through one
actor-scoped category boundary: a hidden category is never written onto a row
by that member, and its current name is never shown to them or recorded in
correction history.
"""

import pytest
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.urls import reverse

from finance.category_services import assign_category, rename_category
from finance.lifecycle_services import leave_household
from finance.models import RefundLink, Transaction, TransactionCorrectionHistory
from finance.refund_links import apply_inherited_category
from finance.splits import split_transaction, unsplit_transaction
from tests.test_bulk_edit import dining, groceries, make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

NEW_NAME = "Synthetic Renamed After Exit"


def _client(person):
    client = Client()
    client.force_login(person.user)
    return client


def _history(txn):
    return list(
        TransactionCorrectionHistory.objects.filter(transaction=txn)
        .order_by("pk")
        .values_list("field_name", "previous_description", "new_description")
    )


def _category_history(txn):
    return [row for row in _history(txn) if row[0] == TransactionCorrectionHistory.Field.CATEGORY]


def _edit_page(person, txn, **params):
    response = _client(person).get(reverse("transaction-edit", args=[txn.pk]), params)
    assert response.status_code == 200
    return response.content.decode()


def _member_with_categorized_purchase():
    """A's private purchase is in H's Groceries; A's private refund is in H's Dining."""
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    purchase = make_transaction(owner, account, description="SYNTHETIC STORE")
    assign_category(owner, purchase.pk, groceries(household).pk)
    refund = make_transaction(owner, account, amount_minor=300, description="SYNTHETIC RETURN")
    assign_category(owner, refund.pk, dining(household).pk)
    return owner, other, household, purchase, refund


def _member_with_split_purchase():
    """A's private purchase is split across H's Groceries and Dining; A's refund is uncategorized."""
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    purchase = make_transaction(owner, account, description="SYNTHETIC STORE")
    split_transaction(
        owner,
        purchase.pk,
        [(groceries(household).pk, -600), (dining(household).pk, -400)],
    )
    refund = make_transaction(owner, account, amount_minor=300, description="SYNTHETIC RETURN")
    groceries_part = purchase.splits.get(category=groceries(household))
    return owner, other, household, purchase, refund, groceries_part


def _leave_and_rename(owner, other, category):
    leave_household(owner)
    rename_category(other, category.pk, NEW_NAME)


def _link(owner, refund, original, part=None):
    data = {"original": original.pk}
    if part is not None:
        data["original_part"] = part.pk
    return _client(owner).post(reverse("transaction-link-refund", args=[refund.pk]), data)


# Whole-purchase link


def test_linking_a_refund_keeps_its_category_when_the_purchase_category_is_hidden():
    owner, other, household, purchase, refund = _member_with_categorized_purchase()
    hidden = groceries(household)
    _leave_and_rename(owner, other, hidden)
    before = _category_history(refund)

    response = _link(owner, refund, purchase)

    assert response.status_code == 302
    assert RefundLink.objects.filter(refund=refund, original=purchase).exists()
    refund.refresh_from_db()
    assert refund.category_id == dining(household).pk
    assert refund.category_source == Transaction.CategorySource.MANUAL
    assert _category_history(refund) == before
    assert not any(NEW_NAME in str(row) for row in _history(refund))
    assert NEW_NAME not in _edit_page(owner, refund)


def test_linking_a_refund_still_inherits_the_purchase_category_while_a_member():
    owner, _other, household, purchase, refund = _member_with_categorized_purchase()

    response = _link(owner, refund, purchase)

    assert response.status_code == 302
    refund.refresh_from_db()
    assert refund.category_id == groceries(household).pk
    assert refund.category_source == Transaction.CategorySource.INHERITED
    assert _history(refund)[-2:] == [
        (TransactionCorrectionHistory.Field.REFUND_LINK, "unlinked", "linked"),
        (TransactionCorrectionHistory.Field.CATEGORY, "Dining", "Groceries"),
    ]


# Split-part link


def test_linking_a_refund_to_a_split_part_keeps_its_category_when_the_part_category_is_hidden():
    owner, other, household, purchase, refund, part = _member_with_split_purchase()
    _leave_and_rename(owner, other, groceries(household))

    response = _link(owner, refund, purchase, part)

    assert response.status_code == 302
    link = RefundLink.objects.get(refund=refund)
    assert link.original_id == purchase.pk
    assert link.original_part_id == part.pk
    refund.refresh_from_db()
    assert refund.category_id is None
    assert refund.category_source != Transaction.CategorySource.INHERITED
    assert _category_history(refund) == []
    assert not any(NEW_NAME in str(row) for row in _history(refund))


def test_linking_a_refund_to_a_split_part_still_inherits_while_a_member():
    owner, _other, household, purchase, refund, part = _member_with_split_purchase()

    response = _link(owner, refund, purchase, part)

    assert response.status_code == 302
    refund.refresh_from_db()
    assert refund.category_id == groceries(household).pk
    assert refund.category_source == Transaction.CategorySource.INHERITED
    assert _category_history(refund) == [(TransactionCorrectionHistory.Field.CATEGORY, "Uncategorized", "Groceries")]


# Split part choices on the link form


def test_split_part_choices_never_show_a_hidden_category_name():
    owner, other, household, purchase, refund, part = _member_with_split_purchase()
    _leave_and_rename(owner, other, groceries(household))

    body = _edit_page(owner, refund, original=purchase.pk)

    assert f'value="{part.pk}"' in body
    assert NEW_NAME not in body
    assert "Groceries" not in body


def test_split_part_choices_name_visible_categories_while_a_member():
    owner, _other, _household, purchase, refund, part = _member_with_split_purchase()

    body = _edit_page(owner, refund, original=purchase.pk)

    assert f'value="{part.pk}"' in body
    assert "Groceries" in body
    assert "Dining" in body


# Direct category edits on a refund


def _linked_refund_in_hidden_category():
    owner, other, household, purchase, refund = _member_with_categorized_purchase()
    _link(owner, refund, purchase)
    refund.refresh_from_db()
    assert refund.category_id == groceries(household).pk
    _leave_and_rename(owner, other, groceries(household))
    return owner, household, refund


def test_clearing_a_refund_category_never_records_a_hidden_category_name():
    owner, _household, refund = _linked_refund_in_hidden_category()

    response = _client(owner).post(reverse("transaction-categorize", args=[refund.pk]), {"category": ""})

    assert response.status_code == 302
    refund.refresh_from_db()
    assert refund.category_id is None
    assert not any(NEW_NAME in str(row) for row in _history(refund))
    assert NEW_NAME not in _edit_page(owner, refund)


def test_setting_a_refund_category_never_records_a_hidden_category_name():
    owner, _household, refund = _linked_refund_in_hidden_category()
    # A new household of the former member's own, with its own categories.
    new_home = make_household(owner, name="Synthetic New Household")

    response = _client(owner).post(
        reverse("transaction-categorize", args=[refund.pk]), {"category": dining(new_home).pk}
    )

    assert response.status_code == 302
    refund.refresh_from_db()
    assert refund.category_id == dining(new_home).pk
    assert _category_history(refund)[-1][1:] == ("Uncategorized", "Dining")
    assert not any(NEW_NAME in str(row) for row in _history(refund))


def test_assign_category_checks_the_target_after_taking_the_household_lock(monkeypatch):
    import finance.category_services as category_services

    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    txn = make_transaction(owner, account)
    target = groceries(household).pk
    real_lock = category_services.lock_actor_household

    def exit_before_lock(person):
        # The member leaves between the request and the lock: the target is hidden by then.
        monkeypatch.setattr(category_services, "lock_actor_household", real_lock)
        leave_household(owner)
        return real_lock(person)

    monkeypatch.setattr(category_services, "lock_actor_household", exit_before_lock)

    with pytest.raises(PermissionDenied):
        assign_category(owner, txn.pk, target)

    txn.refresh_from_db()
    assert txn.category_id is None


# The boundary itself


def test_inherited_category_write_refuses_a_hidden_category_without_a_caller_check():
    owner, other, household, _purchase, refund = _member_with_categorized_purchase()
    hidden = groceries(household)
    _leave_and_rename(owner, other, hidden)
    hidden.refresh_from_db()
    before = _history(refund)

    apply_inherited_category(owner, refund, hidden)

    refund.refresh_from_db()
    assert refund.category_id == dining(household).pk
    assert refund.category_source == Transaction.CategorySource.MANUAL
    assert _history(refund) == before


def test_unsplit_history_never_names_a_hidden_category():
    owner, other, household, purchase, _refund, _part = _member_with_split_purchase()
    _leave_and_rename(owner, other, groceries(household))
    new_home = make_household(owner, name="Synthetic New Household")

    unsplit_transaction(owner, purchase.pk, dining(new_home).pk)

    assert not any(NEW_NAME in str(row) for row in _history(purchase))
    assert _category_history(purchase)[-1][2] == "Dining"
