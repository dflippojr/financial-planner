"""Automatic draw-down of a sinking fund when its planned expense posts (#670).

A transaction pays an occurrence of the fund's linked planned item when it:
- is an active cash-flow outflow on an active account the fund may read: a
  household fund reads only its household's accounts, a private fund only the
  accounts its owner can see; it is not a transfer leg or an untracked transfer;
- is dated on or after the day the item was linked, and within the cadence
  tolerance recurring detection uses (3 days weekly to monthly, 4 quarterly,
  5 annual and one-time) of one of the item's occurrences;
- is within 25% of the item's amount, the recurring amount band;
- and shares a sign of identity with the item: the item's category, the
  merchant of the recurring series the item replaces, or the item's name
  inside the description (compared by their letters, reference codes included).

A payment from before the link settles the due date it was for by the same
rules, but draws nothing. Each payment pays at most one date of one bill, the
one it fits best, whichever fund is asked first (`funds.matched_payments`, #1090).

Each occurrence of the linked item draws at most once (a fund relinked to
another item starts afresh) and each transaction at most once ever. The
draw-down is the transaction's amount, capped at what the fund holds, so a fund
never goes below zero. A draw-down whose transaction is later archived (an
undone import) stops counting; a re-imported copy can then draw the occurrence.

A recorded payment can turn out to be half of a transfer (#1111). The next pass
then undoes the draw-down as a member would, by the same rule: the account must
have room for the money (`fund_services.put_back`). Without room the draw-down
waits, and the fund's page and an alert say why. Either way it no longer pays
its date (`funds.paid_by_transfer`), so the real payment can. When the mark is
gone the same draw-down counts again and takes its date back: from a transfer
that waits, or from a payment that the fund recorded later. That payment is let
go: it is matched again like one that no fund has recorded, so it can pay
another bill. Only a member's undo keeps a payment from every bill for good.
"""

import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from .audit_services import append_event, owned_audience
from .lifecycle_services import lock_ledger_writer
from .fund_services import put_back
from .funds import (
    assigned_minor,
    countable_outflows,
    fund_reader,
    funds_with_transfers,
    left_over,
    linked_item,
    matched_payments,
    put_back_draw_downs,
    transfer_draw_downs,
)
from .models import (
    AuditEvent,
    FundEntry,
    SavingsGoal,
    Transaction,
)

logger = logging.getLogger(__name__)


def _retire_stale(goal, item, occurrence):
    """A live draw-down for this occurrence whose transaction was archived gives way to a new one."""
    FundEntry.objects.filter(
        goal=goal, planned_item=item, kind=FundEntry.Kind.DRAW_DOWN, occurrence_date=occurrence,
        undone_at__isnull=True
    ).filter(transaction__status=Transaction.Status.ARCHIVED).update(undone_at=timezone.now())


def _record_draw_down(goal, reader, transaction_id, *, operation=None):
    append_event(
        action=AuditEvent.Action.RECORD_EDITED,
        actor=None,
        actor_kind=AuditEvent.ActorKind.SCHEDULER,
        effective_member=reader,
        target_type=AuditEvent.TargetType.GOAL,
        target_id=goal.pk,
        changed_fields=("assigned",),
        metadata={"transaction_id": transaction_id} | ({"operation": operation} if operation else {}),
        source=AuditEvent.Source.JOB,
        verified=True,
        **owned_audience(goal),
    )


def _put_back(goal, reader, entry, *, drawn_again=0, operation="fund_put_back"):
    """Undo one draw-down for the app; False when its account has no room, so it stays."""
    try:
        put_back(reader, goal, entry, by=None, drawn_again=drawn_again)
    except (ValidationError, PermissionDenied):
        return False
    _record_draw_down(goal, reader, entry.transaction_id, operation=operation)
    return True


def _let_go(entry):
    """Free the payment of an undone draw-down for any bill it fits; the line stays in the fund's history."""
    entry.transaction = None
    entry.save(update_fields=("transaction",))


