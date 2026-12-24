"""Which charges a bill's note is written on when they join the bill.

A note belongs to the bill as it was when the note was saved. Saved while every
charge was joint, it goes to each new charge that joins. Saved while the bill
held a private charge, it goes to no joint charge that joins later, until it is
saved again. Synthetic data only.
"""

from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from finance.auto_notes import preview_token
from finance.lifecycle_services import archive_account, delete_account, leave_household, share_account
from finance.models import Account, Membership, RecurringSeries, Transaction
from finance.recurring_services import (
    add_recurring_members,
    apply_recurring_note_to_existing,
    create_manual_series,
    merge_recurring_series,
    note_version,
    recurring_note_preview,
    refresh_recurring_series,
    remove_recurring_member,
    set_recurring_series_note,
)
from finance.untracked_transfers import mark_untracked_transfer
from tests.test_alerts import signed_in
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person
from tests.test_recurring_note_readers import BILL, NOTE, Home, apply_note
from tests.test_recurring_series_eligibility import _correct_amount

pytestmark = pytest.mark.django_db


def _delete_account(home, charge):
    archive_account(home.owner, home.card.pk)
    delete_account(home.owner, home.card.pk)


LEAVES = {
    "marked as a transfer": lambda home, charge: mark_untracked_transfer(home.owner, charge.pk),
    "corrected to 0.00": lambda home, charge: _correct_amount(home.owner, charge, Decimal("0.00")),
    "removed by hand": lambda home, charge: remove_recurring_member(home.owner, _series(home).pk, charge.pk),
    "account deleted": _delete_account,
    "account shared": lambda home, charge: share_account(home.owner, home.card.pk, "lent"),
}


def _by_refresh(home, series):
    rows = _later_charges(home)
    refresh_recurring_series(home.owner)
    return rows


def _by_a_later_refresh(home, series):
    refresh_recurring_series(home.owner)
    return _by_refresh(home, series)


def _by_hand(home, series):
    refresh_recurring_series(home.owner)
    rows = [home.charge(home.joint)]
    add_recurring_members(home.owner, series.pk, [row.pk for row in rows])
    return rows


def _by_merge(home, series):
    refresh_recurring_series(home.owner)
    rows = [home.charge(home.joint, date(2025, month, 1)) for month in (6, 7, 8)]
    source = create_manual_series(home.owner, "Synthetic Pool", "monthly", [row.pk for row in rows])
    merge_recurring_series(home.owner, source.pk, series.pk)
    return rows


def _by_merge_into_another(home, series):
    """The noted bill is merged into one without a note, which takes the note; then charges join that one."""
    refresh_recurring_series(home.owner)
    rows = [home.charge(home.joint, date(2025, month, 1)) for month in (6, 7, 8)]
    target = create_manual_series(home.owner, "Synthetic Pool", "monthly", [row.pk for row in rows])
    merge_recurring_series(home.owner, series.pk, target.pk)
    target.refresh_from_db()
    assert target.note == NOTE
    late = home.charge(home.joint, date(2025, 9, 1))
    add_recurring_members(home.owner, target.pk, [late.pk])
    return [late]


JOINS = {
    "same refresh": _by_refresh,
    "later refresh": _by_a_later_refresh,
    "by hand": _by_hand,
    "by merge": _by_merge,
    "after a merge": _by_merge_into_another,
}
every_join = pytest.mark.parametrize("join", list(JOINS.values()), ids=[f"join{n}" for n in range(1, len(JOINS) + 1)])


def _series(home):
    return RecurringSeries.objects.get(person=home.owner)


def _later_charges(home):
    """Two joint charges that continue the bill's schedule."""
    return add_monthly_charges(home.owner, home.joint, count=2, start=date(2026, 4, 15), description=BILL)


def _notes(rows):
    return set(Transaction.objects.filter(pk__in=[row.pk for row in rows]).values_list("note", flat=True))


