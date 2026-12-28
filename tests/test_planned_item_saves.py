"""A planned item's save starts from the item as it is stored. Synthetic data only."""

from datetime import date

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.urls import reverse

from finance import planning_services, planning_views
from finance.lifecycle_services import leave_household
from finance.models import Category, PlannedItem, RecurringSeries
from finance.planning_services import save_planned_item, set_planned_item_enabled
from tests.lock_races import race_two_transactions
from tests.test_sinking_funds import (
    make_account,
    make_household,
    make_item,
    make_person,
    make_transaction,
    signed_in,
)

pytestmark = pytest.mark.django_db


def _item_and_earlier_copy():
    ann, ben = make_person("ann"), make_person("ben")
    item = make_item(ben, amount=150_000, household=make_household(ann, ben))
    return ann, ben, item, PlannedItem.objects.get(pk=item.pk)


def _shown(item, **changes):
    """What the edit page posts for this copy of the item, with some values changed."""
    names = ("scope", "name", "kind", "amount_minor", "start_date", "end_date", "cadence", "category",
             "replaces_series")
    return {name: getattr(item, name) for name in names} | changes


def test_switching_off_starts_from_the_stored_amount():
    ann, ben, item, earlier = _item_and_earlier_copy()
    save_planned_item(ben, _shown(item, amount_minor=165_000), item=item)
    set_planned_item_enabled(ann, earlier, False)
    item.refresh_from_db()
    assert (item.amount_minor, item.enabled) == (165_000, False)


def test_edit_writes_only_what_it_changed():
    ann, ben, item, earlier = _item_and_earlier_copy()
    set_planned_item_enabled(ben, item, False)
    save_planned_item(ben, _shown(item, amount_minor=165_000), item=item)
    save_planned_item(ann, _shown(earlier, name="Synthetic Renamed"), item=earlier)
    item.refresh_from_db()
    assert (item.name, item.amount_minor, item.enabled) == ("Synthetic Renamed", 165_000, False)


def test_changed_dates_are_saved_together():
    ann, ben, item, earlier = _item_and_earlier_copy()
    save_planned_item(ben, _shown(item, end_date=date(2027, 6, 1)), item=item)
    save_planned_item(ann, _shown(earlier, start_date=date(2027, 9, 1)), item=earlier)
    item.refresh_from_db()
    assert (item.start_date, item.end_date) == (date(2027, 9, 1), None)


SAVES = pytest.mark.parametrize("save", [
    lambda person, item: save_planned_item(person, _shown(item, name="Synthetic Renamed"), item=item),
    lambda person, item: set_planned_item_enabled(person, item, False),
], ids=["edit", "switch off"])


@SAVES
def test_save_starts_from_the_stored_item(save):
    ann, ben, item, earlier = _item_and_earlier_copy()
    save_planned_item(ben, _shown(item, scope="private"), item=item)
    with pytest.raises(PermissionDenied):
        save(ann, earlier)
    stored = PlannedItem.objects.get(pk=item.pk)
    assert (stored.scope, stored.household_id, stored.name, stored.enabled) == ("private", None, item.name, True)


@SAVES
@pytest.mark.django_db(transaction=True)
def test_a_waiting_save_starts_from_the_stored_item(save):
    """The second save waits for the first one's locks, then starts from the stored item."""
    if connection.vendor != "postgresql":
        pytest.skip("row locks need PostgreSQL")
    ann, ben, item, earlier = _item_and_earlier_copy()
    errors = race_two_transactions(
        lambda: save_planned_item(ben, _shown(item, scope="private"), item=item),
        lambda: save(ann, earlier),
        planning_services, "changes_on_stored",
    )
    assert errors["first"] is None
    assert isinstance(errors["competing"], PermissionDenied), errors
    stored = PlannedItem.objects.get(pk=item.pk)
    assert (stored.scope, stored.household_id, stored.name, stored.enabled) == ("private", None, item.name, True)


@SAVES
@pytest.mark.parametrize("stored", ["household", "private", "deleted"])
def test_save_checks_the_editor_first(stored, save):
    ann, ben, item, earlier = _item_and_earlier_copy()
    leave_household(ann.user)
    if stored == "private":
        save_planned_item(ben, _shown(item, scope="private"), item=item)
    elif stored == "deleted":
        PlannedItem.objects.filter(pk=item.pk).delete()
    with pytest.raises(PermissionDenied):
        save(ann, earlier)
    assert not PlannedItem.objects.filter(name="Synthetic Renamed").exists()


