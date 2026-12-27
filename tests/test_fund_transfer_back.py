"""A recorded payment that turns out to be half of a transfer goes back into its fund by itself (#1111).

The daily pass puts the money back and draws it down again when the mark goes.
All data is synthetic.
"""

import re
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance import fund_draw_downs, fund_projection, fund_services
from finance.audit_services import purge_old_events
from finance.bills_calendar import calendar_inputs
from finance.fund_draw_downs import apply_fund_draw_downs
from finance.fund_projection import apply_fund_set_asides
from finance.fund_services import (
    account_position,
    assign_to_fund,
    evaluate_fund_alerts,
    fund_history,
    release_from_fund,
    undo_draw_down,
)
from finance.funds import assigned_minor, fund_due_date
from finance.lifecycle_services import delete_member_data
from finance.models import Account, Alert, AuditEvent, FundEntry, PlannedItem, SavingsGoal, Transaction, TransferPair
from finance.planning_services import projected_months_for
from finance.savings_goal_services import set_savings_goal_archived, set_savings_goal_completed
from finance.transfer_pairing import (
    confirm_transfer_pair,
    refresh_transfer_pairs,
    restore_transfer_pair,
    undo_transfer_pair,
)
from tests.properties import harness as ledger
from tests.properties.strategies import HUNTINGTON, Row
from tests.test_sinking_funds import (
    add_balance,
    link_item,
    make_account,
    make_fund,
    make_household,
    make_item,
    make_person,
    make_transaction,
    signed_in,
)

DUE = date(2026, 12, 10)
NEXT_DUE = date(2027, 12, 10)
TODAY = date(2026, 12, 12)
BILL = 120_000


class Paid:
    """A full 1,200.00 fund that recorded a payment from checking for its yearly bill, of 1,200.00 unless told."""

    def __init__(self, *, balance=300_000, payment=BILL, before=None):
        self.owner = make_person("owner")
        self.savings = make_account(self.owner)
        self.checking = make_account(self.owner, name="Synthetic Checking", account_type=Account.Type.CHECKING)
        self.brokerage = make_account(self.owner, name="Synthetic Second Savings")
        add_balance(self.savings, balance)
        self.other = before(self.owner, self.savings) if before else None
        self.fund = make_fund(self.owner, self.savings, target=BILL, target_date=DUE)
        self.item = make_item(self.owner, amount=BILL, start=DUE)
        link_item(self.fund, self.item, linked_on=date(2026, 11, 1))
        assign_to_fund(self.owner, self.fund, BILL, today=date(2026, 11, 5))
        self.payment = make_transaction(self.owner, self.checking, on=DUE, amount_minor=-payment,
                                        description="SYNTHETIC CAR INSURANCE")
        self.daily_pass()
        self.entry = FundEntry.objects.get(kind="draw_down")
        assert (self.held, self.due) == (max(BILL - payment, 0), NEXT_DUE)

    def daily_pass(self, *, today=TODAY):
        return apply_fund_draw_downs(today=today)

    @property
    def held(self):
        return assigned_minor(self.fund)

    @property
    def due(self):
        return fund_due_date(self.fund, TODAY)

    def other_half(self, description, amount=BILL):
        return make_transaction(self.owner, self.brokerage, on=date(2026, 12, 11), amount_minor=amount,
                                description=description)

    def marked_by_the_app(self):
        half = self.other_half("SYNTHETIC TRANSFER IN")
        refresh_transfer_pairs(self.owner, transaction_ids=[half.pk])
        pair = TransferPair.objects.get()
        assert pair.status == TransferPair.Status.AUTO_MARKED
        return pair

    def marked_by_a_member(self, amount=BILL):
        half = self.other_half("SYNTHETIC MONEY IN", amount)
        refresh_transfer_pairs(self.owner, transaction_ids=[half.pk])
        pair = TransferPair.objects.get()
        assert pair.status == TransferPair.Status.SUGGESTED
        return confirm_transfer_pair(self.owner, pair.pk)


@pytest.fixture
def paid(db):
    return Paid()


MARKS = [Paid.marked_by_the_app, Paid.marked_by_a_member]


@pytest.mark.parametrize("mark", MARKS)
def test_the_fund_holds_the_full_amount_again(paid, mark):
    mark(paid)
    paid.daily_pass()
    assert paid.held == BILL
    assert paid.due == DUE


@pytest.mark.parametrize("mark", MARKS)
def test_the_real_payment_then_draws_the_fund_down(paid, mark):
    mark(paid)
    paid.daily_pass()
    real = make_transaction(paid.owner, paid.checking, on=date(2026, 12, 12), amount_minor=-115_000,
                            description="SYNTHETIC CAR INSURANCE CO")
    created = paid.daily_pass()
    assert [(entry.transaction, entry.amount_minor, entry.occurrence_date) for entry in created] == [
        (real, -115_000, DUE)
    ]
    assert (paid.held, paid.due) == (5_000, NEXT_DUE)


def _entry(paid):
    """The one draw-down there is, read again: (amount, undone, who undid it)."""
    entry = FundEntry.objects.get(kind="draw_down", transaction=paid.payment)
    return entry.amount_minor, entry.undone_at is not None, entry.undone_by


def _events(paid):
    """What the audit log says about the fund's money, oldest first, once the first draw-down is recorded."""
    events = AuditEvent.objects.filter(target_type="goal", target_id=paid.fund.pk, actor_kind="scheduler")
    return [event.metadata.get("operation", "drawn") for event in events.order_by("occurred_at", "id")]


