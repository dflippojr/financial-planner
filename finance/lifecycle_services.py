from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import ProtectedError, Q, Subquery
from django.utils import timezone

from .access import DENIED, visible_rows
from .access import require_person
from .account_locks import refund_dependency_transaction, AccountSetGrew as _AccountSetGrew
from .account_locks import holding_accounts, lock_account, lock_refund_dependency_accounts, update_accounts
from .audit_services import append_event, cleanup_member_events, prepare_account_deletion
from .provisional_flags import settle_unlinked_accounts
from .models import (
    AiPlanLink,
    AuditEvent,
    Account,
    AccountLink,
    Alert,
    Budget,
    ImportBatch,
    Invitation,
    Membership,
    PlannedItem,
    Receipt,
    RecurringExclusion,
    RecurringSeries,
    RecurringSeriesMember,
    RefundLink,
    SavedCsvMapping,
    SavingsGoal,
    SimpleFinConnection,
    Transaction,
    TransactionCorrectionHistory,
    TransactionTag,
    TransferPair,
    clear_invalid_loan_pairings,
)

LENT_HANDOVER = "handover"
LENT_DELETE = "delete"
LENT_CHOICES = (LENT_HANDOVER, LENT_DELETE)


# Lock order, for every operation in this module: the household's current
# memberships (in primary-key order), then the member's SimpleFIN connection
# where it is needed (lock_ledger_writer, delete_member_data), then accounts
# in primary-key order (including counterpart accounts of transfer pairs and
# refund links), then the rows being changed or deleted. delete_member_data
# locks the memberships of every household it writes, then the member's
# connection, then every account it will touch, each in one
# pk-ordered pass; any later account lock outside that pass, from any module,
# restarts it (finance.account_locks, #810). Two transactions that take the same locks
# in a different order can each hold what the other awaits, and PostgreSQL then
# aborts one of them with a deadlock error. Always call lock_actor_household()
# first.
def lock_actor_household(person):
    """Lock every current membership of the person's household, in pk order.

    Returns (own_membership, memberships). own_membership is the person's own
    current membership, re-checked under the lock, or None when they have no
    current membership (then nothing is locked).
    """
    # Use a scalar subquery for discovery so a fresh post-lock household read
    # costs the same two statements as the former reference + joined lock.
    reference = Membership.objects.filter(person=person, ended_at__isnull=True).values("household_id")[:1]
    memberships = list(
        Membership.objects.select_for_update(of=("self",))
        .filter(household_id=Subquery(reference), ended_at__isnull=True)
        .order_by("pk")
    )
    own = next((m for m in memberships if m.person_id == person.pk), None)  # pyright: ignore[reportAttributeAccessIssue] - Django supplies the nullable person FK id at runtime
    if memberships:
        # At Read Committed, a joined unlocked Household can retain the
        # locking statement's pre-wait snapshot. This lazy FK read is a NEW
        # statement after all membership locks returned; share its fresh
        # object with every consumer, including candidate/cache windows.
        household = memberships[0].household
        for membership in memberships:
            membership.household = household
    return own, memberships


def lock_ledger_writer(person):
    """lock_actor_household, and for a member with no current household, their SimpleFIN connection.

    A file import and a SimpleFIN sync both write one account's ledger, and the
    sync reads the days file imports own before it writes (#743). In a
    household the membership locks serialize them. A member with none locks
    nothing there and can import only into accounts they alone see, which only
    their own connection syncs; the sync locks that connection row before it
    reads or writes, so a file import takes it first too. So does an action on
    a row that a sync moves to the SimpleFIN copy of its transaction, such as a
    fund's draw-down or a charge's place in a recurring bill: the sync holds
    the account and the transactions by then, and an action that locked the
    moved row first and then needed one of those would deadlock with it
    (#1032, #1033). An answer to a recurring suggestion and the daily draw-down
    take it as well, so neither writes about a row the sync is replacing
    (#1047), and so does a monthly review, which alerts on unusual charges
    (#1051). Whatever needs the connection takes it before any account, fund or
    recurring lock, so this adds no lock cycle: delete_member_data, which
    deletes it last, locks it first, and the recurring refresh a sync ends
    with takes it anew after the sync's commit (#958). (A Person row lock would
    add one: the refresh updates the member after locking their series.) Returns
    what lock_actor_household returns.
    """
    own, memberships = lock_actor_household(person)
    if own is None:
        _lock_simplefin_connection(person)
    return own, memberships


def _lock_simplefin_connection(person):
    list(SimpleFinConnection.objects.select_for_update().filter(owner=person).order_by("pk").values_list("pk"))


def _visible_account_for_update(principal, account_id, **annotations):
    """Lock a visible account; `annotations` are read in the same query."""
    account = lock_account(account_id, queryset=Account.objects.visible_to(principal).annotate(**annotations))
    if account is None:
        raise PermissionDenied(DENIED)
    return account


def _parsed_share_mode(share_mode):
    if share_mode in (Account.ShareMode.CO_OWNED, Account.ShareMode.LENT):
        return share_mode
    raise PermissionDenied(DENIED)


def _lock_ledgers(account_ids):
    ids = sorted({account_id for account_id in account_ids if account_id is not None})
    if not ids:
        return
    list(ImportBatch.objects.select_for_update().filter(account_id__in=ids).order_by("pk"))
    list(Transaction.objects.select_for_update().filter(account_id__in=ids).order_by("pk"))


def _recurring_services():
    """That module imports this one, so it is read when it is needed."""
    from finance import recurring_services

    return recurring_services


def _make_account_private(account, *, audit_actor=None):
    account.scope = Account.Scope.PRIVATE
    account.household = None
    account.share_mode = ""
    if audit_actor is not None:
        # Authorize against the still-shared row before revoking access. The
        # event follows the account's new scope when this transaction commits.
        append_event(account=account, action=AuditEvent.Action.ACCOUNT_UNSHARED, actor=audit_actor, changed_fields=("scope", "share_mode"))
    account.save(update_fields=("scope", "household", "share_mode", "updated_at"))
    clear_invalid_loan_pairings(account)


