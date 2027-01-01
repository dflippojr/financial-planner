"""0106 recomputes stored merchants without reference codes and changes nothing else (#925). Synthetic data only."""

from datetime import date
from importlib import import_module

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.forms.models import model_to_dict

from finance import recurring_services
from finance.lifecycle_services import archive_account
from finance.models import (
    Person, RecurringExclusion, RecurringPriceAcknowledgement, RecurringSeries, RecurringSeriesMember,
)
from finance.recurring_services import (
    add_recurring_members, cancel_recurring_series, confirm_recurring_series, create_manual_series,
    dismiss_recurring_series, merchant_key, merge_recurring_series, refresh_recurring_series, remove_recurring_member, set_recurring_series_kind,
    set_recurring_series_note,
)
from finance.shared_words import SHARED_WORDS, SHARED_WORDS_BY_CATEGORY
from tests.recurring_reference_helpers import CODES, charge_monthly, held, key_with_codes, setup_member
from tests.test_recurring import make_account, make_transaction

upgrade = import_module("finance.migrations.0106_recurring_series_reference_codes")
latest = import_module("finance.migrations.0107_recurring_series_shared_words")

BEFORE = [("finance", "0105_lost_replacement_notice")]
NOTE = "Synthetic zqx note"
# Codes whose letters never change, which the earlier version did recognise.
STEADY = ("P1A2", "P3A4", "P5A6", "P7A8")


def by_name(name):
    return RecurringSeries.objects.get(display_name=name)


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


def merchants():
    return dict(RecurringSeries.objects.values_list("display_name", "merchant_key"))


@pytest.fixture
def populated(monkeypatch):
    """A member's recurring data as the version before #925 left it, built with its own services."""
    with monkeypatch.context() as earlier:
        earlier.setattr(recurring_services, "merchant_key", key_with_codes)
        earlier.setattr(recurring_services, "DETECTION_VERSION", "3")
        owner, account = setup_member()
        # Made by hand, since detection never saw it, with a note and a chosen kind.
        stream = charge_monthly(owner, account, [f"SYNTHSTREAM {code}" for code in CODES[:8]])
        manual = create_manual_series(owner, "Synthetic My Stream", "monthly", [row.pk for row in stream[:3]])
        set_recurring_series_note(owner, manual.pk, NOTE)
        set_recurring_series_kind(owner, manual.pk, "subscription")
        # Detected, because the codes' letters stay the same: one cancelled, one dismissed, one untouched.
        for merchant, amount in (("SYNTHGYM", -2000), ("SYNTHBOX", -3000), ("SYNTHNEWS", -4000)):
            charge_monthly(owner, account, [f"{merchant} {code}" for code in STEADY], amount_minor=amount)
        # A merged pair, whose other merchant holds more charges.
        paper = charge_monthly(owner, account, [f"SYNTHPAPER {code}" for code in CODES[:2]], amount_minor=-5000)
        charge_monthly(owner, account, ["ZQX PRESS"] * 4, amount_minor=-5000, start=date(2026, 3, 15))
        # Plain, with a charge taken off by hand.
        plain = charge_monthly(owner, account, ["SYNTHETIC PLAIN 0412"] * 4, amount_minor=-6000)
        # The member's own bill on a card archived since: no charges left.
        card = make_account(owner, name="Synthetic Old Card")
        charge_monthly(owner, card, [f"SYNTHCLUB {code}" for code in STEADY], amount_minor=-7000)
        refresh_recurring_series(owner)

        gym, box = by_name("SYNTHGYM P1A2"), by_name("SYNTHBOX P1A2")
        confirm_recurring_series(owner, gym.pk)
        cancel_recurring_series(owner, gym.pk)
        dismiss_recurring_series(owner, box.pk)
        merged = create_manual_series(owner, "Synthetic Merged", "monthly", [row.pk for row in paper])
        merge_recurring_series(owner, by_name("ZQX PRESS").pk, merged.pk)
        confirm_recurring_series(owner, by_name("SYNTHETIC PLAIN 0412").pk)
        remove_recurring_member(owner, by_name("SYNTHETIC PLAIN 0412").pk, plain[0].pk)
        club = by_name("SYNTHCLUB P1A2")
        confirm_recurring_series(owner, club.pk)
        set_recurring_series_note(owner, club.pk, NOTE)
        archive_account(owner, card.pk)
        refresh_recurring_series(owner)
        RecurringPriceAcknowledgement.objects.create(person=owner, series=manual, amount_minor=-1099)
    assert not by_name("SYNTHCLUB P1A2").members.exists()
    assert merchants() == EARLIER
    return owner, account, stream


