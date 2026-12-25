"""A member's deletion and a write that queues behind their SimpleFIN sync take the locks in one order (#1047).

A member with no household has no membership lock, so a fund's draw-down, an
answer to a suggestion and a chat card lock their SimpleFIN connection first.
The deletion reached that row only after the accounts, funds and bills, so each
could hold what the other waited for. SQLite has no row locks, so there the two
run one after the other. All data is synthetic.
"""

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection

from finance import fund_draw_downs, lifecycle_services, recurring_services
from finance.chat import proposals
from finance.lifecycle_services import delete_member_data
from finance.models import Person, SimpleFinConnection
from finance.recurring_services import dismiss_recurring_series
from tests.lock_races import race_two_transactions
from tests.test_dismissed_suggestion_after_retire import Card, chat_answer
from tests.test_fund_after_provisional_retire import PaidFund


def _daily_draw_down():
    paid = PaidFund(alone=True, drawn=False)
    return paid.owner, paid.daily_pass


def _dismissal():
    card = Card(alone=True)
    suggestion = card.suggestion(card.owner)
    return card.owner, lambda: dismiss_recurring_series(card.owner, suggestion.pk)


def _chat_card():
    card = Card(alone=True)
    proposal = chat_answer(card.suggestion(card.owner), "dismiss")
    return card.owner, lambda: proposals.apply_proposal(card.owner, proposal.pk)


# What to run, where it holds its first locks, and how it ends when the deletion came first.
WRITES = [
    pytest.param(_daily_draw_down, (fund_draw_downs, "_lock_fund"), type(None), id="daily-draw-down"),
    pytest.param(_dismissal, (recurring_services, "lock_ledger_writer"), PermissionDenied, id="dismissal"),
    pytest.param(_chat_card, (proposals, "lock_ledger_writer"), PermissionDenied, id="chat-card"),
]


def _race(first, competing, pause_module, pause_name):
    if connection.vendor == "postgresql":
        return race_two_transactions(first, competing, pause_module, pause_name)
    errors = {}
    for role, action in (("first", first), ("competing", competing)):
        try:
            action()
            errors[role] = None
        except PermissionDenied as exc:
            errors[role] = exc
    return errors


def _delete(person):
    # A copy of its own, as each request has: deleting a Person clears the id of the object it is called on.
    delete_member_data(Person.objects.get(pk=person.pk))


def _assert_deleted(person, caplog):
    assert not Person.objects.filter(pk=person.pk).exists()
    assert not SimpleFinConnection.objects.exists()
    # The daily pass logs a fund that failed and goes on, so a deadlock there shows only in the log.
    assert [record.getMessage() for record in caplog.records if "draw-down" in record.getMessage()] == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("prepare, _holds, refused", WRITES)
def test_a_write_waits_for_a_deletion_that_already_deleted_an_account(prepare, _holds, refused, caplog):
    person, write = prepare()

    errors = _race(lambda: _delete(person), write, lifecycle_services, "delete_account")

    assert (errors["first"], type(errors["competing"])) == (None, refused), errors
    _assert_deleted(person, caplog)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("prepare, holds, _refused", WRITES)
def test_a_deletion_waits_for_a_write_that_started_first(prepare, holds, _refused, caplog):
    person, write = prepare()

    errors = _race(write, lambda: _delete(person), *holds)

    assert errors == {"first": None, "competing": None}
    _assert_deleted(person, caplog)
