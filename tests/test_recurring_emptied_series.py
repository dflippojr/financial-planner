"""A recurring series left with no charges the member can see is removed. Synthetic data only."""

from datetime import date, datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.export import collect_export_tables
from finance.csv_import.services import undo_import_batch
from finance.lifecycle_services import archive_account, delete_account, leave_household, unshare_account
from finance.models import Account, RecurringSeries, Transaction
from finance.recurring_services import (
    add_recurring_members,
    confirm_recurring_series,
    create_manual_series,
    keep_cancelled_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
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

    repair = import_module("finance.migrations.0101_remove_confirmed_series_without_charges")
    owner, builder, lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    emptied, _rows = confirmed_with_note(builder, lent)
    own_gone, own_rows = confirmed_with_note(builder, own, description="Synthetic Own Box", amount_minor=-1599)
    kept, _kept_rows = confirmed_with_note(owner, lent, description="Synthetic Owner Stream", amount_minor=-2599)
    # The state an earlier refresh left behind: the shared charges went out
    # of sight and the builder's own charges were deleted; both series lost
    # their member rows and were only made inactive. No account of the
    # builder's holds either merchant now, so both go.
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

    assert first.strip() == "confirmed recurring series without charges removed: 2"
    assert second.strip() == "confirmed recurring series without charges removed: 0"
    assert not RecurringSeries.objects.filter(pk__in=[emptied.pk, own_gone.pk]).exists()
    assert RecurringSeries.objects.filter(pk=kept.pk).exists()
    assert collect_export_tables(builder)["recurring_series"] == []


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


def recurring_review_values(person):
    """The monthly review's recurring facts for the month the series was confirmed."""
    from finance.monthly_review import compute_monthly_review_facts

    facts = compute_monthly_review_facts(person, timezone.localdate())
    found = []
    for key in ("price_changes", "missed_charges", "cancellations", "new_recurring"):
        found += [(key, item["name"], item["amount_display"]) for item in facts[key]]
    return found


def assert_nothing_derived_left(person, series, *, charges_in_sight=False):
    """Export, note page and monthly review hold nothing the series took from its charges.

    While the charges are still in sight, the export may list them, so only
    its recurring series rows are checked.
    """
    if charges_in_sight:
        assert [value for value in series_values(person) if value[0] == "recurring_series"] == []
        assert signed_in(person).get(reverse("recurring-note", args=[series.pk])).status_code == 404
    else:
        assert_nothing_left(person, series)
    assert recurring_review_values(person) == []


def _undo_imports(actor, account, rows):
    for batch_id in sorted({row.import_batch_id for row in rows}):
        undo_import_batch(actor, account.pk, batch_id)


def _remove_every_charge(builder, series, rows):
    for row in rows:
        remove_recurring_member(builder, series.pk, row.pk)


def _keep_cancelled_before_every_charge(builder, series, _rows):
    RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=timezone.make_aware(datetime(2025, 12, 1)))
    keep_cancelled_recurring_series(builder, series.pk)


EMPTYING = {
    "owner_archives": lambda owner, builder, lent, series, rows: archive_account(owner, lent.pk),
    "owner_undoes_imports": lambda owner, builder, lent, series, rows: _undo_imports(owner, lent, rows),
    "builder_undoes_imports": lambda owner, builder, lent, series, rows: _undo_imports(builder, lent, rows),
    "owner_deletes_shared_account": lambda owner, builder, lent, series, rows: delete_account(owner, lent.pk),
    "builder_removes_every_charge": lambda owner, builder, lent, series, rows: _remove_every_charge(
        builder, series, rows
    ),
    "builder_keeps_cancelled_bill": lambda owner, builder, lent, series, rows: _keep_cancelled_before_every_charge(
        builder, series, rows
    ),
}
SIGHT_LOSS = ("none", "unshare", "owner_leaves", "builder_leaves")


@pytest.mark.parametrize("sight_loss", SIGHT_LOSS)
@pytest.mark.parametrize("emptying", list(EMPTYING))
def test_a_series_emptied_of_another_members_charges_keeps_nothing_they_derived(emptying, sight_loss):
    owner, builder, lent = household_with_lent_account()
    series, rows = confirmed_with_note(builder, lent)
    assert recurring_review_values(builder) == [("new_recurring", NAME, "-43.21 USD")]

    EMPTYING[emptying](owner, builder, lent, series, rows)
    refresh_recurring_series(builder)
    assert_nothing_derived_left(builder, series, charges_in_sight=True)

    if sight_loss == "unshare" and emptying == "owner_deletes_shared_account":
        # The account is gone: there is nothing left to unshare.
        return
    if sight_loss == "unshare":
        unshare_account(owner, lent.pk)
    elif sight_loss == "owner_leaves":
        leave_household(owner)
    elif sight_loss == "builder_leaves":
        leave_household(builder)
    refresh_recurring_series(builder)

    assert_nothing_derived_left(builder, series, charges_in_sight=sight_loss == "none")
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


