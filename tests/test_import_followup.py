"""An import's follow-up (transfers, rules, suggestions, alerts) is completed later when it fails (#954).

A file import and a manual entry commit their rows first and then run
categorize_imported_batch as a separate step. These tests make that step raise
once and check that the next import into the account, or the daily pass,
finishes it. All data is synthetic.
"""
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse

from finance import transfer_pairing
from finance.alert_services import run_daily_alert_pass
from finance.manual_entry_services import add_manual_transaction
from finance.models import Category, Transaction, TransferPair
from finance.rule_services import apply_rule, save_category_rule
from tests.test_categorization import make_account, make_household, make_person, make_transaction
from tests.test_csv_import_views import commit_data, staging_settings, upload  # noqa: F401 - fixture

CHECKING_CSV = (
    b"When,Memo,Amount,Currency\n"
    b"09/27/2026,SYNTHETIC GROCER,-25.00,USD\n"
    b"09/27/2026,SYNTHETIC TRANSFER TO SAVINGS,-1000.00,USD\n"
)


class FollowUpFailed(Exception):
    """Stands in for any failure after the import committed."""


def failing_refresh(times):
    """Patch refresh_transfer_pairs to raise the first `times` calls, then behave normally."""
    original = transfer_pairing.refresh_transfer_pairs
    calls = {"n": 0}

    def refresh(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= times:
            raise FollowUpFailed("synthetic follow-up failure")
        return original(*args, **kwargs)

    return patch.object(transfer_pairing, "refresh_transfer_pairs", side_effect=refresh)


def household_with_rule(person):
    household = make_household(person)
    groceries = Category.objects.get(household=household, name="Groceries")
    rule = save_category_rule(
        person, owner_kind="personal", description_contains="grocer", account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=groceries.pk, priority=0,
    )
    apply_rule(person, rule.pk)
    return household, groceries


def savings_leg(person, savings, transaction_date):
    return make_transaction(
        person, savings, transaction_date=transaction_date, amount_minor=100000,
        description="Synthetic transfer from checking",
    )


def pair_for(row):
    return TransferPair.objects.filter(leg_a=row).first() or TransferPair.objects.filter(leg_b=row).first()


@pytest.mark.django_db
def test_reimport_after_a_failed_follow_up_pairs_transfers_and_applies_rules(staging_settings):  # noqa: F811
    person = make_person("owner")
    _household, groceries = household_with_rule(person)
    checking = make_account(person, name="Synthetic Checking")
    savings = make_account(person, name="Synthetic Savings", account_type="savings")
    savings_leg(person, savings, date(2026, 9, 27))
    client = Client()
    client.force_login(person.user)
    preview_url = reverse("csv-import-preview", args=(checking.pk,))

    token = upload(client, checking, CHECKING_CSV).context["mapping_form"].initial["token"]
    with failing_refresh(1), pytest.raises(FollowUpFailed):
        client.post(preview_url, commit_data(token))
    # The rows committed, but nothing after them ran.
    grocer = Transaction.objects.get(account=checking, description="SYNTHETIC GROCER")
    leg = Transaction.objects.get(account=checking, amount_minor=-100000)
    assert grocer.category_id is None
    assert pair_for(leg) is None

    # The same file again: every row is a duplicate, so it stores nothing new.
    token = upload(client, checking, CHECKING_CSV).context["mapping_form"].initial["token"]
    client.post(preview_url, commit_data(token))
    assert Transaction.objects.filter(account=checking, status="active").count() == 2

    grocer.refresh_from_db()
    assert (grocer.category_id, grocer.category_source) == (groceries.pk, Transaction.CategorySource.RULE)
    assert pair_for(leg) is not None


@pytest.mark.django_db
def test_daily_pass_completes_a_manual_entry_whose_follow_up_failed():
    person = make_person("owner")
    _household, groceries = household_with_rule(person)
    checking = make_account(person, name="Synthetic Checking")
    savings = make_account(person, name="Synthetic Savings", account_type="savings")
    day = date(2026, 9, 27)
    savings_leg(person, savings, day)

    with failing_refresh(2):
        with pytest.raises(FollowUpFailed):
            add_manual_transaction(
                person, checking.pk, transaction_date=day, amount_minor=-100000,
                description="Synthetic transfer to savings",
            )
        with pytest.raises(FollowUpFailed):
            add_manual_transaction(
                person, checking.pk, transaction_date=day, amount_minor=-2500, description="Synthetic grocer",
            )
    leg = Transaction.objects.get(account=checking, amount_minor=-100000)
    grocer = Transaction.objects.get(account=checking, amount_minor=-2500)
    assert pair_for(leg) is None
    assert grocer.category_id is None

    run_daily_alert_pass(now=leg.created_at + timedelta(hours=1))

    grocer.refresh_from_db()
    assert (grocer.category_id, grocer.category_source) == (groceries.pk, Transaction.CategorySource.RULE)
    assert pair_for(leg) is not None