# -- the mark goes, and comes back --


def test_marked_unmarked_and_marked_again_moves_the_money_each_time_and_never_twice(paid):
    pair = paid.marked_by_a_member()
    for _round in range(2):
        for _pass in range(2):
            paid.daily_pass()
            assert (paid.held, paid.due, _entry(paid)) == (BILL, DUE, (-BILL, True, None))
        undo_transfer_pair(paid.owner, pair.pk)
        for _pass in range(2):
            paid.daily_pass()
            assert (paid.held, paid.due, _entry(paid)) == (0, NEXT_DUE, (-BILL, False, None))
        restore_transfer_pair(paid.owner, pair.pk)
    assert FundEntry.objects.filter(kind="draw_down").count() == 1
    assert _events(paid) == ["drawn", *["fund_put_back", "fund_drawn_again"] * 2]


def test_marked_and_unmarked_between_two_passes_changes_nothing(paid):
    pair = paid.marked_by_the_app()
    undo_transfer_pair(paid.owner, pair.pk)
    paid.daily_pass()
    assert (paid.held, _entry(paid), _events(paid)) == (0, (-BILL, False, None), ["drawn"])


@pytest.mark.parametrize("when", ["before the mark", "while it is marked"])
def test_a_draw_down_a_member_undid_by_hand_stays_undone(paid, when):
    if when == "before the mark":
        undo_draw_down(paid.owner, paid.entry)
    pair = paid.marked_by_a_member()
    if when == "while it is marked":
        undo_draw_down(paid.owner, paid.entry)
    paid.daily_pass()
    undo_transfer_pair(paid.owner, pair.pk)
    paid.daily_pass()
    assert (paid.held, _entry(paid)) == (BILL, (-BILL, True, paid.owner))
    assert _events(paid) == ["drawn"]


def test_the_first_payment_takes_its_date_back_when_its_mark_goes(paid):
    """Both payments count then, and a date is paid once: by the one the fund recorded first, as without any mark."""
    pair = paid.marked_by_a_member()
    paid.daily_pass()
    real = make_transaction(paid.owner, paid.checking, on=date(2026, 12, 12), amount_minor=-115_000,
                            description="SYNTHETIC CAR INSURANCE CO")
    paid.daily_pass()
    assert (paid.held, paid.due) == (5_000, NEXT_DUE)
    undo_transfer_pair(paid.owner, pair.pk)
    for _pass in range(2):
        paid.daily_pass()
        assert (paid.held, paid.due, _entry(paid)) == (0, NEXT_DUE, (-BILL, False, None))
    assert _events(paid) == ["drawn", "fund_put_back", "drawn", "fund_gave_way", "fund_drawn_again"]
    page = signed_in(paid.owner).get(reverse("savings-goal-fund", args=[paid.fund.pk])).content.decode()
    assert "this payment does not pay this date" in page and "marked as half of a transfer" not in page

    # A member says that the first one is not this bill's payment: the other one counts again.
    undo_draw_down(paid.owner, paid.entry)
    paid.daily_pass()
    assert (paid.held, paid.due) == (5_000, NEXT_DUE)
    assert FundEntry.objects.get(kind="draw_down", undone_at=None).transaction == real


@pytest.mark.parametrize("room", [True, False])
@pytest.mark.parametrize(("first", "second"), [(BILL, BILL), (BILL, 115_000), (115_000, BILL)])
def test_a_corrected_mark_gives_the_date_back_to_the_payment(db, first, second, room):
    """The verifier's case (PR 1112): the second payment was the transfer, the first one paid the bill."""
    paid = Paid(payment=first)
    wrong = paid.marked_by_a_member(first)
    paid.daily_pass()
    later = make_transaction(paid.owner, paid.checking, on=TODAY, amount_minor=-second,
                             description="SYNTHETIC CAR INSURANCE CO")
    paid.daily_pass()
    if not room:
        trip = make_fund(paid.owner, paid.savings, name="Synthetic Trip")
        assign_to_fund(paid.owner, trip, account_position(paid.savings, today=TODAY).unassigned_minor, today=TODAY)
    undo_transfer_pair(paid.owner, wrong.pk)
    if first != second:
        make_transaction(paid.owner, paid.brokerage, on=TODAY, amount_minor=second, description="SYNTHETIC MONEY IN")
    refresh_transfer_pairs(paid.owner, transaction_ids=[later.pk])
    (pair,) = TransferPair.objects.filter(status="suggested")
    assert later.pk in (pair.leg_a_id, pair.leg_b_id)
    confirm_transfer_pair(paid.owner, pair.pk)
    # What the first payment leaves goes back into the fund, or out of it when the account has no room.
    left = BILL - first
    for _pass in range(3):
        paid.daily_pass()
        assert (paid.held, paid.due) == (left if room else 0, NEXT_DUE)
    rests = FundEntry.objects.filter(goal=paid.fund, kind="release").values_list("amount_minor", "by_app")
    assert list(rests) == ([] if room or not left else [(-left, True)])
    evaluate_fund_alerts(today=TODAY)
    assert not Alert.objects.filter(dedupe_key__startswith="fund-put-back:").exists()