@pytest.mark.parametrize("status", ["suggested", "dismissed"])
@pytest.mark.parametrize("emptying", ["owner_archives", "owner_undoes_imports", "owner_deletes_shared_account"])
def test_an_open_series_emptied_of_another_members_charges_is_removed(emptying, status):
    owner, builder, lent = household_with_lent_account()
    series, rows = confirmed_with_note(builder, lent)
    RecurringSeries.objects.filter(pk=series.pk).update(status=status, confirmed_at=None)

    EMPTYING[emptying](owner, builder, lent, series, rows)
    refresh_recurring_series(builder)
    leave_household(builder)
    refresh_recurring_series(builder)

    assert_nothing_derived_left(builder, series)
    # A dismissed series keeps its charges, so it stays hidden while they are.
    assert not RecurringSeries.objects.visible_to(builder).filter(pk=series.pk).exists()


def test_a_series_emptied_by_archiving_the_members_own_card_is_kept():
    owner, builder, _lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    series, _rows = confirmed_with_note(builder, own)

    archive_account(builder, own.pk)
    refresh_recurring_series(builder)
    leave_household(owner)
    refresh_recurring_series(builder)

    series.refresh_from_db()
    assert series.status == RecurringSeries.Status.CONFIRMED and not series.is_active
    assert series.note == NOTE and series.display_name == NAME


def test_a_series_keeping_only_its_own_charges_derives_everything_from_them():
    owner, builder, lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    series, _rows = confirmed_with_note(builder, lent)
    mine = make_transaction(
        builder, own, transaction_date=date(2026, 5, 15), amount_minor=-777, description="Synthetic Other Shop"
    )
    add_recurring_members(builder, series.pk, [mine.pk])

    unshare_account(owner, lent.pk)
    refresh_recurring_series(builder)

    (row,) = collect_export_tables(builder)["recurring_series"]
    assert row["display_name"] == "Synthetic Other Shop"
    assert row["merchant_key"] == "synthetic other shop"
    assert row["typical_amount_minor"] == -777
    reasons = RecurringSeries.objects.get(pk=series.pk).reasons
    assert reasons and not [reason for reason in reasons if "5 occurrences" in reason or "%" in reason]
    # The note is the member's own words, so it stays.
    assert row["note"] == NOTE


def test_a_series_whose_own_charges_still_form_a_chain_takes_their_name():
    owner, builder, lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    series, _rows = confirmed_with_note(builder, lent)
    mine = add_monthly_charges(
        builder, own, description="Synthetic Other Shop", amount_minor=AMOUNT_MINOR, count=3, start=date(2026, 5, 15)
    )
    add_recurring_members(builder, series.pk, [row.pk for row in mine])

    unshare_account(owner, lent.pk)
    refresh_recurring_series(builder)

    rows = collect_export_tables(builder)["recurring_series"]
    assert [(row["display_name"], row["merchant_key"]) for row in rows] == [
        ("Synthetic Other Shop", "synthetic other shop")
    ]


def test_repair_keeps_an_emptied_series_whose_merchant_is_on_a_housemates_private_card(capsys):
    from importlib import import_module

    from django.apps import apps

    repair = import_module("finance.migrations.0101_remove_confirmed_series_without_charges")
    owner, builder, _lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    series, _rows = confirmed_with_note(builder, own, description="Synthetic Common Stream", amount_minor=-1599)
    archive_account(builder, own.pk)
    refresh_recurring_series(builder)
    assert not RecurringSeries.objects.get(pk=series.pk).members.exists()
    private = make_account(owner, name="Synthetic Owner Private Card")
    make_transaction(owner, private, amount_minor=-1599, description="SYNTHETIC COMMON STREAM")

    repair.remove_confirmed_series_without_charges(apps, None)

    assert capsys.readouterr().out.strip() == "confirmed recurring series without charges removed: 0"
    series.refresh_from_db()
    assert series.display_name == "Synthetic Common Stream" and series.note == NOTE


