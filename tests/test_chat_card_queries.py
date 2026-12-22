"""How many queries the chat page's proposal cards take, and what batching their reads must not change (#944).

A resolved item card shows only its summary and status line (#721), so it reads no rows. A pending one
reads the rows its items name in one query per table, under the visibility rules each row's own lookup
had: a hidden or removed target stays unnamed, and one that changed cannot be ticked.
"""

import hashlib
import re
from collections import Counter
from datetime import date
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance.budget_services import save_budget
from finance.chat.balance_cards import ACCOUNT_ARCHIVED, SIMPLEFIN_DATE
from finance.chat.proposals import card_for, proposal_tools
from finance.chat.services import start_conversation
from finance.models import (
    Account,
    AiConversationMessage,
    AiProposal,
    BalanceSnapshot,
    Budget,
    Category,
    CategorySuggestion,
    Household,
    Membership,
    Person,
    PlannedItem,
    RecurringSeries,
    RecurringSeriesMember,
    SavingsGoal,
    Transaction,
    TransferPair,
)
from finance.snapshot_services import record_manual_snapshot
from tests.test_chat import PASSWORD, add_txn, checking
from tests.test_chat import harness as harness_fixture  # noqa: F401 - registers the harness fixture
from tests.test_chat_cleanup_cards import _hide, _pair, _suggestion
from tests.test_chat_planning_cards import _apply, _goal, _planned
from tests.test_chat_proposals import _category, _setup

Kind = AiProposal.Kind
SMALL, LARGE = 3, 25
MONTH = date(2026, 3, 1)
CHANGED = "This changed after the suggestion was made. Ask again for a fresh one."


@pytest.fixture(name="member")
def member_fixture(db, harness):
    _state, client, person, household = _setup(harness)
    return SimpleNamespace(person=person, household=household, client=client,
                           conversation=start_conversation(person))


def _suggest(member, tool, args):
    """Store one card through its propose tool, as a chat turn does, and return it."""
    turn = AiConversationMessage.objects.create(
        conversation=member.conversation, role=AiConversationMessage.Role.ASSISTANT, content="A suggestion.")
    handler = {spec.name: spec.handler for spec in proposal_tools(member.conversation, turn)}[tool]
    result = handler(member.person, args)
    assert result.ok, result.text
    return turn.proposals.get()


def _txns(member, count, amount=-1200, label="SYN charge"):
    account = checking(member.person, member.household, f"{label} account")
    return [add_txn(account, member.person, date(2026, 1, 1 + index), amount - index, f"{label} {index}")
            for index in range(count)]


def _categories(member, count, label="SYN category"):
    _category(member.household)  # seeds the household's starter list
    return [Category.objects.create(household=member.household, name=f"{label} {index}") for index in range(count)]


def _series(member, txn, name):
    series = RecurringSeries.objects.create(
        person=member.person, merchant_key=name.lower(), display_name=name, cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=txn.amount_minor, status=RecurringSeries.Status.SUGGESTED,
        confidence=RecurringSeries.Confidence.MEDIUM, reasons=["synthetic"],
        fingerprint=hashlib.sha256(name.encode()).hexdigest(),
    )
    RecurringSeriesMember.objects.create(series=series, transaction=txn)
    return series


# --- One card of `count` items per kind; every item names its own rows ---------


def _planned_card(member, count, label):
    names = _categories(member, 2 * count, label)
    items = [_planned(member.person, name=f"{label} {index}", category=names[index]) for index in range(count)]
    return _suggest(member, "propose_planned_items", {"items": [
        {"planned_item_id": item.pk, "category": names[count + index].name} for index, item in enumerate(items)]})


def _goals_card(member, count, label):
    goals = [_goal(member.person, name=f"{label} {index}") for index in range(count)]
    after = [_goal(member.person, name=f"{label} first {index}") for index in range(count)]
    return _suggest(member, "propose_savings_goals", {"items": [
        {"goal_id": goal.pk, "depends_on_goal_id": first.pk} for goal, first in zip(goals, after, strict=True)]})


def _budgets_card(member, count, label):
    names = _categories(member, count, label)
    for category in names:
        save_budget(member.person, {"scope": "household", "category": category, "effective_month": MONTH,
                                    "amount_minor": 30000})
    return _suggest(member, "propose_set_budgets", {"month": "2026-03", "items": [
        {"category": category.name, "amount_minor": 45000} for category in names]})


