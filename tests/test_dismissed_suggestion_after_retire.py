"""A dismissed recurring suggestion stays dismissed when SimpleFIN replaces its charges (#1047).

The SimpleFIN row is the same charge, so the dismissal covers it as before. A
dismissal still says nothing about charges that came later. All data is synthetic.
"""

import random
from datetime import date, timedelta

import pytest
from django.utils import timezone

from finance import simplefin_services
from finance.chat.proposals import apply_proposal
from finance.csv_import.services import undo_import_batch
from finance.models import (
    AiConversation,
    AiConversationMessage,
    AiProposal,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
)
from finance.recurring_services import (
    _fingerprint,
    confirm_recurring_series,
    dismiss_recurring_series,
    refresh_recurring_series,
)
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row
from tests.sync_races import run_during_sync

NAME = "SYN GYM"
OTHER_NAME = "SYNFIT CLUB DOWNTOWN"
FILED = (7, 8, 9, 10)


def gym(month, description=NAME):
    return Row(date(2026, month, 5), -4000, description, "", "")


class Card:
    """A card with four monthly charges from a file, all provisional, and the suggestion they make."""

    def __init__(self, *, alone=False):
        self.owner = ledger.make_member()
        self.partner = ledger.make_member("partner")
        self.account = ledger.make_account(
            self.owner, "credit_card", household=None if alone else ledger.make_household(self.owner, self.partner)
        )
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 7, 1))
        self.file(*FILED)

    def file(self, *months):
        ledger.import_rows(self.owner, self.account, APPLE_CARD, [gym(month) for month in months])

    def sync(self, *months, description=NAME):
        ledger.sync(self.owner, self.connection, [(f"m{month}", gym(month, description)) for month in months])

    def suggestion(self, person):
        refresh_recurring_series(person)
        return RecurringSeries.objects.get(person=person, status="suggested")

    def ids(self):
        rows = Transaction.objects.filter(account=self.account, status="active").order_by("transaction_date")
        return list(rows.values_list("pk", flat=True))


def shown(person):
    """The series a member still sees as suggestions or bills."""
    return list(RecurringSeries.objects.filter(person=person).exclude(status="dismissed"))


def charges(series):
    rows = RecurringSeriesMember.objects.filter(series=series).order_by("transaction__transaction_date")
    return list(rows.values_list("transaction_id", flat=True))


def chat_answer(suggestion, answer):
    """A chat card that offers to confirm or dismiss a suggestion."""
    conversation = AiConversation.objects.create(member=suggestion.person, expires_at=timezone.now() + timedelta(days=1))
    return AiProposal.objects.create(
        conversation=conversation, kind=AiProposal.Kind.RECURRING,
        message=AiConversationMessage.objects.create(conversation=conversation, role="assistant", content="SYN"),
        payload={"items": [{
            "id": suggestion.pk, "action": answer,
            "before": {"status": suggestion.status, "fingerprint": suggestion.fingerprint},
        }]},
    )


@pytest.fixture
def card(db):
    return Card()


@pytest.mark.parametrize("description", [NAME, OTHER_NAME], ids=["same-name", "other-name"])
@pytest.mark.parametrize("months", [(7,), (10,), (8, 9), FILED], ids=["first", "last", "two", "all"])
def test_a_dismissed_suggestion_stays_dismissed_whichever_charges_are_replaced(card, months, description):
    dismissed = card.suggestion(card.owner)
    dismiss_recurring_series(card.owner, dismissed.pk)

    card.sync(*months, description=description)
    refresh_recurring_series(card.owner)

    assert shown(card.owner) == []
    dismissed.refresh_from_db()
    assert (dismissed.status, charges(dismissed)) == ("dismissed", card.ids())


def test_it_stays_dismissed_when_the_charges_are_replaced_one_sync_at_a_time(card):
    dismissed = card.suggestion(card.owner)
    dismiss_recurring_series(card.owner, dismissed.pk)
    for count in range(1, len(FILED) + 1):
        card.sync(*FILED[:count])
        assert shown(card.owner) == []
    assert charges(dismissed) == card.ids()


