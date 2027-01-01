"""0107 recomputes the merchants 0106 stored with the longer list of shared words (#1029). Synthetic data only."""

from contextlib import contextmanager
from datetime import date
from importlib import import_module

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from finance import recurring_services
from finance.lifecycle_services import archive_account
from finance.models import (
    Membership,
    Person,
    RecurringExclusion,
    RecurringPriceAcknowledgement,
    RecurringSeries,
    RecurringSeriesMember,
)
from finance.recurring_services import (
    cancel_recurring_series,
    confirm_recurring_series,
    create_manual_series,
    dismiss_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
    set_recurring_series_kind,
    set_recurring_series_note,
)
from tests.recurring_reference_helpers import CODES, charge_monthly, held, setup_member
from tests.test_recurring import make_account, make_person, make_transaction

before = import_module("finance.migrations.0106_recurring_series_reference_codes")
upgrade = import_module("finance.migrations.0107_recurring_series_shared_words")

BEFORE = [("finance", "0106_recurring_series_reference_codes")]
NOTE = "Synthetic zqx note"
KEPT = (
    "pk", "person_id", "display_name", "name_typed", "note", "note_updated_at", "kind", "kind_set_at", "status",
    "cadence", "confirmed_at", "cancelled_at", "is_active",
)


@contextmanager
def as_before():
    """Recurring charges as the version before #1029 read them."""
    with pytest.MonkeyPatch.context() as earlier:
        earlier.setattr(recurring_services, "merchant_key", before._key_without_codes)
        earlier.setattr(recurring_services, "DETECTION_VERSION", "4")
        yield


def by_name(name):
    return RecurringSeries.objects.get(display_name=name)


def merchants():
    return dict(RecurringSeries.objects.values_list("display_name", "merchant_key"))


def everything_but_the_merchant():
    """Every stored recurring row and column except merchant_key, and those that only 0113 adds."""
    later = {"cadence_answered_on", "cadence_chosen_on", "cadence_declined", "cadence_misfit_from"}
    columns = [field.attname for field in RecurringSeries._meta.concrete_fields if field.name not in later]
    return (
        [{**row, "merchant_key": None} for row in RecurringSeries.objects.order_by("pk").values(*columns)],
        list(RecurringSeriesMember.objects.order_by("pk").values()),
        list(RecurringExclusion.objects.order_by("pk").values()),
        list(RecurringPriceAcknowledgement.objects.order_by("pk").values()),
        list(Person.objects.order_by("pk").values()),
    )


def add_second_member(owner):
    other = make_person("other")
    Membership.objects.create(household=Membership.objects.get(person=owner).household, person=other)
    return other, make_account(other, name="Synthetic Other Card")


EARLIER = {
    "Synthetic Both": "paypal inst xfer",
    "Synthetic Post": "trading post",
    "APL* 4VEXOR": "apl",
    "Synthetic Cancelled": "goog",
    "Synthetic Merged": "wpy",
    "Synthetic Emptied": "cko",
    "Synthetic Plain": "synthetic plain",
    "Synthetic Coded": "synthstream",
    "Synthetic Theirs": "paypal inst xfer",
}
RECOMPUTED = {
    # Two merchants with as many charges each: the one charged first.
    "Synthetic Both": "paypal inst xfer vexor",
    # Both words are shared now, so its codes count again, as before 0106.
    "Synthetic Post": "trading post p a f c",
    "APL* 4VEXOR": "apl vexor",
    "Synthetic Cancelled": "goog vexor",
    # Its own merchant, not that of the larger series merged into it.
    "Synthetic Merged": "wpy quilla",
    "Synthetic Emptied": "cko vexor",
    "Synthetic Plain": "synthetic plain",
    "Synthetic Coded": "synthstream",
    # The other member's series follows their own charges.
    "Synthetic Theirs": "paypal inst xfer tarns",
}


