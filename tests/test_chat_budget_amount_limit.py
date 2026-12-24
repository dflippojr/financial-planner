"""An amount the database cannot hold never becomes a server error on a chat card (#1036)."""

from datetime import date, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.budget_services import amount_for
from finance.category_services import ensure_household_categories
from finance.chat.proposals import (
    AMOUNT_PROBLEM,
    ProposalError,
    _propose_set_budget,
    apply_proposal,
    proposal_tools,
)
from finance.models import (
    Account,
    AiConversation,
    AiConversationMessage,
    AiProposal,
    Budget,
    Category,
    CategoryRule,
)
from tests.test_chat import add_txn, checking, make_member

AMOUNT_NOT_SAVABLE = "This suggestion's amount is not one the app can save. Ask again for a fresh one."

TOO_LARGE = 10**20
BIGINT_MAX = 2**63 - 1


class World:
    def __init__(self):
        self.user, self.person, self.household = make_member("owner")
        ensure_household_categories(self.household)
        self.category = Category.objects.get(household=self.household, name="Dining")
        self.account = checking(self.person, self.household, "Synthetic Checking")
        self.transaction = add_txn(self.account, self.person, date(2026, 1, 4), -1200, "Synthetic cafe")
        self.brokerage = Account.objects.create(
            name="Synthetic Brokerage", account_type=Account.Type.INVESTMENT, owner=self.person,
            scope=Account.Scope.PRIVATE,
        )
        self.conversation = AiConversation.objects.create(
            member=self.person, expires_at=timezone.now() + timedelta(days=1))
        self.turn = self.new_turn()

    def new_turn(self):
        return AiConversationMessage.objects.create(conversation=self.conversation, role="assistant", content="")

    def tools(self):
        """The propose tools of a new turn, so the limit of cards per turn is never what refuses one."""
        return {tool.name: tool for tool in proposal_tools(self.conversation, self.new_turn())}

    def budget_payload(self, amount):
        return {"category_id": self.category.pk, "scope": "household", "month": "2026-03-01",
                "amount_minor": amount, "budget_id": None, "before_amount_minor": None}

    def rule_payload(self, **bounds):
        return {"owner": "household", "description_contains": "cafe", "category_id": self.category.pk,
                "account_id": None, "min_amount_minor": None, "max_amount_minor": None, "match_ids": [], **bounds}

    def stored(self, kind, payload):
        return AiProposal.objects.create(
            conversation=self.conversation, message=self.turn, kind=kind, payload=payload)


@pytest.fixture
def world(db):
    return World()


def test_an_oversized_budget_suggestion_never_becomes_a_server_error(client, world):
    _propose_set_budget(
        world.person, {"category": "Dining", "amount_minor": TOO_LARGE}, world.conversation, world.turn)
    client.force_login(world.user)
    for proposal in AiProposal.objects.all():  # refusing to store a card is fine too
        response = client.post(reverse("chat-proposal-apply", args=[proposal.pk]))
        assert response.status_code == 302


@pytest.mark.parametrize("amount", [TOO_LARGE, BIGINT_MAX + 1, 1250.7, "1250.7", 0, -1250, True, None, "lots"])
def test_an_unusable_budget_amount_stores_no_card_and_says_why(world, amount):
    result = world.tools()["propose_set_budget"].handler(world.person, {"category": "Dining", "amount_minor": amount})
    assert not result.ok
    assert AMOUNT_PROBLEM in result.text
    assert not AiProposal.objects.exists()


@pytest.mark.parametrize("amount", [1, 1250, 1250.0, "1250", BIGINT_MAX])
def test_a_whole_budget_amount_is_stored_and_applied(world, amount):
    result = world.tools()["propose_set_budget"].handler(
        world.person, {"category": "Dining", "month": "2026-03", "amount_minor": amount})
    assert result.ok
    apply_proposal(world.person, AiProposal.objects.get().pk)
    assert amount_for(Budget.objects.get(), date(2026, 3, 1)) == int(amount)


@pytest.mark.parametrize("amount", [TOO_LARGE, -TOO_LARGE, 1250.7, True])
def test_an_unusable_rule_bound_is_refused_and_not_ignored(world, amount):
    """Dropping the bound instead would widen the rule."""
    for bound in ("min_amount_minor", "max_amount_minor"):
        result = world.tools()["propose_create_rule"].handler(
            world.person, {"description_contains": "cafe", "category": "Dining", bound: amount})
        assert not result.ok
    assert not AiProposal.objects.exists()