@pytest.mark.parametrize("second_first", [False, True])
@pytest.mark.parametrize("marked", [False, True])
def test_a_payment_that_gives_way_still_pays_its_own_bill(db, marked, second_first):
    """The verifier's case (PR 1112): two similar bills, and the second one's payment took the first one's date."""
    second_due = date(2026, 12, 12)

    def second_fund(owner, savings):
        fund = make_fund(owner, savings, name="Synthetic Second Car", target=115_000, target_date=second_due)
        link_item(fund, make_item(owner, amount=115_000, start=second_due), linked_on=date(2026, 11, 2))
        assign_to_fund(owner, fund, 115_000, today=date(2026, 11, 5))
        return fund

    paid = Paid(balance=600_000, before=second_fund if second_first else None)
    second = paid.other or second_fund(paid.owner, paid.savings)
    if marked:
        wrong = paid.marked_by_a_member()
        paid.daily_pass()
    # The second car's bill posts while the first car's payment is wrongly marked.
    make_transaction(paid.owner, paid.checking, on=date(2026, 12, 11), amount_minor=-118_000,
                     description="SYNTHETIC CAR INSURANCE CO")
    paid.daily_pass()
    if marked:
        undo_transfer_pair(paid.owner, wrong.pk)
        # One pass is enough, whichever fund it comes to first.
        paid.daily_pass()
    assert (paid.held, paid.due) == (0, NEXT_DUE)
    assert (assigned_minor(second), fund_due_date(second, TODAY)) == (0, date(2027, 12, 12))


def test_drawing_again_takes_no_more_than_the_fund_holds_now(paid):
    pair = paid.marked_by_a_member()
    paid.daily_pass()
    release_from_fund(paid.owner, paid.fund, 90_000, today=TODAY)
    undo_transfer_pair(paid.owner, pair.pk)
    paid.daily_pass()
    assert (paid.held, _entry(paid)) == (0, (-30_000, False, None))


def test_a_payment_marked_as_an_untracked_transfer_stays_as_it_was(paid):
    # The owner's decision names a transfer between two accounts. This mark has no second half.
    Transaction.objects.filter(pk=paid.payment.pk).update(untracked_transfer=True)
    paid.daily_pass()
    assert (paid.held, _entry(paid)) == (0, (-BILL, False, None))


# -- no room --


@pytest.fixture
def no_room(db):
    """The money of the draw-down went to a second fund, which leaves 200.00 in the account."""
    paid = Paid(balance=140_000)
    paid.other = make_fund(paid.owner, paid.savings, name="Synthetic Trip")
    assign_to_fund(paid.owner, paid.other, BILL, today=TODAY)
    paid.pair = paid.marked_by_a_member()
    paid.daily_pass()
    return paid


def test_without_room_nothing_is_put_back_and_the_member_sees_what_is_missing_and_why(no_room):
    assert (no_room.held, _entry(no_room), _events(no_room)) == (0, (-BILL, False, None), ["drawn"])
    assert account_position(no_room.savings, today=TODAY).unassigned_minor == 20_000

    page = signed_in(no_room.owner).get(reverse("savings-goal-fund", args=[no_room.fund.pk])).content.decode()
    assert "is half of a transfer, so it did not pay the bill." in page
    assert ("Undoing would put 1,200.00 USD back, more than Synthetic Cash Plus&#x27;s unassigned balance of "
            "200.00 USD.") in page
    assert "Put back by the app" not in page

    evaluate_fund_alerts(today=TODAY)
    evaluate_fund_alerts(today=TODAY)
    alert = Alert.objects.get(dedupe_key__startswith="fund-put-back:")
    assert (alert.recipient, alert.link) == (no_room.owner, reverse("savings-goal-fund", args=[no_room.fund.pk]))
    assert "no room" in alert.title and "1,200" not in alert.title


def test_the_money_goes_back_as_soon_as_there_is_room(no_room):
    release_from_fund(no_room.owner, no_room.other, 100_000, today=TODAY)
    no_room.daily_pass()
    assert (no_room.held, _entry(no_room)) == (BILL, (-BILL, True, None))
    assert account_position(no_room.savings, today=TODAY).unassigned_minor == 0


def _late_in_the_calendar(paid):
    (bill,) = [row for row in calendar_inputs(paid.owner, today=TODAY, selected_ids=[paid.checking.pk])
               if row.source_id == paid.item.pk]
    return bill.due_on == TODAY and DUE not in bill.paid_dates


def test_without_room_the_bill_is_unpaid_all_the_same(no_room):
    assert no_room.due == DUE
    assert _late_in_the_calendar(no_room)


@pytest.mark.parametrize("mark", MARKS)
def test_the_late_bill_is_back_in_the_calendar_from_the_mark_on(paid, mark):
    assert not _late_in_the_calendar(paid)
    mark(paid)
    assert _late_in_the_calendar(paid)
    paid.daily_pass()
    assert _late_in_the_calendar(paid)


def test_without_room_the_real_payment_takes_the_money_right_away(no_room):
    real = make_transaction(no_room.owner, no_room.checking, on=date(2026, 12, 12), amount_minor=-115_000,
                            description="SYNTHETIC CAR INSURANCE CO")
    (drawn,) = no_room.daily_pass()
    assert (drawn.transaction, drawn.amount_minor) == (real, -115_000)
    # 1,200.00 back and 1,150.00 out again: the 50.00 that stays has room.
    assert (no_room.held, no_room.due, _entry(no_room)) == (5_000, NEXT_DUE, (-BILL, True, None))
    assert account_position(no_room.savings, today=TODAY).shortfall_minor == 0


