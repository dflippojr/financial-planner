"""A pair the app un-paired comes back when the reason for un-pairing is gone (#1067).

Only a pair the app itself un-paired returns. One a member undid or dismissed
stays that way, and so does one undone before the app recorded who un-paired it.
All rows are synthetic.
"""

import json
from datetime import date

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance import ai_tools
from finance.cash_flow import cash_flow_report
from finance.category_services import assign_category
from finance.export import collect_export_tables
from finance.ledger_counting import income_and_spending_totals
from finance.lifecycle_services import share_account, unshare_account
from finance.models import Account, Category, RefundLinkDrop, Transaction, TransferPair
from finance.refund_links import link_refund
from finance.splits import split_transaction, unsplit_transaction
from finance.transfer_pairing import (
    confirm_transfer_pair,
    dismiss_transfer_pair,
    refresh_transfer_pairs,
    restore_transfer_pair,
    set_transfer_window_days,
    undo_transfer_pair,
)
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

AUTO = TransferPair.Status.AUTO_MARKED
CONFIRMED = TransferPair.Status.CONFIRMED
SUGGESTED = TransferPair.Status.SUGGESTED
UNDONE = TransferPair.Status.UNDONE
DISMISSED = TransferPair.Status.DISMISSED
TODAY = date(2026, 2, 15)