def _mixed_bill(home):
    """A bill of three joint charges and one on the owner's own card, and that charge."""
    series, _rows = home.bill(home.joint)
    private = home.charge(home.card)
    add_recurring_members(home.owner, series.pk, [private.pk])
    return series, private


class LoneHome(Home):
    """The owner is the household's only member, before anyone joined or after the other member left."""

    def __init__(self, *, other_left):
        if other_left:
            super().__init__()
            leave_household(self.other)
            self.joint.refresh_from_db()
            return
        self.owner = make_person("owner")
        household = make_household(self.owner)
        self.card = make_account(self.owner, name="Synthetic Card")
        self.joint = make_account(
            self.owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household
        )


@pytest.fixture
def home():
    return Home()


@pytest.fixture(params=[False, True], ids=["new", "former"])
def lone_home(request):
    return LoneHome(other_left=request.param)


@every_join
@pytest.mark.parametrize("leave", list(LEAVES.values()), ids=[f"change{n}" for n in range(1, len(LEAVES) + 1)])
def test_a_note_saved_on_a_mixed_bill(home, leave, join):
    series, private = _mixed_bill(home)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    leave(home, private)

    rows = join(home, series)

    assert _notes(rows) == {""}


@every_join
def test_a_note_saved_on_a_joint_bill(home, join):
    series, _rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)

    rows = join(home, series)

    assert _notes(rows) == {NOTE}


@every_join
def test_a_note_saved_again(home, join):
    series, private = _mixed_bill(home)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    mark_untracked_transfer(home.owner, private.pk)
    refresh_recurring_series(home.owner)
    set_recurring_series_note(home.owner, series.pk, NOTE)

    rows = join(home, series)

    assert _notes(rows) == {NOTE}


def test_a_note_keeps_going_to_the_owners_own_new_charges(home):
    series, private = _mixed_bill(home)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    mark_untracked_transfer(home.owner, private.pk)
    refresh_recurring_series(home.owner)
    own, joint = home.charge(home.card, date(2025, 7, 1)), home.charge(home.joint, date(2025, 8, 1))

    add_recurring_members(home.owner, series.pk, [own.pk, joint.pk])

    assert (_notes([own]), _notes([joint])) == ({NOTE}, {""})


def test_the_note_stays_on_the_charges_it_is_on(home):
    series, private = _mixed_bill(home)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)
    assert _notes([private]) == {NOTE}

    mark_untracked_transfer(home.owner, private.pk)
    _by_refresh(home, series)

    assert _notes([private]) == {NOTE}


def test_the_note_page_when_the_note_is_saved_again(home):
    series, private = _mixed_bill(home)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    mark_untracked_transfer(home.owner, private.pk)
    rows = _by_refresh(home, series)
    held = RecurringSeries.objects.get(pk=series.pk).members.count()
    client = signed_in(home.owner)
    url = reverse("recurring-note", args=[series.pk])

    before = client.get(url).content.decode()
    after = client.post(url, {"action": "save", "note": NOTE}, follow=True).content.decode()

    assert f"{held} charges are left out" in before
    assert "Save the note again" in before
    assert f"Add the note to existing transactions ({held})" in after
    assert "left out" not in after.split("data-note-left-out")[-1].split("</p>")[0]
    apply_note(home.owner, series)
    assert _notes(rows) == {NOTE}


def test_a_preview_from_before_the_last_save(home):
    series, private = _mixed_bill(home)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    mark_untracked_transfer(home.owner, private.pk)
    refresh_recurring_series(home.owner)
    shown, rows = recurring_note_preview(home.owner, series.pk)
    set_recurring_series_note(home.owner, series.pk, NOTE)

    with pytest.raises(ValidationError, match="changed since its preview"):
        apply_recurring_note_to_existing(
            home.owner, series.pk, previewed_version=note_version(shown), expected_token=preview_token(rows)
        )