def _old_cards(world):
    return [
        world.stored(AiProposal.Kind.SET_BUDGET, world.budget_payload(TOO_LARGE)),
        world.stored(AiProposal.Kind.CREATE_RULE, world.rule_payload(min_amount_minor=TOO_LARGE)),
        world.stored(AiProposal.Kind.CREATE_RULE,
                     world.rule_payload(max_amount_minor=TOO_LARGE, match_ids=[world.transaction.pk])),
    ]


def test_an_old_card_with_an_oversized_amount_ends_with_a_reason_when_applied(client, world):
    client.force_login(world.user)
    page = f"{reverse('chat')}?c={world.conversation.pk}"
    cards = _old_cards(world)
    assert client.get(page).status_code == 200
    for card in cards:
        assert client.post(reverse("chat-proposal-apply", args=[card.pk])).status_code == 302
        card.refresh_from_db()
        assert (card.status, card.result) == (AiProposal.Status.STALE, {"reason": AMOUNT_NOT_SAVABLE})
    assert client.get(page).status_code == 200
    assert not Budget.objects.exists()
    assert not CategoryRule.objects.exists()


def test_an_old_card_with_an_oversized_amount_can_be_dismissed(client, world):
    client.force_login(world.user)
    for card in _old_cards(world):
        assert client.post(reverse("chat-proposal-dismiss", args=[card.pk])).status_code == 302
        card.refresh_from_db()
        assert card.status == AiProposal.Status.DISMISSED
    assert client.get(f"{reverse('chat')}?c={world.conversation.pk}").status_code == 200


# ---------------------------------------------------------------------------
# Class-level check: every amount field of every propose tool
# ---------------------------------------------------------------------------


def _amount_paths(schema, path=()):
    """The path to every `*_minor` field in a tool's parameters; 0 steps into a list's first item."""
    if schema.get("type") == "array":
        yield from _amount_paths(schema["items"], (*path, 0))
    for name, field in schema.get("properties", {}).items():
        if name.endswith("_minor"):
            yield (*path, name)
        else:
            yield from _amount_paths(field, (*path, name))


def _valid_arguments(world):
    """Arguments that each tool with an amount field accepts and that apply cleanly."""
    return {
        "propose_create_rule": {"description_contains": "cafe", "category": "Dining",
                                "min_amount_minor": -5000, "max_amount_minor": 0},
        "propose_set_budget": {"category": "Dining", "month": "2026-03", "amount_minor": 45000},
        "propose_set_budgets": {"month": "2026-03", "items": [{"category": "Dining", "amount_minor": 45000}]},
        "propose_planned_items": {"items": [{
            "action": "create", "name": "Synthetic plan", "kind": "expense", "amount_minor": 45000,
            "start_date": "2026-03-01", "cadence": "monthly", "scope": "private"}]},
        "propose_savings_goals": {"items": [{
            "action": "create", "name": "Synthetic goal", "target_amount_minor": 45000, "priority": 1,
            "scope": "private"}]},
        "propose_splits": {"items": [{"transaction_id": world.transaction.pk, "parts": [
            {"category": "Dining", "amount_minor": 700}, {"category": "Groceries", "amount_minor": 500}]}]},
        "propose_balances": {"items": [{
            "account_id": world.brokerage.pk, "date": "2026-01-31", "amount_minor": 45000,
            "net_contribution_minor": 40000}]},
    }


def _set(args, path, value):
    for step in path[:-1]:
        args = args[step]
    assert path[-1] in args, f"give {path[-1]} a valid value in _valid_arguments"
    args[path[-1]] = value


def test_no_amount_field_of_any_propose_tool_can_end_in_a_server_error(world):
    fields = {name: list(_amount_paths(tool.parameters)) for name, tool in world.tools().items()}
    fields = {name: paths for name, paths in fields.items() if paths}
    assert fields.keys() == _valid_arguments(world).keys()
    for name, paths in fields.items():
        for path in paths:
            for amount in (TOO_LARGE, -TOO_LARGE, BIGINT_MAX + 1):
                args = _valid_arguments(world)[name]
                _set(args, path, amount)
                world.tools()[name].handler(world.person, args)
                for card in AiProposal.objects.filter(status=AiProposal.Status.PENDING):
                    with pytest.raises(ProposalError):
                        apply_proposal(world.person, card.pk)
                AiProposal.objects.all().delete()


def test_the_same_arguments_with_ordinary_amounts_apply(world):
    """Without this, the check above could pass because a tool refuses the arguments for another reason."""
    for name, args in _valid_arguments(world).items():
        result = world.tools()[name].handler(world.person, args)
        assert result.ok, (name, result.text)
        applied = apply_proposal(world.person, AiProposal.objects.latest("pk").pk)
        assert applied.status == AiProposal.Status.APPLIED, name
        Budget.objects.all().delete()
