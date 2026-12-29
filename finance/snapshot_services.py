from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction

from .audit_services import changed_names, record, snapshot as audit_snapshot
from .lifecycle_services import lock_actor_household
from .access import DENIED, require_person
from .models import Account, AuditEvent, BalanceSnapshot
from .account_locks import lock_account


class SnapshotError(Exception):
    """Safe, non-leaking error for a rejected manual snapshot write."""


DUPLICATE_MANUAL = "A manual balance already exists for this date."


def lock_editable_account(principal, account_id):
    person = require_person(principal)
    lock_actor_household(person)
    account = lock_account(
        account_id,
        queryset=Account.objects.visible_to(principal).filter(status=Account.Status.ACTIVE, archived_at__isnull=True),
        of_self=True,
    )
    if account is None:
        raise PermissionDenied(DENIED)
    return account


def _lock_manual_snapshot(account, snapshot_id):
    snapshot = (
        BalanceSnapshot.objects.select_for_update(of=("self",))
        .filter(pk=snapshot_id, account=account, source=BalanceSnapshot.Source.MANUAL)
        .first()
    )
    if snapshot is None:
        raise PermissionDenied(DENIED)
    return snapshot


SNAPSHOT_AUDIT_FIELDS = {"date": "snapshot_date", "amount": "amount_minor", "contribution": "net_contribution_minor"}


def _record_snapshot(person, account, snapshot, action, changed=()):
    record(person, action, AuditEvent.TargetType.BALANCE, snapshot.pk, audience={"account": account}, fields=changed)


def _refresh_calculated(person, account, *, refuse_too_large=True):
    # A manual balance may be, or become, the anchor of saved calculated rows (#676).
    from .calculated_balances import refresh_calculated_balances

    try:
        refresh_calculated_balances(person, account.pk, refuse_too_large=refuse_too_large)
    except ValidationError as exc:
        raise SnapshotError(exc.messages[0]) from exc


def _apply_manual_fields(person, account, snapshot, *, snapshot_date, amount_minor, note, net_contribution_minor):
    before = audit_snapshot(snapshot, SNAPSHOT_AUDIT_FIELDS)
    note_changed = snapshot.note != note
    snapshot.snapshot_date = snapshot_date
    snapshot.amount_minor = amount_minor
    snapshot.note = note
    snapshot.net_contribution_minor = net_contribution_minor
    try:
        snapshot.save(update_fields=("snapshot_date", "amount_minor", "note", "net_contribution_minor"))
    except IntegrityError as exc:
        raise SnapshotError(DUPLICATE_MANUAL) from exc
    changed = changed_names(before, audit_snapshot(snapshot, SNAPSHOT_AUDIT_FIELDS))
    if note_changed:
        changed = sorted([*changed, "note"])
    if changed:
        _record_snapshot(person, account, snapshot, AuditEvent.Action.RECORD_EDITED, changed)
    return snapshot


@transaction.atomic
def record_manual_snapshot(principal, account_id, *, snapshot_date, amount_minor, note="", net_contribution_minor=None):
    account = lock_editable_account(principal, account_id)
    person = require_person(principal)
    existing = (
        BalanceSnapshot.objects.select_for_update(of=("self",))
        .filter(account=account, snapshot_date=snapshot_date, source=BalanceSnapshot.Source.MANUAL)
        .first()
    )
    if existing is not None:
        updated = _apply_manual_fields(
            person,
            account,
            existing,
            snapshot_date=snapshot_date,
            amount_minor=amount_minor,
            note=note,
            net_contribution_minor=net_contribution_minor,
        )
        _refresh_calculated(person, account)
        return updated
    try:
        created = BalanceSnapshot.objects.create(
            account=account,
            snapshot_date=snapshot_date,
            amount_minor=amount_minor,
            currency=account.currency,
            source=BalanceSnapshot.Source.MANUAL,
            note=note,
            net_contribution_minor=net_contribution_minor,
        )
    except IntegrityError as exc:
        raise SnapshotError(DUPLICATE_MANUAL) from exc
    _record_snapshot(person, account, created, AuditEvent.Action.RECORD_CREATED)
    _refresh_calculated(person, account)
    return created


def balance_page_values(snapshot):
    """What the edit page of a manual balance shows."""
    contribution = snapshot.net_contribution_minor
    return {
        "snapshot_date": snapshot.snapshot_date,
        "amount": Decimal(snapshot.amount_minor) / 100,
        "net_contribution": Decimal(contribution) / 100 if contribution is not None else None,
        "note": snapshot.note,
    }


@transaction.atomic
def update_manual_snapshot(
    principal, account_id, snapshot_id, *, snapshot_date, amount_minor, note="", net_contribution_minor=None, page=None
):
    """Edit a manual balance. `page` is the OpenedPage the edit came from; it stops the save to ask."""
    account = lock_editable_account(principal, account_id)
    snapshot = _lock_manual_snapshot(account, snapshot_id)
    if page is not None:
        page.check(balance_page_values(snapshot))
    person = require_person(principal)
    updated = _apply_manual_fields(
        person,
        account,
        snapshot,
        snapshot_date=snapshot_date,
        amount_minor=amount_minor,
        note=note,
        net_contribution_minor=net_contribution_minor,
    )
    _refresh_calculated(person, account)
    return updated


@transaction.atomic
def delete_manual_snapshot(principal, account_id, snapshot_id):
    account = lock_editable_account(principal, account_id)
    snapshot = _lock_manual_snapshot(account, snapshot_id)
    target_id = snapshot.pk
    snapshot.delete()
    person = require_person(principal)
    record(person, AuditEvent.Action.RECORD_DELETED, AuditEvent.TargetType.BALANCE, target_id,
           audience={"account": account})
    _refresh_calculated(person, account, refuse_too_large=False)
