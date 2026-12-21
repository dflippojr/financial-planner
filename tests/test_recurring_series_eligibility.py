"""A series whose charges stop counting, but stay in the ledger, is kept and comes back. Synthetic data only.

A transfer mark, an automatic transfer pair or another change that makes a
charge ineligible while it stays in sight and in the ledger deactivates the
series. It keeps its confirmation and note, and comes back when the charges
count again. Once those charges leave the member's sight, nothing the series
took from them shows. A series that keeps some charges after losing another
member's takes its name, merchant and amount from the ones it keeps, and a
name the member typed is never replaced.
"""

from datetime import date

import pytest
from django.urls import reverse

from finance.export import collect_export_tables
from finance.lifecycle_services import delete_account, leave_household, unshare_account
from finance.models import Account, RecurringSeries, TransferPair
from finance.planning_services import visible_projection_inputs
from finance.recurring_services import (
    add_recurring_members,
    create_manual_series,
    refresh_recurring_series,
    remove_recurring_member,
)
from finance.transfer_pairing import refresh_transfer_pairs, undo_transfer_pair
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.test_alerts import signed_in
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction
from tests.test_recurring_emptied_series import (
    AMOUNT_MINOR,
    NAME,
    NOTE,
    assert_nothing_left,
    confirmed_with_note,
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


def test_a_bill_kept_for_charges_marked_as_transfers_counts_nowhere():
    owner, builder, _household, account = household_account(Account.ShareMode.CO_OWNED)
    series, rows = confirmed_with_note(builder, account)
    for row in rows:
        mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(builder)
    refresh_recurring_series(owner)
    assert_kept_inactive(series)

    for person in (owner, builder):
        assert NAME not in {item.name for item in visible_projection_inputs(person)}
        calendar = signed_in(person).get(reverse("bills-calendar"), {"year": 2026, "month": 5})
        assert calendar.status_code == 200
        assert b"zqx" not in calendar.content.lower()
    # The other member never sees the builder's bill as a live household bill.
    page = signed_in(owner).get(reverse("recurring-review"))
    assert page.status_code == 200
    assert b"zqx" not in page.content.lower()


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
