"""Which readers see a bill's name in a charge's history, and which charges a bill's note is copied to (#684).

A history line that a recurring bill added names the bill to its owner and to
every reader who can see the bill; for anyone else it says "(recurring bill)".
That is decided when the history is read. A line that a categorization rule
added keeps its own text and "(rule: ...)" source. A bill's note is copied to a charge
only when everyone who can see the charge can see the bill.
"""

from datetime import date

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from finance.auto_notes import (
    NOTE_PREVIEW_CHANGED,
    append_note_lines,
    name_recurring_sources,
    preview_token,
    rule_source,
)
from finance.bulk_edit_services import undo_bulk_edit
from finance.export import collect_export_tables
from finance.lifecycle_services import share_account
from finance.models import (
    Account,
    CategoryRule,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
    TransactionCorrectionHistory,
)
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
from finance.rule_services import (
    apply_enabled_rules_to_transactions,
    apply_rule,
    preview_rule,
)
from tests.test_alerts import signed_in
from tests.test_auto_notes import _rule
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

BILL = "Synthetic Gym"
SHOP = "Synthetic Shop"
NOTE = "Family plan"
NAMED = f"{NOTE} (recurring: {BILL})"
UNNAMED = f"{NOTE} (recurring bill)"
SPLIT = "Split (recurring: monthly) with Sam"
RULE_LIKE = f"{BILL} (rule: Q3"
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
    # Only the list: the rest of the page holds random tokens.
    return page.split("Correction history</h2>")[1].split("</ol>")[0] if "Correction history</h2>" in page else ""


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


# --- A bill's own note that reads like a source -----------------------------------------

OWN_NOTES = (SPLIT, "Plan (recurring: monthly)", "Plan (rule: x) y", "Plan (rule: x) (recurring: y) z")


def shared_line(home, note, name=BILL):
    """A joint bill's line on its first charge."""
    series, rows = home.bill(home.joint)
    RecurringSeries.objects.filter(pk=series.pk).update(display_name=name)
    set_recurring_series_note(home.owner, series.pk, note)
    apply_note(home.owner, series)
    return RecurringSeries.objects.filter(pk=series.pk), rows[0]


@pytest.mark.parametrize("on_bill", (True, False), ids=("on the bill", "taken off the bill"))
@pytest.mark.parametrize("name", (BILL, f"{BILL} (recurring: North", f"{BILL} (rule: Q3"))
@pytest.mark.parametrize("note", OWN_NOTES)
def test_a_shared_bills_own_note_text_is_kept(home, note, name, on_bill):
    bill, charge = shared_line(home, note, name)
    if not on_bill:
        RecurringSeriesMember.objects.filter(transaction=charge).delete()

    for reader in (home.owner, home.other):
        assert f"{note} (recurring: {name})</li>" in history_page(reader, charge)


@pytest.mark.parametrize("note", OWN_NOTES)
def test_a_renamed_shared_bills_new_name_follows_its_own_note_text(home, note):
    bill, charge = shared_line(home, note)
    bill.update(display_name="Synthetic Pool")

    assert f"{note} (recurring: Synthetic Pool)</li>" in history_page(home.other, charge)
    assert f"{note} (recurring: {BILL})</li>" in history_page(home.owner, charge)


@pytest.mark.parametrize("note", OWN_NOTES)
@pytest.mark.parametrize("since", ("hidden", "deleted", "renamed and given another note"))
def test_a_note_that_reads_like_a_source_is_cut_at_the_first_one_when_no_bill_fits(home, note, since):
    bill, charge = shared_line(home, note)
    if since == "hidden":
        add_recurring_members(home.owner, bill.get().pk, [home.charge(home.card).pk])
        bill.update(display_name=BILL)
    elif since == "deleted":
        bill.delete()
    else:
        bill.update(display_name="Synthetic Pool", note="Another note")

    page = history_page(home.other, charge)
    # Only a line that can be read in one way takes the new name without the bill's note.
    assert f"{note.split(' (recurring: ')[0]} (recurring bill)</li>" in page
    assert BILL not in page
    assert "Synthetic Pool" not in page