@pytest.fixture
def populated():
    """Two members' recurring data as the version after 0106 left it, built with its own services."""
    with as_before():
        owner, account = setup_member()
        other, their_account = add_second_member(owner)

        def bill(name, descriptions, amount, person=owner, card=account, **kwargs):
            rows = charge_monthly(person, card, descriptions, amount_minor=amount, **kwargs)
            return create_manual_series(person, name, "monthly", [row.pk for row in rows]), rows

        both, _rows = bill(
            "Synthetic Both", ["PAYPAL INST XFER 4VEXOR"] * 3 + ["PAYPAL INST XFER 9TARNS"] * 3, -1000
        )
        set_recurring_series_note(owner, both.pk, NOTE)
        set_recurring_series_kind(owner, both.pk, "subscription")
        bill("Synthetic Post", [f"TRADING POST {code}" for code in CODES[:4]], -2000)
        # Detected, not made by hand: only a suggestion can be dismissed.
        charge_monthly(owner, account, ["APL* 4VEXOR"] * 4, amount_minor=-3000)
        refresh_recurring_series(owner)
        dismiss_recurring_series(owner, by_name("APL* 4VEXOR").pk)
        cancelled, _rows = bill("Synthetic Cancelled", ["GOOG* 4VEXOR"] * 4, -4000)
        cancel_recurring_series(owner, cancelled.pk)
        merged, _rows = bill("Synthetic Merged", ["WPY* 1QUILLA"] * 2, -5000)
        press, _rows = bill("Synthetic Press", ["ZQX PRESS"] * 4, -5000, start=date(2026, 3, 15))
        merge_recurring_series(owner, press.pk, merged.pk)
        plain, rows = bill("Synthetic Plain", ["SYNTHETIC PLAIN 0412"] * 4, -6000)
        remove_recurring_member(owner, plain.pk, rows[0].pk)
        card = make_account(owner, name="Synthetic Old Card")
        emptied, _rows = bill("Synthetic Emptied", ["CKO* 4VEXOR"] * 4, -7000, card=card)
        set_recurring_series_note(owner, emptied.pk, NOTE)
        bill("Synthetic Coded", [f"SYNTHSTREAM {code}" for code in CODES[:4]], -8000)
        bill("Synthetic Theirs", ["PAYPAL INST XFER 9TARNS"] * 4, -1000, person=other, card=their_account)
        archive_account(owner, card.pk)
        for person in (owner, other):
            refresh_recurring_series(person)
        RecurringPriceAcknowledgement.objects.create(person=owner, series=both, amount_minor=-1000)
    assert not emptied.members.exists()
    assert merchants() == EARLIER
    return owner, account, other


@pytest.mark.django_db
def test_the_upgrade_changes_only_the_stored_merchants_and_goes_back(populated, capsys):
    stored = everything_but_the_merchant()
    capsys.readouterr()

    upgrade.apply_added_words(apps, None)
    assert merchants() == RECOMPUTED
    assert everything_but_the_merchant() == stored
    assert capsys.readouterr().out.strip() == "recurring series merchants recomputed: 7"

    upgrade.apply_added_words(apps, None)
    assert merchants() == RECOMPUTED
    assert capsys.readouterr().out.strip() == "recurring series merchants recomputed: 0"

    upgrade.remove_added_words(apps, None)
    assert merchants() == EARLIER
    assert everything_but_the_merchant() == stored