def test_the_dismissal_is_still_known_by_its_charges_when_one_was_added_by_hand(card):
    dismissed = card.suggestion(card.owner)
    RecurringSeriesMember.objects.filter(series=dismissed, transaction_id=card.ids()[3]).update(source="manual")
    dismiss_recurring_series(card.owner, dismissed.pk)

    card.sync(10)

    dismissed.refresh_from_db()
    assert charges(dismissed) == card.ids()
    assert dismissed.fingerprint == _fingerprint(card.ids())
    assert shown(card.owner) == []


def test_each_members_own_answer_counts_when_another_member_syncs(card):
    """The partner dismissed it and the owner, who syncs, did not."""
    kept = card.suggestion(card.owner)
    dismiss_recurring_series(card.partner, card.suggestion(card.partner).pk)

    card.sync(10)
    refresh_recurring_series(card.partner)

    assert shown(card.partner) == []
    assert shown(card.owner) == [kept]
    assert charges(kept) == card.ids()


@pytest.mark.parametrize("months", [(), (10,), FILED], ids=["none", "last", "all"])
def test_a_later_charge_is_judged_the_same_with_and_without_a_replaced_charge(card, months):
    """Today a new charge after a dismissed run suggests the longer run again; a sync must not change that."""
    dismissed = card.suggestion(card.owner)
    dismiss_recurring_series(card.owner, dismissed.pk)
    if months:
        card.sync(*months)

    card.file(11)
    refresh_recurring_series(card.owner)

    (again,) = shown(card.owner)
    assert (again.status, charges(again)) == ("suggested", card.ids())
    assert RecurringSeries.objects.get(pk=dismissed.pk).status == "dismissed"


@pytest.mark.parametrize("confirm", [False, True], ids=["open", "confirmed"])
@pytest.mark.parametrize("months", [(7,), (8,), (9,), (10,), (11,), FILED, (*FILED, 11)], ids=str)
def test_a_longer_bill_keeps_a_replaced_charge_the_dismissed_one_also_holds(card, months, confirm):
    """The later charge came before the sync, so the dismissed suggestion and the longer bill share four charges."""
    dismissed = card.suggestion(card.owner)
    dismiss_recurring_series(card.owner, dismissed.pk)
    card.file(11)
    refresh_recurring_series(card.owner)
    (bill,) = shown(card.owner)
    if confirm:
        confirm_recurring_series(card.owner, bill.pk)
    assert charges(bill) == card.ids()

    card.sync(*months)
    refresh_recurring_series(card.owner)

    (after,) = shown(card.owner)
    assert (after.pk, after.status) == (bill.pk, "confirmed" if confirm else "suggested")
    assert charges(after) == card.ids()
    assert charges(dismissed) == card.ids()[:4]


def test_the_dismissal_still_holds_once_the_later_charge_is_undone(card):
    dismiss_recurring_series(card.owner, card.suggestion(card.owner).pk)
    later = ledger.import_rows(card.owner, card.account, APPLE_CARD, [gym(11)]).batch
    refresh_recurring_series(card.owner)
    card.sync(8)
    assert [charges(bill) for bill in shown(card.owner)] == [card.ids()]

    undo_import_batch(card.owner, card.account.pk, later.pk)
    refresh_recurring_series(card.owner)

    assert shown(card.owner) == []


def test_a_different_bill_from_the_same_merchant_is_still_suggested(card):
    dismissed = card.suggestion(card.owner)
    dismiss_recurring_series(card.owner, dismissed.pk)
    card.sync(10)

    lessons = [Row(date(2026, month, 20), -15_000, NAME, "", "") for month in FILED]
    ledger.import_rows(card.owner, card.account, APPLE_CARD, lessons)
    refresh_recurring_series(card.owner)

    (suggested,) = shown(card.owner)
    assert suggested.typical_amount_minor == -15_000
    assert not set(charges(suggested)) & set(charges(dismissed))


def _random_history(seed):
    """Four charges, a dismissal, then files, answers and syncs in any order; one price, so detection has no ties."""
    rng = random.Random(seed)
    history = [("file", FILED), ("dismiss", None), ("file", (11,))]
    for _ in range(6):
        step = rng.choice(["file", "dismiss", "confirm", "sync", "sync", "sync"])
        history.append((step, tuple(sorted(rng.sample(range(1, 12), 1 if step == "file" else 5)))))
    return history