@pytest.mark.parametrize("removal", ["remove_by_hand", "keep_cancelled"])
def test_removing_another_members_charges_by_hand_leaves_a_series_named_from_its_own(removal):
    owner, builder, lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    series, rows = confirmed_with_note(builder, lent)
    mine = make_transaction(
        builder, own, transaction_date=date(2025, 11, 15), amount_minor=-777, description="Synthetic Other Shop"
    )
    add_recurring_members(builder, series.pk, [mine.pk])

    if removal == "remove_by_hand":
        _remove_every_charge(builder, series, rows)
    else:
        _keep_cancelled_before_every_charge(builder, series, rows)
    unshare_account(owner, lent.pk)
    refresh_recurring_series(builder)

    (row,) = collect_export_tables(builder)["recurring_series"]
    assert (row["display_name"], row["merchant_key"]) == ("Synthetic Other Shop", "synthetic other shop")
    assert row["typical_amount_minor"] == -777


@pytest.mark.parametrize("emptying", ["archives", "undoes_imports"])
def test_a_series_emptied_of_the_members_co_owned_account_goes_when_they_leave(emptying):
    owner, builder, _lent = household_with_lent_account()
    household = builder.memberships.get().household
    joint = make_account(builder, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    series, rows = confirmed_with_note(builder, joint)

    if emptying == "archives":
        archive_account(builder, joint.pk)
    else:
        _undo_imports(builder, joint, rows)
    refresh_recurring_series(builder)
    leave_household(builder)
    refresh_recurring_series(builder)

    assert_nothing_derived_left(builder, series)
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()


def test_a_series_losing_only_its_owners_charge_takes_its_values_from_the_one_it_keeps():
    _owner, builder, lent = household_with_lent_account()
    own = make_account(builder, name="Synthetic Builder Card")
    # One charge on each account: too few for detection, so only the stored
    # series holds them.
    shared = [make_transaction(builder, lent, transaction_date=date(2026, 2, 15), amount_minor=AMOUNT_MINOR, description=NAME)]
    mine = make_transaction(
        builder, own, transaction_date=date(2026, 3, 15), amount_minor=-777, description="Synthetic Other Shop"
    )
    series = create_manual_series(builder, "Synthetic Hand Bill", "monthly", [row.pk for row in shared] + [mine.pk])
    refresh_recurring_series(builder)
    before = RecurringSeries.objects.get(pk=series.pk)
    assert "2 occurrences" in " ".join(before.reasons)

    archive_account(builder, own.pk)
    refresh_recurring_series(builder)

    after = RecurringSeries.objects.get(pk=series.pk)
    assert list(after.members.values_list("transaction_id", flat=True)) == [shared[0].pk]
    assert (after.merchant_key, after.typical_amount_minor) == ("synthetic zqx gym", AMOUNT_MINOR)
    assert "1 occurrences" in " ".join(after.reasons)
    assert after.fingerprint != before.fingerprint
    # The member typed this name, so it stays.
    assert after.display_name == "Synthetic Hand Bill"


def merged_series(builder, lent):
    """A series of "Synthetic Custom" charges that the gym's series was merged into."""
    target, rows = confirmed_with_note(builder, lent, description="Synthetic Custom", amount_minor=-1599)
    source, source_rows = confirmed_with_note(builder, lent)
    merge_recurring_series(builder, source.pk, target.pk)
    return target, rows, source_rows


def test_a_charge_leaving_the_chain_while_in_sight_keeps_a_merged_series_name():
    _owner, builder, lent = household_with_lent_account()
    series, rows, source_rows = merged_series(builder, lent)
    Transaction.objects.filter(pk=rows[0].pk).update(transaction_date=date(2024, 6, 15))

    refresh_recurring_series(builder)

    series.refresh_from_db()
    # Three of the charges it keeps carry the name.
    assert (series.display_name, series.merchant_key) == ("Synthetic Custom", "synthetic custom")
    assert set(series.members.values_list("transaction_id", flat=True)) == {
        row.pk for row in [*rows[1:], *source_rows]
    }


def test_a_merged_series_is_renamed_when_every_charge_with_its_name_leaves_the_chain():
    _owner, builder, lent = household_with_lent_account()
    series, rows, source_rows = merged_series(builder, lent)
    for index, row in enumerate(rows):
        Transaction.objects.filter(pk=row.pk).update(transaction_date=date(2018 + 2 * index, 1 + index, 3 + 7 * index))

    refresh_recurring_series(builder)

    series.refresh_from_db()
    assert (series.display_name, series.merchant_key) == (NAME, "synthetic zqx gym")
    assert set(series.members.values_list("transaction_id", flat=True)) == {row.pk for row in source_rows}