def _recurring_card(member, count, label):
    series = [_series(member, txn, f"{label} {index}") for index, txn in enumerate(_txns(member, count, label=label))]
    return _suggest(member, "propose_recurring_charges",
                    {"items": [{"series_id": row.pk, "action": "confirm"} for row in series]})


def _transfers_card(member, count, label):
    marked = count // 3
    out = _txns(member, count - marked, label=f"{label} out")
    into = _txns(member, count - marked, amount=1200, label=f"{label} in")
    pairs = [_pair(left, right) for left, right in zip(out, into, strict=True)]
    items = [{"pair_id": pair.pk, "action": "confirm"} for pair in pairs]
    items += [{"transaction_id": txn.pk, "action": "mark"} for txn in _txns(member, marked, label=f"{label} mark")]
    return _suggest(member, "propose_transfers", {"items": items})


def _suggestions_card(member, count, label):
    names = _categories(member, count, label)
    rows = [_suggestion(member.person, txn, category)
            for txn, category in zip(_txns(member, count, label=label), names, strict=True)]
    return _suggest(member, "propose_ai_suggestions",
                    {"items": [{"suggestion_id": row.pk, "action": "accept"} for row in rows]})


def _notes_card(member, count, label):
    return _suggest(member, "propose_notes", {"items": [
        {"transaction_id": txn.pk, "note": "Synthetic note"} for txn in _txns(member, count, label=label)]})


def _splits_card(member, count, label):
    names = _categories(member, 2 * count, label)
    return _suggest(member, "propose_splits", {"items": [
        {"transaction_id": txn.pk, "parts": [
            {"category": names[2 * index].name, "amount_minor": 200},
            {"category": names[2 * index + 1].name, "amount_minor": -txn.amount_minor - 200}]}
        for index, txn in enumerate(_txns(member, count, label=label))]})


def _balances_card(member, count, label):
    accounts = [checking(member.person, member.household, f"{label} {index}") for index in range(count)]
    for account in accounts:
        record_manual_snapshot(member.person, account.pk, snapshot_date=MONTH, amount_minor=5000, note="")
    return _suggest(member, "propose_balances", {"items": [
        {"account_id": account.pk, "date": "2026-03-01", "amount_minor": 6000} for account in accounts]})


# Each item kind's builder, and the models whose rows its items name.
ITEM_CARDS = {
    Kind.PLANNED_ITEMS: (_planned_card, (PlannedItem, Category)),
    Kind.SAVINGS_GOALS: (_goals_card, (SavingsGoal,)),
    # Budgets are read twice: the ones the card quotes, and the ones in force for its categories now.
    Kind.SET_BUDGETS: (_budgets_card, (Budget, Budget)),
    Kind.RECURRING: (_recurring_card, (RecurringSeries,)),
    Kind.TRANSFERS: (_transfers_card, (TransferPair, Transaction)),
    Kind.AI_SUGGESTIONS: (_suggestions_card, (CategorySuggestion, Category)),
    Kind.NOTES: (_notes_card, (Transaction,)),
    Kind.SPLITS: (_splits_card, (Transaction, Category)),
    Kind.BALANCES: (_balances_card, (Account, BalanceSnapshot)),
}


def test_every_item_kind_is_covered():
    other = {Kind.SET_CATEGORY, Kind.CREATE_RULE, Kind.SET_BUDGET, Kind.ADD_TAGS}
    assert set(ITEM_CARDS) == set(Kind) - other


def _tables(queries):
    """How often each table is the one a query selects from (its subqueries are not counted)."""
    return Counter(match.group(1) for query in queries
                   if (match := re.match(r'SELECT .*? FROM "(\w+)"', query["sql"], re.DOTALL)))


def _page_queries(client, url):
    client.get(url)  # the first load in a session may write once
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url)
    assert response.status_code == 200
    return response.content.decode(), len(queries)


# --- Criteria 1 and 2: a resolved card's cost does not depend on its rows -----


RESULTS = {
    "applied": lambda count: {"items": [{"status": "updated"}] * count, "count": count},
    "dismissed": lambda count: {},
    "stale": lambda count: {"reason": "Synthetic reason.", "items": [{"status": "stale"}] * count, "count": 0},
}