def test_a_smaller_real_payment_is_recorded_even_when_nothing_is_unassigned(no_room):
    """1,200.00 waits and 1,150.00 is paid: the 50.00 between them has no room, so it leaves the fund, and says so."""
    assign_to_fund(no_room.owner, no_room.other, 20_000, today=TODAY)
    real = make_transaction(no_room.owner, no_room.checking, on=date(2026, 12, 12), amount_minor=-115_000,
                            description="SYNTHETIC CAR INSURANCE CO")
    (drawn,) = no_room.daily_pass()
    assert (drawn.transaction, drawn.amount_minor) == (real, -115_000)
    assert (no_room.held, no_room.due, _entry(no_room)) == (0, NEXT_DUE, (-BILL, True, None))
    assert account_position(no_room.savings, today=TODAY).unassigned_minor == 0
    released = FundEntry.objects.get(goal=no_room.fund, kind="release")
    assert (released.amount_minor, released.actor, released.entry_date) == (-5_000, None, real.transaction_date)
    assert _events(no_room) == ["drawn", "fund_put_back", "drawn", "fund_rest_released"]
    page = signed_in(no_room.owner).get(reverse("savings-goal-fund", args=[no_room.fund.pk])).content.decode()
    assert "Taken out by the app: the account had no room for this rest of a transfer's money" in page
    no_room.daily_pass()
    assert (no_room.held, FundEntry.objects.filter(goal=no_room.fund).count()) == (0, 4)


def test_a_mark_removed_while_the_money_waits_leaves_the_draw_down_alone(no_room):
    undo_transfer_pair(no_room.owner, no_room.pair.pk)
    release_from_fund(no_room.owner, no_room.other, 100_000, today=TODAY)
    no_room.daily_pass()
    assert (no_room.held, no_room.due, _entry(no_room)) == (0, NEXT_DUE, (-BILL, False, None))


def test_undoing_by_hand_is_refused_for_the_same_reason(no_room):
    with pytest.raises(ValidationError) as refused:
        undo_draw_down(no_room.owner, no_room.entry)
    (row,) = [row for row in fund_history(no_room.owner, no_room.fund) if row.waiting]
    assert refused.value.messages == [row.refusal]


def test_a_waiting_transfer_does_not_end_the_late_bill_whose_date_was_corrected(no_room):
    """The payment that a fund recorded for the old date still ends the late bill, but a transfer paid nothing."""
    PlannedItem.objects.filter(pk=no_room.item.pk).update(start_date=date(2026, 12, 9))
    assert _late_in_the_calendar(no_room)
    undo_transfer_pair(no_room.owner, no_room.pair.pk)
    assert not _late_in_the_calendar(no_room)


def test_a_waiting_transfer_is_no_payment_behind_the_funding_plan(no_room):
    def accounts():
        return fund_projection._payment_account_ids(no_room.owner, {no_room.item.pk}, [no_room.fund], {})

    assert accounts() == set()
    undo_transfer_pair(no_room.owner, no_room.pair.pk)
    assert accounts() == {no_room.savings.pk, no_room.checking.pk}


def test_more_waiting_payments_add_no_query_to_the_history(no_room):
    def queries():
        with CaptureQueriesContext(connection) as captured:
            rows = fund_history(no_room.owner, no_room.fund)
        assert all(row.refusal for row in rows if row.waiting)
        return sum(row.waiting for row in rows), len(captured)

    one = queries()
    for year in (2024, 2025):
        out, back = (make_transaction(no_room.owner, account, on=date(year, 12, 10), amount_minor=amount)
                     for account, amount in ((no_room.checking, -BILL), (no_room.brokerage, BILL)))
        TransferPair.objects.create(leg_a=out, leg_b=back, kind="transfer", confidence="high", reasons=[],
                                    status="confirmed")
        FundEntry.objects.create(goal=no_room.fund, kind="assign", reason="manual", amount_minor=BILL,
                                 entry_date=out.transaction_date, actor=no_room.owner)
        FundEntry.objects.create(goal=no_room.fund, kind="draw_down", reason="planned", amount_minor=-BILL,
                                 entry_date=out.transaction_date, transaction=out, occurrence_date=out.transaction_date)
    assert (one[0], queries()) == (1, (3, one[1]))


def test_one_failing_alert_does_not_stop_the_others(no_room, caplog):
    release_from_fund(no_room.owner, no_room.other, 50_000, today=TODAY)
    second = make_fund(no_room.owner, no_room.savings, name="Synthetic Second Fund")
    item = make_item(no_room.owner, name="Synthetic Home Insurance", amount=50_000, start=DUE)
    link_item(second, item, linked_on=date(2026, 11, 1))
    assign_to_fund(no_room.owner, second, 50_000, today=TODAY)
    make_transaction(no_room.owner, no_room.checking, on=DUE, amount_minor=-50_000,
                     description="SYNTHETIC HOME INSURANCE")
    no_room.daily_pass()
    assign_to_fund(no_room.owner, no_room.other, 50_000, today=TODAY)
    half = make_transaction(no_room.owner, no_room.brokerage, on=DUE, amount_minor=50_000,
                            description="SYNTHETIC TRANSFER IN")
    refresh_transfer_pairs(no_room.owner, transaction_ids=[half.pk])
    no_room.daily_pass()
    real = fund_services.put_back_refusals

    def fails_for_the_first(goal, entries):
        if goal.pk == no_room.fund.pk:
            raise KeyError("synthetic failure")
        return real(goal, entries)

    with patch.object(fund_services, "put_back_refusals", fails_for_the_first):
        evaluate_fund_alerts(today=TODAY)
    alert = Alert.objects.get(dedupe_key__startswith="fund-put-back:")
    assert alert.title.startswith("Synthetic Second Fund:")
    assert f"goal {no_room.fund.pk} failed (KeyError)" in caplog.text


# -- history, audit and past months --


