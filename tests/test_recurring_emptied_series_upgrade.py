"""Upgrading removes confirmed series left with no charges, keeping a member's own
cancelled bills. Synthetic data only."""

import re
from decimal import Decimal
from importlib import import_module

import pytest
from django.apps import apps
from django.db import connection
from django.db import transaction as database_transaction
from django.test.utils import CaptureQueriesContext

from finance.account_locks import lock_account
from finance.export import collect_export_tables
from finance.lifecycle_services import archive_account, lock_actor_household
from finance.models import Account, RecurringSeries, RecurringSeriesMember, Transaction
from finance.recurring_services import (
    create_manual_series,
    refresh_recurring_series,
    series_with_others_charges,
)
from finance.transaction_services import correct_transaction
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction
from tests.test_recurring_emptied_series import NOTE, confirmed_with_note, household_with_lent_account

pytestmark = pytest.mark.django_db

repair = import_module("finance.migrations.0101_remove_confirmed_series_without_charges")

NOT_IN_SUBQUERY = re.compile(r"NOT \([^()]* IN \(SELECT", re.IGNORECASE)
NOT_EXISTS = re.compile(r"NOT \(?EXISTS", re.IGNORECASE)


def run_repair(capsys):
    repair.remove_confirmed_series_without_charges(apps, None)
    return capsys.readouterr().out.strip()


def removed(count):
    return f"confirmed recurring series without charges removed: {count}"


def correct_description(actor, row, description):
    with database_transaction.atomic():
        lock_actor_household(actor)
        lock_account(row.account_id)
        locked = Transaction.objects.select_for_update().get(pk=row.pk)
        correct_transaction(actor, locked, {
            "transaction_date": locked.transaction_date,
            "description": description,
            "amount": Decimal(locked.amount_minor) / 100,
        })


def corrected_series(person, account):
    """A confirmed series with a note whose charges' descriptions were all corrected."""
    series, rows = confirmed_with_note(person, account, description="Synthetic Zqx Gym", amount_minor=-4321)
    for row in rows:
        correct_description(person, row, "Zqx Fitness Club")
    refresh_recurring_series(person)
    series.refresh_from_db()
    # The series keeps its charges and follows their corrected descriptions.
    assert series.members.count() == 4
    assert (series.display_name, series.merchant_key) == ("Zqx Fitness Club", "zqx fitness club")
    return series


def named_as_an_earlier_version_left_it(series):
    """An earlier version kept the name and merchant a series was confirmed under."""
    RecurringSeries.objects.filter(pk=series.pk).update(
        display_name="Synthetic Zqx Gym", merchant_key="synthetic zqx gym"
    )


def empty_by_hand(series):
    """The state an earlier refresh left behind: no member rows, inactive."""
    series.members.all().delete()
    RecurringSeries.objects.filter(pk=series.pk).update(is_active=False)


def archived_corrected_bill():
    blair = make_person("blair")
    card = make_account(blair, name="Synthetic Blair Card")
    series = corrected_series(blair, card)
    archive_account(blair, card.pk)
    refresh_recurring_series(blair)
    series.refresh_from_db()
    return blair, series


def test_an_own_bill_whose_descriptions_were_corrected_stays_cancelled_when_its_card_is_archived():
    blair, series = archived_corrected_bill()

    assert not series.members.exists() and series.is_active is False
    assert series.display_name == "Zqx Fitness Club" and series.note == NOTE
    assert [row["display_name"] for row in collect_export_tables(blair)["recurring_series"]] == ["Zqx Fitness Club"]


def test_upgrade_keeps_an_own_bill_whose_descriptions_were_corrected(capsys):
    blair, series = archived_corrected_bill()
    named_as_an_earlier_version_left_it(series)
    assert not series.members.exists() and series.is_active is False

    assert run_repair(capsys) == removed(0)

    series.refresh_from_db()
    assert series.display_name == "Synthetic Zqx Gym" and series.note == NOTE
    assert [row["display_name"] for row in collect_export_tables(blair)["recurring_series"]] == ["Synthetic Zqx Gym"]