@pytest.mark.parametrize("status", list(RESULTS))
def test_page_queries_do_not_grow_with_the_rows_of_resolved_item_cards(member, status):
    """One conversation holding a resolved card of every item kind, first with 3 rows each, then with 25."""
    counts = {}
    for size in (SMALL, LARGE):
        member.conversation = start_conversation(member.person)
        for kind, (build, _models) in ITEM_CARDS.items():
            proposal = build(member, size, f"SYN {kind} {size}")
            AiProposal.objects.filter(pk=proposal.pk).update(
                status=status, result=RESULTS[status](size), resolved_at=timezone.now())
        html, counts[size] = _page_queries(member.client, f"{reverse('chat')}?c={member.conversation.pk}")
        assert html.count(f'data-proposal-status="{status}"') == len(ITEM_CARDS)
        assert "data-proposal-item" not in html
    print(f"{status}: page queries by rows per card {counts}")
    assert counts[SMALL] == counts[LARGE], counts


@pytest.mark.parametrize("status", list(RESULTS))
@pytest.mark.parametrize("kind", list(ITEM_CARDS))
def test_a_resolved_item_card_runs_no_query_and_keeps_its_figures(member, kind, status):
    proposal = ITEM_CARDS[kind][0](member, SMALL, "SYN")
    proposal.status, proposal.result = status, RESULTS[status](SMALL)
    with CaptureQueriesContext(connection) as queries:
        card = card_for(member.person, proposal)
    assert not queries.captured_queries
    assert card["count"] == SMALL and card["result_count"] == proposal.result.get("count")
    assert card["heading"] and card["page_url"] and card["page_label"] and not card["pending"]
    assert card.get("stale_reason") == ("Synthetic reason." if status == "stale" else None)


# --- Criterion 3: a pending card reads each table once ------------------------


@pytest.mark.parametrize("kind", list(ITEM_CARDS))
def test_a_pending_item_card_reads_its_targets_in_one_query_per_table(member, kind):
    build, models = ITEM_CARDS[kind]
    counts = {}
    tables = Counter()
    for size in (SMALL, LARGE):
        proposal = build(member, size, f"SYN {size}")
        with CaptureQueriesContext(connection) as queries:
            card = card_for(member.person, proposal)
        assert [row["selectable"] for row in card["item_rows"]] == [True] * size
        counts[size] = len(queries)
        tables = _tables(queries.captured_queries)
    print(f"{kind}: card queries by rows {counts}")
    assert counts[SMALL] == counts[LARGE], counts
    expected = Counter(model._meta.db_table for model in models)
    assert {table: tables[table] for table in expected} == expected


def test_page_queries_do_not_grow_with_the_rows_of_pending_item_cards(member):
    counts = {}
    for size in (SMALL, LARGE):
        member.conversation = start_conversation(member.person)
        for kind, (build, _models) in ITEM_CARDS.items():
            build(member, size, f"SYN {kind} {size}")
        html, counts[size] = _page_queries(member.client, f"{reverse('chat')}?c={member.conversation.pk}")
        assert html.count('name="item"') == size * len(ITEM_CARDS)
    print(f"pending: page queries by rows per card {counts}")
    assert counts[SMALL] == counts[LARGE], counts


# --- Criteria 3 and 4: rows the member may not see, removed rows, changed rows --
#
# These passed before the reads were batched too: they pin what each row's own lookup showed.


def _rows(member, proposal):
    proposal.refresh_from_db()
    return card_for(member.person, proposal)["item_rows"]


def _state(row):
    return row["title"], row["summary"], row["selectable"]


def _assert_generic(rows, title, summary):
    for row in rows:
        assert _state(row) == (title, summary, False)
        assert not row["changes"] and not row["url"]


def _outsider():
    user = get_user_model().objects.create_user(username="stranger", password=PASSWORD)
    return Person.objects.create(user=user, display_name="Stranger")


def _archive(query):
    query.update(status="archived", archived_at=timezone.now())


def _four_txns(member):
    """A row to keep, one to change, one whose account the member loses, one to archive."""
    keep, change, gone = _txns(member, 3, label="SYN shown")
    [hidden] = _txns(member, 1, label="SYN secret")
    return keep, change, hidden, gone