def test_saving_the_same_note_on_an_unchanged_bill_changes_nothing(home):
    series, _rows = home.bill(home.joint)
    first = set_recurring_series_note(home.owner, series.pk, NOTE)

    again = set_recurring_series_note(home.owner, series.pk, NOTE)

    assert again.note_updated_at == first.note_updated_at


def test_a_note_does_not_follow_its_owner_to_another_household(home):
    lent = make_account(home.owner, name="Synthetic Lent")
    share_account(home.owner, lent.pk, "lent")
    series, _rows = home.bill(lent)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    leave_household(home.owner)
    make_household(home.owner, make_person("new member"), name="Synthetic Second Household")
    share_account(home.owner, lent.pk, "lent")
    before, after = home.charge(lent, date(2025, 7, 1)), home.charge(lent, date(2025, 8, 1))

    add_recurring_members(home.owner, series.pk, [before.pk])
    set_recurring_series_note(home.owner, series.pk, NOTE)
    late = home.charge(lent, date(2025, 9, 1))
    add_recurring_members(home.owner, series.pk, [after.pk, late.pk])

    assert (_notes([before, after]), _notes([late])) == ({""}, {NOTE})


def test_a_note_stored_before_the_upgrade(home):
    series, _rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    RecurringSeries.objects.filter(pk=series.pk).update(note_household=None)
    before = _by_hand(home, series)

    set_recurring_series_note(home.owner, series.pk, NOTE)

    assert (_notes(before), _notes(_by_refresh(home, series))) == ({""}, {NOTE})


every_kind_of_join = pytest.mark.parametrize("join", [_by_refresh, _by_hand], ids=["join1", "join3"])


@every_kind_of_join
@pytest.mark.parametrize("still_held", [True, False], ids=["held", "gone"])
def test_a_lone_members_note_saved_on_a_mixed_bill(lone_home, still_held, join):
    series, private = _mixed_bill(lone_home)
    set_recurring_series_note(lone_home.owner, series.pk, NOTE)
    if not still_held:
        mark_untracked_transfer(lone_home.owner, private.pk)

    rows = join(lone_home, series)

    assert _notes(rows) == {""}
    member = make_person("new member")
    Membership.objects.create(person=member, household=lone_home.joint.household)
    response = signed_in(member).get(reverse("transaction-edit", args=[rows[0].pk]))
    assert response.status_code == 200
    assert NOTE not in response.content.decode()


@every_kind_of_join
def test_a_lone_members_note_saved_on_a_joint_bill(lone_home, join):
    series, _rows = lone_home.bill(lone_home.joint)
    set_recurring_series_note(lone_home.owner, series.pk, NOTE)

    assert _notes(join(lone_home, series)) == {NOTE}


def test_a_lone_members_own_charges_keep_getting_the_note(lone_home):
    series, _private = _mixed_bill(lone_home)
    set_recurring_series_note(lone_home.owner, series.pk, NOTE)
    own = lone_home.charge(lone_home.card, date(2025, 7, 1))

    add_recurring_members(lone_home.owner, series.pk, [own.pk])

    assert _notes([own]) == {NOTE}


@every_join
def test_a_note_saved_while_the_bill_still_holds_a_charge_that_does_not_count(home, join):
    series, private = _mixed_bill(home)
    mark_untracked_transfer(home.owner, private.pk)
    set_recurring_series_note(home.owner, series.pk, NOTE)

    assert _notes(join(home, series)) == {""}


def _save_on_page(home, series, note=NOTE):
    url = reverse("recurring-note", args=[series.pk])
    return signed_in(home.owner).post(url, {"action": "save", "note": note}, follow=True).content.decode()


def _note_page(home, series):
    return signed_in(home.owner).get(reverse("recurring-note", args=[series.pk])).content.decode()


