"""Which readers see a bill's name in a charge's history, and which charges a bill's note is copied to (#684).

A history line that a recurring bill added names the bill to its owner and to
every reader who can see the bill; for anyone else it says "(recurring bill)".
That is decided when the history is read. A bill's note is copied to a charge
only when everyone who can see the charge can see the bill.
"""

from datetime import date

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from finance.auto_notes import NOTE_PREVIEW_CHANGED, append_note_lines, preview_token
from finance.export import collect_export_tables
from finance.models import Account, RecurringSeries, RecurringSeriesMember, Transaction, TransactionCorrectionHistory
from finance.recurring_services import (
    add_recurring_members,
    apply_recurring_note_to_existing,
    confirm_recurring_series,
    create_manual_series,
    merge_recurring_series,
    note_version,
    recurring_note_preview,
    refresh_recurring_series,
    remove_recurring_member,
    set_recurring_series_note,
)
from tests.test_alerts import signed_in
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

BILL = "Synthetic Gym"
SHOP = "Synthetic Shop"
NOTE = "Family plan"
NAMED = f"{NOTE} (recurring: {BILL})"
UNNAMED = f"{NOTE} (recurring bill)"
JOINS = ("by hand", "by detection", "by merge", "on request")


class Home:
    """Two members, the owner's own card and the household's joint account."""

    def __init__(self):
        self.owner, self.other = make_person("owner"), make_person("other")
        household = make_household(self.owner, self.other)
        self.card = make_account(self.owner, name="Synthetic Card")
        self.joint = make_account(
            self.other, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household
        )

    def bill(self, account, description=BILL):
        rows = add_monthly_charges(self.owner, account, description=description)
        refresh_recurring_series(self.owner)
        series = RecurringSeries.objects.get(display_name=description)
        confirm_recurring_series(self.owner, series.pk)
        return RecurringSeries.objects.get(pk=series.pk), rows

    def join(self, series, account, how):
        """A charge in `account` joins `series`, one of the ways a charge gets its note."""
        if how == "on request":
            charge = self.charge(account)
            add_recurring_members(self.owner, series.pk, [charge.pk])
            set_recurring_series_note(self.owner, series.pk, NOTE)
            apply_note(self.owner, series)
        else:
            set_recurring_series_note(self.owner, series.pk, NOTE)
            if how == "by detection":
                (charge,) = add_monthly_charges(
                    self.owner, account, count=1, start=date(2026, 4, 15), description=BILL
                )
                refresh_recurring_series(self.owner)
            elif how == "by merge":
                source, rows = self.bill(account, "Synthetic Pool")
                charge = rows[0]
                merge_recurring_series(self.owner, source.pk, series.pk)
            else:
                charge = self.charge(account)
                add_recurring_members(self.owner, series.pk, [charge.pk])
        assert RecurringSeriesMember.objects.filter(series=series, transaction=charge).exists()
        charge.refresh_from_db()
        return charge

    def charge(self, account, day=date(2025, 6, 1), description=SHOP):
        return make_transaction(
            self.owner, account, transaction_date=day, amount_minor=-777, description=description
        )


@pytest.fixture
def home():
    return Home()


def apply_note(owner, series):
    shown, rows = recurring_note_preview(owner, series.pk)
    if rows:
        apply_recurring_note_to_existing(
            owner, series.pk, previewed_version=note_version(shown), expected_token=preview_token(rows)
        )


def history_page(reader, charge):
    response = signed_in(reader).get(reverse("transaction-edit", args=[charge.pk]))
    assert response.status_code == 200
    page = response.content.decode()
    return page.split("Correction history</h2>")[1] if "Correction history</h2>" in page else ""


def add_line(home, series, charge):
    """A history row that a recurring bill added."""
    append_note_lines(home.owner, [(charge, NOTE, f" (recurring: {series.display_name})")])
    charge.refresh_from_db()


# --- Which charges get the note ---------------------------------------------------------


@pytest.mark.parametrize("how", JOINS)
def test_a_personal_bills_note_is_not_copied_to_a_joint_charge(home, how):
    series, _rows = home.bill(home.card)

    charge = home.join(series, home.joint, how)

    assert charge.note == ""
    assert history_page(home.other, charge) == ""
    series.refresh_from_db()
    assert series.note == NOTE