def _release_simplefin_links_without_access(account_ids, *, initiator=None):
    """Delete SimpleFIN links whose connection owner can no longer see the account.

    Imported transactions stay and the account is free to link again. Call after
    the scope or membership change is saved, so visibility reflects the new state.
    One audit event per affected connection goes to the link owner's own log,
    naming ``initiator`` (when given) as the actor.
    """
    if not account_ids:
        return
    links = list(
        AccountLink.objects.select_for_update(of=("self",))
        .select_related("connection__owner")
        .filter(account_id__in=account_ids)
        .order_by("pk")
    )
    released = {}
    for link in links:
        owner = link.connection.owner
        if Account.objects.visible_to(owner).filter(pk=link.account_id).exists():
            continue
        released.setdefault(link.connection_id, (owner, []))[1].append(link.pk)
    for connection_id, (owner, link_ids) in released.items():
        unlinked = list(AccountLink.objects.filter(pk__in=link_ids).values_list("account_id", flat=True))
        AccountLink.objects.filter(pk__in=link_ids).delete()
        # No sync will retire their provisional rows now (#923).
        settle_unlinked_accounts(unlinked)
        if initiator is not None:
            append_event(action=AuditEvent.Action.SIMPLEFIN_LINKS_CHANGED, actor=initiator, effective_member=owner,
                         affected_member=owner, private_owner=owner, target_id=connection_id,
                         changed_fields=("account_links",), verified=True)


def _actor_may_manage_sharing(person, account):
    if account.scope != Account.Scope.HOUSEHOLD:
        return False
    if account.share_mode == Account.ShareMode.LENT:
        return account.owner_id == person.pk
    return True


def _lock_visible_account_for_refund_link_rule(person, account_id):
    """Lock the account and those the refund link rule reaches from it, in pk order."""
    from finance.refund_links import account_ids_for_refund_link_rule

    extras = account_ids_for_refund_link_rule(account_id) - {account_id}
    return _lock_visible_account_with_counterparts(person, account_id, extras)


@refund_dependency_transaction
def share_account(principal, account_id, share_mode):
    """Share the actor's private account with their current household."""
    person = require_person(principal)
    membership, _memberships = lock_actor_household(person)
    account = _lock_visible_account_for_refund_link_rule(person, account_id)
    _lock_ledgers((account.pk,))
    mode = _parsed_share_mode(share_mode)
    if (
        membership is None
        or account.owner_id != person.pk
        or account.scope != Account.Scope.PRIVATE
    ):
        raise PermissionDenied(DENIED)

    account.scope = Account.Scope.HOUSEHOLD
    account.household = membership.household
    account.share_mode = mode
    account.save(update_fields=("scope", "household", "share_mode", "updated_at"))
    clear_invalid_loan_pairings(account)
    append_event(account=account, action=AuditEvent.Action.ACCOUNT_SHARED, actor=person, changed_fields=("scope", "share_mode"))
    from finance.refund_links import reapply_refund_link_drops_for_account

    reapply_refund_link_drops_for_account(account.pk, person)
    return account


@refund_dependency_transaction
def change_account_share_mode(principal, account_id, share_mode, *, confirm_give_up_ownership=False):
    """Switch a household account between co-owned and lent. Owner only."""
    person = require_person(principal)
    membership, _memberships = lock_actor_household(person)
    account = _lock_visible_account_for_refund_link_rule(person, account_id)
    _lock_ledgers((account.pk,))
    mode = _parsed_share_mode(share_mode)
    if (
        membership is None
        or account.scope != Account.Scope.HOUSEHOLD
        or account.household_id != membership.household_id
        or account.owner_id != person.pk
    ):
        raise PermissionDenied(DENIED)
    if account.share_mode == mode:
        return account
    if account.share_mode == Account.ShareMode.LENT and mode == Account.ShareMode.CO_OWNED:
        if not confirm_give_up_ownership:
            raise PermissionDenied(DENIED)

    account.share_mode = mode
    account.save(update_fields=("share_mode", "updated_at"))
    append_event(account=account, action=AuditEvent.Action.SHARE_MODE_CHANGED, actor=person, changed_fields=("share_mode",))
    from finance.refund_links import reapply_refund_link_drops_for_account

    reapply_refund_link_drops_for_account(account.pk, person)
    return account


def _pair_counterpart_account_ids(account_id, seed_leg_ids=None):
    from finance.transfer_pairing import account_ids_in_pairs_touching_transactions

    if seed_leg_ids is None:
        seed_leg_ids = list(Transaction.objects.filter(account_id=account_id).values_list("pk", flat=True))
    return account_ids_in_pairs_touching_transactions(seed_leg_ids) - {account_id}


def _lock_accounts_in_pk_order(account_ids):
    lock_refund_dependency_accounts(account_ids)


def _lock_visible_account_with_counterparts(person, account_id, extras):
    if not visible_rows(Account, person).filter(pk=account_id).exists():
        raise PermissionDenied(DENIED)
    lock_refund_dependency_accounts(set(extras) | {account_id})
    return _visible_account_for_update(person, account_id)


def _lock_visible_account_with_pair_counterparts(person, account_id, seed_leg_ids=None):
    return _lock_visible_account_with_counterparts(
        person, account_id, _pair_counterpart_account_ids(account_id, seed_leg_ids)
    )


def _refund_account_ids(transaction_ids):
    from finance.refund_links import account_ids_in_refunds_touching_transactions

    return account_ids_in_refunds_touching_transactions(transaction_ids)


def _lock_visible_account_with_pair_and_refund_counterparts(person, account_id, seed_leg_ids=None):
    """Also lock the other accounts of the seed rows' refund links.

    Archiving or deleting writes history on refunds in those accounts, so they
    join the ordered account locks rather than being reached after this
    account's rows are held.
    """
    if seed_leg_ids is None:
        seed_leg_ids = list(Transaction.objects.filter(account_id=account_id).values_list("pk", flat=True))
    extras = _pair_counterpart_account_ids(account_id, seed_leg_ids)
    extras |= _refund_account_ids(seed_leg_ids) - {account_id}
    return _lock_visible_account_with_counterparts(person, account_id, extras)


def create_account(person, *, name, account_type, household=None, share_mode=""):
    """Create an account owned by `person`, private or shared, and audit it."""
    shared = household is not None
    with transaction.atomic():
        account = Account.objects.create(
            name=name,
            account_type=account_type,
            owner=person,
            scope=Account.Scope.HOUSEHOLD if shared else Account.Scope.PRIVATE,
            share_mode=share_mode if shared else "",
            household=household,
            currency="USD",
        )
        append_event(account=account, action=AuditEvent.Action.ACCOUNT_CREATED, actor=person,
                     changed_fields=("scope", "share_mode"))
    return account