EARLIER = {
    "Synthetic My Stream": "synthstream p a f c",
    "SYNTHGYM P1A2": "synthgym p a",
    "SYNTHBOX P1A2": "synthbox p a",
    "SYNTHNEWS P1A2": "synthnews p a",
    "Synthetic Merged": "synthpaper p a f c",
    "SYNTHETIC PLAIN 0412": "synthetic plain",
    "SYNTHCLUB P1A2": "synthclub p a",
}
RECOMPUTED = {
    "Synthetic My Stream": "synthstream",
    "SYNTHGYM P1A2": "synthgym",
    "SYNTHBOX P1A2": "synthbox",
    "SYNTHNEWS P1A2": "synthnews",
    # Its own merchant, not that of the larger series merged into it.
    "Synthetic Merged": "synthpaper",
    "SYNTHETIC PLAIN 0412": "synthetic plain",
    "SYNTHCLUB P1A2": "synthclub",
}


@pytest.mark.django_db
def test_the_upgrade_changes_only_the_stored_merchants_and_goes_back(populated, capsys):
    before = everything_but_the_merchant()
    capsys.readouterr()

    upgrade.drop_reference_codes(apps, None)
    assert merchants() == RECOMPUTED
    assert everything_but_the_merchant() == before
    assert capsys.readouterr().out.strip() == "recurring series merchants recomputed: 6"

    upgrade.drop_reference_codes(apps, None)
    assert capsys.readouterr().out.strip() == "recurring series merchants recomputed: 0"

    upgrade.restore_reference_codes(apps, None)
    assert merchants() == EARLIER
    assert everything_but_the_merchant() == before


@pytest.mark.django_db
def test_what_members_set_survives_the_first_refresh_after_the_upgrade(populated):
    owner, account, stream = populated
    kept_fields = ("display_name", "name_typed", "note", "note_updated_at", "kind", "kind_set_at", "status",
                   "cadence", "confirmed_at", "cancelled_at", "is_active")
    touched = RecurringSeries.objects.filter(status__in=("confirmed", "dismissed"))
    before = {row.pk: model_to_dict(row, kept_fields) for row in touched}
    members = set(RecurringSeriesMember.objects.filter(series__in=touched).values_list("series", "transaction", "source"))
    signature = Person.objects.get(pk=owner.pk).recurring_inputs_signature
    upgrade.drop_reference_codes(apps, None)

    # As the daily pass and the page call it: only the new detection version makes it run.
    refresh_recurring_series(owner, only_if_changed=True)

    assert Person.objects.get(pk=owner.pk).recurring_inputs_signature != signature
    assert {row.pk: model_to_dict(row, kept_fields) for row in touched.all()} == before
    assert members <= set(
        RecurringSeriesMember.objects.filter(series__in=touched).values_list("series", "transaction", "source")
    )
    assert merchants() == RECOMPUTED
    # The bill made by hand now finds its later charges by itself.
    manual = by_name("Synthetic My Stream")
    assert held(manual) == {row.pk for row in stream}
    assert set(manual.members.filter(source="manual").values_list("transaction_id", flat=True)) == {
        row.pk for row in stream[:3]
    }
    new = make_transaction(owner, account, transaction_date=date(2026, 9, 15), amount_minor=-1099,
                           description=f"SYNTHSTREAM {CODES[9]}")
    refresh_recurring_series(owner)
    assert new.pk in held(manual)


@pytest.mark.django_db
def test_two_series_that_get_one_merchant_both_stay(monkeypatch):
    with monkeypatch.context() as earlier:
        earlier.setattr(recurring_services, "merchant_key", key_with_codes)
        owner, account = setup_member()
        rows = charge_monthly(owner, account, [f"SYNTHSTREAM {code}" for code in CODES[:6]])
        first = create_manual_series(owner, "Synthetic First", "monthly", [row.pk for row in rows[:3]])
        second = create_manual_series(owner, "Synthetic Second", "monthly", [row.pk for row in rows[3:]])
    assert first.merchant_key != second.merchant_key

    upgrade.drop_reference_codes(apps, None)
    refresh_recurring_series(owner)

    assert merchants() == {"Synthetic First": "synthstream", "Synthetic Second": "synthstream"}
    assert (held(first), held(second)) == ({row.pk for row in rows[:3]}, {row.pk for row in rows[3:]})


