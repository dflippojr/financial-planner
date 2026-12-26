"""Chat rule cards (#1074): a rule can be applied before household consent, and its card names its account."""

from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.template.loader import render_to_string

from finance.ai.tools import run_tool
from finance.category_services import ensure_household_categories
from finance.chat.proposals import NO_LONGER_APPLIES, ProposalError, apply_proposal, card_for, proposal_tools
from finance.chat.services import start_conversation
from finance.models import Account, AiProposal, Category, CategoryRule, Membership, Person, Transaction
from finance.policy_services import accept_policy, current_policy
from tests.test_chat import PASSWORD, add_txn, checking, make_member

pytestmark = pytest.mark.django_db

RULE = {"description_contains": "synthetic cafe", "category": "Dining"}


@pytest.fixture
def world():
    """A member who accepted the AI policy, a housemate who has not, one shared account and one private."""
    _user, person, household = make_member("alpha")
    housemate = Person.objects.create(
        user=get_user_model().objects.create_user(username="beta", password=PASSWORD), display_name="Beta Example"
    )
    Membership.objects.create(person=housemate, household=household)
    ensure_household_categories(household)
    return {
        "person": person, "housemate": housemate, "household": household,
        "shared": checking(housemate, household, "Synthetic Shared Checking"),
        "private": checking(person, household, "Synthetic Alpha Private", private=True),
        "dining": Category.objects.get(household=household, name="Dining"),
    }


def _propose(person, args):
    conversation = start_conversation(person)
    turn = conversation.messages.create(role="assistant", status="done", content="Here is a suggestion.")
    result = run_tool(person, proposal_tools(conversation, turn), "propose_create_rule", args)
    assert result.ok, result.text
    return result, AiProposal.objects.latest("pk")


def _card(world, proposal):
    """The card as the chat page draws it for the member now."""
    proposal.refresh_from_db()
    html = render_to_string("finance/_chat_proposal.html", {"card": card_for(world["person"], proposal)})
    return " ".join(html.split())


# Find 20: the stale check compares like with like, and still refuses a real change.


@pytest.mark.parametrize("owner", ["household", "personal"])
def test_a_rule_matching_a_household_row_can_be_applied_before_every_member_accepted(world, owner):
    row = add_txn(world["shared"], world["person"], date(2026, 3, 4), -4400, "SYNTHETIC CAFE 1")
    _result, proposal = _propose(world["person"], {**RULE, "owner": owner})
    # The member sees the row on the card before approving it.
    assert "SYNTHETIC CAFE 1" in _card(world, proposal)

    apply_proposal(world["person"], proposal.pk)

    row.refresh_from_db()
    assert row.category_id == world["dining"].pk
    assert row.category_source == Transaction.CategorySource.RULE


def test_the_model_still_learns_nothing_about_the_household_row(world):
    add_txn(world["shared"], world["person"], date(2026, 3, 4), -4400, "SYNTHETIC CAFE 1")

    result, _proposal = _propose(world["person"], RULE)

    assert "The rule would categorize 0 transactions now." in result.text
    assert result.account_ids == () and result.figures == ()


@pytest.mark.parametrize("account", ["shared", "private"])
@pytest.mark.parametrize("change", ["added", "removed"])
def test_a_match_that_changed_between_card_and_approval_is_still_refused(world, account, change):
    person = world["person"]
    add_txn(world["shared"], person, date(2026, 3, 4), -4400, "SYNTHETIC CAFE 1")
    doomed = add_txn(world[account], person, date(2026, 3, 5), -1200, "SYNTHETIC CAFE 2")
    args = {**RULE, "owner": "personal"}  # a personal rule reaches both accounts
    _result, proposal = _propose(person, args)
    if change == "added":
        add_txn(world[account], person, date(2026, 3, 6), -900, "SYNTHETIC CAFE 3")
    else:
        Transaction.objects.filter(pk=doomed.pk).update(description="Synthetic bookshop")

    with pytest.raises(ProposalError, match=NO_LONGER_APPLIES):
        apply_proposal(person, proposal.pk)

    assert not CategoryRule.objects.exists()
    proposal.refresh_from_db()
    assert proposal.status == AiProposal.Status.STALE


# Find 21: the card of a rule limited to one account names that account.


def test_the_card_names_the_account_a_rule_is_limited_to(world):
    add_txn(world["private"], world["person"], date(2026, 3, 4), -4400, "SYNTHETIC CAFE 1")
    _result, proposal = _propose(
        world["person"],
        {**RULE, "owner": "personal", "account_id": world["private"].pk, "min_amount_minor": -5000},
    )
    named = "the account is <strong>Synthetic Alpha Private</strong>"
    assert named in _card(world, proposal)

    apply_proposal(world["person"], proposal.pk)

    # The sentence stays on the applied card, and so does the account.
    assert named in _card(world, proposal)
    assert CategoryRule.objects.get().account_id == world["private"].pk


def test_a_rule_for_every_account_names_none(world):
    _result, proposal = _propose(world["person"], {**RULE, "owner": "personal"})

    assert "the account is" not in _card(world, proposal)


@pytest.mark.parametrize("resolved", [False, True])
def test_an_account_the_member_can_no_longer_see_is_not_named_but_the_limit_is(world, resolved):
    accept_policy(world["housemate"], current_policy())
    _result, proposal = _propose(world["person"], {**RULE, "account_id": world["shared"].pk})
    if resolved:
        AiProposal.objects.filter(pk=proposal.pk).update(status=AiProposal.Status.DISMISSED)
    Account.objects.filter(pk=world["shared"].pk).update(
        scope=Account.Scope.PRIVATE, household=None, share_mode="", owner=world["housemate"]
    )

    card = _card(world, proposal)

    assert "Synthetic Shared Checking" not in card
    assert "the account is <strong>an unavailable account</strong>" in card