def _hand_over(goal, reader, holder, amount, *, waits):
    """Undo the draw-down that holds a date, for a payment of `amount` that takes the date over.

    The payment takes its money out of the fund at once, so only what it leaves
    of the undone draw-down needs room. Without it, a payment that counts keeps
    the date and None is returned; with it, that payment is let go. A transfer
    that `waits` paid nothing, so it gives the date away all the same: returns
    the rest that has no room, for `_release_rest`, once the payment is counted.
    """
    rest = left_over(assigned_minor(goal), holder, amount)
    returned = -holder.amount_minor
    operation = "fund_put_back" if waits else "fund_gave_way"
    if _put_back(goal, reader, holder, drawn_again=returned - rest, operation=operation):
        if not waits:
            _let_go(holder)
        return 0
    if not waits:
        return None
    _put_back(goal, reader, holder, drawn_again=returned)
    return rest


def _release_rest(goal, reader, rest, transaction_id, on):
    """Take out what `_hand_over` found no room for, so the fund holds what it held."""
    if not rest:
        return
    FundEntry.objects.create(
        goal=goal, kind=FundEntry.Kind.RELEASE, reason=FundEntry.Reason.BALANCE_DROP, amount_minor=-rest,
        entry_date=on, by_app=True,
    )
    _record_draw_down(goal, reader, transaction_id, operation="fund_rest_released")


def _draw_again(goal, reader, entry):
    """Count a draw-down that the app had put back, for at most what the fund holds now.

    A date is paid once. A transfer that waits for room gives it back, and so
    does a payment that the fund recorded later. A payment that counts but does
    not get the date is let go, so the matching can give it to any bill.
    """
    rest = 0
    if entry.planned_item_id is not None:
        _retire_stale(goal, entry.planned_item_id, entry.occurrence_date)
        # Not `_paying_draw_downs`: a waiting transfer holds the date too, and a date has one counted draw-down.
        holder = FundEntry.objects.filter(
            goal=goal, planned_item=entry.planned_item_id, occurrence_date=entry.occurrence_date,
            kind=FundEntry.Kind.DRAW_DOWN, undone_at__isnull=True,
        ).first()
        if holder is not None:
            waits = transfer_draw_downs(goal).filter(pk=holder.pk).exists()
            # One whose transaction is gone could never count again, so it keeps the date.
            if not waits and (holder.pk < entry.pk or holder.transaction is None):
                _record_draw_down(goal, reader, entry.transaction_id, operation="fund_gave_way")
                _let_go(entry)
                return
            rest = _hand_over(goal, reader, holder, -entry.amount_minor, waits=waits)
            if rest is None:
                return
    entry.amount_minor = max(entry.amount_minor, -max(assigned_minor(goal), 0))
    entry.undone_at = None
    entry.by_app = False
    entry.save(update_fields=("amount_minor", "undone_at", "by_app"))
    _record_draw_down(goal, reader, entry.transaction_id, operation="fund_drawn_again")
    _release_rest(goal, reader, rest, entry.transaction_id, entry.entry_date)


def _follow_transfer_marks(goal, *, transaction_ids=None):
    """Bring a locked fund's draw-downs in line with the transfer marks of their payments (#1111)."""
    reader, household_only = fund_reader(goal)
    if reader is None:
        return
    waiting = transfer_draw_downs(goal)
    unmarked = put_back_draw_downs(goal).filter(transaction__in=countable_outflows(goal, reader, household_only))
    if transaction_ids is not None:
        waiting = waiting.filter(transaction__in=transaction_ids)
        unmarked = unmarked.filter(transaction__in=transaction_ids)
    for entry in waiting.order_by("entry_date", "pk"):
        _put_back(goal, reader, entry)
    # The oldest date first, and of its payments the one recorded first.
    for entry in unmarked.order_by("occurrence_date", "pk"):
        _draw_again(goal, reader, entry)