@pytest.mark.parametrize("on_bill", (True, False), ids=("on a shared bill", "on no bill"))
@pytest.mark.parametrize("since", ("unchanged", "renamed", "deleted"))
def test_a_bill_whose_name_ends_like_a_shared_bills_stays_unnamed(home, since, on_bill):
    hidden, _rows = home.bill(home.card)
    shared, _rows = home.bill(home.joint, "Synthetic Pool")
    charge = home.charge(home.joint)
    if on_bill:
        add_recurring_members(home.owner, shared.pk, [charge.pk])
    RecurringSeries.objects.filter(pk=shared.pk).update(display_name="Synthetic Pool", note="Pool note")
    bill = RecurringSeries.objects.filter(pk=hidden.pk)
    bill.update(display_name=f"{BILL} (recurring: Synthetic Pool")
    add_line(home, bill.get(), charge)
    if since == "renamed":
        bill.update(display_name="Synthetic Shop")
    elif since == "deleted":
        bill.delete()

    assert BILL not in history_page(home.other, charge)


@pytest.mark.parametrize("note", (NOTE, *OWN_NOTES))
def test_a_shared_bill_is_named_beside_a_personal_one_of_the_same_name(home, note):
    _bill, charge = shared_line(home, note)
    own = [home.charge(home.card, date(2025, month, 1)) for month in (6, 7)]
    create_manual_series(home.owner, BILL, "monthly", [row.pk for row in own])

    assert f"{note} (recurring: {BILL})</li>" in history_page(home.other, charge)


@pytest.mark.parametrize("renamed", (False, True), ids=("name kept", "renamed"))
@pytest.mark.parametrize("status", ("confirmed", "suggested", "dismissed"))
@pytest.mark.parametrize("same_name", (True, False), ids=("same name", "longer name"))
@pytest.mark.parametrize("note", (OWN_NOTES[0], OWN_NOTES[3]))
def test_a_shared_bills_line_reads_the_same_beside_a_personal_bill(home, note, same_name, status, renamed):
    shared, charge = shared_line(home, note)
    own = [home.charge(home.card, date(2025, month, 1)) for month in (6, 7)]
    personal = create_manual_series(home.owner, "Synthetic Own", "monthly", [row.pk for row in own])
    longer = f"{note} (recurring: {BILL}".split(" (recurring: ", 1)[1]
    RecurringSeries.objects.filter(pk=personal.pk).update(display_name=BILL if same_name else longer, status=status)
    if renamed:
        shared.update(display_name="Synthetic Pool")

    name = "Synthetic Pool" if renamed else BILL
    assert f"{note} (recurring: {name})</li>" in history_page(home.other, charge)


# --- Lines a categorization rule added --------------------------------------------------


def store_rule_line(actor, rule, charges):
    """The rule's line on `charges`, as a charge has it whose account was shared after the rule ran."""
    append_note_lines(actor, [(charge, rule.note, rule_source(rule)) for charge in charges])


def add_rule_line(home, contains=SHOP, note=SPLIT, **kwargs):
    """The owner's rule, its line on the charges it matches."""
    rule = _rule(home.owner, home.joint.household, contains=contains, note=note, **kwargs)
    _rule_row, matches = preview_rule(home.owner, rule.pk)
    assert matches
    store_rule_line(home.owner, rule, matches)
    return rule


def rule_like_line(home):
    """A joint charge with a line from the owner's personal bill, whose name reads like a rule's source."""
    series, _rows = home.bill(home.card)
    RecurringSeries.objects.filter(pk=series.pk).update(display_name=RULE_LIKE)
    series.refresh_from_db()
    charge = home.charge(home.joint)
    add_line(home, series, charge)
    return series, charge


@pytest.mark.parametrize("owner_kind", ("personal", "household"))
@pytest.mark.parametrize("on_bill", (False, True), ids=("on no bill", "on a shared bill"))
def test_a_rules_line_keeps_its_text_and_source(home, on_bill, owner_kind):
    charge = home.bill(home.joint)[1][0] if on_bill else home.charge(home.joint)
    contains = BILL if on_bill else SHOP
    add_rule_line(home, contains, owner_kind=owner_kind)

    for reader in (home.other, home.owner):
        assert f"{SPLIT} (rule: {contains})" in history_page(reader, charge)