def test_the_note_page_names_no_other_member_to_a_lone_member(lone_home):
    series, private = _mixed_bill(lone_home)
    mixed = _save_on_page(lone_home, series)
    mark_untracked_transfer(lone_home.owner, private.pk)
    refresh_recurring_series(lone_home.owner)
    joint = _note_page(lone_home, series)

    assert "3 charges are left out" in mixed
    assert "Save the note again" not in mixed
    assert "3 charges are left out" in joint
    assert "Save the note again" in joint
    assert "another household member" not in mixed + joint


def test_the_note_page_asks_for_a_save_when_every_charge_has_the_note(home):
    series, _rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)
    RecurringSeries.objects.filter(pk=series.pk).update(note_household=None)

    before, after = _note_page(home, series), _save_on_page(home, series)

    assert "Save the note again" in before
    assert "left out" not in before.split("data-note-left-out")[-1].split("</p>")[0]
    assert "Save the note again" not in after


RULE = (
    "New charges on private accounts get the note on their own. New charges on joint accounts get it only if the "
    "note was saved on a bill with every charge on a joint account, and everyone who can see the new charge can "
    "also see the bill."
)


def _what_the_page_says(page):
    """The section's first paragraph, which holds the rule, and the whole page's text."""
    text = " ".join(page.split())
    return text.split("data-auto-note-existing")[1].split("<p ")[1].split("</p>")[0], text


def _join_by_hand(home, series, *accounts):
    """New charges on `accounts` that join the bill in one step, and the note each then has."""
    charges = [home.charge(account, date(2025, 9, day)) for day, account in enumerate(accounts, 1)]
    add_recurring_members(home.owner, series.pk, [charge.pk for charge in charges])
    return [_notes([charge]).pop() for charge in charges]


def test_the_note_page_says_the_same_rule_for_every_bill(home):
    bills = {
        "joint": home.bill(home.joint, "Synthetic Gym")[0],
        "private": home.bill(home.card, "Synthetic Pool")[0],
        "mixed": home.bill(home.joint, "Synthetic Club")[0],
    }
    add_recurring_members(home.owner, bills["mixed"].pk, [home.charge(home.card).pk])

    pages = {name: _what_the_page_says(_save_on_page(home, series)) for name, series in bills.items()}

    assert len({rule for rule, _text in pages.values()}) == 1
    for _rule, text in pages.values():
        assert RULE in text
        assert "Note saved.</" in text.replace(" </", "</")
        assert "will get it" not in text
        assert "left out too" not in text
    assert [name for name, (_rule, text) in pages.items() if "3 charges are left out" in text] == ["mixed"]
    assert _join_by_hand(home, bills["joint"], home.joint) == [NOTE]
    assert _join_by_hand(home, bills["private"], home.joint) == [""]


@pytest.mark.parametrize("refreshed", [True, False], ids=["refreshed", "not-refreshed"])
def test_the_note_page_after_a_private_charge_stops_counting(home, refreshed):
    series, _rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    private = home.charge(home.card)
    add_recurring_members(home.owner, series.pk, [private.pk])
    mark_untracked_transfer(home.owner, private.pk)
    if refreshed:
        refresh_recurring_series(home.owner)

    _rule, text = _what_the_page_says(_note_page(home, series))
    late = _by_refresh(home, series)

    assert RULE in text
    assert "joint accounts do not" not in text
    assert "left out too" not in text
    assert _notes(late) == {NOTE}


def test_a_private_and_a_joint_charge_that_join_a_joint_bill_in_one_step(home):
    series, _rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)

    assert _join_by_hand(home, series, home.card, home.joint) == [NOTE, ""]


def test_a_lone_members_joint_charge_joins_after_a_private_one(lone_home):
    series, _rows = lone_home.bill(lone_home.joint)
    set_recurring_series_note(lone_home.owner, series.pk, NOTE)
    _join_by_hand(lone_home, series, lone_home.card)

    assert _join_by_hand(lone_home, series, lone_home.joint) == [NOTE]
