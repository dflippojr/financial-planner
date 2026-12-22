"""A series whose charges stop counting, but stay in the ledger, is kept and comes back. Synthetic data only.

A transfer mark, an automatic transfer pair or another change that makes a
charge ineligible while it stays in sight and in the ledger deactivates the
series. It keeps its confirmation and note, and comes back when the charges
count again. Once those charges leave the member's sight, nothing the series
took from them shows. A series that keeps some charges after losing another
member's takes its name, merchant and amount from the ones it keeps, and a
name the member typed is never replaced.
"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied
from django.db import transaction as database_transaction
from django.urls import reverse

from finance.account_locks import lock_account
from finance.alert_services import alerts_for
from finance.csv_import.parser import Mapping, read_csv
from finance.csv_import.services import commit_csv_import
from finance.export import collect_export_tables
from finance.lifecycle_services import archive_account, delete_account, leave_household, lock_actor_household, unshare_account
from finance.models import Account, ImportBatch, RecurringSeries, Transaction, TransferPair
from finance.planning_services import visible_projection_inputs
from finance.recurring_review import missed_charge, next_expected_date, price_change
from finance.recurring_services import (
    _display_name,
    add_recurring_members,
    confirm_recurring_series,
    create_manual_series,
    refresh_recurring_series,
    remove_recurring_member,
    set_recurring_series_kind,
    set_recurring_series_note,
)
from finance.transaction_services import correct_transaction
from finance.transfer_pairing import refresh_transfer_pairs, undo_transfer_pair
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.test_alerts import signed_in
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction
from tests.test_recurring_emptied_series_upgrade import correct_description
from tests.test_recurring_emptied_series import (
    AMOUNT_MINOR,
    NAME,
    NOTE,
    _undo_imports,
    assert_nothing_derived_left,
    assert_nothing_left,
    confirmed_with_note,
    household_with_lent_account,
    recurring_review_values,
)

pytestmark = pytest.mark.django_db

SHARE_MODES = (Account.ShareMode.CO_OWNED, Account.ShareMode.LENT)


def household_account(share_mode, *, owned_by="owner"):
    owner = make_person("owner")
    builder = make_person("builder")
    household = make_household(owner, builder)
    account = make_account(
        builder if owned_by == "builder" else owner,
        name="Synthetic Joint",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=share_mode,
    )
    return owner, builder, household, account


def assert_kept_inactive(series):
    kept = RecurringSeries.objects.get(pk=series.pk)
    assert (kept.status, kept.is_active, kept.note, kept.display_name) == (
        RecurringSeries.Status.CONFIRMED,
        False,
        NOTE,
        NAME,
    )


def assert_restored(series):
    kept = RecurringSeries.objects.get(pk=series.pk)
    assert (kept.status, kept.is_active, kept.note, kept.display_name, kept.members.count()) == (
        RecurringSeries.Status.CONFIRMED,
        True,
        NOTE,
        NAME,
        4,
    )
    assert RecurringSeries.objects.filter(person=series.person).count() == 1


@pytest.mark.parametrize("share_mode", SHARE_MODES)
def test_marking_another_members_charges_as_transfers_keeps_the_bill_and_unmarking_restores_it(share_mode):
    owner, builder, _household, account = household_account(share_mode)
    series, rows = confirmed_with_note(builder, account)

    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    assert_kept_inactive(series)

    for row in rows:
        unmark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    assert_restored(series)


LOAN_NAME = "Synthetic Auto Loan Payment"
LOAN_MINOR = -25000


def _pair_with_a_loan_account(owner, household, rows):
    """The other member adds a household loan account whose payments match the bill's charges."""
    loan = make_account(
        owner,
        name="Synthetic Loan",
        account_type=Account.Type.LOAN,
        scope=Account.Scope.HOUSEHOLD,
        household=household,
    )
    for row in rows:
        make_transaction(
            owner,
            loan,
            transaction_date=row.transaction_date,
            amount_minor=-row.amount_minor,
            description="Synthetic Payment Received",
        )
    refresh_transfer_pairs(owner)
    pairs = list(TransferPair.objects.filter(status=TransferPair.Status.AUTO_MARKED).order_by("pk"))
    assert len(pairs) == len(rows)
    return pairs