def _bill(person, key):
    return RecurringSeries.objects.create(
        person=person, merchant_key=key, display_name=f"Synthetic {key}", cadence="monthly",
        typical_amount_minor=-4_321, confidence="high", status="confirmed", reasons=[],
        fingerprint="a" * 64,
    )


def test_rename_leaves_the_stored_bill_as_it_is():
    ann, ben, item, _earlier = _item_and_earlier_copy()
    first, second = _bill(ben, "first"), _bill(ann, "second")
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=first)
    earlier = PlannedItem.objects.get(pk=item.pk)
    # Ann's page offers only her own bills, so it shows none here.
    values = _shown(earlier, name="Synthetic Renamed", replaces_series=None)
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=second)
    save_planned_item(ann, values, item=earlier)
    item.refresh_from_db()
    assert (item.name, item.replaces_series_id) == ("Synthetic Renamed", second.pk)


@pytest.mark.parametrize("new", [True, False], ids=["new item", "edit"])
def test_save_reads_the_replaced_bill_as_stored(new):
    ann, _ben, item, _earlier = _item_and_earlier_copy()
    bill = _bill(ann, "gym")
    earlier = RecurringSeries.objects.get(pk=bill.pk)
    bill.delete()
    with pytest.raises(PermissionDenied):
        save_planned_item(ann, _shown(item, name="Synthetic Renamed", replaces_series=earlier),
                          item=None if new else item)
    assert not PlannedItem.objects.filter(name="Synthetic Renamed").exists()


def test_save_reads_the_category_as_stored():
    ann, _ben, item, _earlier = _item_and_earlier_copy()
    other = make_household(make_person("cal"))
    category = Category.objects.create(household=other, name="Synthetic Garden", code="custom")
    with pytest.raises(PermissionDenied):
        save_planned_item(ann, _shown(item, category=category), item=item)
    item.refresh_from_db()
    assert item.category_id is None


@pytest.mark.parametrize("change", [
    {"start_date": date(2027, 4, 1)}, {"end_date": date(2027, 9, 1)}, {"cadence": "monthly"},
], ids=["start", "end", "cadence"])
def test_rename_leaves_the_stored_dates_as_they_are(change):
    ann, ben, item, _earlier = _item_and_earlier_copy()
    PlannedItem.objects.filter(pk=item.pk).update(end_date=date(2027, 6, 1))
    item.refresh_from_db()
    earlier = PlannedItem.objects.get(pk=item.pk)
    before = {name: getattr(item, name) for name in ("start_date", "end_date", "cadence")}
    save_planned_item(ben, _shown(item, **change), item=item)
    save_planned_item(ann, _shown(earlier, name="Synthetic Renamed"), item=earlier)
    expected = before | change | {"name": "Synthetic Renamed"}
    assert PlannedItem.objects.filter(pk=item.pk).values(*expected).get() == expected


@pytest.mark.parametrize("step", ["_form", "save_planned_item"], ids=["before the form", "before the save"])
def test_rename_keeps_a_hidden_bill_that_becomes_visible_meanwhile(step, monkeypatch):
    from finance.lifecycle_services import share_account
    from finance.models import RecurringSeriesMember

    ann, ben, item, _earlier = _item_and_earlier_copy()
    account = make_account(ben)
    charge = make_transaction(ben, account, on=date(2026, 12, 1), amount_minor=-4_321)
    bill = _bill(ann, "gym")
    RecurringSeriesMember.objects.create(series=bill, transaction=charge)
    PlannedItem.objects.filter(pk=item.pk).update(replaces_series=bill)
    go_on = getattr(planning_views, step)

    def share_then_go_on(*args, **kwargs):
        share_account(ben.user, account.pk, "lent")
        return go_on(*args, **kwargs)

    monkeypatch.setattr(planning_views, step, share_then_go_on)
    client = signed_in(ann)
    if step != "_form":
        assert "Synthetic gym" not in client.get(reverse("planned-item-edit", args=[item.pk])).content.decode()
    response = client.post(reverse("planned-item-edit", args=[item.pk]), {
        "name": "Synthetic Renamed", "kind": "expense", "amount": "1500", "start_date": "2027-03-15",
        "cadence": "annual", "scope": "household"})
    assert response.status_code == 302
    item.refresh_from_db()
    assert (item.name, item.replaces_series_id) == ("Synthetic Renamed", bill.pk)