def test_the_history_and_the_audit_event_say_that_the_app_did_it(paid):
    paid.marked_by_the_app()
    (row,) = [row for row in fund_history(paid.owner, paid.fund) if row.entry.kind == "draw_down"]
    assert (row.waiting, row.refusal, row.put_back) == (True, "", False)
    paid.daily_pass()

    (row,) = [row for row in fund_history(paid.owner, paid.fund) if row.entry.kind == "draw_down"]
    assert (row.put_back, row.waiting, row.can_undo, row.entry.undone_by) == (True, False, False, None)
    page = signed_in(paid.owner).get(reverse("savings-goal-fund", args=[paid.fund.pk])).content.decode()
    assert "Put back by the app" in page and "marked as half of a transfer" in page
    event = AuditEvent.objects.get(metadata__operation="fund_put_back")
    assert (event.actor, event.actor_kind, event.source) == (None, "scheduler", "job")
    assert (event.private_owner, event.changed_fields) == (paid.owner, ["assigned"])
    assert event.metadata["transaction_id"] == paid.payment.pk


@pytest.mark.parametrize("by_hand", [False, True])
def test_a_past_month_reads_the_same_as_after_an_undo_by_hand(paid, by_hand):
    month_ends = [date(2026, 11, 30), date(2026, 12, 9), date(2026, 12, 31)]
    assert [assigned_minor(paid.fund, as_of=day) for day in month_ends] == [BILL, BILL, 0]
    if by_hand:
        undo_draw_down(paid.owner, paid.entry)
    else:
        paid.marked_by_the_app()
        paid.daily_pass(today=date(2027, 1, 15))
    assert [assigned_minor(paid.fund, as_of=day) for day in month_ends] == [BILL, BILL, BILL]


# -- funds that changed since --


def _archive(paid):
    set_savings_goal_archived(paid.owner, paid.fund, True)


def _complete(paid):
    set_savings_goal_completed(paid.owner, paid.fund, True)


def _unlink(paid):
    SavingsGoal.objects.filter(pk=paid.fund.pk).update(funds_planned_item=None, planned_item_linked_on=None)


def _relink(paid):
    other = make_item(paid.owner, name="Synthetic Other Bill", amount=BILL, start=DUE)
    SavingsGoal.objects.filter(pk=paid.fund.pk).update(
        funds_planned_item=other, planned_item_linked_on=date(2026, 12, 11)
    )


def _switch_item_off(paid):
    paid.item.enabled = False
    paid.item.save()


@pytest.mark.parametrize("change", [_archive, _complete, _unlink, _relink, _switch_item_off])
def test_a_fund_that_was_closed_or_changed_since_gets_its_money_back_too(paid, change):
    change(paid)
    pair = paid.marked_by_a_member()
    paid.daily_pass()
    assert (paid.held, _entry(paid)) == (BILL, (-BILL, True, None))
    undo_transfer_pair(paid.owner, pair.pk)
    paid.daily_pass()
    assert (paid.held, _entry(paid)) == (0, (-BILL, False, None))


def test_the_projection_counts_the_bill_of_a_closed_fund_again(paid):
    """An early payment of a fund that was archived since: the bill is spending again once it proves a transfer."""
    paid.item.start_date = date(2027, 1, 5)
    paid.item.save()
    FundEntry.objects.filter(pk=paid.entry.pk).update(occurrence_date=date(2027, 1, 5))
    _archive(paid)

    def spending():
        months = projected_months_for(paid.owner, horizon=3, today=TODAY)
        return [month.spending_minor for month in apply_fund_set_asides(paid.owner, months, today=TODAY)]

    assert spending() == [0, 0, 0]
    paid.marked_by_a_member()
    assert spending() == [BILL, 0, 0]


def test_an_archived_account_keeps_the_money_waiting(paid):
    Account.objects.filter(pk=paid.savings.pk).update(status="archived", archived_at=timezone.now())
    paid.marked_by_a_member()
    paid.daily_pass()
    assert _entry(paid) == (-BILL, False, None)
    fund = SavingsGoal.objects.get(pk=paid.fund.pk)
    (row,) = [row for row in fund_history(paid.owner, fund) if row.waiting]
    assert row.refusal == "This fund's account is archived."


def test_one_failing_fund_does_not_stop_the_others(paid, caplog):
    other = make_fund(paid.owner, paid.savings, name="Synthetic Second Fund")
    item = make_item(paid.owner, name="Synthetic Home Insurance", amount=40_000, start=DUE)
    link_item(other, item, linked_on=date(2026, 11, 1))
    assign_to_fund(paid.owner, other, 40_000, today=TODAY)
    make_transaction(paid.owner, paid.checking, on=DUE, amount_minor=-40_000, description="SYNTHETIC HOME INSURANCE")
    paid.marked_by_a_member()
    real = fund_draw_downs.put_back

    def fails_once(*args, **kwargs):
        real(*args, **kwargs)
        raise KeyError("synthetic failure")

    with patch.object(fund_draw_downs, "put_back", fails_once):
        paid.daily_pass()
    assert (paid.held, assigned_minor(other)) == (0, 0)
    assert f"goal {paid.fund.pk} failed (KeyError)" in caplog.text
    paid.daily_pass()
    assert paid.held == BILL


# -- a household fund and two members --