@pytest.mark.parametrize("joint_owner", ["owner", "builder"])
def test_an_automatic_pair_on_another_members_import_keeps_the_bill_and_undoing_it_restores_it(joint_owner):
    owner, builder, household, joint = household_account(Account.ShareMode.CO_OWNED, owned_by=joint_owner)
    series, rows = confirmed_with_note(builder, joint, description=LOAN_NAME, amount_minor=LOAN_MINOR)

    pairs = _pair_with_a_loan_account(owner, household, rows)
    refresh_recurring_series(builder)
    kept = RecurringSeries.objects.get(pk=series.pk)
    assert (kept.status, kept.is_active, kept.note, kept.display_name) == (
        RecurringSeries.Status.CONFIRMED,
        False,
        NOTE,
        LOAN_NAME,
    )

    for pair in pairs:
        undo_transfer_pair(owner, pair.pk)
    refresh_recurring_series(builder)
    kept = RecurringSeries.objects.get(pk=series.pk)
    assert (kept.status, kept.is_active, kept.note, kept.display_name, kept.members.count()) == (
        RecurringSeries.Status.CONFIRMED,
        True,
        NOTE,
        LOAN_NAME,
        4,
    )


# The bill's name holds a space, which no form token can, so a random token
# never matches it.
PAGE_MARKER = NAME.lower().split(" ", 1)[1].encode()


def _shown_to(person):
    """Where a live bill shows: the projection and the Recurring page."""
    page = signed_in(person).get(reverse("recurring-review"))
    assert page.status_code == 200
    return (NAME in {item.name for item in visible_projection_inputs(person)}, PAGE_MARKER in page.content.lower())


@pytest.fixture
def a_form_token_spelling_zqx(monkeypatch):
    """Every page's form token contains "ZqX", as a random token can (about 1 load in 500)."""
    monkeypatch.setattr("django.template.context_processors.get_token", lambda request: "ZqX" + "a" * 61)


def test_a_bill_kept_for_charges_marked_as_transfers_counts_nowhere(a_form_token_spelling_zqx):
    owner, builder, _household, account = household_account(Account.ShareMode.CO_OWNED)
    series, rows = confirmed_with_note(builder, account)
    # The live bill shows to the builder, and its charges to the other member.
    assert _shown_to(builder) == (True, True)
    raised_while_live = {alert.pk for alert in alerts_for(builder)}
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder, today=date(2027, 3, 1))
    refresh_recurring_series(owner)
    assert_kept_inactive(series)
    # No new missed-charge or other review alert for a bill kept this way.
    assert [alert for alert in alerts_for(builder) if alert.pk not in raised_while_live] == []

    for person in (owner, builder):
        assert NAME not in {item.name for item in visible_projection_inputs(person)}
    # The other member never sees the builder's bill as a live household bill.
    page = signed_in(owner).get(reverse("recurring-review"))
    assert page.status_code == 200
    assert PAGE_MARKER not in page.content.lower()


def test_a_bill_kept_for_marked_charges_takes_no_changes_by_hand():
    owner, builder, _household, account = household_account(Account.ShareMode.CO_OWNED)
    series, rows = confirmed_with_note(builder, account)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)

    with pytest.raises(PermissionDenied):
        remove_recurring_member(builder, series.pk, rows[0].pk)
    with pytest.raises(PermissionDenied):
        set_recurring_series_kind(builder, series.pk, RecurringSeries.Kind.SUBSCRIPTION)
    assert_kept_inactive(series)
    assert RecurringSeries.objects.get(pk=series.pk).members.count() == 4


def _lose_sight(sight_loss, owner, builder, account):
    if sight_loss == "unshare":
        unshare_account(owner, account.pk)
    elif sight_loss == "owner_leaves":
        leave_household(owner)
    else:
        leave_household(builder)


def assert_nothing_shown(builder, series):
    assert_nothing_left(builder, series)
    assert recurring_review_values(builder) == []
    assert not RecurringSeries.objects.visible_to(builder).filter(pk=series.pk).exists()


@pytest.mark.parametrize(
    ("share_mode", "sight_loss"),
    [
        (Account.ShareMode.LENT, "unshare"),
        (Account.ShareMode.LENT, "owner_leaves"),
        (Account.ShareMode.LENT, "builder_leaves"),
        (Account.ShareMode.CO_OWNED, "unshare"),
        (Account.ShareMode.CO_OWNED, "builder_leaves"),
    ],
)
def test_a_bill_kept_for_marked_charges_shows_nothing_once_they_leave_sight(share_mode, sight_loss):
    owner, builder, _household, account = household_account(share_mode)
    series, rows = confirmed_with_note(builder, account)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)

    _lose_sight(sight_loss, owner, builder, account)
    # Before the builder's next refresh, and after it.
    assert_nothing_shown(builder, series)
    refresh_recurring_series(builder)
    assert_nothing_shown(builder, series)