def test_a_rules_line_on_a_charge_another_member_imported_keeps_its_source(home):
    rule = _rule(home.owner, home.joint.household, contains=SHOP, note=SPLIT)
    apply_rule(home.owner, rule.pk)
    charge = home.charge(home.joint)

    apply_enabled_rules_to_transactions(home.other, [charge])
    store_rule_line(home.other, rule, [charge])

    for reader in (home.other, home.owner):
        assert f"{SPLIT} (rule: {SHOP})" in history_page(reader, charge)


def test_a_rules_line_a_chat_card_added_keeps_both_endings(home):
    charge = home.charge(home.joint)
    add_rule_line(home)
    entry = TransactionCorrectionHistory.objects.get(transaction=charge)
    entry.new_description += " (via chat suggestion)"
    entry.save()

    assert f"{SPLIT} (rule: {SHOP}) (via chat suggestion)" in history_page(home.other, charge)


@pytest.mark.parametrize("rule_first", (True, False))
def test_a_rules_line_and_a_bills_line_on_one_charge_each_keep_their_source(home, rule_first):
    series, rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    if rule_first:
        add_rule_line(home, BILL)
        apply_note(home.owner, series)
    else:
        apply_note(home.owner, series)
        add_rule_line(home, BILL)

    page = history_page(home.other, rows[0])
    assert NAMED in page
    assert f"{SPLIT} (rule: {BILL})" in page

    add_recurring_members(home.owner, series.pk, [home.charge(home.card).pk])
    page = history_page(home.other, rows[0])
    assert UNNAMED in page
    assert NAMED not in page
    assert f"{SPLIT} (rule: {BILL})" in page


@pytest.mark.parametrize("since", ("edited", "deleted"))
@pytest.mark.parametrize("on_bill", (False, True), ids=("on no bill", "on a shared bill"))
def test_a_line_whose_rule_changed_since_names_no_bill(home, on_bill, since):
    charge = home.bill(home.joint)[1][0] if on_bill else home.charge(home.joint)
    contains = BILL if on_bill else SHOP
    rule = add_rule_line(home, contains)
    if since == "edited":
        _rule(home.owner, home.joint.household, rule_id=rule.pk, contains=contains, note="Another note")
    else:
        rule.delete()

    page = history_page(home.other, charge)
    assert "Split (recurring bill)" in page
    assert "(recurring: " not in page
    assert f"{SPLIT} (rule: {contains})" in history_page(home.owner, charge)


# --- A bill whose name reads like a rule's source ---------------------------------------


@pytest.mark.parametrize("fitting_rule", (False, True), ids=("no rule", "a rule with the same text"))
@pytest.mark.parametrize("since", ("unchanged", "renamed", "deleted"))
def test_a_bill_named_like_a_rule_stays_unnamed_to_other_readers(home, since, fitting_rule):
    if fitting_rule:
        _rule(home.owner, home.joint.household, contains="Q3", note=f"{NOTE} (recurring: {BILL}")
    series, charge = rule_like_line(home)
    if since == "renamed":
        RecurringSeries.objects.filter(pk=series.pk).update(display_name="Synthetic Pool")
    elif since == "deleted":
        series.delete()

    page = history_page(home.other, charge)
    assert UNNAMED in page
    assert BILL not in page
    assert "Q3" not in page
    assert f"{NOTE} (recurring: {RULE_LIKE})" in history_page(home.owner, charge)


def test_a_bill_named_like_a_rule_stays_unnamed_when_the_charges_note_is_edited(home):
    _rule(home.owner, home.joint.household, contains="Q3", note=f"{NOTE} (recurring: {BILL}")
    _series, charge = rule_like_line(home)
    Transaction.objects.filter(pk=charge.pk).update(note="")

    assert UNNAMED in history_page(home.other, charge)
    assert BILL not in history_page(home.other, charge)


@pytest.mark.parametrize("name", (f"{BILL} (via chat suggestion", f"{BILL} (North) (via chat suggestion"))
def test_a_bill_named_like_a_chat_ending_follows_the_rule_for_every_name(home, name):
    series, rows = home.bill(home.joint)
    RecurringSeries.objects.filter(pk=series.pk).update(display_name=name)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)
    recorded = f"{NOTE} (recurring: {name})"
    for reader in (home.owner, home.other):
        assert f"{recorded}</li>" in history_page(reader, rows[0])

    add_recurring_members(home.owner, series.pk, [home.charge(home.card).pk])
    RecurringSeries.objects.filter(pk=series.pk).update(display_name=name)

    page = history_page(home.other, rows[0])
    assert UNNAMED in page
    assert BILL not in page
    assert f"{recorded}</li>" in history_page(home.owner, rows[0])


