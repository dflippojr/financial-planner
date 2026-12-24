"""Upgrading removes dismissed series left with no charges, by the merchant rule
the upgrade already uses for confirmed ones. Synthetic data only."""

from importlib import import_module

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from finance.export import collect_export_tables
from finance.lifecycle_services import delete_account, unshare_account
from finance.models import RecurringSeries, RecurringSeriesMember
from finance.recurring_services import dismiss_recurring_series, refresh_recurring_series
from tests.test_recurring import add_monthly_charges, make_account, make_transaction
from tests.test_recurring_emptied_series import AMOUNT_MINOR, NAME, household_with_lent_account, series_values
from tests.test_recurring_emptied_series_upgrade import correct_description

BEFORE = [("finance", "0102_recurring_series_name_typed")]


@pytest.fixture
def upgrade(transactional_db):
    """Each call upgrades from the version before the change to the latest one, or goes to `target`.

    A test sets its rows up at the latest version, whose columns the current
    models need; going back to BEFORE keeps the rows.
    """
    head = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(target=None):
        MigrationExecutor(connection).migrate(target or BEFORE)
        if target is None:
            MigrationExecutor(connection).migrate(head)

    try:
        yield migrate
    finally:
        MigrationExecutor(connection).migrate(head)


def dismissed(person, account, *, description=NAME, amount_minor=AMOUNT_MINOR):
    """A suggestion the member dismissed, with its charges."""
    rows = add_monthly_charges(person, account, description=description, amount_minor=amount_minor, count=4)
    refresh_recurring_series(person)
    series = RecurringSeries.objects.get(person=person, display_name=description)
    dismiss_recurring_series(person, series.pk)
    series.refresh_from_db()
    assert series.status == RecurringSeries.Status.DISMISSED and series.members.count() == 4
    return series, rows


def without_charges(person, *, name=NAME, merchant_key="synthetic zqx gym", fingerprint="a"):
    """The row an earlier version left behind: dismissed, inactive, no charges."""
    return RecurringSeries.objects.create(
        person=person, merchant_key=merchant_key, display_name=name, cadence="monthly",
        typical_amount_minor=AMOUNT_MINOR, currency="USD", status="dismissed", confidence="high",
        reasons=["4 occurrences at a monthly interval"], fingerprint=fingerprint * 64, is_active=False,
    )


def test_after_the_upgrade_the_export_holds_nothing_of_a_dismissed_series_without_charges(upgrade, capsys):
    owner, builder, lent = household_with_lent_account()
    series, _rows = dismissed(builder, lent)
    left = {field.attname: getattr(series, field.attname) for field in RecurringSeries._meta.concrete_fields}
    unshare_account(owner, lent.pk)
    delete_account(owner, lent.pk)
    # This version removes the row with the account; an earlier one kept it.
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    RecurringSeries.objects.create(**{**left, "is_active": False})
    # The same merchant on another member's own card does not keep it.
    make_transaction(owner, make_account(owner, name="Synthetic Owner Card"), amount_minor=-1, description=NAME)
    without_charges(builder, name="Synthetic Zqx 12", merchant_key="", fingerprint="b")
    assert {key for _table, key, _value in series_values(builder)} >= {
        "display_name", "merchant_key", "typical_amount_minor", "typical_amount_decimal"
    }

    upgrade()

    assert series_values(builder) == []
    assert collect_export_tables(builder)["recurring_series"] == []
    assert "dismissed recurring series without charges removed: 2" in capsys.readouterr().out


@pytest.mark.parametrize("corrected", [False, True])
def test_the_upgrade_keeps_a_dismissed_series_whose_merchant_is_on_the_members_own_account(upgrade, corrected):
    _owner, builder, _lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    row = make_transaction(builder, own, amount_minor=AMOUNT_MINOR, description="SYNTHETIC ZQX GYM 0042")
    if corrected:
        correct_description(builder, row, "Fitness Club")
    series = without_charges(builder)

    upgrade()

    assert [row["id"] for row in collect_export_tables(builder)["recurring_series"]] == [series.pk]


def test_the_upgrade_keeps_a_dismissed_series_that_still_has_charges(upgrade):
    _owner, builder, lent = household_with_lent_account()
    series, rows = dismissed(builder, lent)

    upgrade()

    series.refresh_from_db()
    assert series.status == RecurringSeries.Status.DISMISSED
    assert set(series.members.values_list("transaction_id", flat=True)) == {row.pk for row in rows}


def test_the_upgrade_goes_back_and_forward_again_with_the_kept_rows_in_place(upgrade):
    _owner, builder, lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    make_transaction(builder, own, amount_minor=-1599, description="Synthetic Own Stream")
    without_charges(builder)
    without_charges(builder, name="Synthetic Own Stream", merchant_key="synthetic own stream", fingerprint="b")
    dismissed(builder, lent, description="Synthetic Lent Box", amount_minor=-2599)

    # The columns both versions have.
    earlier = MigrationExecutor(connection).loader.project_state(BEFORE).apps.get_model("finance", "RecurringSeries")
    columns = [field.attname for field in earlier._meta.concrete_fields]

    def rows():
        return list(RecurringSeries.objects.order_by("pk").values(*columns)), RecurringSeriesMember.objects.count()

    upgrade()
    settled = rows()
    assert [row["display_name"] for row in settled[0]] == ["Synthetic Own Stream", "Synthetic Lent Box"]

    upgrade(BEFORE)
    assert rows() == settled

    upgrade()
    assert rows() == settled


@pytest.mark.django_db
def test_the_upgrade_keeps_a_dismissed_series_that_gains_charges_while_it_runs(monkeypatch, capsys):
    repair = import_module("finance.migrations.0103_remove_dismissed_series_without_charges")
    _owner, builder, _lent = household_with_lent_account()
    series = without_charges(builder)
    card = make_account(builder, name="Synthetic Builder Card")
    newer = make_transaction(builder, card, amount_minor=AMOUNT_MINOR, description="Synthetic Newer Charge")
    keys = repair._keys

    def refilled_meanwhile(descriptions, wanted):
        # Another process adds a charge to the series after it was read as empty.
        RecurringSeriesMember.objects.get_or_create(series=series, transaction=newer)
        return keys(descriptions, wanted)

    monkeypatch.setattr(repair, "_keys", refilled_meanwhile)

    repair.remove_dismissed_series_without_charges(apps, None)

    assert capsys.readouterr().out.strip() == "dismissed recurring series without charges removed: 0"
    assert series.members.count() == 1