def _bills_after(username, history, *, with_syncs):
    """Every series the member ends up with, each with the days of its charges."""
    owner = ledger.make_member(username)
    account = ledger.make_account(owner, "credit_card")
    connection = ledger.link_simplefin(owner, account, date(2026, 1, 1))
    filed = set()
    for step, months in history:
        if step == "file":
            ledger.import_rows(owner, account, APPLE_CARD, [gym(month) for month in months if month not in filed])
            filed.update(months)
        elif step == "sync" and with_syncs:
            ledger.sync(owner, connection, [(f"m{month}", gym(month)) for month in months if month in filed])
        elif step != "sync":
            answer = dismiss_recurring_series if step == "dismiss" else confirm_recurring_series
            for suggestion in RecurringSeries.objects.filter(person=owner, status__in=("suggested", "possible")):
                answer(owner, suggestion.pk)
        refresh_recurring_series(owner)
    days = "transaction__transaction_date"
    return sorted(
        (bill.status, list(bill.members.order_by(days).values_list(days, flat=True)))
        for bill in RecurringSeries.objects.filter(person=owner)
    )


@pytest.mark.django_db
@pytest.mark.parametrize("seed", range(8))
def test_a_sync_that_only_replaces_charges_changes_no_bill_and_no_dismissal(seed):
    """The same history with and without its syncs, whatever happened in between."""
    history = _random_history(seed)
    filed_only = _bills_after("filed", history, with_syncs=False)
    assert _bills_after("synced", history, with_syncs=True) == filed_only, history


def test_a_replaced_charge_keeps_what_simplefin_sent(card):
    """Following a dismissal changes no amount, date or category."""
    dismiss_recurring_series(card.owner, card.suggestion(card.owner).pk)
    values = ("transaction_date", "amount_minor", "category_id", "status")
    filed = list(Transaction.objects.filter(pk__in=card.ids()).order_by("pk").values_list(*values[:3]))

    card.sync(*FILED)

    active = Transaction.objects.filter(status="active").order_by("transaction_date").values_list(*values[:3])
    retired = Transaction.objects.filter(status="archived").order_by("transaction_date").values_list(*values[:3])
    assert list(active) == filed
    assert list(retired) == filed


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("pause_at", ["_carry_member_work", "move_alerts_to_replacements"])
@pytest.mark.parametrize("alone", [True, False], ids=["no-household", "household"])
def test_dismissing_during_the_sync_that_replaces_a_charge(alone, pause_at):
    """Also just after the sync moved what members chose, when a dismissal would come too late to move."""
    card = Card(alone=alone)
    suggestion = card.suggestion(card.owner)

    outcomes = run_during_sync(
        lambda: dismiss_recurring_series(card.owner, suggestion.pk), lambda: card.sync(10), pause_at=pause_at
    )

    assert outcomes == {"action": "ok", "sync": "ok"}
    refresh_recurring_series(card.owner)
    assert shown(card.owner) == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("alone", [True, False], ids=["no-household", "household"])
def test_a_page_that_refreshes_during_the_sync_does_not_bring_it_back(alone):
    card = Card(alone=alone)
    dismiss_recurring_series(card.owner, card.suggestion(card.owner).pk)
    assert run_during_sync(lambda: refresh_recurring_series(card.owner), lambda: card.sync(10)) == {
        "action": "ok", "sync": "ok",
    }
    refresh_recurring_series(card.owner)
    assert shown(card.owner) == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("answer, status", [("confirm", "confirmed"), ("dismiss", "dismissed")])
def test_answering_on_a_chat_card_during_a_sync_does_not_deadlock(answer, status):
    """The card holds the accounts while it answers, so a member with no household must queue before it takes them."""
    card = Card(alone=True)
    suggestion = card.suggestion(card.owner)
    proposal = chat_answer(suggestion, answer)

    # The sync has its own lock and has not taken the accounts yet.
    outcomes = run_during_sync(
        lambda: apply_proposal(card.owner, proposal.pk), card.sync,
        module=simplefin_services, pause_at="lock_refund_dependency_accounts",
    )

    assert outcomes == {"action": "ok", "sync": "ok"}
    assert RecurringSeries.objects.get(pk=suggestion.pk).status == status
