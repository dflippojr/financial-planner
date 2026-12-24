"""Which charges a categorization rule's note is copied to (#684).

A rule's note goes to a charge only when every household member who can see the
charge can see the rule: a household rule's note to every charge it applies to,
a personal rule's note to charges only its owner can see. The rule sets the
category, or marks the transfer, on all of them.
"""

from datetime import date, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance.auto_notes import NOTE_PREVIEW_CHANGED, NOTHING_TO_ADD, preview_token
from finance.chat.proposals import apply_proposal
from finance.lifecycle_services import share_account
from finance.manual_entry_services import add_manual_transaction
from finance.models import (
    Account,
    AiConversation,
    AiConversationMessage,
    AiProposal,
    CategoryRule,
    Membership,
    Transaction,
    TransactionCorrectionHistory,
)
from finance.rule_services import (
    apply_enabled_rules_to_transactions,
    apply_rule,
    apply_rule_note_to_existing,
    rule_note_matches,
    save_category_rule,
)
from tests.test_alerts import signed_in
from tests.test_auto_notes import _category, _confirmed_rule, _note_history, _rule
from tests.test_csv_import_views import commit_data, staging_settings, upload  # noqa: F401 - staging_settings is a fixture
from tests.test_recurring import make_account, make_household, make_person, make_transaction
from tests.test_simplefin import _link_checking, _sync_on, account_payload, posted_txn

pytestmark = pytest.mark.django_db

NOTE = "Covered by the shop warranty"
SHOP = "Synthetic Shop"
SOURCED = f"{NOTE} (rule: {SHOP})"


class Home:
    """Two members, the owner's own card and the household's joint account."""

    def __init__(self):
        self.owner, self.other = make_person("owner"), make_person("other")
        self.household = make_household(self.owner, self.other)
        self.card = make_account(self.owner, name="Synthetic Card")
        self.joint = make_account(
            self.other, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=self.household
        )

    def charge(self, account, day=1):
        return make_transaction(
            self.owner, account, transaction_date=date(2026, 5, day), amount_minor=-700 - day, description=SHOP
        )

    def rule(self, person=None, *, confirmed=True, **kwargs):
        kwargs = {"note": NOTE, "contains": SHOP, **kwargs}
        return (_confirmed_rule if confirmed else _rule)(person or self.owner, self.household, **kwargs)


@pytest.fixture
def home():
    return Home()


def add_to_existing(person, rule, rows=None):
    rows = rule_note_matches(person, rule) if rows is None else rows
    return apply_rule_note_to_existing(
        person, rule.pk, previewed_version=rule.updated_at.isoformat(), expected_token=preview_token(rows)
    )


def notes(*charges):
    for charge in charges:
        charge.refresh_from_db()
    return [charge.note for charge in charges]


def category_entries(charge):
    return list(TransactionCorrectionHistory.objects.filter(
        transaction=charge, field_name=TransactionCorrectionHistory.Field.CATEGORY
    ).values_list("new_description", flat=True))


# --- New charges ------------------------------------------------------------------------


def test_a_personal_rule_adds_its_note_to_own_charges_and_sets_the_category_on_all(home):
    rule = home.rule()
    own, joint = home.charge(home.card), home.charge(home.joint)

    apply_enabled_rules_to_transactions(home.owner, [own, joint])

    assert notes(own, joint) == [NOTE, ""]
    assert own.category_id == joint.category_id == rule.category_id
    assert joint.category_source == Transaction.CategorySource.RULE
    assert _note_history(own) == [("", SOURCED)]
    assert _note_history(joint) == []
    for charge in (own, joint):
        assert [entry.endswith(f" (rule: {SHOP})") for entry in category_entries(charge)] == [True]


def test_a_personal_rule_keeps_its_note_off_a_joint_charge_another_member_imports(home):
    rule = home.rule()
    joint = home.charge(home.joint)

    apply_enabled_rules_to_transactions(home.other, [joint])

    assert notes(joint) == [""]
    assert joint.category_id == rule.category_id
    assert _note_history(joint) == []


def test_a_household_rule_adds_its_note_to_a_joint_charge(home):
    home.rule(owner_kind="household")
    joint = home.charge(home.joint)

    apply_enabled_rules_to_transactions(home.other, [joint])

    assert notes(joint) == [NOTE]
    assert _note_history(joint) == [("", SOURCED)]


def test_the_note_of_a_rule_that_runs_later_is_not_added_instead(home):
    home.rule()
    home.rule(owner_kind="household", note="Household note")
    joint = home.charge(home.joint)

    apply_enabled_rules_to_transactions(home.owner, [joint])

    assert notes(joint) == [""]


def test_a_note_already_on_a_joint_charge_is_kept(home):
    home.rule()
    joint = home.charge(home.joint)
    Transaction.objects.filter(pk=joint.pk).update(note="Own words")

    apply_enabled_rules_to_transactions(home.owner, [joint])

    assert notes(joint) == ["Own words"]


