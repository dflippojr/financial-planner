from decimal import Decimal
from types import SimpleNamespace

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from .access import DENIED
from .access import require_person as _person
from .access import visible_rows
from .cash_flow import format_minor
from .households import current_household
from .audit_services import changed_names, owned_audience, record, snapshot
from .edit_permission_services import (
    changes_on_stored,
    check_can_edit,
    hidden_links,
    load_stored,
    save_changed_columns,
    shown_values,
    stored_choice,
    stored_columns,
    without_hidden_blanks,
)
from .lifecycle_services import lock_actor_household
from .models import Account, AuditEvent, BalanceSnapshot, PlannedItem, SavingsGoal
from .balance_history import source_rank_expression
from .net_worth import signed_balance_minor
from .account_locks import lock_accounts

SOURCE_SNAPSHOT = "snapshot"
SOURCE_MANUAL = "manual"
SOURCE_NONE = "none"
# A sinking fund (#670): the goal's assigned share of its account.
SOURCE_FUND = "fund"


def months_left(today, target_date):
    """Calendar months from today to target_date, a partial month counting as one.

    Pinned by the issue owner so the progress math stays testable; see
    issue #77's comment for the formula and worked examples.
    """
    months = (target_date.year - today.year) * 12 + (target_date.month - today.month)
    if target_date.day >= today.day:
        months += 1
    if target_date >= today:
        months = max(months, 1)
    return months


def _fund_amount(principal, goal, *, as_of, household_only):
    """A share goal's assigned amount on `as_of`; the account is named only when the viewer can see it."""
    from .funds import assigned_minor

    accounts = visible_rows(Account, principal)
    if household_only:
        accounts = accounts.filter(scope=Account.Scope.HOUSEHOLD)
    visible_account = None
    if goal.linked_account_id is not None:
        visible_account = accounts.filter(pk=goal.linked_account_id).first()
    return assigned_minor(goal, as_of=as_of), SOURCE_FUND, None, visible_account


def _current_amount(principal, goal, *, as_of, household_only=False):
    if goal.share_of_account:
        return _fund_amount(principal, goal, as_of=as_of, household_only=household_only)
    visible_account = None
    if goal.linked_account_id is not None:
        accounts = Account.objects.visible_to(principal)
        if household_only:
            # A shared plan must come out the same for every member, so it
            # ignores a balance held in the goal owner's private account.
            accounts = accounts.filter(scope=Account.Scope.HOUSEHOLD)
        visible_account = accounts.filter(pk=goal.linked_account_id).first()
        if visible_account is not None:
            # Same precedence as Accounts and Net worth: the latest date on or
            # before as_of, and on one date a SimpleFIN snapshot outranks a
            # manual one, and both outrank a calculated one.
            snapshot = (
                BalanceSnapshot.objects.filter(
                    account_id=goal.linked_account_id,
                    snapshot_date__lte=as_of,
                )
                .annotate(_source_rank=source_rank_expression())
                .order_by("-snapshot_date", "-_source_rank", "-pk")
                .first()
            )
            if snapshot is not None:
                # The balance Net worth shows: an amount owed is negative
                # whatever its source, so a debt never counts as money saved.
                current = signed_balance_minor(visible_account.account_type, snapshot.source, snapshot.amount_minor)
                return current, SOURCE_SNAPSHOT, snapshot.snapshot_date, visible_account
    if goal.manual_amount_minor is not None and goal.manual_amount_date is not None and goal.manual_amount_date <= as_of:
        return goal.manual_amount_minor, SOURCE_MANUAL, goal.manual_amount_date, visible_account
    return 0, SOURCE_NONE, None, visible_account