@pytest.mark.parametrize("how", JOINS)
def test_a_personal_bills_note_is_copied_to_a_personal_charge(home, how):
    series, _rows = home.bill(home.card)

    charge = home.join(series, home.card, how)

    assert charge.note == NOTE
    assert NAMED in history_page(home.owner, charge)


@pytest.mark.parametrize("how", JOINS)
def test_a_household_bill_copies_its_note_and_names_itself_to_both_members(home, how):
    series, _rows = home.bill(home.joint)

    charge = home.join(series, home.joint, how)

    assert charge.note == NOTE
    assert NAMED in history_page(home.owner, charge)
    assert NAMED in history_page(home.other, charge)


def test_a_charge_that_makes_a_household_bill_personal_gets_the_note(home):
    series, _rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    own, joint = home.charge(home.card), home.charge(home.joint, date(2025, 7, 1))

    add_recurring_members(home.owner, series.pk, [own.pk, joint.pk])

    own.refresh_from_db()
    joint.refresh_from_db()
    assert (own.note, joint.note) == (NOTE, "")


def test_a_member_without_a_household_gets_the_note_on_every_charge():
    owner = make_person("owner")
    card = make_account(owner)
    rows = add_monthly_charges(owner, card, description=BILL)
    refresh_recurring_series(owner)
    series = RecurringSeries.objects.get()
    confirm_recurring_series(owner, series.pk)
    set_recurring_series_note(owner, series.pk, NOTE)

    apply_note(owner, series)

    assert set(Transaction.objects.filter(pk__in=[row.pk for row in rows]).values_list("note", flat=True)) == {NOTE}


def test_the_note_page_says_how_many_charges_are_left_out(home):
    series, rows = home.bill(home.card)
    joint = [home.charge(home.joint, date(2025, month, 1)) for month in (6, 7)]
    add_recurring_members(home.owner, series.pk, [row.pk for row in joint])
    client = signed_in(home.owner)
    url = reverse("recurring-note", args=[series.pk])
    client.post(url, {"action": "save", "note": NOTE})

    page = client.get(url).content.decode()
    assert f"Add the note to existing transactions ({len(rows)})" in page
    assert "2 charges are left out" in page

    series.refresh_from_db()
    page = client.post(
        url, {"action": "apply", "note_version": note_version(series), "preview_token": preview_token(rows)}, follow=True
    ).content.decode()
    assert f"Added the note to {len(rows)} transactions." in page
    assert "2 charges are left out" in page
    assert {row.note for row in Transaction.objects.filter(pk__in=[row.pk for row in joint])} == {""}


def test_the_note_page_of_a_household_bill_leaves_no_charge_out(home):
    series, rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)

    page = signed_in(home.owner).get(reverse("recurring-note", args=[series.pk])).content.decode()

    assert f"Add the note to existing transactions ({len(rows)})" in page
    assert "left out:" not in page


def test_a_bill_that_turns_personal_after_the_preview_needs_a_fresh_preview(home):
    series, rows = home.bill(home.joint)
    own = home.charge(home.card)
    series = set_recurring_series_note(home.owner, series.pk, NOTE)
    _series, previewed = recurring_note_preview(home.owner, series.pk)
    assert len(previewed) == len(rows)
    add_recurring_members(home.owner, series.pk, [own.pk])

    with pytest.raises(ValidationError, match=NOTE_PREVIEW_CHANGED):
        apply_recurring_note_to_existing(
            home.owner, series.pk, previewed_version=note_version(series), expected_token=preview_token(previewed)
        )


# --- Who sees the bill's name -----------------------------------------------------------


@pytest.mark.parametrize("typed", (False, True), ids=("named from charges", "typed name"))
def test_the_history_names_a_bill_only_to_readers_who_can_see_it(home, typed):
    if typed:
        rows = add_monthly_charges(home.owner, home.joint, description=SHOP)
        series = create_manual_series(home.owner, BILL, "monthly", [row.pk for row in rows])
    else:
        series, rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)
    assert NAMED in history_page(home.other, rows[0])

    own = home.charge(home.card)
    add_recurring_members(home.owner, series.pk, [own.pk])

    assert UNNAMED in history_page(home.other, rows[0])
    assert BILL not in history_page(home.other, rows[0])
    assert NAMED in history_page(home.owner, rows[0])

    remove_recurring_member(home.owner, series.pk, own.pk)
    assert NAMED in history_page(home.other, rows[0])