def _take_away(hidden, gone):
    _hide(hidden.account)
    _archive(Transaction.objects.filter(pk=gone.pk))


def test_planned_rows_hidden_removed_or_changed(member):
    keep, change, hidden, gone = [
        _planned(member.person, name=f"SYN planned {name}") for name in ("keep", "change", "secret", "gone")]
    proposal = _suggest(member, "propose_planned_items", {"items": [
        {"planned_item_id": item.pk, "amount_minor": 80000} for item in (keep, change, hidden, gone)]})
    PlannedItem.objects.filter(pk=change.pk).update(amount_minor=71000)
    PlannedItem.objects.filter(pk=hidden.pk).update(owner=_outsider())
    PlannedItem.objects.filter(pk=gone.pk).delete()
    kept, changed, *others = _rows(member, proposal)
    assert _state(kept) == ("Edit: SYN planned keep", "", True)
    assert kept["changes"] == [{"label": "Amount", "before": "700.00 USD", "after": "800.00 USD"}]
    assert _state(changed) == ("Edit: SYN planned change", CHANGED, False)
    _assert_generic(others, "Edit a planned item", "This planned item is no longer available.")


def test_planned_rows_never_name_a_category_of_another_household(member):
    housing = _category(member.household, "Housing")
    item = _planned(member.person, category=housing)
    proposal = _suggest(member, "propose_planned_items", {"items": [
        {"planned_item_id": item.pk, "category": "Dining"}, {"planned_item_id": item.pk, "category": ""}]})
    Category.objects.filter(pk=housing.pk).update(
        household=Household.objects.create(name="Another Synthetic Household"), name="SYN secret category")
    renamed, cleared = _rows(member, proposal)
    assert renamed["changes"] == [{"label": "Category", "before": "an unavailable category", "after": "Dining"}]
    assert cleared["changes"] == [{"label": "Category", "before": "an unavailable category", "after": "No category"}]


def test_goal_rows_hidden_archived_or_changed(member):
    keep, change, hidden, archived, first = [
        _goal(member.person, name=f"SYN goal {name}") for name in ("keep", "change", "secret", "archived", "first")]
    items = [{"goal_id": goal.pk, "depends_on_goal_id": first.pk} for goal in (keep, change, hidden, archived)]
    # A refused row keeps the model's own id, however large; it must not break the rows beside it.
    items.append({"name": "SYN goal new", "target_amount_minor": 100, "depends_on_goal_id": 10**30})
    items.append({"name": "SYN goal text", "target_amount_minor": 100, "depends_on_goal_id": "soon"})
    proposal = _suggest(member, "propose_savings_goals", {"items": items})
    SavingsGoal.objects.filter(pk=change.pk).update(target_amount_minor=1)
    SavingsGoal.objects.filter(pk__in=(hidden.pk, first.pk)).update(owner=_outsider())
    _archive(SavingsGoal.objects.filter(pk=archived.pk))
    kept, changed, secret, stored, huge, text = _rows(member, proposal)
    assert _state(kept) == ("Adjust: SYN goal keep", "", True)
    assert kept["changes"] == [{"label": "Buy after", "before": "nothing", "after": "an unavailable goal"}]
    assert _state(changed) == ("Adjust: SYN goal change", CHANGED, False)
    _assert_generic([secret], "Adjust a goal", "This goal is no longer available.")
    # The card has never checked whether a goal is archived; Apply refuses that row.
    assert _state(stored) == ("Adjust: SYN goal archived", "", True)
    for row in (huge, text):
        assert "after an unavailable goal" in row["summary"] and row["error"] and not row["selectable"]