def test_a_bill_kept_for_an_automatic_pair_shows_nothing_once_the_builder_leaves():
    owner, builder, household, joint = household_account(Account.ShareMode.CO_OWNED)
    series, rows = confirmed_with_note(builder, joint)
    _pair_with_a_loan_account(owner, household, rows)
    refresh_recurring_series(builder)

    leave_household(builder)
    assert_nothing_shown(builder, series)
    refresh_recurring_series(builder)
    assert_nothing_shown(builder, series)


OWN_NAME = "Synthetic Own Shop"
OWN_MINOR = -777


def _open_series_with_an_own_charge(status):
    owner = make_person("owner")
    builder = make_person("builder")
    household = make_household(owner, builder)
    lent = make_account(
        owner, name="Synthetic Lent", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.LENT,
    )
    add_monthly_charges(owner, lent, description=NAME, amount_minor=AMOUNT_MINOR, count=4)
    refresh_recurring_series(builder)
    series = RecurringSeries.objects.get(person=builder, display_name=NAME)
    card = make_account(builder, name="Synthetic Builder Card")
    own = make_transaction(
        builder, card, transaction_date=date(2026, 5, 20), amount_minor=OWN_MINOR, description=OWN_NAME
    )
    add_recurring_members(builder, series.pk, [own.pk])
    RecurringSeries.objects.filter(pk=series.pk).update(status=status)
    return owner, builder, lent, series


def assert_nothing_of_the_lost_charges(builder, series):
    found = []
    for table, rows in collect_export_tables(builder).items():
        for row in rows:
            for key, value in row.items():
                if "zqx" in str(value).lower():
                    found.append((table, key, value))
                if table == "recurring_series" and key == "typical_amount_minor" and value == AMOUNT_MINOR:
                    found.append((table, key, value))
    assert found == []
    # The series keeps the charge added by hand, and everything it shows comes from that charge.
    row = RecurringSeries.objects.visible_to(builder).get(pk=series.pk)
    assert (row.display_name, row.merchant_key, row.typical_amount_minor) == (
        OWN_NAME,
        "synthetic own shop",
        OWN_MINOR,
    )


@pytest.mark.parametrize("sight_loss", ["none", "unshare", "owner_leaves"])
@pytest.mark.parametrize("status", ["suggested", "possible", "dismissed"])
def test_deleting_an_account_leaves_a_partly_emptied_series_nothing_of_its_charges(status, sight_loss):
    owner, builder, lent, series = _open_series_with_an_own_charge(status)
    if sight_loss == "unshare":
        unshare_account(owner, lent.pk)
    elif sight_loss == "owner_leaves":
        leave_household(owner)
    if sight_loss != "none":
        refresh_recurring_series(builder)

    delete_account(owner, lent.pk)
    # Right after the delete, and after the builder's next refresh.
    assert_nothing_of_the_lost_charges(builder, series)
    refresh_recurring_series(builder)
    assert_nothing_of_the_lost_charges(builder, series)


TYPED_NAME = "Builder Typed Name"


@pytest.mark.parametrize("account_owner", ["owner", "builder"])
def test_removing_a_charge_by_hand_keeps_the_name_the_member_typed(account_owner):
    owner, builder, _household, joint = household_account(Account.ShareMode.CO_OWNED, owned_by=account_owner)
    rows = [
        make_transaction(
            owner, joint, transaction_date=date(2026, month, 15), amount_minor=-6000,
            description=f"Synthetic Util {month}",
        )
        for month in (1, 2, 3)
    ]
    series = create_manual_series(builder, TYPED_NAME, RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows])

    remove_recurring_member(builder, series.pk, rows[0].pk)

    series.refresh_from_db()
    assert series.display_name == TYPED_NAME


