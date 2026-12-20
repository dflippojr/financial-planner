"""A recurring series left with no charges the member can see is removed. Synthetic data only."""

from datetime import date

import pytest
from django.urls import reverse

from finance.export import collect_export_tables
from finance.csv_import.services import undo_import_batch
from finance.lifecycle_services import delete_account, leave_household, unshare_account
from finance.models import Account, RecurringSeries, Transaction
from finance.recurring_services import (
    add_recurring_members,
    confirm_recurring_series,
    refresh_recurring_series,
    set_recurring_series_note,
)
from tests.test_alerts import signed_in
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

NAME = "Synthetic Zqx Gym"
NOTE = "Synthetic zqx note"
AMOUNT_MINOR = -4321


def confirmed_with_note(person, account, *, description=NAME, amount_minor=AMOUNT_MINOR):
    rows = add_monthly_charges(person, account, description=description, amount_minor=amount_minor, count=4)
    refresh_recurring_series(person)
    series = RecurringSeries.objects.get(person=person, display_name=description)
    confirm_recurring_series(person, series.pk)
    set_recurring_series_note(person, series.pk, NOTE)
    return series, rows


def series_values(person):
    """Every exported value that carries the series' name, note or amount."""
    found = []
    for table, rows in collect_export_tables(person).items():
        for row in rows:
            for key, value in row.items():
                text = str(value).lower()
                if "zqx" in text or (table == "recurring_series" and key.startswith("typical_amount")):
                    found.append((table, key, value))
    return found


def assert_nothing_left(person, series):
    assert series_values(person) == []
    page = signed_in(person).get(reverse("recurring-note", args=[series.pk]))
    assert page.status_code == 404
    assert b"zqx" not in page.content.lower()


def household_with_lent_account():
    """The account owner lends a household account; the builder sees its charges."""
    owner = make_person("owner")
    builder = make_person("builder")
    household = make_household(owner, builder)
    lent = make_account(
        owner, name="Synthetic Lent", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.LENT,
    )
    return owner, builder, lent


def test_unsharing_removes_the_other_members_series_built_on_the_account():
    owner, builder, lent = household_with_lent_account()
    series, _rows = confirmed_with_note(builder, lent)

    unshare_account(owner, lent.pk)
    refresh_recurring_series(builder)

    assert_nothing_left(builder, series)
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


@pytest.mark.parametrize("leaver", ["builder", "account_owner"])
def test_leaving_the_household_removes_a_series_built_on_the_other_members_account(leaver):
    owner, builder, lent = household_with_lent_account()
    series, _rows = confirmed_with_note(builder, lent)

    leave_household(builder if leaver == "builder" else owner)
    refresh_recurring_series(builder)

    assert_nothing_left(builder, series)
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


@pytest.mark.parametrize("status", ["confirmed", "suggested", "dismissed"])
def test_deleting_an_unshared_account_removes_the_other_members_series_on_it(status):
    owner, builder, lent = household_with_lent_account()
    series, _rows = confirmed_with_note(builder, lent)
    if status != "confirmed":
        RecurringSeries.objects.filter(pk=series.pk).update(status=status, confirmed_at=None)

    unshare_account(owner, lent.pk)
    delete_account(owner, lent.pk)

    assert_nothing_left(builder, series)
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


def test_unsharing_keeps_a_series_built_only_from_the_members_own_charges():
    owner, builder, lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    other, _rows = confirmed_with_note(builder, lent)
    mine, _own_rows = confirmed_with_note(builder, own, description="Synthetic Own Stream", amount_minor=-1599)

    unshare_account(owner, lent.pk)
    refresh_recurring_series(builder)

    mine.refresh_from_db()
    assert not RecurringSeries.objects.filter(pk=other.pk).exists()
    assert mine.is_active and mine.status == RecurringSeries.Status.CONFIRMED
    assert mine.note == NOTE and mine.members.count() == 4
    assert RecurringSeries.objects.visible_to(builder).filter(pk=mine.pk).exists()


def test_a_series_emptied_by_undoing_the_members_own_import_is_kept():
    builder = make_person("builder")
    make_household(builder)
    own = make_account(builder, name="Synthetic Builder Card")
    series, rows = confirmed_with_note(builder, own)

    for row in rows:
        undo_import_batch(builder, own.pk, row.import_batch_id)
    refresh_recurring_series(builder)

    series.refresh_from_db()
    assert series.status == RecurringSeries.Status.CONFIRMED
    assert not series.is_active
    assert series.note == NOTE
    assert series.members.count() == 0
    # A series with no charges left stays visible to its owner: it can only
    # come from their own charges, and the page lists a cancelled one.
    assert RecurringSeries.objects.visible_to(builder).filter(pk=series.pk).exists()
    assert [row["display_name"] for row in collect_export_tables(builder)["recurring_series"]] == [NAME]


def test_repair_removes_an_emptied_series_whose_charges_are_out_of_sight_once(capsys):
    from importlib import import_module

    from django.apps import apps

    repair = import_module("finance.migrations.0100_remove_confirmed_series_without_charges")
    owner, builder, lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    emptied, _rows = confirmed_with_note(builder, lent)
    own_gone, own_rows = confirmed_with_note(builder, own, description="Synthetic Own Box", amount_minor=-1599)
    kept, _kept_rows = confirmed_with_note(owner, lent, description="Synthetic Owner Stream", amount_minor=-2599)
    # The state an earlier refresh left behind: the shared charges went out
    # of sight and the builder's own charges were deleted; both series lost
    # their member rows and were only made inactive.
    unshare_account(owner, lent.pk)
    emptied.members.all().delete()
    own_gone.members.all().delete()
    Transaction.objects.filter(pk__in=[row.pk for row in own_rows]).delete()
    RecurringSeries.objects.filter(pk__in=[emptied.pk, own_gone.pk]).update(is_active=False)
    assert series_values(builder) != []

    repair.remove_confirmed_series_without_charges(apps, None)
    first = capsys.readouterr().out
    repair.remove_confirmed_series_without_charges(apps, None)
    second = capsys.readouterr().out

    assert first.strip() == "confirmed recurring series without charges removed: 1"
    assert second.strip() == "confirmed recurring series without charges removed: 0"
    assert not RecurringSeries.objects.filter(pk=emptied.pk).exists()
    assert RecurringSeries.objects.filter(pk=own_gone.pk).exists()
    assert RecurringSeries.objects.filter(pk=kept.pk).exists()
    assert [row["display_name"] for row in collect_export_tables(builder)["recurring_series"]] == ["Synthetic Own Box"]


def test_unsharing_hides_a_suggestion_holding_a_charge_added_by_hand():
    owner, builder, lent = household_with_lent_account()
    add_monthly_charges(builder, lent, description=NAME, amount_minor=AMOUNT_MINOR, count=4)
    refresh_recurring_series(builder)
    series = RecurringSeries.objects.get(person=builder, display_name=NAME)
    assert series.status == RecurringSeries.Status.SUGGESTED
    extra = make_transaction(
        builder, lent, transaction_date=date(2026, 6, 3), amount_minor=-999, description="Synthetic Zqx Extra"
    )
    add_recurring_members(builder, series.pk, [extra.pk])

    unshare_account(owner, lent.pk)
    refresh_recurring_series(builder)

    assert series_values(builder) == []