@transaction.atomic
def rename_account(principal, account_id, name):
    """Rename an active account the actor can still see once the locks are held."""
    person = require_person(principal)
    lock_actor_household(person)
    account = _visible_account_for_update(person, account_id)
    if account.status != Account.Status.ACTIVE or account.archived_at is not None:
        raise PermissionDenied(DENIED)
    renamed = account.name != name
    account.name = name
    account.save(update_fields=("name", "updated_at"))
    if renamed:
        append_event(account=account, action=AuditEvent.Action.ACCOUNT_RENAMED, actor=person, changed_fields=("name",))
    return account


def debt_page_values(account):
    """What the debt payoff details of a liability show; only a loan has a payment day."""
    payment = account.minimum_payment_minor
    return {
        "apr_percent": account.apr_percent,
        "minimum_payment": Decimal(payment) / 100 if payment is not None else None,
        **({"payment_day": account.payment_day} if account.account_type == Account.Type.LOAN else {}),
    }


@transaction.atomic
def update_debt_terms(principal, account_id, *, apr_percent, minimum_payment_minor, payment_day, page=None):
    """Save APR, minimum payment, and loan due day for a visible liability.

    `page` is the OpenedPage the edit came from; it stops the save to ask.
    """
    person = require_person(principal)
    lock_actor_household(person)
    account = _visible_account_for_update(person, account_id)
    if account.status != Account.Status.ACTIVE or account.archived_at is not None:
        raise PermissionDenied(DENIED)
    if account.account_type not in Account.LIABILITY_TYPES:
        raise PermissionDenied(DENIED)
    if page is not None:
        page.check(debt_page_values(account))
    if account.account_type != Account.Type.LOAN:
        payment_day = None
    elif payment_day is not None and not 1 <= int(payment_day) <= 31:
        raise ValidationError("Payment day must be between 1 and 31.")
    if apr_percent is not None and apr_percent < 0:
        raise ValidationError("APR cannot be negative.")
    if minimum_payment_minor is not None and minimum_payment_minor < 0:
        raise ValidationError("Minimum payment cannot be negative.")
    changed = [
        field for field, old, new in (
            ("apr_percent", account.apr_percent, apr_percent),
            ("minimum_payment", account.minimum_payment_minor, minimum_payment_minor),
            ("payment_day", account.payment_day, payment_day),
        ) if old != new
    ]
    account.apr_percent = apr_percent
    account.minimum_payment_minor = minimum_payment_minor
    account.payment_day = payment_day
    account.save(update_fields=("apr_percent", "minimum_payment_minor", "payment_day", "updated_at"))
    if changed:
        append_event(account=account, action=AuditEvent.Action.DEBT_TERMS_CHANGED, actor=person, changed_fields=changed)
    return account


@refund_dependency_transaction
def unshare_account(principal, account_id):
    """Return a visible household account to its owner's private scope."""
    person = require_person(principal)
    membership, memberships = lock_actor_household(person)
    if not Account.objects.visible_to(person).filter(pk=account_id).exists():
        raise PermissionDenied(DENIED)
    account = _lock_visible_account_with_pair_counterparts(person, account_id)
    _lock_ledgers((account.pk,))
    if (
        account.scope != Account.Scope.HOUSEHOLD
        or membership is None
        or account.household_id != membership.household_id
        or not _actor_may_manage_sharing(person, account)
    ):
        raise PermissionDenied(DENIED)

    _make_account_private(account, audit_actor=person)
    _release_simplefin_links_without_access((account.pk,), initiator=person)
    from finance.transfer_pairing import revalidate_pairs_touching_account

    revalidate_pairs_touching_account(person, account_id)
    from finance.chat.services import delete_conversations_without_access

    delete_conversations_without_access((account.pk,))
    _recurring_services().forget_unseen_dates([other.person for other in memberships if other.person != account.owner])