def test_budget_rows_hidden_archived_or_changed(member):
    names = _categories(member, 6)
    keep, change, hidden, archived, fresh, taken = names
    saved = {category.pk: save_budget(member.person, {"scope": "household", "category": category,
                                                      "effective_month": MONTH, "amount_minor": 30000})
             for category in (keep, change, hidden, archived)}
    # A later month's amount is not this card's month.
    save_budget(member.person, {"scope": "household", "category": keep, "effective_month": date(2026, 4, 1),
                                "amount_minor": 99900}, budget=saved[keep.pk])
    proposal = _suggest(member, "propose_set_budgets", {"month": "2026-03", "items": [
        {"category": category.name, "amount_minor": 45000} for category in names]})
    save_budget(member.person, {"scope": "household", "category": change, "effective_month": MONTH,
                                "amount_minor": 31000}, budget=saved[change.pk])
    Budget.objects.filter(pk=saved[hidden.pk].pk).update(scope="private", household=None, owner=_outsider())
    _archive(Budget.objects.filter(pk=saved[archived.pk].pk))
    save_budget(member.person, {"scope": "household", "category": taken, "effective_month": MONTH,
                                "amount_minor": 1000})
    # The member's own private budget is not the household's.
    save_budget(member.person, {"scope": "private", "category": fresh, "effective_month": MONTH,
                                "amount_minor": 2000})
    rows = _rows(member, proposal)
    amounts = [{"label": "Amount", "before": "300.00 USD", "after": "450.00 USD"}]
    assert _state(rows[0]) == (keep.name, "", True) and rows[0]["changes"] == amounts
    assert _state(rows[1]) == (change.name, CHANGED, False)
    _assert_generic([rows[2]], hidden.name, "This budget is no longer available.")
    assert _state(rows[3]) == (archived.name, CHANGED, False)
    assert _state(rows[4]) == (fresh.name, "New budget of 450.00 USD", True)
    assert _state(rows[5]) == (taken.name, CHANGED, False)


def test_recurring_rows_hidden_deleted_or_changed(member):
    txns = _four_txns(member)
    series = [_series(member, txn, f"SYN series {name}")
              for txn, name in zip(txns, ("keep", "change", "secret", "gone"), strict=True)]
    proposal = _suggest(member, "propose_recurring_charges",
                        {"items": [{"series_id": row.pk, "action": "confirm"} for row in series]})
    RecurringSeries.objects.filter(pk=series[1].pk).update(status=RecurringSeries.Status.DISMISSED)
    _hide(txns[2].account)
    series[3].delete()
    kept, changed, *others = _rows(member, proposal)
    assert kept["title"] == "Confirm: SYN series keep" and kept["selectable"]
    assert _state(changed) == ("Confirm: SYN series change", "Already dismissed.", False)
    _assert_generic(others, "Confirm a recurring charge", "This recurring charge is not available.")


def test_transfer_rows_hidden_removed_or_changed(member):
    outs = _four_txns(member)
    pairs = [_pair(out, into) for out, into in zip(outs, _txns(member, 4, amount=1200, label="SYN in"), strict=True)]
    marks = _txns(member, 3, label="SYN mark")
    [secret] = _txns(member, 1, label="SYN secret mark")
    proposal = _suggest(member, "propose_transfers", {"items": [
        *({"pair_id": pair.pk, "action": "confirm"} for pair in pairs),
        *({"transaction_id": txn.pk, "action": "mark"} for txn in (*marks, secret))]})
    TransferPair.objects.filter(pk=pairs[1].pk).update(status=TransferPair.Status.DISMISSED)
    _hide(outs[2].account)
    TransferPair.objects.filter(pk=pairs[3].pk).delete()
    Transaction.objects.filter(pk=marks[1].pk).update(untracked_transfer=True)
    _archive(Transaction.objects.filter(pk=marks[2].pk))
    Account.objects.filter(pk=secret.account_id).update(household=None, share_mode="", scope="private",
                                                        owner=Person.objects.get(display_name="Outsider"))
    rows = _rows(member, proposal)
    assert rows[0]["title"] == "Confirm transfer: SYN shown 0 → SYN in 0" and rows[0]["selectable"]
    assert rows[1]["summary"] == "Already dismissed." and not rows[1]["selectable"]
    _assert_generic(rows[2:4], "Confirm a transfer pair", "This transfer pair is not available.")
    assert rows[4]["title"] == "Mark as untracked transfer: SYN mark 0" and rows[4]["selectable"]
    assert rows[5]["summary"] == CHANGED and not rows[5]["selectable"]
    _assert_generic(rows[6:], "Mark as untracked transfer: a transaction", "This transaction is not available.")