@pytest.mark.django_db
def test_what_members_set_survives_the_first_refresh_and_nothing_is_suggested_twice(populated):
    owner, account, other = populated
    stored = list(RecurringSeries.objects.order_by("pk").values(*KEPT))
    members = set(RecurringSeriesMember.objects.values_list("series", "transaction", "source"))
    signatures = set(Person.objects.values_list("recurring_inputs_signature", flat=True))
    upgrade.apply_added_words(apps, None)

    # As the daily pass and the page call it: only the new detection version makes it run.
    for person in (owner, other):
        refresh_recurring_series(person, only_if_changed=True)

    assert signatures.isdisjoint(Person.objects.values_list("recurring_inputs_signature", flat=True))
    assert list(RecurringSeries.objects.order_by("pk").values(*KEPT)) == stored
    assert set(RecurringSeriesMember.objects.values_list("series", "transaction", "source")) == members
    assert merchants() == RECOMPUTED

    # The next charge of either merchant of the joined bill is not suggested as a second bill.
    new = [
        make_transaction(owner, account, transaction_date=date(2026, 7, 15), amount_minor=-1000,
                         description=f"PAYPAL INST XFER {name}")
        for name in ("4VEXOR", "9TARNS")
    ]
    refresh_recurring_series(owner)
    assert not RecurringSeries.objects.filter(status="suggested").exists()
    assert new[1].pk in held(by_name("Synthetic Both"))
    assert held(by_name("Synthetic Theirs")).isdisjoint(row.pk for row in new)


@pytest.mark.django_db
def test_a_series_that_joined_two_merchants_keeps_its_charges_and_new_merchants_stay_apart():
    """A refresh never splits a stored series (known limit); merchants it has not joined yet get their own."""
    with as_before():
        owner, account = setup_member()
        joined = [
            *charge_monthly(owner, account, ["INST XFER 4VEXOR"] * 3),
            *charge_monthly(owner, account, ["INST XFER 9TARNS"] * 3, start=date(2026, 4, 15)),
        ]
        refresh_recurring_series(owner)
        assert RecurringSeries.objects.get().merchant_key == "inst xfer"
    upgrade.apply_added_words(apps, None)
    later = charge_monthly(owner, account, ["INST XFER 1QUILLA"] * 3, start=date(2026, 7, 15))

    refresh_recurring_series(owner)

    series = RecurringSeries.objects.order_by("merchant_key")
    assert [(row.merchant_key, row.status, held(row)) for row in series] == [
        ("inst xfer quilla", "suggested", {row.pk for row in later}),
        ("inst xfer vexor", "suggested", {row.pk for row in joined}),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("descriptions, merchant, kept", [
    (["INST XFER 4VEXOR"] * 4 + ["INST XFER 9TARNS"], "inst xfer vexor", 4),
    ([f"TRADING POST {code}" for code in CODES[:5]], "trading post p a f c", 5),
])
def test_a_detected_bill_the_member_confirmed_survives(descriptions, merchant, kept):
    with as_before():
        owner, account = setup_member()
        rows = charge_monthly(owner, account, descriptions)
        refresh_recurring_series(owner)
        series = RecurringSeries.objects.get()
        confirm_recurring_series(owner, series.pk)
        set_recurring_series_note(owner, series.pk, NOTE)
        set_recurring_series_kind(owner, series.pk, "subscription")
        refresh_recurring_series(owner)
        assert held(series) == {row.pk for row in rows}
    stored = list(RecurringSeries.objects.values(*KEPT))
    upgrade.apply_added_words(apps, None)

    refresh_recurring_series(owner, only_if_changed=True)

    assert list(RecurringSeries.objects.values(*KEPT)) == stored
    assert merchants() == {series.display_name: merchant}
    assert held(series) == {row.pk for row in rows[:kept]}


@pytest.mark.django_db(transaction=True)
def test_the_migration_runs_back_and_forward_on_populated_rows(populated):
    head = MigrationExecutor(connection).loader.graph.leaf_nodes()
    upgrade.apply_added_words(apps, None)
    stored = everything_but_the_merchant()
    try:
        MigrationExecutor(connection).migrate(BEFORE)
        assert (merchants(), everything_but_the_merchant()) == (EARLIER, stored)
        MigrationExecutor(connection).migrate(head)
        assert (merchants(), everything_but_the_merchant()) == (RECOMPUTED, stored)
    finally:
        MigrationExecutor(connection).migrate(head)