@pytest.mark.parametrize("holder", ["co_owned_account", "housemates_private_card"])
def test_corrected_descriptions_outside_the_members_own_accounts_do_not_keep_a_series(capsys, holder):
    alex, blair = make_person("alex"), make_person("blair")
    home = make_household(alex, blair)
    if holder == "co_owned_account":
        account = make_account(alex, name="Synthetic Co", scope=Account.Scope.HOUSEHOLD, household=home)
        series = corrected_series(alex, account)
    else:
        lent = make_account(
            blair, name="Synthetic Lent", scope=Account.Scope.HOUSEHOLD, household=home,
            share_mode=Account.ShareMode.LENT,
        )
        series = corrected_series(alex, lent)
        card = make_account(blair, name="Synthetic Blair Card")
        row = make_transaction(blair, card, amount_minor=-4321, description="Synthetic Zqx Gym")
        correct_description(blair, row, "Zqx Fitness Club")
    named_as_an_earlier_version_left_it(series)
    empty_by_hand(series)

    assert run_repair(capsys) == removed(1)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


def test_upgrade_removes_a_series_whose_merchant_is_only_on_the_members_co_owned_account(capsys):
    alex, blair = make_person("alex"), make_person("blair")
    home = make_household(alex, blair)
    co_owned = make_account(alex, name="Synthetic Co", scope=Account.Scope.HOUSEHOLD, household=home)
    assert co_owned.share_mode == Account.ShareMode.CO_OWNED
    series, _rows = confirmed_with_note(alex, co_owned, description="Synthetic Co Gym", amount_minor=-1599)
    empty_by_hand(series)

    assert run_repair(capsys) == removed(1)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


def test_a_series_without_a_merchant_is_not_kept_by_an_own_charge_without_letters(capsys):
    owner, builder, lent = household_with_lent_account()
    rows = add_monthly_charges(owner, lent, description="1234 5678", amount_minor=-2500, count=3)
    series = create_manual_series(builder, "Synthetic Digits", "monthly", [row.pk for row in rows])
    assert series.merchant_key == ""
    own = make_account(builder, name="Synthetic Builder Card")
    make_transaction(builder, own, amount_minor=-100, description="9999")
    empty_by_hand(series)

    assert run_repair(capsys) == removed(1)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


def test_a_series_without_a_merchant_built_from_own_charges_is_removed_too(capsys):
    casey = make_person("casey")
    card = make_account(casey, name="Synthetic Casey Card")
    rows = add_monthly_charges(casey, card, description="1234 5678", amount_minor=-2500, count=3)
    series = create_manual_series(casey, "Synthetic Digits", "monthly", [row.pk for row in rows])
    assert series.merchant_key == ""
    archive_account(casey, card.pk)
    refresh_recurring_series(casey)
    assert not RecurringSeries.objects.get(pk=series.pk).members.exists()

    assert run_repair(capsys) == removed(1)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


def test_upgrade_keeps_a_series_that_gains_charges_while_it_runs(capsys, monkeypatch):
    _owner, builder, lent = household_with_lent_account()
    series, _rows = confirmed_with_note(builder, lent)
    empty_by_hand(series)
    card = make_account(builder, name="Synthetic Builder Card")
    newer = make_transaction(builder, card, amount_minor=-4321, description="Synthetic Newer Charge")
    keys = repair._keys

    def refilled_meanwhile(transactions, wanted):
        # Another process adds a charge to the series after it was read as empty.
        RecurringSeriesMember.objects.get_or_create(series=series, transaction=newer)
        return keys(transactions, wanted)

    monkeypatch.setattr(repair, "_keys", refilled_meanwhile)

    assert run_repair(capsys) == removed(0)

    assert list(RecurringSeries.objects.get(pk=series.pk).members.values_list("transaction_id", flat=True)) == [newer.pk]


def test_upgrade_reads_series_without_charges_with_not_exists(capsys):
    _owner, builder, lent = household_with_lent_account()
    series, _rows = confirmed_with_note(builder, lent)
    empty_by_hand(series)

    with CaptureQueriesContext(connection) as queries:
        assert run_repair(capsys) == removed(1)

    reads = [query["sql"] for query in queries.captured_queries if "finance_recurringseriesmember" in query["sql"]]
    assert any(NOT_EXISTS.search(sql) for sql in reads)
    assert not [sql for sql in reads if NOT_IN_SUBQUERY.search(sql)]


def test_finding_series_with_another_members_charges_uses_not_exists():
    _owner, builder, lent = household_with_lent_account()
    series, rows = confirmed_with_note(builder, lent)

    with CaptureQueriesContext(connection) as queries:
        found = series_with_others_charges([series.pk], [row.pk for row in rows])

    assert found == {series.pk}
    member_reads = [query["sql"] for query in queries.captured_queries if "finance_recurringseriesmember" in query["sql"]]
    assert member_reads and any(NOT_EXISTS.search(sql) for sql in member_reads)
    assert not [sql for sql in member_reads if NOT_IN_SUBQUERY.search(sql)]