@pytest.mark.parametrize("left", (False, True), ids=("one member", "the other member left"))
def test_a_household_account_only_the_rules_owner_can_see_gets_the_note(left):
    owner = make_person("owner")
    people = (owner, make_person("other")) if left else (owner,)
    household = make_household(*people)
    if left:
        Membership.objects.filter(person=people[1]).update(ended_at=timezone.now())
    joint = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    _confirmed_rule(owner, household, note=NOTE, contains=SHOP)
    charge = make_transaction(owner, joint, description=SHOP)

    apply_enabled_rules_to_transactions(owner, [charge])

    assert notes(charge) == [NOTE]


def untracked_rule(home, rule_id=None, **kwargs):
    return save_category_rule(
        home.owner, rule_id=rule_id, owner_kind="personal", description_contains=SHOP, account_id=None,
        min_amount_minor=None, max_amount_minor=None, category_id=None, priority=0,
        action=CategoryRule.Action.UNTRACKED_TRANSFER, **kwargs,
    )


def test_a_personal_untracked_transfer_rule_marks_a_joint_charge_without_its_note(home):
    apply_rule(home.owner, untracked_rule(home, note=NOTE).pk)
    own, joint = home.charge(home.card), home.charge(home.joint)

    apply_enabled_rules_to_transactions(home.owner, [own, joint])

    assert notes(own, joint) == [NOTE, ""]
    assert own.untracked_transfer and joint.untracked_transfer
    entry = TransactionCorrectionHistory.objects.get(transaction=joint)
    assert entry.field_name == TransactionCorrectionHistory.Field.UNTRACKED
    assert entry.new_description.endswith(f" (rule: {SHOP})")


@pytest.mark.parametrize("person", ("owner", "other"))
def test_a_typed_in_joint_charge_gets_the_category_without_the_note(home, person):
    rule = home.rule()

    joint = add_manual_transaction(
        getattr(home, person), home.joint.pk, transaction_date=date(2026, 5, 1), amount_minor=-700, description=SHOP
    )
    own = add_manual_transaction(
        home.owner, home.card.pk, transaction_date=date(2026, 5, 1), amount_minor=-700, description=SHOP
    )

    assert notes(joint, own) == ["", NOTE]
    assert joint.category_id == own.category_id == rule.category_id


@pytest.mark.parametrize("importer", ("owner", "other"))
def test_an_imported_file_gets_the_category_without_the_note_on_a_joint_account(home, importer, staging_settings):  # noqa: F811 - the imported fixture
    rule = home.rule(contains="grocer")
    client = signed_in(getattr(home, importer))
    token = upload(client, home.joint).context["mapping_form"].initial["token"]

    client.post(reverse("csv-import-preview", args=(home.joint.pk,)), commit_data(token))

    imported = Transaction.objects.get(account=home.joint)
    assert (imported.category_id, imported.note) == (rule.category_id, "")


@pytest.mark.parametrize("shared", (False, True), ids=("own account", "shared account"))
def test_a_sync_adds_the_note_only_on_an_own_account(home, monkeypatch, shared):
    rule = home.rule(contains="stream")
    account, connection = _link_checking(
        home.owner, monkeypatch, [account_payload(transactions=[posted_txn(txn_id="t-1", day=12, amount="-25.00")])]
    )
    if shared:
        share_account(home.owner, account.pk, "lent")

    _sync_on(home.owner, connection, monkeypatch, date(2026, 3, 31))

    synced = Transaction.objects.get(account=account, source_transaction_id="t-1")
    assert (synced.category_id, synced.note) == (rule.category_id, "" if shared else NOTE)


def test_the_readers_of_many_rules_notes_are_looked_up_together(home):
    def queries(count, note):
        CategoryRule.objects.update(enabled=False)
        charges = []
        for number in range(count):
            text = f"{SHOP} {count}{bool(note)}{number}"
            rule = home.rule(confirmed=False, note=note, contains=text)
            CategoryRule.objects.filter(pk=rule.pk).update(confirmed_at=timezone.now())
            charges.append(make_transaction(home.owner, home.joint, description=text))
        with CaptureQueriesContext(connection) as captured:
            assert len(apply_enabled_rules_to_transactions(home.owner, charges)) == count
        return len(captured)

    assert queries(5, NOTE) - queries(5, "") == queries(1, NOTE) - queries(1, "")


# --- Existing charges -------------------------------------------------------------------


def test_only_own_charges_get_a_personal_rules_note_on_request(home):
    rule = home.rule()
    own, joint = home.charge(home.card), home.charge(home.joint)

    changed, _undo = add_to_existing(home.owner, rule)

    assert [txn.pk for txn in changed] == [own.pk]
    assert notes(own, joint) == [NOTE, ""]
    assert _note_history(own) == [("", SOURCED)]