def test_a_line_two_bills_fit_is_unnamed_when_the_reader_can_see_only_one(home):
    name = f"{BILL} (North) (via chat suggestion"
    series, _rows = home.bill(home.card)
    shared, _rows = home.bill(home.joint, "Synthetic Pool")
    RecurringSeries.objects.filter(pk=series.pk).update(display_name=name)
    RecurringSeries.objects.filter(pk=shared.pk).update(display_name=f"{BILL} (North")
    series.refresh_from_db()
    charge = home.charge(home.joint)
    add_line(home, series, charge)

    assert UNNAMED in history_page(home.other, charge)
    assert BILL not in history_page(home.other, charge)


@pytest.mark.parametrize("since", ("renamed", "note edited"))
def test_a_bill_named_like_a_rule_and_a_chat_ending_stays_unnamed(home, since):
    name = f"{BILL} (rule: Q3) (via chat suggestion"
    _rule(home.owner, home.joint.household, contains="Q3", note=f"{NOTE} (recurring: {BILL}")
    series, _rows = home.bill(home.card)
    bill = RecurringSeries.objects.filter(pk=series.pk)
    bill.update(display_name=name)
    charge = home.charge(home.joint)
    add_line(home, bill.get(), charge)
    if since == "renamed":
        bill.update(display_name="Synthetic Pool")
    else:
        Transaction.objects.filter(pk=charge.pk).update(note="")

    page = history_page(home.other, charge)
    assert UNNAMED in page
    assert BILL not in page
    assert "Q3" not in page


# --- A rule whose matched text reads like a bill's source --------------------------------


@pytest.mark.parametrize("author", ("owner", "other"))
def test_a_merged_bills_line_stays_unnamed_beside_a_rule_with_the_same_text(home, author):
    _rule(getattr(home, author), home.joint.household, contains=f"Q3 (recurring: {BILL}", note=NOTE)
    lent = make_account(home.owner, name="Synthetic Lent")
    rows = [home.charge(account, date(2025, month, 1)) for month, account in enumerate((lent, home.card, home.card), 1)]
    series = create_manual_series(home.owner, BILL, "monthly", [row.pk for row in rows])
    series = set_recurring_series_note(home.owner, series.pk, f"{NOTE} (rule: Q3")
    _series, preview = recurring_note_preview(home.owner, series.pk)
    _changed, undo = apply_recurring_note_to_existing(
        home.owner, series.pk, previewed_version=note_version(series), expected_token=preview_token(preview)
    )
    undo_bulk_edit(home.owner, undo.pk)
    target, _rows = home.bill(home.card, "Synthetic Pool")
    share_account(home.owner, lent.pk, "lent")
    merge_recurring_series(home.owner, series.pk, target.pk)

    page = history_page(home.other, rows[0])
    assert f"{NOTE} (rule: Q3 (recurring bill)" in page
    assert BILL not in page


@pytest.mark.parametrize("added", (".", " "))
def test_a_renamed_bills_line_stays_unnamed_when_its_note_gets_one_more_character(home, added):
    _rule(home.owner, home.joint.household, contains=f"Q3 (recurring: {BILL}", note=NOTE)
    series, _rows = home.bill(home.card)
    charge = home.charge(home.joint)
    line = f"{NOTE} (rule: Q3"
    append_note_lines(home.owner, [(charge, line, f" (recurring: {BILL})")])
    RecurringSeries.objects.filter(pk=series.pk).update(display_name="Synthetic Pool")
    Transaction.objects.filter(pk=charge.pk).update(note=line + added)

    page = history_page(home.other, charge)
    assert f"{line} (recurring bill)" in page
    assert BILL not in page