@pytest.mark.parametrize("change", ["refresh", "one_charge_marked_as_transfer"])
def test_a_refresh_keeps_the_name_the_member_typed(change):
    builder = make_person("builder")
    make_household(builder)
    card = make_account(builder, name="Synthetic Builder Card")
    rows = add_monthly_charges(builder, card, description="Synthetic Util", amount_minor=-6000, count=4)
    series = create_manual_series(builder, TYPED_NAME, RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows])

    if change == "one_charge_marked_as_transfer":
        mark_untracked_transfer(builder, rows[-1].pk)
    refresh_recurring_series(builder)

    series.refresh_from_db()
    assert series.display_name == TYPED_NAME


@pytest.mark.parametrize("sight_loss", ["unshare", "owner_leaves"])
def test_a_bill_kept_for_marked_charges_shows_nothing_when_the_account_is_deleted_out_of_sight(sight_loss):
    owner, builder, _household, account = household_account(Account.ShareMode.LENT)
    series, rows = confirmed_with_note(builder, account)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)

    _lose_sight(sight_loss, owner, builder, account)
    delete_account(owner, account.pk)
    assert_nothing_shown(builder, series)
    refresh_recurring_series(builder)
    assert_nothing_shown(builder, series)


def named_by_an_earlier_refresh(series, name):
    """A series made by hand that a refresh named after a chain it found, before typed names were recorded."""
    RecurringSeries.objects.filter(pk=series.pk).update(display_name=name, name_typed=False)


@pytest.mark.parametrize("loss", ["unshare", "delete_shared_account", "remove_by_hand"])
def test_a_series_made_by_hand_named_after_lost_charges_takes_its_name_from_those_it_keeps(loss):
    owner, builder, lent = household_with_lent_account()
    rows = add_monthly_charges(owner, lent, description=NAME, amount_minor=AMOUNT_MINOR, count=4)
    card = make_account(builder, name="Synthetic Builder Card")
    own = make_transaction(
        builder, card, transaction_date=date(2026, 5, 15), amount_minor=OWN_MINOR, description=OWN_NAME
    )
    series = create_manual_series(
        builder, TYPED_NAME, RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows] + [own.pk]
    )
    named_by_an_earlier_refresh(series, NAME)

    if loss == "unshare":
        unshare_account(owner, lent.pk)
        refresh_recurring_series(builder)
    elif loss == "delete_shared_account":
        delete_account(owner, lent.pk)
    else:
        for row in rows:
            remove_recurring_member(builder, series.pk, row.pk)
    if loss != "remove_by_hand":
        assert_nothing_of_the_lost_charges(builder, series)
    else:
        # The charges are still in sight, so only the series row is checked.
        row = RecurringSeries.objects.get(pk=series.pk)
        assert (row.display_name, row.merchant_key, row.typical_amount_minor) == (
            OWN_NAME,
            "synthetic own shop",
            OWN_MINOR,
        )


LONG_NAME = "Synthetic Zqx Gym " + " ".join(f"Club{number:03d}" for number in range(40))


@pytest.mark.parametrize("change", ["description_corrected", "description_over_200_characters"])
def test_a_name_taken_from_another_members_charges_is_replaced_once_they_leave_sight(change):
    owner, builder, lent = household_with_lent_account()
    description = LONG_NAME if change == "description_over_200_characters" else NAME
    rows = add_monthly_charges(owner, lent, description=description, amount_minor=AMOUNT_MINOR, count=2)
    card = make_account(builder, name="Synthetic Builder Card")
    own = add_monthly_charges(
        builder, card, description=OWN_NAME, amount_minor=OWN_MINOR, count=3, start=date(2026, 3, 15)
    )
    series = create_manual_series(
        builder, TYPED_NAME, RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows + own]
    )
    # The name an earlier refresh took from the other member's charges.
    named_by_an_earlier_refresh(series, _display_name(rows))
    assert len(description) > 200 or RecurringSeries.objects.get(pk=series.pk).display_name == NAME
    if change == "description_corrected":
        for row in rows:
            correct_description(owner, row, "Corrected Label")

    unshare_account(owner, lent.pk)
    refresh_recurring_series(builder)

    found = [
        (table, key, value)
        for table, table_rows in collect_export_tables(builder).items()
        for row in table_rows
        for key, value in row.items()
        if "zqx" in str(value).lower()
    ]
    assert found == []
    assert RecurringSeries.objects.get(pk=series.pk).display_name == OWN_NAME


def test_a_typed_name_that_matches_the_merchant_is_kept():
    builder = make_person("builder")
    make_household(builder)
    card = make_account(builder, name="Synthetic Builder Card")
    rows = add_monthly_charges(builder, card, description="Synthetic Util", amount_minor=-6000, count=4)
    series = create_manual_series(builder, "SYNTHETIC UTIL", RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows])

    refresh_recurring_series(builder)

    series.refresh_from_db()
    assert series.display_name == "SYNTHETIC UTIL"