@pytest.mark.django_db
def test_suggestions_that_get_one_merchant_keep_charges_added_by_hand(monkeypatch):
    """The refresh regroups what detection found; a charge the member added stays where they put it."""
    with monkeypatch.context() as earlier:
        earlier.setattr(recurring_services, "merchant_key", key_with_codes)
        owner, account = setup_member()
        texts = [f"SYNTHSTREAM {code}" for code in ("P1A2", "P3A4", "P5A6", "Q1Z2", "Q3Z4", "Q5Z6")]
        rows = charge_monthly(owner, account, texts)
        extra = make_transaction(owner, account, transaction_date=date(2026, 4, 28), amount_minor=-1500,
                                 description="ZQX EXTRA")
        refresh_recurring_series(owner)
        edited = by_name("SYNTHSTREAM Q1Z2")
        add_recurring_members(owner, edited.pk, [extra.pk])
        assert RecurringSeries.objects.count() == 2
    upgrade.drop_reference_codes(apps, None)
    assert set(merchants().values()) == {"synthstream"}
    assert RecurringSeries.objects.count() == 2

    refresh_recurring_series(owner)

    assert extra.pk in held(edited)
    everything = [pk for series in RecurringSeries.objects.all() for pk in held(series)]
    assert sorted(everything) == sorted([*(row.pk for row in rows), extra.pk])


@pytest.mark.django_db
def test_a_dismissed_series_stays_when_its_merchants_later_charges_join_the_chain(monkeypatch):
    with monkeypatch.context() as earlier:
        earlier.setattr(recurring_services, "merchant_key", key_with_codes)
        owner, account = setup_member()
        rows = charge_monthly(owner, account, ["SYNTHSTREAM"] * 3 + [f"SYNTHSTREAM {code}" for code in CODES[:3]])
        refresh_recurring_series(owner)
        dismissed = by_name("SYNTHSTREAM")
        dismiss_recurring_series(owner, dismissed.pk)
    upgrade.drop_reference_codes(apps, None)

    refresh_recurring_series(owner)

    dismissed.refresh_from_db()
    assert (dismissed.status, held(dismissed)) == ("dismissed", {row.pk for row in rows[:3]})
    # The chain grew, so it is suggested, as when a new charge arrives.
    suggested = RecurringSeries.objects.get(status="suggested")
    assert held(suggested) == {row.pk for row in rows}


@pytest.mark.django_db
def test_a_stored_merchant_no_charge_carries_is_left_alone():
    owner, account = setup_member()
    rows = charge_monthly(owner, account, [f"SYNTHSTREAM {code}" for code in CODES[:3]])
    series = create_manual_series(owner, "Synthetic Renamed", "monthly", [row.pk for row in rows])
    RecurringSeries.objects.filter(pk=series.pk).update(merchant_key="synthetic earlier name")

    upgrade.drop_reference_codes(apps, None)

    assert merchants() == {"Synthetic Renamed": "synthetic earlier name"}


def test_the_upgrade_reads_descriptions_as_detection_does():
    """A later change to the list needs a new migration; this test then moves to that one's copy."""
    assert latest.SHARED_WORDS == SHARED_WORDS
    assert latest.SHARED_WORDS_BY_CATEGORY == SHARED_WORDS_BY_CATEGORY
    assert latest.EARLIER_SHARED_WORDS == upgrade.SHARED_WORDS
    names = ("SYNTHSTREAM", "7ELEVEN", "A24", "Synthé Café", "THE", "PAYPAL *", "APLPAY", "JANUARY", "BAKERY", "INST", "TRADING", "", "X" * 199 + " Y")
    for name in names:
        for tail in ("", " 0412", *(f" {code}" for code in (*CODES, *STEADY, "T2"))):
            for text in (name + tail, f"SQ *{name}{tail}", f"{tail} {name} STORE"):
                assert latest._current_key(text) == merchant_key(text), text
                assert latest._earlier_key(text) == upgrade._key_without_codes(text), text
                assert upgrade._key_with_codes(text) == key_with_codes(text), text


@pytest.mark.django_db(transaction=True)
def test_the_migration_runs_back_and_forward_on_populated_rows(populated):
    head = MigrationExecutor(connection).loader.graph.leaf_nodes()
    upgrade.drop_reference_codes(apps, None)
    before = everything_but_the_merchant()
    try:
        MigrationExecutor(connection).migrate(BEFORE)
        assert (merchants(), everything_but_the_merchant()) == (EARLIER, before)
        MigrationExecutor(connection).migrate(head)
        assert (merchants(), everything_but_the_merchant()) == (RECOMPUTED, before)
    finally:
        MigrationExecutor(connection).migrate(head)