def test_a_request_that_names_a_joint_charge_is_refused(home):
    rule = home.rule()
    own, joint = home.charge(home.card), home.charge(home.joint)

    with pytest.raises(ValidationError, match=NOTE_PREVIEW_CHANGED):
        add_to_existing(home.owner, rule, [own, joint])

    assert notes(own, joint) == ["", ""]


@pytest.mark.parametrize("other_charge", (False, True), ids=("only charge", "one of two"))
def test_an_account_shared_after_the_preview_keeps_its_charges_without_the_note(home, other_charge):
    rule = home.rule()
    lent = make_account(home.owner, name="Synthetic Lent")
    charges = [home.charge(lent)] + ([home.charge(home.card)] if other_charge else [])
    share_account(home.owner, lent.pk, "lent")

    with pytest.raises(ValidationError, match=NOTE_PREVIEW_CHANGED if other_charge else NOTHING_TO_ADD):
        add_to_existing(home.owner, rule, charges)

    assert set(notes(*charges)) == {""}


def test_a_household_rules_note_reaches_existing_joint_charges_on_request(home):
    rule = home.rule(owner_kind="household")
    joint = home.charge(home.joint)

    add_to_existing(home.other, rule)

    assert notes(joint) == [NOTE]


def test_an_untracked_transfer_rules_note_skips_the_joint_charges_it_marked(home):
    own, joint = home.charge(home.card), home.charge(home.joint)
    rule = untracked_rule(home)
    apply_rule(home.owner, rule.pk)
    rule = untracked_rule(home, rule.pk, note=NOTE)

    add_to_existing(home.owner, rule)

    assert notes(own, joint) == [NOTE, ""]
    assert joint.untracked_transfer


# --- The rule's page --------------------------------------------------------------------


def rule_page(person, rule, data=None):
    client = signed_in(person)
    url = reverse("category-rule-detail", args=[rule.pk])
    response = client.post(url, data, follow=True) if data else client.get(url)
    assert response.status_code == 200
    return response.content.decode()


def test_the_rule_page_says_how_many_charges_are_left_out(home):
    rule = home.rule()
    own = home.charge(home.card)
    joint = [home.charge(home.joint, day) for day in (1, 2, 3)]
    # This one has the line already, so it is not counted.
    Transaction.objects.filter(pk=joint[2].pk).update(note=NOTE)

    page = rule_page(home.owner, rule)
    assert "Add the note to existing transactions (1)" in page
    assert "2 charges are left out: another household member can see them, but not this rule." in page
    assert "New transactions get the note on their own." in page

    page = rule_page(home.owner, rule, {
        "action": "apply_note", "rule_version": rule.updated_at.isoformat(), "preview_token": preview_token([own]),
    })
    assert "Added the note to 1 transaction." in page
    assert "2 charges are left out" in page
    assert notes(own, *joint) == [NOTE, "", "", NOTE]


def test_the_rule_page_offers_no_button_when_every_charge_is_left_out(home):
    rule = home.rule()
    home.charge(home.joint)

    page = rule_page(home.owner, rule)

    assert "1 charge is left out: another household member can see it, but not this rule." in page
    assert "No other existing transactions need this note." in page
    assert 'value="apply_note"' not in page


@pytest.mark.parametrize("owner_kind", ("personal", "household"))
def test_the_rule_page_leaves_nothing_out_when_every_reader_can_see_the_rule(home, owner_kind):
    rule = home.rule(owner_kind=owner_kind)
    home.charge(home.card if owner_kind == "personal" else home.joint)

    page = rule_page(home.owner, rule)

    assert "Add the note to existing transactions (1)" in page
    assert "left out:" not in page


# --- Paths that add no note -------------------------------------------------------------


@pytest.mark.parametrize("how", ("rule page", "chat card"))
@pytest.mark.parametrize("owner_kind", ("personal", "household"))
def test_applying_a_rule_sets_the_category_and_adds_no_note(home, owner_kind, how):
    joint = home.charge(home.joint)
    category = _category(home.household)
    if how == "chat card":
        conversation = AiConversation.objects.create(
            member=home.owner, backend="local", expires_at=timezone.now() + timedelta(days=1)
        )
        turn = AiConversationMessage.objects.create(conversation=conversation, role=AiConversationMessage.Role.ASSISTANT)
        proposal = AiProposal.objects.create(
            conversation=conversation, message=turn, kind=AiProposal.Kind.CREATE_RULE,
            payload={
                "owner": owner_kind, "description_contains": SHOP, "account_id": None, "min_amount_minor": None,
                "max_amount_minor": None, "category_id": category.pk, "match_ids": [joint.pk],
            },
        )
        assert apply_proposal(home.owner, proposal.pk).status == AiProposal.Status.APPLIED
    else:
        apply_rule(home.owner, home.rule(confirmed=False, owner_kind=owner_kind).pk)

    assert notes(joint) == [""]
    assert joint.category_id == category.pk
    (entry,) = category_entries(joint)
    assert f" (rule: {SHOP})" in entry