def _correct_amount(actor, row, amount):
    with database_transaction.atomic():
        lock_actor_household(actor)
        lock_account(row.account_id)
        locked = Transaction.objects.select_for_update().get(pk=row.pk)
        correct_transaction(actor, locked, {
            "transaction_date": locked.transaction_date,
            "description": locked.description,
            "amount": amount,
        })


@pytest.mark.parametrize("step", ["refresh", "delete_account"])
@pytest.mark.parametrize("amount", [Decimal("0.00"), Decimal("5.00")], ids=["zero", "positive"])
def test_a_charge_corrected_to_no_charge_is_not_held(amount, step):
    owner, builder, lent = household_with_lent_account()
    series, _rows = confirmed_with_note(builder, lent)
    joint = make_account(
        owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=lent.household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    added = make_transaction(
        owner, joint, transaction_date=date(2026, 5, 15), amount_minor=-999, description="Synthetic Joint Shop"
    )
    add_recurring_members(builder, series.pk, [added.pk])
    _correct_amount(owner, added, amount)
    unshare_account(owner, lent.pk)

    if step == "refresh":
        refresh_recurring_series(builder)
    else:
        delete_account(owner, lent.pk)
        refresh_recurring_series(builder)

    # The corrected row is no charge, so nothing holds the bill.
    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    assert RecurringSeries.objects.filter(person=builder, typical_amount_minor__gte=0).count() == 0


HOUSE_HELP = "Builder House Help"
CANCELLED_AT = datetime(2026, 6, 1, tzinfo=UTC)


def _irregular_bill_by_hand(builder, owner, joint, *, cancelled):
    """Three charges of different merchants, dates and amounts: no chain detection can find."""
    rows = [
        make_transaction(owner, joint, transaction_date=day, amount_minor=minor, description=description)
        for day, minor, description in (
            (date(2026, 1, 3), -12000, "Synthetic Cleaner Alpha"),
            (date(2026, 2, 20), -8500, "Synthetic Helper Beta"),
            (date(2026, 4, 2), -15000, "Synthetic Help Gamma"),
        )
    ]
    series = create_manual_series(builder, HOUSE_HELP, RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows])
    if cancelled:
        RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=CANCELLED_AT)
    return series, rows


def assert_active_again(series, members, *, cancelled):
    kept = RecurringSeries.objects.get(pk=series.pk)
    assert (kept.status, kept.is_active, kept.display_name, kept.members.count(), kept.cancelled_at) == (
        RecurringSeries.Status.CONFIRMED,
        True,
        HOUSE_HELP,
        members,
        CANCELLED_AT if cancelled else None,
    )


@pytest.mark.parametrize("cancelled", [False, True], ids=["running", "cancelled"])
@pytest.mark.parametrize("change", ["mark_then_unmark", "pair_then_undo"])
def test_a_bill_made_by_hand_with_no_chain_comes_back_when_its_charges_count_again(change, cancelled):
    owner, builder, household, joint = household_account(Account.ShareMode.CO_OWNED)
    series, rows = _irregular_bill_by_hand(builder, owner, joint, cancelled=cancelled)

    if change == "mark_then_unmark":
        for row in rows:
            mark_untracked_transfer(owner, row.pk)
    else:
        pairs = _pair_with_a_loan_account(owner, household, rows)
    refresh_recurring_series(builder)
    kept = RecurringSeries.objects.get(pk=series.pk)
    assert (kept.is_active, kept.members.count()) == (False, 3)

    if change == "mark_then_unmark":
        for row in rows:
            unmark_untracked_transfer(owner, row.pk)
    else:
        for pair in pairs:
            undo_transfer_pair(owner, pair.pk)
    refresh_recurring_series(builder, only_if_changed=True)
    refresh_recurring_series(builder)
    assert_active_again(series, 3, cancelled=cancelled)


