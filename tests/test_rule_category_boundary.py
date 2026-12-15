"""Rule history names only categories the member can see."""

import pytest
from django.utils import timezone

from finance.lifecycle_services import leave_household
from finance.category_services import rename_category
from finance.models import CategoryRule, Transaction, TransactionCorrectionHistory
from finance.rule_services import apply_enabled_rules_to_transactions, apply_rule, preview_rule, save_category_rule
from tests.test_bulk_edit import groceries, make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

NEW_NAME = "Synthetic Renamed After Exit"


def _rule(person, category, text):
    return save_category_rule(
        person, owner_kind="personal", description_contains=text, account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=category.pk, priority=1,
    )


def _purchase_whose_category_was_renamed_after_exit():
    """A's private purchase holds H's Groceries; A leaves H, B renames it, A joins H2."""
    owner, other = make_person("owner"), make_person("other")
    household = make_household(owner, other)
    account = make_account(owner)
    purchase = make_transaction(owner, account, description="SYNTHETIC KROGER")
    first = _rule(owner, groceries(household), "kroger")
    apply_rule(owner, first.pk)
    purchase.refresh_from_db()
    assert purchase.category_id == groceries(household).pk
    assert purchase.category_source == Transaction.CategorySource.RULE

    leave_household(owner)
    rename_category(other, groceries(household).pk, NEW_NAME)
    new_household = make_household(owner, name="Synthetic Second")
    second = _rule(owner, groceries(new_household), "synthetic kroger")
    return owner, purchase, second


def _assert_history_hides_the_renamed_category(purchase):
    rows = list(
        TransactionCorrectionHistory.objects.filter(transaction=purchase)
        .values_list("previous_description", "new_description")
    )
    assert not any(NEW_NAME in (prev or "") + (new or "") for prev, new in rows), rows
    assert rows[-1] == ("Uncategorized", "Groceries (rule: synthetic kroger)")


def test_rule_history_shows_only_categories_the_member_can_see():
    owner, purchase, second = _purchase_whose_category_was_renamed_after_exit()
    _, matches = preview_rule(owner, second.pk)
    assert purchase.pk in {item.pk for item in matches}
    apply_rule(owner, second.pk)

    _assert_history_hides_the_renamed_category(purchase)


def test_import_time_rule_history_shows_only_categories_the_member_can_see():
    # The path CSV import and SimpleFIN sync reach: only confirmed rules apply.
    owner, purchase, second = _purchase_whose_category_was_renamed_after_exit()
    CategoryRule.objects.filter(pk=second.pk).update(confirmed_at=timezone.now())
    applications = apply_enabled_rules_to_transactions(owner, [purchase])
    assert [application.rule_id for application in applications] == [second.pk]

    _assert_history_hides_the_renamed_category(purchase)