def test_each_reader_of_one_entry_gets_the_wording_for_them(home):
    series, rows = home.bill(home.card)
    charge = home.charge(home.joint)
    add_recurring_members(home.owner, series.pk, [charge.pk])
    add_line(home, series, charge)

    assert UNNAMED in history_page(home.other, charge)
    assert BILL not in history_page(home.other, charge)
    assert NAMED in history_page(home.owner, charge)


def test_a_reader_who_can_see_the_bill_sees_the_name_it_has_now(home):
    series, rows = home.bill(home.card)
    charge = home.charge(home.joint)
    add_recurring_members(home.owner, series.pk, [charge.pk])
    add_line(home, series, charge)
    for row in rows:
        remove_recurring_member(home.owner, series.pk, row.pk)
    series.refresh_from_db()
    assert series.display_name == SHOP

    page = history_page(home.other, charge)
    assert f"{NOTE} (recurring: {SHOP})" in page
    assert BILL not in page
    assert NAMED in history_page(home.owner, charge)


def test_a_charge_taken_off_a_household_bill_still_names_it(home):
    series, rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)

    remove_recurring_member(home.owner, series.pk, rows[0].pk)

    assert NAMED in history_page(home.other, rows[0])


def test_a_charge_on_no_bill_is_not_named_after_two_bills_of_one_name(home):
    series, rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)
    remove_recurring_member(home.owner, series.pk, rows[0].pk)
    own = [home.charge(home.card, date(2025, month, 1)) for month in (6, 7)]
    create_manual_series(home.owner, BILL, "monthly", [row.pk for row in own])

    assert UNNAMED in history_page(home.other, rows[0])
    assert NAMED in history_page(home.owner, rows[0])


def test_a_deleted_bill_is_named_only_to_the_member_who_had_it(home):
    series, rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)
    RecurringSeries.objects.all().delete()

    assert UNNAMED in history_page(home.other, rows[0])
    assert NAMED in history_page(home.owner, rows[0])


def test_the_ending_a_chat_card_adds_is_kept(home):
    series, _rows = home.bill(home.card)
    charge = home.charge(home.joint)
    add_recurring_members(home.owner, series.pk, [charge.pk])
    add_line(home, series, charge)
    entry = TransactionCorrectionHistory.objects.get(transaction=charge)
    entry.new_description += " (via chat suggestion)"
    entry.save()

    assert f"{UNNAMED} (via chat suggestion)" in history_page(home.other, charge)
    assert f"{NAMED} (via chat suggestion)" in history_page(home.owner, charge)


@pytest.mark.parametrize("previous,new,shown", (
    ("", "Plan (recurring: Gym)", "Plan (recurring bill)"),
    ("Old", "Old\nPlan (recurring: Gym (North))", "Old\nPlan (recurring bill)"),
    ("Old", "Old\nPlan (recurring: Gym (recurring: North))", "Old\nPlan (recurring bill)"),
    ("Kept (recurring: Old)", "Kept (recurring: Old)\nPlan (recurring: Gym)", "Kept (recurring: Old)\nPlan (recurring bill)"),
    ("Old", "Old\nPlan (rule: gym)", "Old\nPlan (rule: gym)"),
    ("Old", "Plan (recurring: monthly)", "Plan (recurring: monthly)"),
    ("", "Plan (recurring: monthly) until May", "Plan (recurring: monthly) until May"),
))
def test_only_the_line_a_bill_added_is_reworded(previous, new, shown):
    entry = TransactionCorrectionHistory(
        field_name=TransactionCorrectionHistory.Field.NOTE, previous_description=previous, new_description=new
    )
    assert entry.new_display == shown


def test_an_entry_read_without_a_reader_does_not_name_the_bill(home):
    series, rows = home.bill(home.card)
    rows[0].note = "First month free"
    add_line(home, series, rows[0])

    entry = TransactionCorrectionHistory.objects.get(transaction=rows[0])

    assert entry.previous_display == "First month free"
    assert entry.new_display == f"First month free\n{UNNAMED}"


def test_the_export_of_a_joint_charge_has_no_personal_bill_name(home):
    series, _rows = home.bill(home.card)
    charge = home.charge(home.joint)
    add_recurring_members(home.owner, series.pk, [charge.pk])
    add_line(home, series, charge)

    def cells(reader):
        return [str(value) for rows in collect_export_tables(reader).values() for row in rows for value in row.values()]

    assert any(SHOP in cell for cell in cells(home.other))
    assert not any(BILL in cell for cell in cells(home.other))
    assert any(BILL in cell for cell in cells(home.owner))