@pytest.mark.parametrize("owner_kind", ("personal", "household"))
@pytest.mark.parametrize("bill", ("none", "confirmed", "dismissed", "renamed", "deleted"))
def test_a_rules_line_reads_the_same_whatever_bills_the_other_member_has(home, bill, owner_kind):
    contains = f"pay (recurring: {BILL}"
    rule = _rule(home.other, home.joint.household, contains=contains, note=NOTE, owner_kind=owner_kind)
    apply_rule(home.other, rule.pk)
    if bill != "none":
        series, _rows = home.bill(home.card)
        found = RecurringSeries.objects.filter(pk=series.pk)
        if bill == "dismissed":
            found.update(status=RecurringSeries.Status.DISMISSED)
        elif bill == "renamed":
            found.update(display_name="Synthetic Pool")
        elif bill == "deleted":
            found.delete()
    charge = home.charge(home.joint, description=f"Synthetic {contains}")

    apply_enabled_rules_to_transactions(home.owner, [charge])
    charge.refresh_from_db()
    store_rule_line(home.owner, rule, [charge])

    assert f"{NOTE} (rule: pay (recurring bill)</li>" in history_page(home.other, charge)


def test_a_rules_line_on_a_shared_bills_charge_is_not_credited_to_that_bill(home):
    contains = f"{BILL} (recurring: monthly"
    charge = home.charge(home.joint, description=f"{contains})")
    series, _rows = home.bill(home.joint)
    add_recurring_members(home.owner, series.pk, [charge.pk])
    add_rule_line(home, contains, note=NOTE)

    page = history_page(home.other, charge)
    assert f"{NOTE} (rule: {BILL} (recurring bill)" in page
    assert "(recurring: " not in page


@pytest.mark.parametrize("at_the_same_time", (False, True))
def test_a_rule_written_after_the_entry_does_not_change_its_wording(home, at_the_same_time):
    series, charge = rule_like_line(home)
    series.delete()
    Transaction.objects.filter(pk=charge.pk).update(note="")
    _rule(home.other, home.joint.household, contains="Q3", note=f"{NOTE} (recurring: {BILL}", owner_kind="household")
    if at_the_same_time:
        written = TransactionCorrectionHistory.objects.get(transaction=charge).recorded_at
        CategoryRule.objects.update(updated_at=written)

    assert UNNAMED in history_page(home.other, charge)
    assert BILL not in history_page(home.other, charge)


def test_a_shared_bill_named_like_a_rule_is_named_while_it_has_that_name(home):
    series, rows = home.bill(home.joint)
    RecurringSeries.objects.filter(pk=series.pk).update(display_name=RULE_LIKE)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)
    assert f"{NOTE} (recurring: {RULE_LIKE})" in history_page(home.other, rows[0])

    RecurringSeries.objects.filter(pk=series.pk).update(display_name=BILL)
    assert UNNAMED in history_page(home.other, rows[0])


def test_more_entries_need_no_more_queries(home):
    series, rows = home.bill(home.joint)
    set_recurring_series_note(home.owner, series.pk, NOTE)
    apply_note(home.owner, series)
    rules = [add_rule_line(home, BILL)]

    def read():
        entries = TransactionCorrectionHistory.objects.filter(transaction=rows[0]).select_related("actor")
        with CaptureQueriesContext(connection) as queries:
            shown = [entry.new_display for entry in name_recurring_sources(entries, home.other)]
        return len(queries), shown

    before, _shown = read()
    for number in range(2, 5):
        rules.append(add_rule_line(home, BILL, note=f"{SPLIT} {number}", priority=-number))
    after, shown = read()

    assert sum(" (rule: " in value.rsplit("\n")[-1] for value in shown) == len(rules)
    assert after == before


def test_lines_full_of_sources_keep_the_queries_small(home):
    charge = home.charge(home.joint)
    TransactionCorrectionHistory.objects.bulk_create([
        TransactionCorrectionHistory(
            transaction=charge, actor=home.owner, field_name=TransactionCorrectionHistory.Field.NOTE,
            new_description=f"{number} (recurring: b{marker * 150})",
        )
        for number in range(10) for marker in (" (recurring: b", " (rule: a")
    ])
    entries = list(TransactionCorrectionHistory.objects.filter(transaction=charge).select_related("actor"))

    with CaptureQueriesContext(connection) as queries:
        name_recurring_sources(entries, home.other)

    recorded = sum(len(entry.new_description) for entry in entries)
    assert sum(len(query["sql"]) for query in queries) < 2 * recorded
