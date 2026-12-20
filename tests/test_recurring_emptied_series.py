"""A recurring series left with no charges the member can see is removed. Synthetic data only."""

from datetime import date

import pytest
from django.urls import reverse

from finance.export import collect_export_tables
from finance.csv_import.services import undo_import_batch
from finance.lifecycle_services import leave_household, unshare_account
from finance.models import Account, RecurringSeries
from finance.recurring_services import confirm_recurring_series, refresh_recurring_series, set_recurring_series_note
from tests.test_alerts import signed_in
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person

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


def leaked_values(person):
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
    assert leaked_values(person) == []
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


def test_a_series_with_no_charges_is_hidden_from_export_and_note_page():
    # The state an earlier refresh left behind: the charges went out of sight,
    # their member rows were dropped and the series only made inactive.
    owner, builder, lent = household_with_lent_account()
    series, _rows = confirmed_with_note(builder, lent)
    unshare_account(owner, lent.pk)
    series.members.all().delete()
    RecurringSeries.objects.filter(pk=series.pk).update(is_active=False)

    assert_nothing_left(builder, series)
    assert not RecurringSeries.objects.visible_to(builder).filter(pk=series.pk).exists()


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
