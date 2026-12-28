"""Tags and links of a household that the member is not in, away from the edit pages. Synthetic data only."""

from datetime import date
from types import SimpleNamespace

import pytest
from django.urls import reverse

from finance.bulk_edit_services import apply_bulk_edit, undo_bulk_edit
from finance.chat.proposals import _apply_planned_row, _planned_row, card_for
from finance.lifecycle_services import leave_household, share_account
from finance.models import AiProposal, AuditEvent, Category, PlannedItem, SavingsGoal, Tag, Transaction
from finance.note_sources import VIA_CHAT
from finance.tag_services import rename_tag
from tests.page_forms import open_form
from tests.test_chat import harness as harness_fixture  # noqa: F401 - registers the harness fixture
from tests.test_chat_proposals import _propose, _setup
from tests.test_sinking_funds import (
    make_account,
    make_household,
    make_item,
    make_person,
    make_transaction,
    signed_in,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def moved():
    """Ann was in a household with Ben and is now in one with Cat, with whom she shares an account."""
    ann, ben, cat = make_person("ann"), make_person("ben"), make_person("cat")
    former = make_household(ann, ben)
    account = make_account(ann, name="Synthetic Own")
    row = make_transaction(ann, account, on=date(2026, 11, 3), amount_minor=-500)
    old = Tag.objects.create(household=former, name="Synthetic Former Tag")

    def move():
        leave_household(ann.user)
        household = make_household(ann, cat)
        share_account(ann.user, account.pk, "co_owned")
        return Tag.objects.create(household=household, name="Synthetic New Tag")

    return SimpleNamespace(ann=ann, ben=ben, cat=cat, former=former, account=account, row=row, old=old, move=move)


def _edit(person, row, action, *tags):
    return apply_bulk_edit(
        person, matching=Transaction.objects.filter(pk=row.pk), transaction_ids=[row.pk], action=action,
        tag_ids=[tag.pk for tag in tags],
    )[1]


def _tags(row):
    return sorted(row.tags.values_list("name", flat=True))


def _history(person, row):
    """The tag lines of the transaction's page as this member reads them."""
    page = signed_in(person).get(reverse("transaction-edit", args=[row.pk]))
    lines = [(entry.previous_display, entry.new_display) for entry in page.context["correction_history"]
             if entry.field_name == "tags"]
    assert all(new in page.content.decode() for _previous, new in lines)
    return lines


@pytest.mark.parametrize("reader", ["ann", "cat"])
def test_a_bulk_edit_and_its_undo_read_the_same_with_and_without_a_former_tag(moved, reader):
    new = moved.move()
    reader, plain = getattr(moved, reader), make_transaction(
        moved.ann, moved.account, on=date(2026, 11, 4), amount_minor=-500)
    moved.row.tags.add(moved.old)
    lines = []
    for row, former in ((moved.row, [moved.old.name]), (plain, [])):
        undo = _edit(moved.cat, row, "add_tags", new)
        assert _tags(row) == sorted([*former, new.name])
        undo_bulk_edit(moved.cat, undo.pk)
        assert _tags(row) == former
        row.tags.add(new)
        undo = _edit(moved.cat, row, "remove_tags", new)
        assert _tags(row) == former
        undo_bulk_edit(moved.cat, undo.pk)
        assert _tags(row) == sorted([*former, new.name])
        lines.append(_history(reader, row))
    added, removed = ("No tags", new.name), (new.name, "No tags")
    assert lines == [[added, removed, removed, added]] * 2


def test_a_tag_line_is_read_by_the_household_it_was_written_in(moved):
    _edit(moved.ann, moved.row, "add_tags", moved.old)
    line = ("No tags", moved.old.name)
    assert _history(moved.ann, moved.row) == [line]
    new = moved.move()
    _edit(moved.ann, moved.row, "add_tags", new)
    assert _tags(moved.row) == [moved.old.name, new.name]
    for reader in (moved.ann, moved.cat):
        assert _history(reader, moved.row) == [("No tags", new.name)]


def test_a_tag_line_stays_after_a_rename_and_after_its_writer_left(moved):
    account = make_account(moved.ben, name="Synthetic Joint", household=moved.former)
    row = make_transaction(moved.ben, account, on=date(2026, 11, 5), amount_minor=-700)
    _edit(moved.ann, row, "add_tags", moved.old)
    rename_tag(moved.ben.user, moved.old.pk, "Synthetic Renamed Tag")
    leave_household(moved.ann.user)
    assert _history(moved.ben, row) == [("No tags", "Synthetic Former Tag")]


def test_undo_after_the_member_left_takes_back_the_edit_without_a_line(moved):
    kept = Tag.objects.create(household=moved.former, name="Synthetic Kept Tag")
    moved.row.tags.add(kept)
    undo = _edit(moved.ann, moved.row, "add_tags", moved.old)
    leave_household(moved.ann.user)
    undo_bulk_edit(moved.ann, undo.pk)
    assert _tags(moved.row) == [kept.name]
    assert _history(moved.ann, moved.row) == []


def test_tags_added_in_chat_name_only_what_the_member_sees(moved, harness):
    state, client, person, household = _setup(harness)
    account = make_account(person, name="Synthetic Chat", household=household)
    row = make_transaction(person, account, on=date(2026, 11, 6), amount_minor=-900)
    row.tags.add(moved.old)
    _propose(state, person, "propose_add_tags", {"transaction_ids": [row.pk], "tags": ["Synthetic Chat Tag"]})
    assert client.post(reverse("chat-proposal-apply", args=[AiProposal.objects.get().pk])).status_code == 302
    assert _tags(row) == ["Synthetic Chat Tag", moved.old.name]
    assert _history(person, row) == [("No tags", f"Synthetic Chat Tag{VIA_CHAT}")]


def test_chat_edits_a_planned_item_with_and_without_a_former_category_alike(moved):
    category = Category.objects.create(household=moved.former, name="Synthetic Former Category")
    items = [make_item(moved.ann, category=value) for value in (category, None)]
    moved.move()
    rows = [_planned_row(moved.ann, {"action": "edit", "planned_item_id": item.pk, "amount_minor": 777})
            for item in items]
    assert {**rows[0], "id": None} == {**rows[1], "id": None}
    assert rows[0]["error"] is None
    for row in rows:
        _apply_planned_row(moved.ann, None, row)
    assert [PlannedItem.objects.values_list("amount_minor", "category_id").get(pk=item.pk) for item in items] == [
        (777, category.pk), (777, None)]


def test_a_chat_card_that_clears_a_category_still_does_after_the_member_left(moved):
    category = Category.objects.create(household=moved.former, name="Synthetic Former Category")
    item = make_item(moved.ann, category=category)
    row = _planned_row(moved.ann, {"action": "edit", "planned_item_id": item.pk, "category": ""})
    leave_household(moved.ann.user)
    _apply_planned_row(moved.ann, None, row)
    assert PlannedItem.objects.values_list("category_id", flat=True).get(pk=item.pk) is None


def test_a_chat_card_offers_the_edit_with_and_without_a_former_category_alike(moved, harness):
    state, client, person, _household = _setup(harness)
    category = Category.objects.create(household=moved.former, name="Synthetic Former Category")
    cards = []
    for value in (category, None):
        AiProposal.objects.all().delete()
        item = make_item(person, category=value)
        _propose(state, person, "propose_planned_items", {"items": [{"planned_item_id": item.pk, "amount_minor": 777}]})
        proposal = AiProposal.objects.get()
        card = card_for(person, proposal)["item_rows"][0]
        assert card["selectable"] and category.name not in client.get(reverse("chat")).content.decode()
        cards.append({**card, "url": ""})
        client.post(reverse("chat-proposal-apply", args=[proposal.pk]), {"item_selection": "1", "item": ["0"]})
        assert PlannedItem.objects.values_list("amount_minor", "category").get(pk=item.pk) == (777, value and value.pk)
    assert cards[0] == cards[1]


def _moved_fields(client, url, has, target_id, **changes):
    assert open_form(client, url, has).send(scope="household", **changes).status_code == 302
    events = AuditEvent.objects.filter(target_type__in=("planned_item", "goal"), target_id=target_id)
    return events.order_by("-occurred_at").first().changed_fields


def test_the_audit_entry_of_a_move_reads_the_same_with_and_without_a_former_category(moved):
    category = Category.objects.create(household=moved.former, name="Synthetic Former Category")
    items = [make_item(moved.ann, category=value) for value in (category, None)]
    chosen = Category.objects.create(household=moved.move().household, name="Synthetic New Category")
    client = signed_in(moved.ann)
    fields = [_moved_fields(client, reverse("planned-item-edit", args=[item.pk]), "cadence", item.pk) for item in items]
    assert fields == [["scope"], ["scope"]]
    PlannedItem.objects.update(scope="private", household=None, category=category)
    # A category that the member chose is a change they made.
    assert _moved_fields(client, reverse("planned-item-edit", args=[items[0].pk]), "cadence", items[0].pk,
                         category=chosen.pk) == ["category", "scope"]


def test_the_audit_entry_of_a_moved_fund_reads_the_same_with_and_without_an_item_out_of_sight(moved):
    item = make_item(moved.ben, household=moved.former)
    own = make_account(moved.ann, name="Synthetic Savings")
    goals = [SavingsGoal.objects.create(
        owner=moved.ann, name="Synthetic Fund", target_amount_minor=100_000, target_date=date(2090, 4, 30),
        scope="private", linked_account=own, share_of_account=True, funds_planned_item=value) for value in (item, None)]
    moved.move()
    client = signed_in(moved.ann)
    fields = [_moved_fields(client, reverse("savings-goal-edit", args=[goal.pk]), "target_amount", goal.pk,
                            linked_account=moved.account.pk) for goal in goals]
    assert fields == [["account", "scope"], ["account", "scope"]]
    assert not SavingsGoal.objects.filter(funds_planned_item=item).exists()