def test_suggestion_rows_hidden_deleted_changed_or_another_members(member):
    txns = [*_four_txns(member), *_txns(member, 2, label="SYN more")]
    dining = _category(member.household)
    rows = [_suggestion(member.person, txn, dining) for txn in txns]
    proposal = _suggest(member, "propose_ai_suggestions",
                        {"items": [{"suggestion_id": row.pk, "action": "accept"} for row in rows]})
    CategorySuggestion.objects.filter(pk=rows[1].pk).update(status=CategorySuggestion.Status.REJECTED)
    _hide(txns[2].account)
    CategorySuggestion.objects.filter(pk=rows[3].pk).delete()
    CategorySuggestion.objects.filter(pk=rows[4].pk).update(member=_outsider())
    Transaction.objects.filter(pk=txns[5].pk).update(description="SYN reworded")
    kept, rejected, hidden, deleted, others, reworded = _rows(member, proposal)
    assert kept["title"] == "Accept: SYN shown 0" and kept["selectable"]
    assert kept["summary"].endswith("suggested Dining")
    assert _state(rejected) == ("Accept: SYN shown 1", "Already rejected.", False)
    _assert_generic([hidden, deleted, others], "Accept a category suggestion", "This suggestion is not available.")
    assert _state(reworded) == ("Accept: SYN reworded", CHANGED, False)


def test_note_rows_hidden_removed_or_changed(member):
    txns = _four_txns(member)
    proposal = _suggest(member, "propose_notes", {"items": [
        {"transaction_id": txn.pk, "note": "Synthetic line"} for txn in txns]})
    Transaction.objects.filter(pk=txns[1].pk).update(note="Edited since")
    _take_away(txns[2], txns[3])
    kept, changed, *others = _rows(member, proposal)
    assert kept["title"] == "Add a note: SYN shown 0" and kept["selectable"] and kept["note"] == "Synthetic line"
    assert _state(changed) == ("Add a note: SYN shown 1", CHANGED, False)
    _assert_generic(others, "Add a note to a transaction", "This transaction is not available.")


def test_split_rows_hidden_removed_or_changed(member):
    txns = _four_txns(member)
    first, second = _categories(member, 2)
    proposal = _suggest(member, "propose_splits", {"items": [
        {"transaction_id": txn.pk, "parts": [
            {"category": first.name, "amount_minor": 200},
            {"category": second.name, "amount_minor": -txn.amount_minor - 200}]} for txn in txns]})
    Transaction.objects.filter(pk=txns[1].pk).update(amount_minor=-5000)
    _take_away(txns[2], txns[3])
    Category.objects.filter(pk=second.pk).update(household=Household.objects.create(name="Another Synthetic Household"))
    kept, changed, *others = _rows(member, proposal)
    assert kept["title"] == "Split: SYN shown 0" and kept["selectable"]
    assert kept["summary"].endswith("into SYN category 0 2.00 USD · an unavailable category 10.00 USD")
    assert _state(changed) == ("Split: SYN shown 1", CHANGED, False)
    _assert_generic(others, "Split a transaction", "This transaction is not available.")


def test_balance_rows_hidden_archived_or_changed(member):
    keep, change, hidden, archived, synced = accounts = [
        checking(member.person, member.household, f"SYN balance {name}")
        for name in ("keep", "change", "secret", "archived", "synced")]
    # The same date on another account, and another date on this one, must not be mistaken for a row's own.
    record_manual_snapshot(member.person, keep.pk, snapshot_date=MONTH, amount_minor=5000, note="SYN old note")
    items = [{"account_id": account.pk, "date": "2026-03-01", "amount_minor": 6000, "note": "SYN new note"}
             for account in accounts]
    items.append({"account_id": keep.pk, "date": "2026-02-01", "amount_minor": 7000})
    items.append({"account_id": keep.pk, "date": "someday", "amount_minor": 7000})
    proposal = _suggest(member, "propose_balances", {"items": items})
    record_manual_snapshot(member.person, change.pk, snapshot_date=MONTH, amount_minor=1, note="")
    _hide(hidden)
    _archive(Account.objects.filter(pk=archived.pk))
    BalanceSnapshot.objects.create(account=synced, snapshot_date=MONTH, amount_minor=1,
                                   source=BalanceSnapshot.Source.SIMPLEFIN)
    BalanceSnapshot.objects.create(account=keep, snapshot_date=MONTH, amount_minor=1,
                                   source=BalanceSnapshot.Source.CALCULATED)
    rows = _rows(member, proposal)
    assert rows[0]["title"] == "SYN balance keep · 2026-03-01" and rows[0]["selectable"]
    assert rows[0]["changes"] == [{"label": "Balance", "before": "50.00 USD", "after": "60.00 USD"},
                                  {"label": "Note", "before": "SYN old note", "after": "SYN new note"}]
    assert _state(rows[1]) == ("SYN balance change · 2026-03-01", CHANGED, False)
    _assert_generic([rows[2]], "Record a balance", "This account is not available.")
    assert _state(rows[3]) == ("SYN balance archived · 2026-03-01", ACCOUNT_ARCHIVED, False) and not rows[3]["url"]
    assert _state(rows[4]) == ("SYN balance synced · 2026-03-01", SIMPLEFIN_DATE, False)
    assert _state(rows[5]) == ("SYN balance keep · 2026-02-01", "Balance 70.00 USD", True)
    assert rows[6]["error"] and not rows[6]["selectable"]