class World:
    """A 500.00 move from checking to savings, three days apart."""

    def __init__(self, *, wording=True, days=3):
        self.owner = make_person("owner")
        self.member = make_person("member")
        self.household = make_household(self.owner, self.member)
        self.checking = make_account(self.owner)
        self.savings = make_account(self.owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
        self.out = make_transaction(
            self.owner, self.checking, transaction_date=date(2026, 1, 1), amount_minor=-50000,
            description="Synthetic online transfer to savings" if wording else "SYN MOVE OUT",
        )
        self.into = make_transaction(
            self.owner, self.savings, transaction_date=date(2026, 1, 1 + days), amount_minor=50000,
            description="Synthetic online transfer from checking" if wording else "SYN MOVE IN",
        )
        self.client = Client()
        self.client.force_login(self.owner.user)
        refresh_transfer_pairs(self.owner)

    @property
    def pair(self):
        return TransferPair.objects.get(leg_a=self.out, leg_b=self.into)

    def edit(self, row, **changes):
        """Correct a row on its edit page, as a member does."""
        row.refresh_from_db()
        data = {
            "transaction_date": row.transaction_date.isoformat(), "description": row.description,
            "amount": f"{row.amount_minor / 100:.2f}", **changes,
        }
        response = self.client.post(reverse("transaction-edit", args=(row.pk,)), data)
        assert response.status_code == 302

    def totals(self):
        totals = income_and_spending_totals(self.owner)
        return totals.income_minor, totals.spending_minor

    def another_credit(self, *, day=1, description="Synthetic online transfer from checking"):
        other = make_account(self.owner, name="Synthetic Second Savings", account_type=Account.Type.SAVINGS)
        return make_transaction(
            self.owner, other, transaction_date=date(2026, 1, day), amount_minor=50000, description=description,
        )


def _marked_legs():
    legs = []
    for pair in TransferPair.objects.filter(status__in=(AUTO, CONFIRMED)):
        legs += [pair.leg_a_id, pair.leg_b_id]
    return legs


# What the issue asks for -----------------------------------------------------


def test_a_pair_returns_when_the_match_window_is_put_back():
    world = World()
    assert world.totals() == (0, 0)

    set_transfer_window_days(world.owner, 0)
    assert world.pair.status == UNDONE
    assert world.totals() == (50000, 50000)

    set_transfer_window_days(world.owner, 5)
    assert world.pair.status == AUTO
    assert world.totals() == (0, 0)


@pytest.mark.parametrize(("typo", "fixed"), [
    pytest.param({"amount": "-5000.00"}, {"amount": "-500.00"}, id="amount"),
    pytest.param({"transaction_date": "2025-01-01"}, {"transaction_date": "2026-01-01"}, id="date"),
])
def test_an_auto_marked_pair_returns_after_a_typo_is_corrected(typo, fixed):
    world = World()
    world.edit(world.out, **typo)
    assert world.pair.status == UNDONE

    world.edit(world.out, **fixed)

    assert world.pair.status == AUTO
    assert world.totals() == (0, 0)


@pytest.mark.parametrize("days", [3, 20], ids=["inside the window", "outside the window"])
@pytest.mark.parametrize(("typo", "fixed"), [
    pytest.param({"amount": "-5000.00"}, {"amount": "-500.00"}, id="amount"),
    pytest.param({"transaction_date": "2025-01-01"}, {"transaction_date": "2026-01-01"}, id="date"),
])
def test_a_confirmed_pair_returns_as_confirmed_after_a_typo_is_corrected(typo, fixed, days):
    """No transfer wording, so only the member's confirmation ever paired these rows."""
    world = World(wording=False, days=3)
    assert world.pair.status == SUGGESTED
    confirm_transfer_pair(world.owner, world.pair.pk)
    if days != 3:
        world.edit(world.into, transaction_date=f"2026-01-{1 + days}")
        assert world.pair.status == CONFIRMED

    world.edit(world.out, **typo)
    world.edit(world.out, **fixed)

    assert world.pair.status == CONFIRMED
    assert world.totals() == (0, 0)


@pytest.mark.parametrize("settle", ["undo", "dismiss"])
def test_a_pair_a_member_undid_or_dismissed_stays_that_way(settle):
    world = World(wording=settle == "undo")
    if settle == "undo":
        undo_transfer_pair(world.owner, world.pair.pk)
    else:
        dismiss_transfer_pair(world.owner, world.pair.pk)
    settled = world.pair.status
    assert settled == (UNDONE if settle == "undo" else DISMISSED)

    set_transfer_window_days(world.owner, 0)
    set_transfer_window_days(world.owner, 5)
    world.edit(world.out, amount="-5000.00")
    world.edit(world.out, amount="-500.00")
    refresh_transfer_pairs(world.owner)

    assert world.pair.status == settled
    assert world.totals() == (50000, 50000)


def test_a_pair_that_came_back_and_was_then_undone_by_a_member_stays_undone():
    world = World()
    set_transfer_window_days(world.owner, 0)
    set_transfer_window_days(world.owner, 5)
    undo_transfer_pair(world.owner, world.pair.pk)

    set_transfer_window_days(world.owner, 0)
    set_transfer_window_days(world.owner, 5)
    assert world.pair.status == UNDONE

    # Restore still works on it, and the app's own un-pairing after that is followed again.
    restore_transfer_pair(world.owner, world.pair.pk)
    world.edit(world.out, amount="-5000.00")
    world.edit(world.out, amount="-500.00")
    assert world.pair.status == CONFIRMED


def test_an_undone_pair_with_no_record_of_who_undid_it_stays_undone():
    """Before migration 0095 a member's Undo left no trace, so an old undone pair is never brought back."""
    world = World()
    TransferPair.objects.filter(pk=world.pair.pk).update(status=UNDONE)

    refresh_transfer_pairs(world.owner)
    set_transfer_window_days(world.owner, 0)
    set_transfer_window_days(world.owner, 5)

    assert world.pair.status == UNDONE


# Where a pair comes back ------------------------------------------------------


def test_another_members_private_pair_returns_when_the_window_is_put_back():
    world = World()
    set_transfer_window_days(world.member, 0)
    assert world.pair.status == UNDONE

    set_transfer_window_days(world.member, 5)

    assert world.pair.status == AUTO
    assert world.totals() == (0, 0)


def test_a_confirmed_pair_returns_when_a_split_is_removed():
    """A member who cannot see the pair may split its shared leg, and unsplit it again."""
    world = World(wording=False)
    shared = make_account(world.owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=world.household)
    Transaction.objects.filter(pk=world.out.pk).update(account=shared)
    confirm_transfer_pair(world.owner, world.pair.pk)
    dining, shopping = (Category.objects.get(household=world.household, name=name) for name in ("Dining", "Shopping"))

    split_transaction(world.member, world.out.pk, [
        {"amount_minor": -20000, "category_id": dining.pk}, {"amount_minor": -30000, "category_id": shopping.pk},
    ])
    assert world.pair.status == UNDONE
    unsplit_transaction(world.member, world.out.pk, dining.pk)

    assert world.pair.status == CONFIRMED
    assert world.totals() == (0, 0)


def test_a_pair_un_paired_by_unsharing_returns_at_the_next_refresh_after_sharing_again():
    """The refund link the pair drops for the member who sees both legs is dropped again with it (#570)."""
    world = World(wording=False)
    share = {"scope": Account.Scope.HOUSEHOLD, "household": world.household, "share_mode": Account.ShareMode.CO_OWNED}
    joint = make_account(world.member, name="Synthetic Joint", **share)
    Transaction.objects.filter(pk=world.out.pk).update(account=joint)
    refund = make_transaction(world.member, joint, transaction_date=date(2026, 1, 2), amount_minor=1500)
    link_refund(world.member, refund.pk, world.out.pk)
    confirm_transfer_pair(world.owner, world.pair.pk)

    def dropped_for():
        return list(RefundLinkDrop.objects.filter(pair=world.pair).values_list("person_id", flat=True))

    assert dropped_for() == [world.owner.pk]

    unshare_account(world.member, joint.pk)
    assert world.pair.status == UNDONE
    assert dropped_for() == []
    share_account(world.member, joint.pk, Account.ShareMode.CO_OWNED)
    refresh_transfer_pairs(world.owner, transaction_ids=[world.into.pk])

    assert world.pair.status == CONFIRMED
    assert dropped_for() == [world.owner.pk]
    assert world.totals() == (0, 0)


def test_a_pair_with_an_archived_row_never_returns_and_keeps_no_record():
    world = World()
    Transaction.objects.filter(pk=world.out.pk).update(status=Transaction.Status.ARCHIVED, archived_at=timezone.now())
    refresh_transfer_pairs(world.owner)
    assert world.pair.status == UNDONE
    assert not any("un-paired by the app" in reason for reason in world.pair.reasons)


def test_a_suggestion_the_app_retired_is_suggested_again():
    world = World(wording=False)
    set_transfer_window_days(world.owner, 0)
    assert world.pair.status == UNDONE

    set_transfer_window_days(world.owner, 5)

    assert world.pair.status == SUGGESTED
    assert world.totals() == (50000, 50000)


def test_a_returning_pair_remembers_the_categories_the_rows_have_now():
    world = World()
    dining, shopping = (Category.objects.get(household=world.household, name=name) for name in ("Dining", "Shopping"))
    assign_category(world.owner, world.out.pk, dining.pk)
    set_transfer_window_days(world.owner, 0)
    assign_category(world.owner, world.out.pk, shopping.pk)
    set_transfer_window_days(world.owner, 5)

    undo_transfer_pair(world.owner, world.pair.pk)

    world.out.refresh_from_db()
    assert world.out.category == shopping


# What keeps a pair from coming back -------------------------------------------


def test_a_pair_does_not_return_on_a_leg_of_a_pair_a_member_confirmed():
    """One the app marked by itself gives way instead: tests/test_transfer_pair_guesses.py."""
    world = World()
    world.edit(world.out, amount="-5000.00")
    Transaction.objects.filter(pk=world.into.pk).update(description="SYN MOVE IN")
    # The member confirms the credit with another debit while the first one is mistyped.
    third = make_account(world.owner, name="Synthetic Third")
    debit = make_transaction(
        world.owner, third, transaction_date=date(2026, 1, 4), amount_minor=-50000, description="SYN MOVE",
    )
    refresh_transfer_pairs(world.owner, transaction_ids=[debit.pk])
    confirm_transfer_pair(world.owner, TransferPair.objects.get(leg_b=debit).pk)

    world.edit(world.out, amount="-500.00")

    assert world.pair.status == UNDONE
    assert sorted(_marked_legs()) == sorted([world.into.pk, debit.pk])
    assert world.totals() == (0, 50000)


def test_a_returning_pair_replaces_a_suggestion_on_its_leg():
    world = World()
    world.edit(world.out, amount="-5000.00")
    third = make_account(world.owner, name="Synthetic Third")
    debit = make_transaction(
        world.owner, third, transaction_date=date(2026, 1, 4), amount_minor=-50000, description="SYN MOVE",
    )
    Transaction.objects.filter(pk=world.into.pk).update(description="SYN MOVE IN")
    refresh_transfer_pairs(world.owner, transaction_ids=[debit.pk])
    assert TransferPair.objects.get(leg_b=debit).status == SUGGESTED

    world.edit(world.out, amount="-500.00")

    assert world.pair.status == AUTO
    assert not TransferPair.objects.filter(leg_b=debit).exists()
    # A later rebuild settles the same way: neither leg is ever taken twice.
    refresh_transfer_pairs(world.owner)
    assert sorted(_marked_legs()) == sorted([world.out.pk, world.into.pk])
    assert world.totals() == (0, 50000)


def test_a_pair_on_a_leg_a_member_freed_returns_only_as_a_suggestion():
    """Refresh marks nothing on a leg of a pair a member undid (#635 owner decision); the member may confirm."""
    world = World()
    world.edit(world.out, amount="-5000.00")
    third = make_account(world.owner, name="Synthetic Third")
    debit = make_transaction(
        world.owner, third, transaction_date=date(2026, 1, 4), amount_minor=-50000,
        description="Synthetic online transfer to savings",
    )
    refresh_transfer_pairs(world.owner, transaction_ids=[debit.pk])
    undo_transfer_pair(world.owner, TransferPair.objects.get(leg_b=debit).pk)

    world.edit(world.out, amount="-500.00")

    assert world.pair.status == SUGGESTED
    assert _marked_legs() == []


def test_an_auto_marked_pair_without_wording_returns_only_as_a_suggestion():
    world = World()
    world.edit(world.out, amount="-5000.00")
    Transaction.objects.filter(pk=world.into.pk).update(description="SYN MOVE IN")

    world.edit(world.out, amount="-500.00", description="SYN MOVE OUT")

    assert world.pair.status == SUGGESTED


# Pages, chat and exports agree ------------------------------------------------


def _shown(world):
    """(income, spending) for January as the ledger, the Cash flow page, the chat tool and the export show it."""
    window = date(2026, 1, 1), date(2026, 1, 31)
    totals = income_and_spending_totals(world.owner, date_from=window[0], date_to=window[1])
    report = cash_flow_report(world.owner, date_from=window[0], date_to=window[1], today=TODAY)
    chat = json.loads(ai_tools.cash_flow_totals(
        world.owner, {"date_from": window[0].isoformat(), "date_to": window[1].isoformat()}
    ).text)
    rows = [row for row in collect_export_tables(world.owner)["transactions"]
            if not row["excluded_from_income_and_spending"]]
    amounts = [Transaction.objects.get(pk=row["id"]).amount_minor for row in rows]
    return {
        "ledger": (totals.income_minor, totals.spending_minor),
        "page": (report.summary.income_minor, report.summary.spending_minor),
        "chat": (chat["income_minor"], chat["spending_minor"]),
        "export": (sum(a for a in amounts if a > 0), -sum(a for a in amounts if a < 0)),
    }


def test_the_page_chat_and_export_agree_before_during_and_after():
    world = World()
    assert set(_shown(world).values()) == {(0, 0)}
    set_transfer_window_days(world.owner, 0)
    assert set(_shown(world).values()) == {(50000, 50000)}
    set_transfer_window_days(world.owner, 5)
    assert set(_shown(world).values()) == {(0, 0)}


def test_the_transfers_page_lists_a_returned_pair_under_excluded():
    world = World()
    set_transfer_window_days(world.owner, 0)
    set_transfer_window_days(world.owner, 5)

    page = world.client.get(reverse("transfer-review")).content.decode()

    assert f'value="{world.pair.pk}"' in page
    assert "un-paired by the app" not in page