def test_a_bill_made_by_hand_comes_back_while_one_of_its_charges_still_does_not_count():
    owner, builder, _household, joint = household_account(Account.ShareMode.CO_OWNED)
    card = make_account(builder, name="Synthetic Builder Card")
    shared = make_transaction(
        owner, joint, transaction_date=date(2026, 1, 3), amount_minor=-12000, description="Synthetic Cleaner Alpha"
    )
    own = make_transaction(
        builder, card, transaction_date=date(2026, 2, 20), amount_minor=-8500, description="Synthetic Helper Beta"
    )
    series = create_manual_series(builder, HOUSE_HELP, RecurringSeries.Cadence.MONTHLY, [shared.pk, own.pk])
    mark_untracked_transfer(owner, shared.pk)
    mark_untracked_transfer(builder, own.pk)
    refresh_recurring_series(builder)
    assert RecurringSeries.objects.get(pk=series.pk).is_active is False

    unmark_untracked_transfer(owner, shared.pk)
    refresh_recurring_series(builder)
    # The own charge still does not count, so the bill runs on the shared one.
    assert_active_again(series, 1, cancelled=False)


def _mixed_bill(builder, account, *, description=NAME, amount_minor=AMOUNT_MINOR, own_charges=1):
    """A confirmed bill of 4 charges on a shared account and own charges added by hand.

    Three own charges form a chain of their own, which detection finds once
    the shared ones stop counting.
    """
    series, rows = confirmed_with_note(builder, account, description=description, amount_minor=amount_minor)
    card = make_account(builder, name="Synthetic Builder Card")
    own = [
        make_transaction(
            builder, card, transaction_date=date(2026, 5 + index, 20), amount_minor=OWN_MINOR, description=OWN_NAME
        )
        for index in range(own_charges)
    ]
    add_recurring_members(builder, series.pk, [row.pk for row in own])
    series.refresh_from_db()
    return series, rows, own


def bill_values(series):
    kept = RecurringSeries.objects.get(pk=series.pk)
    return (
        kept.status, kept.is_active, kept.display_name, kept.merchant_key, kept.typical_amount_minor, kept.note,
        set(kept.members.values_list("transaction_id", flat=True)),
    )


@pytest.mark.parametrize("own_charges", [1, 3], ids=["one_own_charge", "own_charges_forming_a_chain"])
@pytest.mark.parametrize("share_mode", SHARE_MODES)
def test_marking_the_shared_charges_of_a_mixed_bill_keeps_it_and_unmarking_restores_it(share_mode, own_charges):
    owner, builder, _household, account = household_account(share_mode)
    series, rows, own = _mixed_bill(builder, account, own_charges=own_charges)
    before = bill_values(series)
    # The usual amount follows the latest charges, so three own ones set it.
    assert before == (
        RecurringSeries.Status.CONFIRMED, True, NAME, "synthetic zqx gym",
        AMOUNT_MINOR if own_charges == 1 else OWN_MINOR, NOTE, {row.pk for row in rows + own},
    )

    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    # Still the same bill: the marked charges are held, not lost.
    assert bill_values(series) == before

    for row in rows:
        unmark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    assert bill_values(series) == before
    assert RecurringSeries.objects.filter(person=builder).count() == 1


@pytest.mark.parametrize("joint_owner", ["owner", "builder"])
def test_pairing_the_shared_charges_of_a_mixed_bill_keeps_it_and_undoing_restores_it(joint_owner):
    owner, builder, household, joint = household_account(Account.ShareMode.CO_OWNED, owned_by=joint_owner)
    series, rows, _own = _mixed_bill(builder, joint, description=LOAN_NAME, amount_minor=LOAN_MINOR)
    before = bill_values(series)

    pairs = _pair_with_a_loan_account(owner, household, rows)
    refresh_recurring_series(builder)
    assert bill_values(series) == before

    for pair in pairs:
        undo_transfer_pair(owner, pair.pk)
    refresh_recurring_series(builder)
    assert bill_values(series) == before
    assert RecurringSeries.objects.filter(person=builder).count() == 1


def _bill_whose_latest_charge_is_held():
    """A confirmed bill of 3 own charges and a later, dearer one on the other member's joint account.

    The other member marks the joint charge as a transfer, so the bill holds it.
    """
    owner, builder, _household, joint = household_account(Account.ShareMode.CO_OWNED)
    card = make_account(builder, name="Synthetic Builder Card")
    add_monthly_charges(builder, card, description=NAME, amount_minor=AMOUNT_MINOR, count=3)
    latest = make_transaction(
        owner, joint, transaction_date=date(2026, 4, 15), amount_minor=-5000, description=NAME
    )
    refresh_recurring_series(builder)
    series = RecurringSeries.objects.get(person=builder, display_name=NAME)
    confirm_recurring_series(builder, series.pk)
    assert series.members.count() == 4
    live = RecurringSeries.objects.get(pk=series.pk)
    # While it counts, the joint charge is the bill's latest and a price change.
    assert next_expected_date(live) == date(2026, 5, 15)
    assert price_change(live) is not None

    mark_untracked_transfer(owner, latest.pk)
    refresh_recurring_series(builder)
    held = RecurringSeries.objects.get(pk=series.pk)
    assert (held.is_active, held.members.count(), held.members.filter(held=True).count()) == (True, 4, 1)
    return builder, held