@pytest.mark.parametrize("kind", [Kind.PLANNED_ITEMS, Kind.SET_BUDGETS, Kind.NOTES, Kind.BALANCES])
def test_a_card_hides_every_shared_row_once_the_member_leaves_the_household(member, kind):
    proposal = ITEM_CARDS[kind][0](member, SMALL, "SYN")
    PlannedItem.objects.update(scope="household", household=member.household)
    Membership.objects.filter(person=member.person).update(ended_at=timezone.now())
    for row in _rows(member, proposal):
        assert row["unavailable"] and not row["selectable"] and not row["url"] and "SYN" not in row["title"]


# --- Criterion 2: the figures a resolved card shows, after a real Apply -------


def _card_html(member, proposal):
    html = member.client.get(f"{reverse('chat')}?c={proposal.conversation_id}").content.decode()
    match = re.search(rf'<section id="proposal-{proposal.pk}"[^>]*>.*?</section>', html, re.DOTALL)
    assert match
    return match.group(0)


@pytest.mark.parametrize("ticked, line", [([0, 1, 2], "Applied 3 of 3 items."), ([0, 2], "Applied 2 of 3 items.")])
def test_an_applied_card_counts_the_items_it_proposed_even_once_they_are_hidden(member, ticked, line):
    proposal = _notes_card(member, 3, "SYN")
    _apply(member.client, proposal, ticked=ticked)
    proposal.refresh_from_db()
    assert proposal.status == AiProposal.Status.APPLIED
    assert line in _card_html(member, proposal)
    # The count is the card's own, so losing sight of the rows does not change it.
    _hide(Account.objects.get())
    html = _card_html(member, proposal)
    assert line in html and "Notes</strong>" in html and "Open transactions" in html and "SYN" not in html


def test_a_dismissed_and_a_stale_card_keep_their_status_line(member):
    dismissed = _notes_card(member, 3, "SYN one")
    member.client.post(reverse("chat-proposal-dismiss", args=[dismissed.pk]))
    assert "Dismissed." in _card_html(member, dismissed)
    stale = _notes_card(member, 3, "SYN two")
    Transaction.objects.update(note="Edited since")
    _apply(member.client, stale, ticked=[0, 1, 2])
    stale.refresh_from_db()
    assert stale.status == AiProposal.Status.STALE
    assert "None of the ticked items could be applied." in _card_html(member, stale)


@pytest.mark.parametrize("tool, args", [
    ("propose_set_category", {"category": "Dining"}), ("propose_add_tags", {"tags": ["SYN tag"]})])
def test_a_resolved_transaction_card_still_counts_only_the_rows_the_member_can_see(member, tool, args):
    _category(member.household)
    shown, [hidden] = _txns(member, 2, label="SYN shown"), _txns(member, 1, label="SYN secret")
    proposal = _suggest(member, tool, {"transaction_ids": [txn.pk for txn in (*shown, hidden)], **args})
    member.client.post(reverse("chat-proposal-apply", args=[proposal.pk]))
    assert re.search(r"(on|to) 3 transactions:", _card_html(member, proposal))
    _hide(hidden.account)
    html = _card_html(member, proposal)
    assert re.search(r"(on|to) 2 transactions:", html) and "Applied to 3." in html