class Shared:
    """A household fund whose bill was paid from the household's checking account, and a second member."""

    def __init__(self):
        self.owner, self.member = make_person("owner"), make_person("member")
        self.household = make_household(self.owner, self.member)
        self.savings = make_account(self.owner, household=self.household)
        self.checking = make_account(self.owner, name="Synthetic Shared Checking", household=self.household,
                                     account_type=Account.Type.CHECKING)
        self.private = make_account(self.member, name="Synthetic Hidden Savings")
        add_balance(self.savings, 300_000)
        self.fund = make_fund(self.owner, self.savings, target=BILL, target_date=DUE, household=self.household)
        self.item = make_item(self.owner, amount=BILL, start=DUE, household=self.household)
        link_item(self.fund, self.item, linked_on=date(2026, 11, 1))
        assign_to_fund(self.owner, self.fund, BILL, today=date(2026, 11, 5))
        self.payment = make_transaction(self.owner, self.checking, on=DUE, amount_minor=-BILL,
                                        description="SYNTHETIC CAR INSURANCE")
        apply_fund_draw_downs(today=TODAY)
        self.entry = FundEntry.objects.get(kind="draw_down")
        assert self.held == 0

    @property
    def held(self):
        return assigned_minor(self.fund)

    def member_marks(self, account):
        half = make_transaction(self.member, account, on=date(2026, 12, 11), amount_minor=BILL,
                                description="SYNTHETIC MONEY IN")
        refresh_transfer_pairs(self.member, transaction_ids=[half.pk])
        pair = confirm_transfer_pair(self.member, TransferPair.objects.get().pk)
        apply_fund_draw_downs(today=TODAY)
        return pair


@pytest.mark.parametrize("page", ["savings-goals", "fund-set-asides", "savings-goal-plan", "home", "bills-calendar", "planned-items"])
def test_a_page_of_private_funds_loads_no_owner_per_fund(db, page):
    """Whose view decides about a fund's transfers is asked for every fund, so the lists bring its owner along."""
    owner = make_person("owner")
    savings = make_account(owner)
    add_balance(savings, 300_000)
    client = signed_in(owner)

    def owners_loaded():
        client.get(reverse(page))
        with CaptureQueriesContext(connection) as queries:
            assert client.get(reverse(page)).status_code == 200
        return sum('FROM "finance_person" WHERE "finance_person"."id" =' in query["sql"] for query in queries)

    loaded = []
    for number in range(3):
        fund = make_fund(owner, savings, name=f"Synthetic Fund {number}")
        link_item(fund, make_item(owner, name=f"Synthetic Bill {number}", start=date(2027, 6, 10)))
        loaded.append(owners_loaded())
    assert loaded == loaded[:1] * 3


@pytest.fixture
def shared(db):
    return Shared()


def test_another_members_mark_between_household_accounts_puts_the_money_back(shared):
    pair = shared.member_marks(shared.savings)
    assert (shared.held, _entry(shared)) == (BILL, (-BILL, True, None))
    event = AuditEvent.objects.get(metadata__operation="fund_put_back")
    assert (event.actor, event.household) == (None, shared.household)
    undo_transfer_pair(shared.owner, pair.pk)
    apply_fund_draw_downs(today=TODAY)
    assert (shared.held, _entry(shared)) == (0, (-BILL, False, None))


def test_a_pair_with_a_members_private_account_changes_nothing_and_tells_nobody(shared):
    # The household's totals still count this payment (#297), so its fund does too.
    def histories():
        pages = [signed_in(person).get(reverse("savings-goal-fund", args=[shared.fund.pk])).content.decode()
                 for person in (shared.owner, shared.member)]
        assert not any("Synthetic Hidden Savings" in page for page in pages)
        # Without the Undo form's token, which is new each time.
        return [re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "",
                       page.split('id="fund-history-heading"')[1].split("</section>")[0]) for page in pages]

    before = histories()
    shared.member_marks(shared.private)
    evaluate_fund_alerts(today=TODAY)
    assert (shared.held, _entry(shared), _events(shared)) == (0, (-BILL, False, None), ["drawn"])
    assert not Alert.objects.filter(dedupe_key__startswith="fund-put-back:").exists()
    assert histories() == before
    assert not any("transfer" in history.lower() for history in before)


def test_a_private_fund_does_not_follow_a_pair_its_owner_cannot_see(shared):
    """The owner's private fund paid from the shared account; the other member pairs that payment with a hidden one."""
    own_savings = make_account(shared.owner, name="Synthetic Own Savings")
    add_balance(own_savings, 300_000)
    fund = make_fund(shared.owner, own_savings, name="Synthetic Own Fund")
    item = make_item(shared.owner, name="Synthetic Own Policy", amount=50_000, start=DUE)
    link_item(fund, item, linked_on=date(2026, 11, 1))
    assign_to_fund(shared.owner, fund, 50_000, today=TODAY)
    make_transaction(shared.owner, shared.checking, on=DUE, amount_minor=-50_000, description="SYNTHETIC OWN POLICY")
    apply_fund_draw_downs(today=TODAY)
    assert assigned_minor(fund) == 0
    half = make_transaction(shared.member, shared.private, on=DUE, amount_minor=50_000, description="SYNTHETIC MONEY IN")
    refresh_transfer_pairs(shared.member, transaction_ids=[half.pk])
    confirm_transfer_pair(shared.member, TransferPair.objects.get().pk)
    apply_fund_draw_downs(today=TODAY)
    assert assigned_minor(fund) == 0
    assert not any(row.waiting for row in fund_history(shared.owner, fund))