def test_a_held_charge_moves_no_next_expected_date():
    _builder, series = _bill_whose_latest_charge_is_held()
    assert next_expected_date(series) == date(2026, 4, 15)


def test_a_held_charge_is_no_price_change():
    _builder, series = _bill_whose_latest_charge_is_held()
    assert price_change(series) is None


def test_a_held_charge_does_not_stand_in_for_a_missed_one():
    builder, series = _bill_whose_latest_charge_is_held()
    missed = missed_charge(series, builder, today=date(2026, 5, 1))
    assert missed is not None
    assert missed.expected_on == date(2026, 4, 15)


HELD_EMPTYING = {
    "owner_archives": lambda owner, builder, joint, rows: archive_account(owner, joint.pk),
    "owner_undoes_imports": lambda owner, builder, joint, rows: _undo_imports(owner, joint, rows),
    "builder_undoes_imports": lambda owner, builder, joint, rows: _undo_imports(builder, joint, rows),
}


def _held_bill_on_a_joint_account():
    owner, builder, _household, joint = household_account(Account.ShareMode.CO_OWNED)
    series, rows = confirmed_with_note(builder, joint)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    assert_kept_inactive(series)
    return owner, builder, joint, series, rows


@pytest.mark.parametrize("emptying", list(HELD_EMPTYING))
def test_undoing_or_archiving_the_charges_a_bill_holds_removes_it_on_the_daily_refresh(emptying):
    owner, builder, joint, series, rows = _held_bill_on_a_joint_account()

    HELD_EMPTYING[emptying](owner, builder, joint, rows)
    refresh_recurring_series(builder, only_if_changed=True)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    assert_nothing_derived_left(builder, series, charges_in_sight=True)


def test_reimporting_the_charges_a_held_bill_lost_only_suggests_it_again():
    owner, builder, joint, series, rows = _held_bill_on_a_joint_account()
    _undo_imports(owner, joint, rows)
    for row in rows:
        make_transaction(
            owner, joint, transaction_date=row.transaction_date, amount_minor=row.amount_minor,
            description=row.description, fingerprint=f"{row.pk:064x}",
        )

    refresh_recurring_series(builder, only_if_changed=True)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    again = RecurringSeries.objects.get(person=builder, display_name=NAME)
    assert (again.status, again.note, again.confirmed_at) == (RecurringSeries.Status.SUGGESTED, "", None)


@pytest.mark.parametrize("sight_loss", ["unshare", "owner_leaves", "builder_leaves"])
def test_the_daily_refresh_removes_a_held_bill_once_its_charges_leave_sight(sight_loss):
    owner, builder, _household, account = household_account(Account.ShareMode.LENT)
    series, rows = confirmed_with_note(builder, account)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    assert_kept_inactive(series)

    _lose_sight(sight_loss, owner, builder, account)
    refresh_recurring_series(builder, only_if_changed=True)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    assert_nothing_shown(builder, series)


def _import_the_bill(owner, joint):
    """The other member imports four monthly charges onto the joint account through the CSV import."""
    content = b"When,Memo,Amount,Currency\n" + b"".join(
        f"{month:02d}/15/2026,{NAME},-43.21,USD\n".encode() for month in (1, 2, 3, 4)
    )
    commit_csv_import(
        owner.user, joint.pk, content=content, document=read_csv(content), mapping=Mapping(
            date_column="When", description_column="Memo", date_format="mdy_slash_4", number_format="dot_comma",
            amount_mode="signed", amount_column="Amount", currency_column="Currency",
        ),
        source=ImportBatch.Source.HUNTINGTON, date_range_start=date(2026, 1, 1), date_range_end=date(2026, 12, 31),
    )
    return list(Transaction.objects.filter(account=joint, status=Transaction.Status.ACTIVE).order_by("pk"))