def draw_down_goal(goal, *, today, transaction_ids=None):
    """Draw one fund down for each newly posted occurrence of its planned item; returns new entries."""
    item = linked_item(goal)
    if item is None or goal.planned_item_linked_on is None:
        return []
    reader, _household_only = fund_reader(goal)
    if reader is None:
        return []
    _settled, payments = matched_payments(goal, item, until=today)
    if transaction_ids is not None:
        wanted = set(transaction_ids)
        payments = {occurrence: txn for occurrence, txn in payments.items() if txn.pk in wanted}
    created = []
    for occurrence, txn in sorted(payments.items()):
        # A transfer that waits for room gives its date to the real payment, which takes the money right away.
        waiting = transfer_draw_downs(goal).filter(planned_item=item, occurrence_date=occurrence).first()
        rest = _hand_over(goal, reader, waiting, abs(txn.amount_minor), waits=True) if waiting is not None else 0
        _retire_stale(goal, item, occurrence)
        # An empty fund still records the payment (drawing nothing), so money
        # assigned later is never taken for an occurrence already paid.
        held = max(assigned_minor(goal), 0)
        entry = FundEntry.objects.create(
            goal=goal,
            kind=FundEntry.Kind.DRAW_DOWN,
            reason=FundEntry.Reason.PLANNED,
            amount_minor=-min(abs(txn.amount_minor), held),
            entry_date=txn.transaction_date,
            transaction=txn,
            planned_item=item,
            occurrence_date=occurrence,
        )
        _record_draw_down(goal, reader, txn.pk)
        _release_rest(goal, reader, rest, txn.pk, txn.transaction_date)
        created.append(entry)
    return created


def _lock_fund(goal_id):
    """Lock a fund for its draw-down, after any sync that may be replacing one of its payments; None to leave it.

    A sync moves the draw-downs of the rows it retires (#1032), so one written
    meanwhile would stay on a retired row (#1047). Every sync into an account
    the fund reads holds the locks lock_ledger_writer takes for its reader. They
    come before the goal, the order every fund write takes. A fund whose reader
    changed while this waited is left to the next pass.
    """
    goals = SavingsGoal.objects.select_related("funds_planned_item__replaces_series", "owner").filter(pk=goal_id)
    goal = goals.first()
    reader = fund_reader(goal)[0] if goal is not None else None
    if reader is None:
        return None
    lock_ledger_writer(reader)
    goal = goals.select_for_update(of=("self",)).first()
    return goal if goal is not None and fund_reader(goal)[0] == reader else None


def apply_fund_draw_downs(*, today=None, transaction_ids=None):
    """Run draw-downs for every fund with a linked planned item, each fund in its own transaction.

    A fund whose recorded payment became half of a transfer, or stopped being
    one, is brought in line first, also when it is closed or linked elsewhere
    since. All funds are, before any payment is matched: one that a fund lets go
    may pay another fund's bill. Returns the new draw-downs only.
    `transaction_ids` narrows the search to given rows. One fund's failure is
    logged by id and error type only and the rest still run.
    """
    today = today or timezone.localdate()
    moved = list(funds_with_transfers(transaction_ids=transaction_ids, put_back=True).values_list("pk", flat=True))
    failed = _each_fund(moved, lambda goal: _follow_transfer_marks(goal, transaction_ids=transaction_ids))
    goal_ids = SavingsGoal.objects.filter(
        share_of_account=True,
        funds_planned_item__isnull=False,
        funds_planned_item__enabled=True,
        status=SavingsGoal.Status.ACTIVE,
    ).exclude(pk__in=failed).order_by("pk").values_list("pk", flat=True)
    created = []
    _each_fund(
        list(goal_ids),
        lambda goal: created.extend(draw_down_goal(goal, today=today, transaction_ids=transaction_ids)),
    )
    return created


def _each_fund(goal_ids, work):
    """Do `work` on each fund, locked and in its own transaction; returns the ids of those that failed."""
    failed = []
    for goal_id in goal_ids:
        try:
            with transaction.atomic():
                goal = _lock_fund(goal_id)
                if goal is not None:
                    work(goal)
        except Exception as exc:  # One fund must not stop the others.
            from .pass_isolation import database_unavailable

            if database_unavailable(exc):
                raise
            logger.error("Fund draw-down for goal %s failed (%s).", goal_id, type(exc).__name__)
            failed.append(goal_id)
    return failed
