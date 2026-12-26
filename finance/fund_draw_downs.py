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
gone the same draw-down counts again, unless another payment took its date.
"""

import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .audit_services import append_event, owned_audience
from .lifecycle_services import lock_ledger_writer
from .fund_services import put_back
from .funds import (
    assigned_minor,
    countable_outflows,
    fund_reader,
    funds_with_transfers,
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


def _put_back_transfer(goal, reader, entry, *, drawn_again=0):
    """Undo one draw-down whose payment is half of a transfer; False when its account has no room, so it waits."""
    try:
        put_back(reader, goal, entry, by=None, drawn_again=drawn_again)
    except (ValidationError, PermissionDenied):
        return False
    _record_draw_down(goal, reader, entry.transaction_id, operation="fund_put_back")
    return True


def _draw_again(goal, reader, entry):
    """Count a draw-down that the app had put back, for at most what the fund holds now.

    Not when another payment has taken its date: a date is paid once.
    """
    if entry.planned_item_id is not None:
        _retire_stale(goal, entry.planned_item_id, entry.occurrence_date)
        if FundEntry.objects.filter(
            goal=goal, planned_item=entry.planned_item_id, occurrence_date=entry.occurrence_date,
            kind=FundEntry.Kind.DRAW_DOWN, undone_at__isnull=True,
        ).exists():
            return
    entry.amount_minor = max(entry.amount_minor, -max(assigned_minor(goal), 0))
    entry.undone_at = None
    entry.by_app = False
    entry.save(update_fields=("amount_minor", "undone_at", "by_app"))
    _record_draw_down(goal, reader, entry.transaction_id, operation="fund_drawn_again")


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
        _put_back_transfer(goal, reader, entry)
    for entry in unmarked.order_by("entry_date", "pk"):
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
        # An empty fund still records the payment (drawing nothing), so money
        # assigned later is never taken for an occurrence already paid.
        held = max(assigned_minor(goal), 0)
        # A transfer that waits for room gives its date to the real payment, which takes the money right away.
        waiting = transfer_draw_downs(goal).filter(planned_item=item, occurrence_date=occurrence).first()
        rest = 0
        if waiting is not None:
            returned = -waiting.amount_minor
            held += returned
            drawn = min(abs(txn.amount_minor), held)
            if not _put_back_transfer(goal, reader, waiting, drawn_again=drawn):
                # What the payment leaves has no room either. It is taken out below, so the fund holds what it held.
                rest = returned - drawn
                _put_back_transfer(goal, reader, waiting, drawn_again=returned)
        _retire_stale(goal, item, occurrence)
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
        if rest:
            FundEntry.objects.create(
                goal=goal, kind=FundEntry.Kind.RELEASE, reason=FundEntry.Reason.BALANCE_DROP, amount_minor=-rest,
                entry_date=txn.transaction_date, by_app=True,
            )
            _record_draw_down(goal, reader, txn.pk, operation="fund_rest_released")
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
    since. Returns the new draw-downs only. `transaction_ids` narrows the
    search to given rows. One fund's failure is logged by id and error type only and the rest still run.
    """
    today = today or timezone.localdate()
    moved = funds_with_transfers(transaction_ids=transaction_ids, put_back=True)
    goal_ids = list(
        SavingsGoal.objects.filter(
            Q(
                share_of_account=True,
                funds_planned_item__isnull=False,
                funds_planned_item__enabled=True,
                status=SavingsGoal.Status.ACTIVE,
            )
            | Q(pk__in=moved.order_by().values("pk"))
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    created = []
    for goal_id in goal_ids:
        try:
            with transaction.atomic():
                goal = _lock_fund(goal_id)
                if goal is None:
                    continue
                _follow_transfer_marks(goal, transaction_ids=transaction_ids)
                created.extend(draw_down_goal(goal, today=today, transaction_ids=transaction_ids))
        except Exception as exc:  # One fund must not stop the others.
            from .pass_isolation import database_unavailable

            if database_unavailable(exc):
                raise
            logger.error("Fund draw-down for goal %s failed (%s).", goal_id, type(exc).__name__)
    return created