def test_reimporting_through_the_csv_import_only_suggests_a_held_bill_again():
    owner, builder, _household, joint = household_account(Account.ShareMode.CO_OWNED)
    rows = _import_the_bill(owner, joint)
    refresh_recurring_series(builder)
    series = RecurringSeries.objects.get(person=builder, display_name=NAME)
    confirm_recurring_series(builder, series.pk)
    set_recurring_series_note(builder, series.pk, NOTE)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    assert_kept_inactive(series)

    _undo_imports(owner, joint, rows)
    again = _import_the_bill(owner, joint)
    # The import makes new rows; the undone ones stay archived.
    assert not {row.pk for row in again} & {row.pk for row in rows}
    refresh_recurring_series(builder, only_if_changed=True)

    assert not RecurringSeries.objects.filter(pk=series.pk).exists()
    suggested = RecurringSeries.objects.get(person=builder, display_name=NAME)
    assert (suggested.status, suggested.note, suggested.confirmed_at) == (RecurringSeries.Status.SUGGESTED, "", None)


def _derived_from_the_lost_charges(builder):
    """Exported values carrying the lost charges' name, merchant or amount (the note is the member's own)."""
    return [
        (table, key, value)
        for table, rows in collect_export_tables(builder).items()
        for row in rows
        for key, value in row.items()
        if (table, key) != ("recurring_series", "note")
        and ("zqx gym" in str(value).lower() or (table == "recurring_series" and value == AMOUNT_MINOR))
    ]


@pytest.mark.parametrize("sight_loss", ["unshare", "owner_leaves", "builder_leaves", "delete_after_unshare"])
def test_a_mixed_bill_holding_marked_charges_shows_nothing_of_them_once_they_leave_sight(sight_loss):
    owner, builder, _household, account = household_account(Account.ShareMode.LENT)
    series, rows, _own = _mixed_bill(builder, account)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    assert RecurringSeries.objects.get(pk=series.pk).members.filter(held=True).count() == 4

    if sight_loss == "delete_after_unshare":
        unshare_account(owner, account.pk)
        delete_account(owner, account.pk)
    else:
        _lose_sight(sight_loss, owner, builder, account)
    # Before any refresh the bill is hidden, and nothing of the lost charges shows.
    assert _derived_from_the_lost_charges(builder) == []
    assert [value for value in recurring_review_values(builder) if NAME in value or "-43.21 USD" in value] == []
    if sight_loss != "delete_after_unshare":
        assert not RecurringSeries.objects.visible_to(builder).filter(pk=series.pk).exists()

    refresh_recurring_series(builder, only_if_changed=True)
    assert _derived_from_the_lost_charges(builder) == []
    row = RecurringSeries.objects.visible_to(builder).get(pk=series.pk)
    assert (row.display_name, row.merchant_key, row.typical_amount_minor, row.members.count()) == (
        OWN_NAME,
        "synthetic own shop",
        OWN_MINOR,
        1,
    )


def test_removing_a_held_charge_by_hand_keeps_the_rest_of_a_mixed_bill():
    owner, builder, _household, account = household_account(Account.ShareMode.CO_OWNED)
    series, rows, own = _mixed_bill(builder, account)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)

    remove_recurring_member(builder, series.pk, rows[0].pk)
    refresh_recurring_series(builder)

    kept = RecurringSeries.objects.get(pk=series.pk)
    assert (kept.is_active, kept.display_name, kept.note) == (True, NAME, NOTE)
    assert set(kept.members.values_list("transaction_id", "held")) == {
        *((row.pk, True) for row in rows[1:]), (own[0].pk, False)
    }


def test_removing_the_last_charge_that_counts_by_hand_leaves_a_held_bill_that_comes_back():
    owner, builder, _household, account = household_account(Account.ShareMode.CO_OWNED)
    series, rows, own = _mixed_bill(builder, account)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)

    page = signed_in(builder).post(
        reverse("recurring-review"), {"series_id": series.pk, "action": "remove", "transaction_id": own[0].pk}
    )
    assert page.status_code == 302
    # The page's refresh leaves the bill holding the marked charges, inactive.
    assert_kept_inactive(series)
    assert RecurringSeries.objects.get(pk=series.pk).members.filter(held=True).count() == 4
    assert NAME not in {item.name for item in visible_projection_inputs(builder)}

    for row in rows:
        unmark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    assert_restored(series)