def test_a_draw_down_undone_by_a_member_who_deleted_their_data_stays_undone(shared):
    undo_draw_down(shared.member, shared.entry)
    delete_member_data(shared.member)
    assert _entry(shared) == (-BILL, True, None)
    apply_fund_draw_downs(today=TODAY)
    assert (shared.held, _entry(shared)) == (BILL, (-BILL, True, None))
    (row,) = [row for row in fund_history(shared.owner, shared.fund) if row.entry.kind == "draw_down"]
    assert not row.put_back


def _draw_down_row(shared):
    (row,) = [row for row in fund_history(shared.owner, shared.fund) if row.entry.kind == "draw_down"]
    return row


@pytest.mark.parametrize("deleted", [False, True])
def test_an_app_put_back_is_drawn_again_after_a_member_deleted_their_data(shared, deleted):
    pair = shared.member_marks(shared.savings)
    assert shared.held == BILL
    if deleted:
        delete_member_data(shared.member)
    assert _draw_down_row(shared).put_back
    undo_transfer_pair(shared.owner, pair.pk)
    apply_fund_draw_downs(today=TODAY)
    assert (shared.held, fund_due_date(shared.fund, TODAY)) == (0, NEXT_DUE)


def test_an_app_put_back_is_still_known_when_the_audit_trail_has_expired(shared):
    pair = shared.member_marks(shared.savings)
    purge_old_events(now=timezone.now() + timedelta(days=settings.AUDIT_RETENTION_DAYS + 1))
    assert not AuditEvent.objects.filter(metadata__operation="fund_put_back").exists()
    delete_member_data(shared.member)
    assert _draw_down_row(shared).put_back
    undo_transfer_pair(shared.owner, pair.pk)
    apply_fund_draw_downs(today=TODAY)
    assert (shared.held, fund_due_date(shared.fund, TODAY)) == (0, NEXT_DUE)


def test_the_last_undo_decides_after_the_member_deleted_their_data(shared):
    """The app puts the money back and draws it again; then a member undoes the same draw-down by hand."""
    pair = shared.member_marks(shared.savings)
    undo_transfer_pair(shared.owner, pair.pk)
    apply_fund_draw_downs(today=TODAY)
    undo_draw_down(shared.member, _draw_down_row(shared).entry)
    delete_member_data(shared.member)
    apply_fund_draw_downs(today=TODAY)
    assert (shared.held, _entry(shared)) == (BILL, (-BILL, True, None))
    assert not _draw_down_row(shared).put_back


def test_an_app_put_back_is_known_on_the_row_that_replaced_the_payment(shared):
    shared.member_marks(shared.savings)
    synced = make_transaction(shared.owner, shared.checking, on=DUE, amount_minor=-BILL,
                              description="SYNTHETIC CAR INSURANCE")
    # What a sync does with the row it retires (provisional_rows).
    FundEntry.objects.filter(transaction=shared.payment).update(transaction=synced)
    Transaction.objects.filter(pk=shared.payment.pk).update(status="archived", archived_at=timezone.now())
    delete_member_data(shared.member)
    assert _draw_down_row(shared).put_back
    apply_fund_draw_downs(today=TODAY)
    assert (shared.held, fund_due_date(shared.fund, TODAY)) == (0, NEXT_DUE)


@pytest.mark.parametrize("by_member", [False, True])
def test_who_took_the_rest_out_is_still_known_after_a_member_deleted_their_data(shared, by_member):
    if by_member:
        # What releasing a shortfall by hand writes.
        FundEntry.objects.create(goal=shared.fund, kind="release", reason="balance_drop", amount_minor=-5_000,
                                 entry_date=TODAY, actor=shared.member)
    else:
        other = make_fund(shared.owner, shared.savings, name="Synthetic Trip", household=shared.household)
        assign_to_fund(shared.owner, other, 300_000, today=TODAY)
        shared.member_marks(shared.savings)
        make_transaction(shared.owner, shared.checking, on=date(2026, 12, 12), amount_minor=-115_000,
                         description="SYNTHETIC CAR INSURANCE CO")
        apply_fund_draw_downs(today=TODAY)
    delete_member_data(shared.member)
    (row,) = [row for row in fund_history(shared.owner, shared.fund) if row.entry.kind == "release"]
    assert (row.entry.actor, row.released_by_app) == (None, not by_member)


def test_without_room_every_member_is_told_and_no_account_of_the_pair_is_named(shared):
    other = make_fund(shared.owner, shared.savings, name="Synthetic Trip", household=shared.household)
    assign_to_fund(shared.owner, other, 300_000, today=TODAY)
    second = make_account(shared.owner, name="Synthetic Second Shared", household=shared.household)
    shared.member_marks(second)
    evaluate_fund_alerts(today=TODAY)
    alerts = Alert.objects.filter(dedupe_key__startswith="fund-put-back:")
    assert {alert.recipient for alert in alerts} == {shared.owner, shared.member}
    for person in (shared.owner, shared.member):
        page = signed_in(person).get(reverse("savings-goal-fund", args=[shared.fund.pk])).content.decode()
        assert "Its money is not back in the fund" in page and "Synthetic Second Shared" not in page


# -- a SimpleFIN row replaces either half (#1032, #1047) --

PAYMENT = Row(DUE, -BILL, "SYN CAR INSURANCE", "", "")