def goal_progress(principal, goal, *, today, household_only=False):
    """Informational progress toward a goal's target, from the viewer's perspective.

    A linked account the viewer can no longer see falls back to the manual
    amount without exposing the account's balance or name.
    """
    current_minor, source, as_of, visible_account = _current_amount(
        principal, goal, as_of=today, household_only=household_only
    )
    target_minor = goal.target_amount_minor
    reached = current_minor >= target_minor
    due_date = goal.target_date
    funded_item = None
    ask_by = due_date
    if goal.share_of_account:
        from .funds import fund_due_date, linked_item

        # A fund for a planned item is due at the item's next occurrence.
        due_date = fund_due_date(goal, today)
        funded_item = linked_item(goal)
        ask_by = due_date
        if funded_item is not None and due_date is not None and due_date < today:
            # A late occurrence that can still post: not past due, the rest is needed now
            # (as the monthly suggestion asks).
            ask_by = today
    dated = due_date is not None
    past_due = (not reached) and dated and ask_by < today
    remaining_minor = max(target_minor - current_minor, 0)
    # Exact integer math: an unreached goal never rounds up to 100%.
    percent = 100 if reached else max(0, min(99, current_minor * 100 // target_minor))
    monthly_needed_minor = None
    if not reached and not past_due and dated:
        months = months_left(today, ask_by)
        monthly_needed_minor = -(-remaining_minor // months)
    # The item it saves for has no date left that can still be paid: it asks for nothing more.
    finished = funded_item is not None and due_date is None
    return SimpleNamespace(
        goal=goal,
        current_amount_minor=current_minor,
        current_amount_display=format_minor(current_minor, goal.currency),
        source=source,
        as_of=as_of,
        linked_account=visible_account,
        target_amount_minor=target_minor,
        target_amount_display=format_minor(target_minor, goal.currency),
        remaining_minor=remaining_minor,
        remaining_display=format_minor(remaining_minor, goal.currency),
        percent=percent,
        monthly_needed_minor=monthly_needed_minor,
        monthly_needed_display=(
            format_minor(monthly_needed_minor, goal.currency) if monthly_needed_minor is not None else None
        ),
        reached=reached,
        past_due=past_due,
        completed=goal.completed_at is not None,
        archived=goal.status == SavingsGoal.Status.ARCHIVED,
        share_of_account=goal.share_of_account,
        due_date=due_date,
        funded_item=funded_item,
        finished=finished,
    )


GOAL_AUDIT_FIELDS = {
    "scope": "scope", "name": "name", "target": "target_amount_minor", "date": "target_date",
    "account": "linked_account_id", "amount": "manual_amount_minor", "priority": "priority",
    "dependency": "depends_on_id", "time_sensitive": "time_sensitive",
    "fund": "share_of_account", "planned_item": "funds_planned_item_id",
}
DEPENDENCY_SCOPE_ERROR = "A goal can only depend on a goal in the same scope (private or household)."
DEPENDENCY_CYCLE_ERROR = "That dependency would make the goals wait on each other."
DEPENDENTS_SCOPE_ERROR = "Other goals depend on this one; change or clear their dependency before changing its scope."


def _goal_household(person, scope):
    if scope != SavingsGoal.Scope.HOUSEHOLD:
        return None
    household = current_household(person)
    if household is None:
        raise ValidationError("Join a household before adding a household savings goal.")
    return household


def _chain_reaches(start, goal_pk):
    """True when following depends_on links from `start` arrives at `goal_pk`.

    Reads each link from the database, because callers may hold copies of goals
    whose links an earlier save in the same transaction has already changed.
    """
    seen = set()
    current_pk = start.pk
    while current_pk is not None and current_pk not in seen:
        if current_pk == goal_pk:
            return True
        seen.add(current_pk)
        current_pk = SavingsGoal.objects.filter(pk=current_pk).values_list("depends_on_id", flat=True).first()
    return False


def validate_dependency(person, goal, dependency, *, scope, household):
    """Reject a dependency the editor cannot see, in another scope, or that loops; returns it as stored.

    A dependency stays within the goal's own scope so a household goal can never
    point at a private goal the other members cannot see.
    """
    dependency = stored_choice(visible_rows(SavingsGoal, person), dependency, None)
    if dependency is None:
        return None
    if goal.pk is not None and dependency.pk == goal.pk:
        raise ValidationError("A goal cannot depend on itself.")
    if scope == SavingsGoal.Scope.HOUSEHOLD:
        same_scope = dependency.scope == scope and dependency.household_id == household.pk
    else:
        same_scope = dependency.scope == scope and dependency.owner_id == person.pk
    if not same_scope:
        raise ValidationError(DEPENDENCY_SCOPE_ERROR)
    if goal.pk is not None and _chain_reaches(dependency, goal.pk):
        raise ValidationError(DEPENDENCY_CYCLE_ERROR)
    return dependency


def _check_dependents_keep_scope(goal, scope):
    if goal.pk is not None and goal.scope != scope and goal.dependents.exclude(scope=scope).exists():
        raise ValidationError(DEPENDENTS_SCOPE_ERROR)


FUND_ACCOUNT_REQUIRED = "Choose the checking or savings account this fund holds a share of."
FUND_ACCOUNT_TYPE_ERROR = "A fund can only hold a share of a checking or savings account."
FUND_SCOPE_ERROR = (
    "A household fund needs a household account, and a private fund one of your own private accounts."
)
FUND_MOVE_ERROR = "Release this fund's assigned money before moving it to another account or scope."
FUND_OFF_ERROR = "Release this fund's assigned money before it stops holding a share of the account."
FUND_MANUAL_ERROR = "A fund's amount comes from what you assign to it; leave this blank."
FUND_STARTED_ERROR = "This goal became a fund in the meantime. Open it again before you change its account."
FUND_STOPPED_ERROR = (
    "This goal stopped being a fund in the meantime. Open it again before you change its account or planned item."
)
PLANNED_ITEM_SHARE_ERROR = "Only a goal that holds a share of an account can fund a planned item."
PLANNED_ITEM_KIND_ERROR = "Choose a planned expense to fund."
PLANNED_ITEM_SCOPE_ERROR = "A goal can only fund a planned item in the same scope (private or household)."
PLANNED_ITEM_TAKEN_ERROR = "Another goal already funds that planned item."
TARGET_REQUIRED_ERROR = "Enter a target amount, or choose a planned item to take it from."
DATE_REQUIRED_ERROR = "Enter a target date, or choose a planned item to take it from."


def _planned_item_in_scope(person, item, *, scope, household):
    if scope == SavingsGoal.Scope.HOUSEHOLD:
        return item.scope == PlannedItem.Scope.HOUSEHOLD and household is not None and item.household_id == household.pk
    return item.scope == PlannedItem.Scope.PRIVATE and item.owner_id == person.pk


def validate_planned_item_link(person, goal, item, *, scope, household, share):
    """Reject a planned item the editor cannot see, of another scope, or already funded; returns it as stored."""
    item = stored_choice(visible_rows(PlannedItem, person), item, None)
    if item is None:
        return None
    if not share:
        raise ValidationError(PLANNED_ITEM_SHARE_ERROR)
    if item.kind != PlannedItem.Kind.EXPENSE:
        raise ValidationError(PLANNED_ITEM_KIND_ERROR)
    if not _planned_item_in_scope(person, item, scope=scope, household=household):
        raise ValidationError(PLANNED_ITEM_SCOPE_ERROR)
    taken = SavingsGoal.objects.filter(funds_planned_item_id=item.pk)
    if goal.pk is not None:
        taken = taken.exclude(pk=goal.pk)
    if taken.exists():
        raise ValidationError(PLANNED_ITEM_TAKEN_ERROR)
    return item


def validate_fund(goal, *, share, account, scope, household, owner_id):
    """Check a share goal's account against its scope, and protect money already assigned.

    `goal` holds the saved state (pk None for a new goal); the keyword
    arguments are the state being saved.
    """
    from .funds import SHARE_ACCOUNT_TYPES, assigned_minor, fund_matches_account

    assigned = assigned_minor(goal) if goal.pk is not None and goal.share_of_account else 0
    if not share:
        if assigned:
            raise ValidationError(FUND_OFF_ERROR)
        return
    if account is None:
        raise ValidationError(FUND_ACCOUNT_REQUIRED)
    if account.account_type not in SHARE_ACCOUNT_TYPES:
        raise ValidationError(FUND_ACCOUNT_TYPE_ERROR)
    candidate = SavingsGoal(
        scope=scope, household_id=household.pk if household is not None else None, owner_id=owner_id
    )
    if not fund_matches_account(candidate, account):
        raise ValidationError(FUND_SCOPE_ERROR)
    moved = goal.pk is not None and (
        goal.linked_account_id != account.pk or goal.scope != scope
    )
    if assigned and moved:
        raise ValidationError(FUND_MOVE_ERROR)


def _apply_payload(person, goal, payload):
    """Set the fields a payload carries; a key the payload omits stays as it is."""
    if "target_amount_minor" in payload:
        goal.target_amount_minor = payload["target_amount_minor"]
    if "target_date" in payload:
        goal.target_date = payload["target_date"]
    if "priority" in payload:
        goal.priority = payload["priority"]
    if "time_sensitive" in payload:
        goal.time_sensitive = payload["time_sensitive"]
    if "manual_amount_minor" in payload:
        goal.manual_amount_minor = payload["manual_amount_minor"]
        goal.manual_amount_date = payload.get("manual_amount_date")
    if "linked_account" in payload:
        goal.linked_account = _linked_account(person, goal, payload["linked_account"])
    if "share_of_account" in payload:
        goal.share_of_account = bool(payload["share_of_account"])
    if goal.share_of_account:
        # A fund's amount comes from its entries, never a typed figure.
        goal.manual_amount_minor = None
        goal.manual_amount_date = None


def _fill_blanks(person, payload, sent, item, *, shown_date, scope, household):
    """The payload with a blank target and date taken from `item`, the planned item the saved goal will fund.

    `sent` is the payload before changes_on_stored, which may leave the item out.
    The item fills the blanks only if the editor can see it and it still fits the
    goal. An item without a next date gives a blank date. Without an item a blank
    target is refused, and so is a date that the editor cleared while sending an
    item. A payload without the item's key clears the date.
    """
    from .funds import next_occurrence

    blank_target = "target_amount_minor" in payload and payload["target_amount_minor"] is None
    blank_date = "funds_planned_item" in sent and "target_date" in payload and payload["target_date"] is None
    if not blank_target and not blank_date:
        return payload
    if item is not None:
        item = visible_rows(PlannedItem, person).filter(pk=item.pk, kind=PlannedItem.Kind.EXPENSE).first()
        if item is not None and not _planned_item_in_scope(person, item, scope=scope, household=household):
            item = None
    filled = {}
    if blank_target:
        if item is None:
            raise ValidationError(TARGET_REQUIRED_ERROR)
        filled["target_amount_minor"] = item.amount_minor
    if blank_date:
        if item is None and sent["funds_planned_item"] is not None and shown_date is not None:
            raise ValidationError(DATE_REQUIRED_ERROR)
        filled["target_date"] = next_occurrence(item, timezone.localdate()) if item is not None else None
    return {**payload, **filled}


def _apply_planned_item(goal, payload, *, today):
    """Link or unlink the funded planned item."""
    if not goal.share_of_account:
        goal.funds_planned_item = None
        goal.planned_item_linked_on = None
        return
    if "funds_planned_item" not in payload:
        return
    item = payload["funds_planned_item"]
    if item is None:
        goal.funds_planned_item = None
        goal.planned_item_linked_on = None
        return
    if goal.funds_planned_item_id != item.pk:
        goal.funds_planned_item = item
        goal.planned_item_linked_on = today


def _linked_account(person, goal, linked_account):
    if linked_account is not None and linked_account.pk == goal.linked_account_id:
        return goal.linked_account
    return stored_choice(visible_rows(Account, person), linked_account, None)


# The goal fields a form carries; each group is saved together (see changes_on_stored).
GOAL_FORM_GROUPS = (
    ("scope",), ("name",), ("target_amount_minor",), ("target_date",), ("priority",), ("depends_on",),
    ("time_sensitive",), ("manual_amount_minor", "manual_amount_date"),
    ("share_of_account", "linked_account", "funds_planned_item"),
)


def hidden_goal_links(principal, goal):
    """The links of the goal that its edit form cannot offer this member; see hidden_links."""
    return hidden_links(goal, {
        "linked_account": visible_rows(Account, principal),
        "funds_planned_item": visible_rows(PlannedItem, principal).filter(kind=PlannedItem.Kind.EXPENSE),
    })


# Fields of the edit page that share one question, as they are saved together.
GOAL_PAGE_GROUPS = (
    ("manual_amount", "manual_amount_date"), ("share_of_account", "linked_account", "funds_planned_item"),
)


def goal_page_values(principal, goal):
    """What the edit page shows this member; a link the form can't offer is blank, as no link is."""
    blank = hidden_goal_links(principal, goal)
    dependency = visible_rows(SavingsGoal, principal).filter(pk=goal.depends_on_id).first()
    manual = goal.manual_amount_minor
    return {
        "name": goal.name,
        "target_amount": Decimal(goal.target_amount_minor) / 100,
        "target_date": goal.target_date,
        "priority": goal.priority,
        "depends_on": dependency.pk if dependency is not None else None,
        "time_sensitive": goal.time_sensitive,
        "scope": goal.scope,
        "linked_account": None if "linked_account" in blank else goal.linked_account_id,
        "share_of_account": goal.share_of_account,
        "funds_planned_item": None if "funds_planned_item" in blank else goal.funds_planned_item_id,
        "manual_amount": Decimal(manual) / 100 if manual is not None else None,
        "manual_amount_date": goal.manual_amount_date,
    }


def _check_still_a_fund(payload, shown, goal):
    """Refuse another account or item from an editor who saw a fund that is none now, or the other way round.

    Taking the share as the editor saw it would end the fund, or start one, without a word.
    """
    if goal.share_of_account == shown["share_of_account"]:
        return
    if payload.get("share_of_account", shown["share_of_account"]) != shown["share_of_account"]:
        return
    links = [name for name in ("linked_account", "funds_planned_item") if name in payload]
    if any(getattr(payload[name], "pk", None) != shown[name] for name in links):
        raise ValidationError(FUND_STARTED_ERROR if goal.share_of_account else FUND_STOPPED_ERROR)


@transaction.atomic
def save_savings_goal(principal, payload, *, goal=None, hidden=None, page=None):
    """Create or edit a goal. Optional payload keys that are absent are left unchanged.

    An edit starts from the goal as stored and the payload that changes_on_stored
    leaves; _fill_blanks and the rules for a fund then apply to the result. `hidden`
    is hidden_goal_links as the request read the goal; without it, as of this call.
    `page` is the OpenedPage the edit came from: it stops the save when the member
    must be asked about a newer value.
    """
    person = _person(principal, check_authenticated=False)
    lock_actor_household(person)
    shown_date = None
    if goal is None:
        goal = SavingsGoal(owner=person)
        before = stored = None
        unseen = set()
        payload = {"target_amount_minor": None} | payload
        sent = payload
    else:
        shown = shown_values(goal, GOAL_FORM_GROUPS)
        hidden = hidden_goal_links(person, goal) if hidden is None else hidden
        if payload.get("scope", goal.scope) != goal.scope:
            hidden = hidden - {"funds_planned_item"}  # A move to another scope chooses its item anew.
        load_stored(goal, SavingsGoal.objects.select_for_update(of=("self",)))
        check_can_edit(person, goal)
        if page is not None:
            page.check(goal_page_values(person, goal))
            if "target_date" in page.kept_blanks:
                # The member chose to keep the blank date, so the planned item doesn't fill it.
                payload = {name: value for name, value in payload.items() if name != "target_date"}
        shown_date = shown["target_date"]
        sent = without_hidden_blanks(payload, hidden)
        payload = changes_on_stored(sent, shown, goal, GOAL_FORM_GROUPS)
        _check_still_a_fund(payload, shown, goal)
        before = snapshot(goal, GOAL_AUDIT_FIELDS)
        unseen = {"planned_item"} if "funds_planned_item" in hidden_goal_links(person, goal) else set()
        stored = stored_columns(goal)
    scope = payload["scope"] if stored is None else payload.get("scope", goal.scope)
    assigned_household = _goal_household(person, scope)
    if stored is not None:
        if goal.scope != scope and goal.owner_id != person.pk:  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
            raise PermissionDenied(DENIED)
        _check_dependents_keep_scope(goal, scope)
    was_household = stored is not None and goal.scope == SavingsGoal.Scope.HOUSEHOLD
    dependency = payload["depends_on"] if "depends_on" in payload else goal.depends_on
    dependency = validate_dependency(person, goal, dependency, scope=scope, household=assigned_household)
    share = bool(payload["share_of_account"]) if "share_of_account" in payload else goal.share_of_account
    item = payload["funds_planned_item"] if "funds_planned_item" in payload else goal.funds_planned_item
    if share and payload.get("manual_amount_minor") is not None:
        raise ValidationError(FUND_MANUAL_ERROR)
    if share or goal.share_of_account:
        account = (
            _linked_account(person, goal, payload["linked_account"])
            if "linked_account" in payload
            else goal.linked_account
        )
        if stored is not None:
            _lock_fund_accounts(goal, account)
        validate_fund(
            goal, share=share, account=account, scope=scope, household=assigned_household,
            owner_id=goal.owner_id,  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
        )
    if share and item is not None and (
        item.pk != goal.funds_planned_item_id or goal.scope != scope  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    ):
        item = validate_planned_item_link(
            person, goal, item, scope=scope, household=assigned_household, share=share
        )
        if "funds_planned_item" in payload:
            payload = {**payload, "funds_planned_item": item}
    payload = _fill_blanks(
        person, payload, sent, item if share else None,
        shown_date=shown_date, scope=scope, household=assigned_household,
    )
    _apply_payload(person, goal, payload)
    _apply_planned_item(goal, payload, today=timezone.localdate())
    goal.scope = scope
    goal.household = assigned_household
    goal.name = payload["name"] if "name" in payload else goal.name
    goal.currency = "USD"
    goal.depends_on = dependency
    if stored is None:
        goal.save()
        record(person, AuditEvent.Action.RECORD_CREATED, AuditEvent.TargetType.GOAL, goal.pk,
               audience=owned_audience(goal))
        return goal
    save_changed_columns(goal, stored)
    changed = changed_names(before, snapshot(goal, GOAL_AUDIT_FIELDS), unseen)
    if changed:
        record(person, AuditEvent.Action.RECORD_EDITED, AuditEvent.TargetType.GOAL, goal.pk,
               audience=owned_audience(goal), fields=changed)
    if was_household and goal.scope != SavingsGoal.Scope.HOUSEHOLD:
        from .chat.services import delete_conversations_without_access

        delete_conversations_without_access(goal_ids=(goal.pk,))
    return goal


def _lock_fund_accounts(saved, account):
    """Lock the fund's saved and new accounts in id order, after its goal row.

    The same order as an assignment and a chat edit (goal, then account), so none deadlock.
    """
    saved_account_id = saved.linked_account_id  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    ids = sorted({pk for pk in (saved_account_id, account.pk if account is not None else None) if pk is not None})
    lock_accounts(ids, pks_only=True)


@transaction.atomic
def set_savings_goal_completed(principal, goal, completed):
    person = _person(principal, check_authenticated=False)
    lock_actor_household(person)
    load_stored(goal, SavingsGoal.objects.select_for_update(of=("self",)))
    check_can_edit(person, goal)
    was_completed = goal.completed_at is not None
    goal.completed_at = timezone.now() if completed else None
    goal.save(update_fields=["completed_at", "updated_at"])
    if was_completed != bool(completed):
        record(person, AuditEvent.Action.RECORD_COMPLETED if completed else AuditEvent.Action.RECORD_RESTORED,
               AuditEvent.TargetType.GOAL, goal.pk, audience=owned_audience(goal), fields=("status",))


@transaction.atomic
def set_savings_goal_archived(principal, goal, archived):
    person = _person(principal, check_authenticated=False)
    lock_actor_household(person)
    load_stored(goal, SavingsGoal.objects.select_for_update(of=("self",)))
    check_can_edit(person, goal)
    was_archived = goal.status == SavingsGoal.Status.ARCHIVED
    if archived:
        goal.status = SavingsGoal.Status.ARCHIVED
        goal.archived_at = timezone.now()
    else:
        goal.status = SavingsGoal.Status.ACTIVE
        goal.archived_at = None
    goal.save(update_fields=["status", "archived_at", "updated_at"])
    if was_archived != bool(archived):
        record(person, AuditEvent.Action.RECORD_ARCHIVED if archived else AuditEvent.Action.RECORD_RESTORED,
               AuditEvent.TargetType.GOAL, goal.pk, audience=owned_audience(goal), fields=("status",))