@refund_dependency_transaction
def archive_account(principal, account_id):
    """Soft-delete a visible account and every active provenance row beneath it."""
    person = require_person(principal)
    _membership, memberships = lock_actor_household(person)
    if not Account.objects.visible_to(person).filter(pk=account_id).exists():
        raise PermissionDenied(DENIED)
    account = _lock_visible_account_with_pair_and_refund_counterparts(person, account_id)
    _lock_ledgers((account.pk,))
    if account.scope == Account.Scope.HOUSEHOLD and not _actor_may_manage_sharing(person, account):
        raise PermissionDenied(DENIED)
    now = timezone.now()

    ImportBatch.objects.select_for_update().filter(
        account=account,
        status=ImportBatch.Status.ACTIVE,
    ).update(status=ImportBatch.Status.ARCHIVED, archived_at=now)
    archived_ids = list(
        Transaction.objects.select_for_update()
        .filter(account=account, status=Transaction.Status.ACTIVE)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    from finance.refund_links import drop_refund_links_to_originals, track_deleted_refund_counting

    with track_deleted_refund_counting(archived_ids, person):
        Transaction.objects.filter(pk__in=archived_ids).update(status=Transaction.Status.ARCHIVED, archived_at=now)
        drop_refund_links_to_originals(archived_ids, person)
    if account.status == Account.Status.ACTIVE:
        account.status = Account.Status.ARCHIVED
        account.archived_at = now
        account.save(update_fields=("status", "archived_at", "updated_at"))
        append_event(account=account, action=AuditEvent.Action.ACCOUNT_ARCHIVED, actor=person, changed_fields=("status",))
    from finance.transfer_pairing import refresh_transfer_pairs, revalidate_pairs_touching_account

    revalidate_pairs_touching_account(person, account_id)
    seed_ids = list(Transaction.objects.filter(account_id=account_id).values_list("pk", flat=True))
    transaction.on_commit(lambda: refresh_transfer_pairs(person, transaction_ids=seed_ids))
    _recurring_services().forget_unseen_dates([person, *(membership.person for membership in memberships)])


@refund_dependency_transaction
def end_current_membership(person, *, audit_actor=None):
    """End this person's current membership and apply shared-account exit rules.

    Shared by leave_household and the operator eviction command so the two
    cannot drift. Locks the household's current memberships in primary-key
    order, then the person's household-scoped accounts, then the household's
    planned items and budgets.
    """
    own_membership, current_memberships = lock_actor_household(person)
    if own_membership is None:
        raise PermissionDenied(DENIED)

    remaining_memberships = sorted(
        (
            membership
            for membership in current_memberships
            if membership.pk != own_membership.pk
        ),
        key=lambda membership: (membership.joined_at, membership.pk),
    )
    household_account_ids = list(
        Account.objects.filter(
            scope=Account.Scope.HOUSEHOLD,
            household_id=own_membership.household_id,
        ).values_list("pk", flat=True)
    )
    # Pairs from a household account to a private one may lose their only
    # shared viewer, so lock those counterparts with the household's accounts.
    seed_leg_ids = list(
        Transaction.objects.filter(account_id__in=household_account_ids).values_list("pk", flat=True)
    )
    counterpart_ids = _pair_counterpart_account_ids(None, seed_leg_ids)
    graph = lock_refund_dependency_accounts(set(household_account_ids) | counterpart_ids)
    household_accounts = list(Account.objects.filter(
        pk__in=graph.account_ids, scope=Account.Scope.HOUSEHOLD, household=own_membership.household,
    ).order_by("pk"))
    _lock_ledgers(account.pk for account in household_accounts)
    from .models import Budget, CategoryRule, PlannedItem, SavingsGoal

    # A reply store locks the planned items, budgets, goals and rules its
    # conversation quoted, after its accounts and in that order, so it waits for
    # this leave instead of reading the ending membership as current.
    household_rows = {
        model: list(
            model.objects.select_for_update()
            .filter(**{field: own_membership.household})
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        for model, field in (
            (PlannedItem, "household"), (Budget, "household"), (SavingsGoal, "household"),
            (CategoryRule, "owner_household"),
        )
    }
    transitioned_at = timezone.now()
    transitions = _apply_shared_account_exit(
        person,
        household_accounts,
        remaining_memberships,
        transitioned_at,
    )

    if audit_actor is not None:
        # Append while the leaver still belongs to the household, so each event
        # is authorized against the account's current access.
        for account, action, fields in transitions:
            append_event(account=account, action=action, actor=audit_actor, affected_member=person, changed_fields=fields)
    own_membership.ended_at = transitioned_at
    own_membership.save(update_fields=("ended_at",))
    _revalidate_after_exit(person, transitions, seed_leg_ids)
    _release_simplefin_links_without_access([account.pk for account in household_accounts], initiator=audit_actor)
    # A departing member's outstanding codes end with their membership.
    Invitation.objects.filter(
        invited_by=person,
        household_id=own_membership.household_id,
        used_at__isnull=True,
    ).delete()
    # Plan links through another member's harness only last while both share a household.
    AiPlanLink.objects.filter(person=person).exclude(connection__owner=person).delete()
    AiPlanLink.objects.filter(connection__owner=person).exclude(person=person).delete()
    from finance.chat.services import delete_conversations_without_access

    delete_conversations_without_access(
        (account.pk for account in household_accounts),
        planned_item_ids=household_rows[PlannedItem],
        budget_ids=household_rows[Budget],
        goal_ids=household_rows[SavingsGoal],
        rule_ids=household_rows[CategoryRule],
    )
    _recurring_services().forget_unseen_dates([membership.person for membership in current_memberships])
    if audit_actor is not None:
        append_event(action=AuditEvent.Action.MEMBER_LEFT, actor=audit_actor, affected_member=person,
                     household=own_membership.household, target_id=person.pk)


def _revalidate_after_exit(person, transitions, seed_leg_ids):
    """Apply the unshare cleanup to a membership exit, as `unshare_account` does.

    Pairs touching the household's accounts are revalidated now that the
    membership has ended, and loans keep only same-scope asset pairings.
    """
    from finance.transfer_pairing import revalidate_pairs_for_leg_ids

    revalidate_pairs_for_leg_ids(person, seed_leg_ids)
    made_private = [
        account.pk for account, action, _fields in transitions if action == AuditEvent.Action.ACCOUNT_UNSHARED
    ]
    for account in Account.objects.filter(pk__in=made_private).select_related("secured_asset").order_by("pk"):
        clear_invalid_loan_pairings(account)


def _apply_shared_account_exit(person, household_accounts, remaining_memberships, transitioned_at):
    account_ids = [account.pk for account in household_accounts]
    transitions = []
    unshared = (AuditEvent.Action.ACCOUNT_UNSHARED, ("scope", "share_mode"))
    if not remaining_memberships:
        transitions = [(account, *unshared) for account in household_accounts]
        if account_ids:
            update_accounts(
                Account.objects.filter(pk__in=account_ids),
                owner_id=person.pk,
                scope=Account.Scope.PRIVATE,
                household=None,
                share_mode="",
                updated_at=transitioned_at,
            )
        return transitions
    successor_id = remaining_memberships[0].person_id
    lent = [
        account for account in household_accounts
        if account.owner_id == person.pk and account.share_mode == Account.ShareMode.LENT
    ]
    co_owned = [
        account for account in household_accounts
        if account.owner_id == person.pk and account.share_mode == Account.ShareMode.CO_OWNED
    ]
    lent_ids = [account.pk for account in lent]
    co_owned_ids = [account.pk for account in co_owned]
    transitions = [(account, *unshared) for account in lent]
    transitions += [(account, AuditEvent.Action.ACCOUNT_OWNER_CHANGED, ("owner",)) for account in co_owned]
    if lent_ids:
        update_accounts(
            Account.objects.filter(pk__in=lent_ids),
            scope=Account.Scope.PRIVATE,
            household=None,
            share_mode="",
            updated_at=transitioned_at,
        )
    if co_owned_ids:
        update_accounts(
            Account.objects.filter(pk__in=co_owned_ids),
            owner_id=successor_id,
            updated_at=transitioned_at,
        )
    return transitions


def leave_household(principal):
    """End the actor's current membership and apply shared-account exit rules."""
    person = require_person(principal)
    end_current_membership(person, audit_actor=person)


def _related_ids_for_account_delete(tx_ids):
    from finance.refund_links import refund_rows_touching
    from finance.transfer_pairing import pair_rows_touching

    pair_rows = pair_rows_touching(tx_ids)
    refund_rows = refund_rows_touching(tx_ids)
    pair_ids = [pk for pk, _left, _right in pair_rows]
    refund_ids = [pk for pk, _refund, _original in refund_rows]
    related_tx_ids = set(tx_ids)
    related_tx_ids.update(leg_id for _pk, left_id, right_id in pair_rows for leg_id in (left_id, right_id))
    related_tx_ids.update(tx_id for _pk, refund_id, original_id in refund_rows for tx_id in (refund_id, original_id))
    return pair_ids, refund_ids, related_tx_ids


def _lock_rows_for_account_delete(account):
    tx_ids = list(Transaction.objects.filter(account_id=account.pk).order_by("pk").values_list("pk", flat=True))
    pair_ids, refund_ids, related_tx_ids = _related_ids_for_account_delete(tx_ids)
    locked_txs = []
    if related_tx_ids:
        locked_txs = list(
            Transaction.objects.select_for_update(of=("self",))
            .select_related("account", "category")
            .filter(pk__in=related_tx_ids)
            .order_by("pk")
        )
    pairs = []
    if pair_ids:
        pairs = list(
            TransferPair.objects.select_for_update(of=("self",)).filter(pk__in=sorted(pair_ids)).order_by("pk")
        )
    refunds = []
    if refund_ids:
        refunds = list(RefundLink.objects.select_for_update().filter(pk__in=sorted(refund_ids)).order_by("pk"))
    members = []
    exclusions = []
    if tx_ids:
        members = list(
            RecurringSeriesMember.objects.select_for_update().filter(transaction_id__in=tx_ids).order_by("pk")
        )
        exclusions = list(
            RecurringExclusion.objects.select_for_update().filter(transaction_id__in=tx_ids).order_by("pk")
        )
    series_ids = sorted({member.series_id for member in members})
    if series_ids:
        list(RecurringSeries.objects.select_for_update(of=("self",)).filter(pk__in=series_ids).order_by("pk"))
    if tx_ids:
        list(
            TransactionTag.objects.select_for_update()
            .filter(transaction_id__in=tx_ids)
            .order_by("pk")
        )
        list(
            TransactionCorrectionHistory.objects.select_for_update()
            .filter(transaction_id__in=tx_ids)
            .order_by("pk")
        )
        list(Receipt.objects.select_for_update().filter(transaction_id__in=tx_ids).order_by("pk"))
    list(ImportBatch.objects.select_for_update().filter(account_id=account.pk).order_by("pk"))
    return locked_txs, pairs, refunds, members, exclusions, series_ids, tx_ids


def _repair_then_delete_account_rows(person, account):
    from finance.transfer_pairing import unmark_locked_pairs

    locked_txs, pairs, refunds, members, exclusions, series_ids, tx_ids = _lock_rows_for_account_delete(account)
    from finance.refund_links import track_deleted_refund_counting

    # Judged before the member rows go: a series built on charges that were
    # not its owner's own is removed, not kept with their name and amount.
    others = _recurring_services().series_with_others_charges(series_ids, tx_ids)
    with track_deleted_refund_counting(tx_ids, person):
        unmark_locked_pairs(pairs, {item.pk: item for item in locked_txs}, person)
        if pairs:
            TransferPair.objects.filter(pk__in=[pair.pk for pair in pairs]).delete()
        if refunds:
            RefundLink.objects.filter(pk__in=[link.pk for link in refunds]).delete()
        if members:
            RecurringSeriesMember.objects.filter(pk__in=[member.pk for member in members]).delete()
        if exclusions:
            RecurringExclusion.objects.filter(pk__in=[row.pk for row in exclusions]).delete()
        _recurring_services().revalidate_series_after_member_removal(person, series_ids, others_ids=others)
        _delete_rule_history_for_account(account, tx_ids)
        if tx_ids:
            from finance.receipt_services import delete_receipts_for_transactions

            TransactionTag.objects.filter(transaction_id__in=tx_ids).delete()
            TransactionCorrectionHistory.objects.filter(transaction_id__in=tx_ids).delete()
            delete_receipts_for_transactions(tx_ids)
            Transaction.objects.filter(pk__in=tx_ids).delete()
        ImportBatch.objects.filter(account_id=account.pk).delete()
        Alert.objects.filter(Q(account_id=account.pk) | Q(pk__in=account.sourced_alerts.values("pk"))).delete()
        account.delete()


def _delete_rule_history_for_account(account, tx_ids):
    """Remove rule rows that would block deleting the account.

    Rule-application entries for the account's transactions go with them.
    A rule limited to this account is deleted with its applications, unless
    an application still holds entries for other accounts (the rule once
    applied more widely): then the rule is kept, disabled, and no longer
    limited to an account, so those rows stay reversible.
    """
    from finance.models import CategoryRule, RuleApplication, RuleApplicationEntry

    if tx_ids:
        RuleApplicationEntry.objects.filter(transaction_id__in=tx_ids).delete()
    account_rule_ids = set(CategoryRule.objects.filter(account_id=account.pk).values_list("pk", flat=True))
    if not account_rule_ids:
        return
    still_used = set(
        RuleApplicationEntry.objects.filter(application__rule_id__in=account_rule_ids).values_list(
            "application__rule_id", flat=True
        )
    )
    CategoryRule.objects.filter(pk__in=still_used).update(account=None, enabled=False)
    unused = account_rule_ids - still_used
    RuleApplication.objects.filter(rule_id__in=unused).delete()
    CategoryRule.objects.filter(pk__in=unused).delete()
    if unused:
        from finance.chat.services import delete_conversations_without_access

        # A deleted rule is no longer visible to anyone who quoted it in chat.
        delete_conversations_without_access(rule_ids=unused)


@refund_dependency_transaction
def delete_account(principal, account_id):
    """Permanently delete an account and every row that belongs to it."""
    person = require_person(principal)
    _membership, memberships = lock_actor_household(person)
    if not Account.objects.visible_to(person).filter(pk=account_id).exists():
        raise PermissionDenied(DENIED)
    account = _lock_visible_account_with_pair_and_refund_counterparts(person, account_id)
    if account.owner_id != person.pk:
        raise PermissionDenied(DENIED)
    if not Account.objects.visible_to(person).filter(pk=account.pk).exists():
        raise PermissionDenied(DENIED)
    kept_id = account.pk
    name = account.name
    append_event(account=account, action=AuditEvent.Action.ACCOUNT_DELETED, actor=person)
    prepare_account_deletion(account)
    _repair_then_delete_account_rows(person, account)
    from finance.chat.services import delete_conversations_for_account

    delete_conversations_for_account(kept_id)
    _recurring_services().forget_unseen_dates([person, *(membership.person for membership in memberships)])
    return name


def last_household_member(person):
    membership = Membership.objects.filter(person=person, ended_at__isnull=True).first()
    if membership is None:
        return False
    return (
        Membership.objects.filter(household_id=membership.household_id, ended_at__isnull=True).count()
        == 1
    )


def lent_household_accounts(person):
    """Household accounts this member has lent, in primary-key order."""
    membership = Membership.objects.filter(person=person, ended_at__isnull=True).first()
    if membership is None:
        return []
    return list(
        Account.objects.filter(
            owner=person,
            scope=Account.Scope.HOUSEHOLD,
            household_id=membership.household_id,
            share_mode=Account.ShareMode.LENT,
        ).order_by("pk")
    )


def member_deletion_counts(person):
    """Counts shown on the delete-my-data confirmation page (counts only)."""
    from .models import (
        AiJob,
        AiPlanLink,
        AiProviderConnection,
        AiUsageEvent,
        Budget,
        CategoryRule,
        CategorySuggestion,
        PlannedItem,
        PrivacyPolicyAcceptance,
        Passkey,
        RecoveryCode,
        RecurringSeries,
        RuleApplication,
        SavingsGoal,
        SheetComparisonSettings,
        SheetMonthTotal,
        SimpleFinConnection,
    )

    private_ids = list(
        Account.objects.filter(owner=person, scope=Account.Scope.PRIVATE).values_list("pk", flat=True)
    )
    personal_records = (
        CategoryRule.objects.filter(owner_person=person).count()
        + RuleApplication.objects.filter(rule__owner_person=person).count()
        + Budget.objects.filter(owner=person, scope=Budget.Scope.PRIVATE).count()
        + PlannedItem.objects.filter(owner=person, scope=PlannedItem.Scope.PRIVATE).count()
        + SavingsGoal.objects.filter(owner=person, scope=SavingsGoal.Scope.PRIVATE).count()
        + RecurringSeries.objects.filter(person=person).count()
        + AiProviderConnection.objects.filter(owner=person).count()
        + AiJob.objects.filter(member=person).count()
        + AiPlanLink.objects.filter(person=person).count()
        + AiUsageEvent.objects.filter(member=person).count()
        + CategorySuggestion.objects.filter(member=person).count()
        + SimpleFinConnection.objects.filter(owner=person).count()
        + PrivacyPolicyAcceptance.objects.filter(person=person).count()
        + RecoveryCode.objects.filter(user_id=person.user_id).count()
        + Passkey.objects.filter(member=person).count()
        + SheetMonthTotal.objects.filter(member=person).count()
        + SheetComparisonSettings.objects.filter(member=person).count()
    )
    return {
        "private_account_count": len(private_ids),
        "transaction_count": Transaction.objects.filter(account_id__in=private_ids).count(),
        "import_count": ImportBatch.objects.filter(account_id__in=private_ids).count(),
        "personal_record_count": personal_records,
    }


def _parsed_lent_choices(person, lent_choices):
    lent = lent_household_accounts(person)
    required = {account.pk for account in lent}
    submitted = {} if lent_choices is None else {int(pk): value for pk, value in lent_choices.items()}
    if set(submitted) != required:
        raise ValidationError("Every lent account needs a choice.")
    if any(value not in LENT_CHOICES for value in submitted.values()):
        raise ValidationError("Every lent account needs a choice.")
    return lent, submitted


def _handover_lent_accounts(lent, submitted, successor):
    handover_ids = [account.pk for account in lent if submitted[account.pk] == LENT_HANDOVER]
    if handover_ids and successor is None:
        raise ValidationError("Every lent account needs a choice.")
    if handover_ids:
        update_accounts(
            Account.objects.filter(pk__in=handover_ids),
            share_mode=Account.ShareMode.CO_OWNED,
            updated_at=timezone.now(),
        )


def _release_household_owned_rows(person):
    """Hand household rows this person still owns to a current member, in every household.

    The person may own rows in a household they already left (or were evicted
    from). Each household's earliest current member takes them over; a household
    with nobody current keeps its other rows; only this person's rows there go.
    """
    from .models import Budget, PlannedItem, SavedCsvMapping, SavingsGoal

    owned = (
        PlannedItem.objects.filter(owner=person, scope=PlannedItem.Scope.HOUSEHOLD),
        SavingsGoal.objects.filter(owner=person, scope=SavingsGoal.Scope.HOUSEHOLD),
        Budget.objects.filter(owner=person, scope=Budget.Scope.HOUSEHOLD),
    )
    household_ids = set()
    for rows in owned:
        household_ids.update(rows.values_list("household_id", flat=True))
    household_ids.update(SavedCsvMapping.objects.filter(created_by=person).values_list("household_id", flat=True))
    for household_id in sorted(pk for pk in household_ids if pk is not None):
        successor_membership = (
            Membership.objects.filter(household_id=household_id, ended_at__isnull=True)
            .exclude(person=person)
            .select_related("person")
            .order_by("joined_at", "pk")
            .first()
        )
        if successor_membership is None:
            # Nobody current to hand them to: remove only this person's rows there,
            # never other former members' rows or the household itself.
            for rows in owned:
                rows.filter(household_id=household_id).delete()
            mine = list(
                SavedCsvMapping.objects.filter(created_by=person, household_id=household_id).values_list("pk", flat=True)
            )
            if mine:
                ImportBatch.objects.filter(saved_csv_mapping_id__in=mine).update(saved_csv_mapping=None)
                update_accounts(Account.objects.filter(default_saved_csv_mapping_id__in=mine), default_saved_csv_mapping=None)
                SavedCsvMapping.objects.filter(pk__in=mine).delete()
            continue
        successor = successor_membership.person
        for rows in owned:
            rows.filter(household_id=household_id).update(owner=successor)
        SavedCsvMapping.objects.filter(created_by=person, household_id=household_id).update(created_by=successor)


def _delete_personal_records(person):
    from .models import (
        AccountSortSettings,
        Alert,
        AlertSettings,
        AiJob,
        AiPlanLink,
        AiProviderConnection,
        AiUsageEvent,
        BillsCalendarSettings,
        Budget,
        CategoryRule,
        CategorySuggestion,
        PlannedItem,
        PrivacyPolicyAcceptance,
        RecurringExclusion,
        RecurringSeries,
        RecurringSeriesMember,
        RuleApplication,
        RuleApplicationEntry,
        SavingsGoal,
        SheetComparisonSettings,
        SheetMonthTotal,
        SimpleFinConnection,
    )

    PlannedItem.objects.filter(owner=person, scope=PlannedItem.Scope.PRIVATE).delete()
    SavingsGoal.objects.filter(owner=person, scope=SavingsGoal.Scope.PRIVATE).delete()
    Budget.objects.filter(owner=person, scope=Budget.Scope.PRIVATE).delete()
    rule_ids = list(CategoryRule.objects.filter(owner_person=person).values_list("pk", flat=True))
    if rule_ids:
        RuleApplicationEntry.objects.filter(application__rule_id__in=rule_ids).delete()
        RuleApplication.objects.filter(rule_id__in=rule_ids).delete()
        CategoryRule.objects.filter(pk__in=rule_ids).delete()
    series_ids = list(RecurringSeries.objects.filter(person=person).values_list("pk", flat=True))
    if series_ids:
        RecurringSeriesMember.objects.filter(series_id__in=series_ids).delete()
        RecurringSeries.objects.filter(pk__in=series_ids).delete()
    SimpleFinConnection.objects.filter(owner=person).delete()
    CategorySuggestion.objects.filter(member=person).delete()
    from .models import SavedTransactionFilter

    SavedTransactionFilter.objects.filter(member=person).delete()
    AiJob.objects.filter(member=person).delete()
    AiPlanLink.objects.filter(person=person).delete()
    AiUsageEvent.objects.filter(member=person).delete()
    AiProviderConnection.objects.filter(owner=person).delete()
    PrivacyPolicyAcceptance.objects.filter(person=person).delete()
    RecurringExclusion.objects.filter(person=person).delete()
    Alert.objects.filter(recipient=person).delete()
    AlertSettings.objects.filter(person=person).delete()
    BillsCalendarSettings.objects.filter(person=person).delete()
    SheetMonthTotal.objects.filter(member=person).delete()
    SheetComparisonSettings.objects.filter(member=person).delete()
    AccountSortSettings.objects.filter(person=person).delete()
    from .models import MemberSecurityEvent, Passkey
    from .security_services import revoke_indexed_sessions_for_user

    MemberSecurityEvent.objects.filter(member=person).delete()
    # Sign the member out through the session index before dropping it;
    # revoke_user_sessions later finds only pending sign-ins by user.
    revoke_indexed_sessions_for_user(person.user)
    Passkey.objects.filter(member=person).delete()
    person.privacy_policy_declined_version = None
    person.privacy_policy_dismissed_version = None
    person.save(update_fields=("privacy_policy_declined_version", "privacy_policy_dismissed_version", "updated_at"))


def _anonymize_shared_actor_refs(person):
    from .models import BudgetRolloverReset, Invitation, RuleApplication

    TransactionCorrectionHistory.objects.filter(actor=person).update(actor=None)
    ImportBatch.objects.filter(imported_by=person).update(imported_by=None)
    RuleApplication.objects.filter(applied_by=person).update(applied_by=None)
    Invitation.objects.filter(invited_by=person).update(invited_by=None)
    BudgetRolloverReset.objects.filter(actor=person).update(actor=None)
    Membership.objects.filter(person=person).update(person=None)


def _tear_down_household(household_id):
    from .models import (
        Budget,
        Category,
        CategoryRule,
        Household,
        Invitation,
        PlannedItem,
        RuleApplication,
        RuleApplicationEntry,
        SavedCsvMapping,
        SavingsGoal,
        Tag,
    )

    if Membership.objects.filter(household_id=household_id, ended_at__isnull=True).exists():
        return
    rule_ids = list(CategoryRule.objects.filter(owner_household_id=household_id).values_list("pk", flat=True))
    if rule_ids:
        RuleApplicationEntry.objects.filter(application__rule_id__in=rule_ids).delete()
        RuleApplication.objects.filter(rule_id__in=rule_ids).delete()
        CategoryRule.objects.filter(pk__in=rule_ids).delete()
    PlannedItem.objects.filter(household_id=household_id).delete()
    SavingsGoal.objects.filter(household_id=household_id).delete()
    Budget.objects.filter(household_id=household_id).delete()
    Tag.objects.filter(household_id=household_id).delete()
    mapping_ids = list(SavedCsvMapping.objects.filter(household_id=household_id).values_list("pk", flat=True))
    if mapping_ids:
        ImportBatch.objects.filter(saved_csv_mapping_id__in=mapping_ids).update(saved_csv_mapping=None)
        update_accounts(Account.objects.filter(default_saved_csv_mapping_id__in=mapping_ids), default_saved_csv_mapping=None)
        SavedCsvMapping.objects.filter(pk__in=mapping_ids).delete()
    Category.objects.filter(household_id=household_id).delete()
    Invitation.objects.filter(household_id=household_id).delete()
    Membership.objects.filter(household_id=household_id).delete()
    Household.objects.filter(pk=household_id).delete()


def _delete_empty_household(household_id):
    """Remove a household with no current members, all at once or not at all.

    Former members' private transactions, splits, rules, or budgets may still use
    its categories or tags (PROTECT). Then the whole teardown rolls back and the
    household keeps every row, rather than changing another person's private data
    or deleting only part of the household.
    """
    try:
        with transaction.atomic():
            _tear_down_household(household_id)
    except ProtectedError:
        pass


def _delete_login_user(user):
    from allauth.socialaccount.models import SocialAccount

    from finance.auth_services import revoke_user_sessions

    SocialAccount.objects.filter(user=user).delete()
    revoke_user_sessions(user)
    user.delete()


def _accounts_member_deletion_touches(person, own_household_id, last_member):
    """Every account delete_member_data may lock or write, so it locks them all in one pk-ordered pass (#810).

    The member's own accounts and their current household's accounts (the exit
    may make any of them the member's and delete it), the other accounts of
    pairs and refund links touching those, loans secured by any of them (their
    pairing is cleared), and the accounts whose default CSV mapping the
    deletion clears: mappings it deletes because nobody else is current in
    their household, and, for the last member, every mapping of their own
    household. A mapping handed over to another member stays a default, so
    its accounts are not written (review r2 on #811).
    """
    ids = set(Account.objects.filter(owner=person).values_list("pk", flat=True))
    if own_household_id is not None:
        ids.update(
            Account.objects.filter(scope=Account.Scope.HOUSEHOLD, household_id=own_household_id)
            .values_list("pk", flat=True)
        )
    deleted_mappings = SavedCsvMapping.objects.filter(created_by=person).exclude(
        household__memberships__in=Membership.objects.filter(ended_at__isnull=True).exclude(person=person)
    )
    mappings = Q(default_saved_csv_mapping__in=deleted_mappings)
    if own_household_id is not None and last_member:
        mappings |= Q(default_saved_csv_mapping__household_id=own_household_id)
    seed_ids = list(Transaction.objects.filter(account_id__in=ids).values_list("pk", flat=True))
    ids |= _pair_counterpart_account_ids(None, seed_ids)
    ids |= _refund_account_ids(seed_ids)
    ids.update(Account.objects.filter(Q(secured_asset_id__in=ids) | mappings).values_list("pk", flat=True))
    return ids


def _households_member_deletion_writes(person, own_household_id, account_ids):
    """Households whose rows delete_member_data writes, as _release_household_owned_rows and the accounts reach them.

    Their current memberships are locked first, in one pk-ordered pass, so a
    remaining member's mapping edit, import, refund link or bulk undo in a
    former household waits for the deletion or it waits for them (review r2
    on #811): every one of those takes its household's membership locks first.
    """
    ids = {own_household_id} if own_household_id is not None else set()
    for rows in (
        PlannedItem.objects.filter(owner=person, scope=PlannedItem.Scope.HOUSEHOLD),
        SavingsGoal.objects.filter(owner=person, scope=SavingsGoal.Scope.HOUSEHOLD),
        Budget.objects.filter(owner=person, scope=Budget.Scope.HOUSEHOLD),
        SavedCsvMapping.objects.filter(created_by=person),
    ):
        ids.update(rows.values_list("household_id", flat=True))
    ids.update(
        Account.objects.filter(pk__in=account_ids, scope=Account.Scope.HOUSEHOLD).values_list("household_id", flat=True)
    )
    ids.discard(None)
    return ids


class MemberDeletionUnsettled(RuntimeError):
    """The member's accounts kept changing under the deletion; nothing was deleted."""


MEMBER_DELETION_ATTEMPTS = 5


def delete_member_data(principal, lent_choices=None):
    """Remove this member's private data and login, keeping shared household rows.

    Each attempt is one transaction. It locks the memberships of every
    household it writes, then the member's SimpleFIN connection, then every
    account it will touch, each in one pk-ordered pass, and reads the
    households and accounts again. If either grew, or a later step asks for an
    account the first pass does not hold, the attempt rolls back, releasing
    every lock, and starts again with a fresh first pass (#810).
    After MEMBER_DELETION_ATTEMPTS it fails loudly instead.
    """
    known_accounts, known_households = set(), set()
    for _attempt in range(MEMBER_DELETION_ATTEMPTS):
        try:
            return _delete_member_data_once(principal, lent_choices, known_accounts, known_households)
        except _AccountSetGrew as grew:
            known_accounts |= grew.account_ids
            known_households |= grew.household_ids
    raise MemberDeletionUnsettled(
        f"The member's accounts changed during each of {MEMBER_DELETION_ATTEMPTS} attempts; nothing was deleted."
    )


def _lock_memberships_of_households(own_membership_id, household_ids):
    """Lock the current memberships of these households in one pk-ordered pass.

    Returns the person's own membership (own_membership_id) if it is still
    current among them, or None, and every membership locked.
    """
    if not household_ids:
        return None, []
    memberships = list(
        Membership.objects.select_for_update()
        .filter(household_id__in=sorted(household_ids), ended_at__isnull=True)
        .order_by("pk")
    )
    own = next((membership for membership in memberships if membership.pk == own_membership_id), None)
    return own, memberships


@transaction.atomic
def _delete_member_data_once(principal, lent_choices, known_accounts, known_households):
    person = require_person(principal)
    user = person.user
    lent, submitted = _parsed_lent_choices(person, lent_choices)
    reference_id, reference_household_id = Membership.objects.filter(
        person=person, ended_at__isnull=True
    ).values_list("pk", "household_id").first() or (None, None)
    guessed_accounts = known_accounts | _accounts_member_deletion_touches(
        person, reference_household_id, last_member=False
    )
    household_ids = known_households | _households_member_deletion_writes(
        person, reference_household_id, guessed_accounts
    )
    own_membership, _memberships = _lock_memberships_of_households(reference_id, household_ids)
    # Deleted last, locked here: a sync, a draw-down or a recurring answer holds it before the rows deleted below (#1047).
    _lock_simplefin_connection(person)
    household_id = reference_household_id if own_membership is not None else None
    remaining = []
    if own_membership is not None:
        # Already locked above; read again for the successor, earliest joined first.
        remaining = list(
            Membership.objects.filter(household_id=household_id, ended_at__isnull=True)
            .exclude(pk=own_membership.pk)
            .select_related("person")
            .order_by("joined_at", "pk")
        )
    successor = remaining[0].person if remaining else None

    def settled_sets():
        accounts = _accounts_member_deletion_touches(person, household_id, last_member=not remaining)
        return accounts, _households_member_deletion_writes(person, household_id, accounts)

    accounts, households = settled_sets()
    accounts |= known_accounts
    if not households <= household_ids:
        raise _AccountSetGrew(accounts, household_ids | households)
    # The discovery already fixed the household lock set. A newly found refund
    # account must restart that outer pass too, before taking any account lock.
    with holding_accounts(accounts):
        _lock_accounts_in_pk_order(accounts)
    # A link committed between the read and the lock reaches an account not
    # locked yet. Taking it now could be out of pk order, so start again.
    again_accounts, again_households = settled_sets()
    if not again_accounts <= accounts or not again_households <= household_ids:
        raise _AccountSetGrew(accounts | again_accounts, household_ids | again_households)
    with holding_accounts(accounts):
        _delete_member_data_under_locks(person, user, lent, submitted, household_id, successor)


def _delete_member_data_under_locks(person, user, lent, submitted, household_id, successor):
    _handover_lent_accounts(lent, submitted, successor)
    if household_id is not None:
        end_current_membership(person)
    _release_household_owned_rows(person)
    remaining_private_ids = list(
        Account.objects.filter(owner=person).order_by("pk").values_list("pk", flat=True)
    )
    for account_id in remaining_private_ids:
        delete_account(person, account_id)
    _delete_personal_records(person)
    cleanup_member_events(person)
    _anonymize_shared_actor_refs(person)
    if household_id is not None:
        _delete_empty_household(household_id)
    person.delete()
    _delete_login_user(user)