class Synced:
    """A paid fund whose payment and its later other half come from files; SimpleFIN then sends one of them."""

    def __init__(self, replaced, *, other_half="SYN TRANSFER IN"):
        self.owner = ledger.make_member()
        reserve = ledger.make_account(self.owner, "savings", name="Synthetic Reserve")
        self.accounts = {
            "payment": ledger.make_account(self.owner, "checking", name="Synthetic Checking"),
            "other half": ledger.make_account(self.owner, "savings", name="Synthetic Second Savings"),
        }
        self.rows = {"payment": PAYMENT, "other half": Row(date(2026, 12, 11), BILL, other_half, "", "")}
        self.replaced = replaced
        self.connection = ledger.link_simplefin(self.owner, self.accounts[replaced], date(2026, 12, 1))
        add_balance(reserve, 300_000)
        self.fund = make_fund(self.owner, reserve, target=BILL, target_date=DUE)
        link_item(self.fund, make_item(self.owner, name="Syn Car Insurance", amount=BILL, start=DUE),
                  linked_on=date(2026, 11, 1))
        assign_to_fund(self.owner, self.fund, BILL, today=date(2026, 11, 5))
        self.import_file("payment")
        self.daily_pass()
        assert self.held == 0

    @property
    def held(self):
        return assigned_minor(self.fund)

    def import_file(self, which):
        ledger.import_rows(self.owner, self.accounts[which], HUNTINGTON, [self.rows[which]])

    def daily_pass(self):
        apply_fund_draw_downs(today=TODAY)

    def sync(self):
        before = Transaction.objects.get(account=self.accounts[self.replaced], status="active")
        ledger.sync(self.owner, self.connection, [("row", self.rows[self.replaced])])
        before.refresh_from_db()
        assert before.status == "archived"

    def marked_pairs(self):
        return TransferPair.objects.excluding_income_and_spending().count()


@pytest.mark.django_db
@pytest.mark.parametrize("passes_before_the_sync", [0, 1])
@pytest.mark.parametrize("replaced", ["payment", "other half"])
def test_the_money_goes_back_once_when_simplefin_replaces_either_half(replaced, passes_before_the_sync):
    world = Synced(replaced)
    world.import_file("other half")
    for _pass in range(passes_before_the_sync):
        world.daily_pass()
        assert world.held == BILL
    world.sync()
    assert world.marked_pairs() == 1
    for _pass in range(2):
        world.daily_pass()
        assert world.held == BILL
    entry = FundEntry.objects.get(kind="draw_down")
    assert (entry.transaction.status, entry.undone_by) == ("active", None)

    # The mark goes: the draw-down is back, on the row that is active now.
    undo_transfer_pair(world.owner, TransferPair.objects.excluding_income_and_spending().get().pk)
    world.daily_pass()
    entry = FundEntry.objects.get(kind="draw_down")
    assert (world.held, entry.undone_at, entry.amount_minor) == (0, None, -BILL)


@pytest.mark.django_db
@pytest.mark.parametrize("replaced", ["payment", "other half"])
def test_a_members_mark_that_the_sync_drops_waits_for_the_member_again(replaced):
    """A sync drops the pair of a row it replaces, so without wording the app only suggests it: it is a payment again."""
    world = Synced(replaced, other_half="SYN MONEY IN")
    world.import_file("other half")
    confirm_transfer_pair(world.owner, TransferPair.objects.get().pk)
    world.daily_pass()
    assert world.held == BILL
    world.sync()
    world.daily_pass()
    assert (world.marked_pairs(), world.held) == (0, 0)
    confirm_transfer_pair(world.owner, TransferPair.objects.get(status="suggested").pk)
    world.daily_pass()
    assert (world.held, FundEntry.objects.filter(kind="draw_down").count()) == (BILL, 1)


@pytest.mark.django_db
@pytest.mark.parametrize("room", [True, False])
@pytest.mark.parametrize("amount", [BILL, 115_000])
@pytest.mark.parametrize("replaced", ["payment", "other half"])
def test_a_sync_that_drops_a_members_mark_gives_the_date_back_until_the_member_confirms_again(replaced, amount, room):
    """The real payment is recorded already; the bill stays paid, once, and the fund loses nothing it could keep."""
    world = Synced(replaced, other_half="SYN MONEY IN")
    world.import_file("other half")
    confirm_transfer_pair(world.owner, TransferPair.objects.get().pk)
    world.daily_pass()
    elsewhere = ledger.make_account(world.owner, "checking", name="Synthetic Third Checking")
    real = make_transaction(world.owner, elsewhere, on=TODAY, amount_minor=-amount,
                            description="SYN CAR INSURANCE CO")

    def paid_by():
        for _pass in range(2):
            world.daily_pass()
        assert fund_due_date(world.fund, TODAY) == NEXT_DUE
        entry = FundEntry.objects.get(kind="draw_down", undone_at=None)
        return entry.transaction == real, world.held

    assert paid_by() == (True, BILL - amount)
    world.sync()
    # The app only suggests the pair again, so the first payment counts, as if it had never been marked.
    assert (world.marked_pairs(), paid_by()) == (0, (False, 0))
    if not room:
        savings = world.fund.linked_account
        trip = make_fund(world.owner, savings, name="Synthetic Trip", target=500_000)
        assign_to_fund(world.owner, trip, account_position(savings, today=TODAY).unassigned_minor, today=TODAY)
    pair = confirm_transfer_pair(world.owner, TransferPair.objects.get(status="suggested").pk)
    # Of two equal payments the app may suggest the other one; whichever is not the transfer pays.
    real_pays = real.pk not in (pair.leg_a_id, pair.leg_b_id)
    assert real_pays or amount == BILL
    assert paid_by() == (real_pays, BILL - amount if room else 0)
    rests = list(FundEntry.objects.filter(goal=world.fund, kind="release").values_list("amount_minor", flat=True))
    assert rests == ([] if room or amount == BILL else [amount - BILL])
