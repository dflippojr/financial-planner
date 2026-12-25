from dataclasses import dataclass
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import BooleanField, Case, Exists, ExpressionWrapper, F, OuterRef, Prefetch, Q, Subquery, Value, When
from django.db.models.functions import Cast, Coalesce
from django.urls import reverse
from django.utils import timezone

from .access import DENIED, require_person
from .alert_services import schedule_after_category_change
from .category_services import assignable_categories, ensure_household_categories
from .households import current_household
from .ledger_counting import editing_exclusion_exists_for, exclusion_exists_for
from .ledger_edits import CategoryBoundary, category_ids_of
from .refund_links import (
    drop_refund_links_to_originals,
    refunds_following_each,
    restore_refund_categories,
    track_deleted_refund_counting,
)
from .audit_services import changed_names, origin, record, snapshot
from .auto_notes import (
    NO_NOTE_TO_ADD,
    append_note_lines,
    apply_line_to_existing,
    rows_needing_line,
    rule_source,
    validate_note_line,
    with_rule_note,
)
from .untracked_transfers import history_label as untracked_history_label
from .lifecycle_services import lock_actor_household
from .models import (
    Account,
    AuditEvent,
    Category,
    CategoryRule,
    CategorySuggestion,
    Household,
    Membership,
    RefundLink,
    RuleApplication,
    RuleApplicationEntry,
    Transaction,
    TransactionCorrectionHistory,
    TransferPair,
)
from .account_locks import refund_dependency_transaction, lock_refund_dependency_accounts


def _rule_or_404(principal, rule_id):
    person = require_person(principal)
    rule = (
        CategoryRule.objects.visible_to(person)
        .select_related("category", "account", "owner_person", "owner_household")
        .filter(pk=rule_id)
        .first()
    )
    if rule is None:
        raise PermissionDenied(DENIED)
    return person, rule


def _personal_account_ids(person):
    return set(Account.objects.visible_to(person).values_list("pk", flat=True))


def _validate_rule_account(rule, person, household):
    if rule.account_id is None:
        return
    if rule.owner_person_id:
        if rule.account_id not in _personal_account_ids(person):
            raise ValidationError("Choose an account you can access.")
        return
    if rule.account.scope != Account.Scope.HOUSEHOLD or rule.account.household_id != household.pk:
        raise ValidationError("A household rule can only target a household-shared account.")


def _validate_rule_category(rule, household):
    if rule.marks_untracked_transfer:
        # The mark is its own action (#642); the rule never carries a category.
        if rule.category_id is not None or rule.scope_household_id != household.pk:
            raise ValidationError("Choose a household category.")
        return
    if rule.category.household_id != household.pk or rule.category.code == Category.Code.TRANSFER:
        raise ValidationError("Choose a household category.")


def _rule_category(person, action, category_id):
    """The rule's category: an assignable one, or None for an untracked-transfer rule."""
    if action == CategoryRule.Action.UNTRACKED_TRANSFER:
        return None
    if action != CategoryRule.Action.CATEGORIZE:
        raise ValidationError("Choose what the rule does.")
    category = assignable_categories(person).filter(pk=category_id).first()
    if category is None:
        raise PermissionDenied(DENIED)
    return category


def _set_rule_action(rule, action, category, household):
    rule.action = action
    rule.category = category
    rule.scope_household = household if action == CategoryRule.Action.UNTRACKED_TRANSFER else None


def _visible_rule_account(person, account_id):
    if not account_id:
        return None
    account = Account.objects.visible_to(person).filter(pk=account_id).first()
    if account is None:
        raise PermissionDenied(DENIED)
    return account


def _rule_for_save(person, household, rule_id, owner_kind, enabled):
    if rule_id is None:
        return CategoryRule(enabled=enabled)
    _, rule = _rule_or_404(person, rule_id)
    if owner_kind == "personal" and rule.owner_person_id != person.pk:
        raise PermissionDenied(DENIED)
    if owner_kind == "household" and rule.owner_household_id != household.pk:
        raise PermissionDenied(DENIED)
    return rule


def _set_rule_owner(rule, person, household, owner_kind):
    if owner_kind == "personal":
        rule.owner_person = person
        rule.owner_household = None
        return
    if owner_kind == "household":
        rule.owner_person = None
        rule.owner_household = household
        return
    raise ValidationError("Choose personal or household.")


RULE_AUDIT_FIELDS = {
    "match": "description_contains", "account": "account_id", "amount": "min_amount_minor",
    "target": "max_amount_minor", "category": "category_id", "priority": "priority", "enabled": "enabled",
    "owner": "owner_household_id", "kind": "action", "note": "note",
}
# Fields whose change alters what a rule does to a transaction's category or mark,
# so the rule must be previewed and applied again. A note-only edit keeps it
# confirmed: the note reaches only new transactions on its own (#684).
RULE_MATCH_FIELDS = {key: value for key, value in RULE_AUDIT_FIELDS.items() if key != "note"}


def _rule_audience(rule):
    if rule.owner_household_id:
        return {"household": Household(pk=rule.owner_household_id)}
    return {"private_owner": rule.owner_person}


def _actor_audience(person, rule):
    """Household rule events go to the household; otherwise to the acting member alone.

    Callers hold a rule that was read through the actor's visibility, so a
    household rule means the actor is a current member of that household.
    """
    if rule.owner_household_id:
        return {"household": Household(pk=rule.owner_household_id)}
    return {"private_owner": person}


@transaction.atomic
def save_category_rule(
    principal,
    *,
    rule_id=None,
    owner_kind,
    description_contains,
    account_id,
    min_amount_minor,
    max_amount_minor,
    category_id,
    priority,
    enabled=True,
    action=CategoryRule.Action.CATEGORIZE,
    note=None,
):
    """Create or edit a rule. `note` None keeps the stored note (blank for a new rule)."""
    person = require_person(principal)
    household = current_household(person)
    if household is None:
        raise PermissionDenied(DENIED)
    note_line = None if note is None else validate_note_line(note)
    lock_actor_household(person)
    ensure_household_categories(household)
    cleaned = (description_contains or "").strip()
    if not cleaned:
        raise ValidationError("Enter text to match in the description.")
    if min_amount_minor is not None and max_amount_minor is not None and min_amount_minor > max_amount_minor:
        raise ValidationError("The minimum amount must be at most the maximum.")
    category = _rule_category(person, action, category_id)
    rule = _rule_for_save(person, household, rule_id, owner_kind, enabled)
    before = snapshot(rule, RULE_AUDIT_FIELDS) if rule.pk else None
    match_before = snapshot(rule, RULE_MATCH_FIELDS) if rule.pk else None
    _set_rule_owner(rule, person, household, owner_kind)
    rule.description_contains = cleaned
    rule.account = _visible_rule_account(person, account_id)
    rule.min_amount_minor = min_amount_minor
    rule.max_amount_minor = max_amount_minor
    _set_rule_action(rule, action, category, household)
    rule.priority = priority
    rule.enabled = enabled
    if note_line is not None:
        rule.note = note_line
    # A new or edited rule must be previewed and applied again before it
    # categorizes imports and syncs on its own; a note-only edit stays confirmed.
    if match_before is None or changed_names(match_before, snapshot(rule, RULE_MATCH_FIELDS)):
        rule.confirmed_at = None
    _validate_rule_account(rule, person, household)
    _validate_rule_category(rule, household)
    rule.save()
    if before is None:
        record(person, AuditEvent.Action.RECORD_CREATED, AuditEvent.TargetType.RULE, rule.pk,
               audience=_rule_audience(rule))
    else:
        changed = changed_names(before, snapshot(rule, RULE_AUDIT_FIELDS))
        if changed == ["enabled"]:
            action = AuditEvent.Action.RECORD_ENABLED if rule.enabled else AuditEvent.Action.RECORD_DISABLED
        else:
            action = AuditEvent.Action.RECORD_EDITED
        if changed:
            record(person, action, AuditEvent.TargetType.RULE, rule.pk, audience=_rule_audience(rule), fields=changed)
    return rule


@transaction.atomic
def set_rule_enabled(principal, rule_id, enabled):
    person, rule = _rule_or_404(principal, rule_id)
    lock_actor_household(person)
    was_enabled = rule.enabled
    rule.enabled = bool(enabled)
    rule.save(update_fields=("enabled", "updated_at"))
    if was_enabled != rule.enabled:
        record(person, AuditEvent.Action.RECORD_ENABLED if rule.enabled else AuditEvent.Action.RECORD_DISABLED,
               AuditEvent.TargetType.RULE, rule.pk, audience=_rule_audience(rule), fields=("enabled",))
    return rule


def _people_who_can_see(account):
    if account.scope == Account.Scope.PRIVATE:
        return [account.owner_id]
    return list(
        Membership.objects.filter(household_id=account.household_id, ended_at__isnull=True).values_list(
            "person_id", flat=True
        )
    )


def personal_rule_is_inactive(rule):
    if not rule.owner_person_id:
        return False
    cached = getattr(rule, "_cached_inactive", None)
    if cached is None:
        cached = not Membership.objects.filter(
            person_id=rule.owner_person_id,
            household_id=rule.rule_household_id,
            ended_at__isnull=True,
        ).exists()
        rule._cached_inactive = cached
    return cached


# The household a rule reaches, as `CategoryRule.rule_household_id` reads it, for
# use inside a subquery on the rule.
_RULE_HOUSEHOLD = Coalesce(OuterRef("category__household_id"), OuterRef("scope_household_id"))


def ordered_rules_for_account(account, *, confirmed_only=False):
    enabled = CategoryRule.objects.filter(enabled=True)
    if confirmed_only:
        enabled = enabled.filter(confirmed_at__isnull=False)
    eligible = Q(owner_household__isnull=True, owner_person_id__in=_people_who_can_see(account))
    if account.scope == Account.Scope.HOUSEHOLD:
        eligible |= Q(owner_household_id=account.household_id)
    rules = list(enabled.filter(eligible).select_related("category", "account", "owner_person")
        .annotate(_cached_inactive=~Exists(Membership.objects.filter(
            person_id=OuterRef("owner_person_id"),
            household_id=_RULE_HOUSEHOLD,
            ended_at__isnull=True,
        )))
        .order_by("priority", "pk")
    )
    personal = [rule for rule in rules if not rule.owner_household_id and not personal_rule_is_inactive(rule)]
    household = [rule for rule in rules if rule.owner_household_id]
    return personal + household


def _owner_account_ids(rule):
    cached = getattr(rule, "_cached_owner_account_ids", None)
    if cached is None:
        cached = _personal_account_ids(rule.owner_person)
        rule._cached_owner_account_ids = cached
    return cached


def _rule_owner_matches_transaction(rule, txn):
    if rule.owner_household_id:
        return (
            txn.account.scope == Account.Scope.HOUSEHOLD
            and txn.account.household_id == rule.owner_household_id
        )
    if not rule.owner_person_id:
        return True
    if personal_rule_is_inactive(rule) or txn.account_id not in _owner_account_ids(rule):
        return False
    if txn.account.scope != Account.Scope.HOUSEHOLD:
        return True
    return txn.account.household_id == rule.rule_household_id


def _rule_fields_match(rule, description, account_id, amount_minor):
    if rule.description_contains.casefold() not in description.casefold():
        return False
    if rule.account_id and account_id != rule.account_id:
        return False
    if rule.min_amount_minor is not None and amount_minor < rule.min_amount_minor:
        return False
    return rule.max_amount_minor is None or amount_minor <= rule.max_amount_minor


def rule_matches_transaction(rule, txn):
    return _rule_fields_match(rule, txn.description, txn.account_id, txn.amount_minor) and (
        _rule_owner_matches_transaction(rule, txn)
    )


def first_matching_rule(txn, rules=None):
    candidates = rules if rules is not None else ordered_rules_for_account(txn.account)
    for rule in candidates:
        if rule_matches_transaction(rule, txn):
            return rule
    return None


def _is_winning_rule(txn, rule, rules=None):
    winner = first_matching_rule(txn, rules)
    return winner is not None and winner.pk == rule.pk


# A category rule never overwrites a category set by hand or split into parts.
# Marking a row as an untracked transfer (#642) keeps its category, so an
# untracked-transfer rule reaches those rows too, but never an investment account.
_CATEGORIZABLE = ~Q(category_source__in=(Transaction.CategorySource.MANUAL, Transaction.CategorySource.SPLIT))
_MARKABLE = ~Q(account__account_type=Account.Type.INVESTMENT)


def _candidate_base(person, *, keep_marked=False):
    """Rows any rule may change: active cash flow, not inherited from a purchase or a
    linked refund, and not already left out of income and spending.

    keep_marked also keeps rows left out only by an untracked-transfer mark: an
    untracked-transfer rule's note reaches the rows it already marked (#684).
    """
    left_out = Q(_edit_excluded=False) | Q(untracked_transfer=True) if keep_marked else Q(_edit_excluded=False)
    return (
        Transaction.objects.visible_to(person)
        .filter(status=Transaction.Status.ACTIVE, kind=Transaction.Kind.CASH_FLOW)
        .exclude(category_source=Transaction.CategorySource.INHERITED)
        .filter(Q(refund_link__isnull=True))
        .annotate(_excluded=exclusion_exists_for(person), _edit_excluded=editing_exclusion_exists_for(person))
        .filter(left_out)
    )


def _candidate_queryset(person, *, untracked=False, keep_marked=False):
    return (
        _candidate_base(person, keep_marked=keep_marked)
        .filter(_MARKABLE if untracked else _CATEGORIZABLE)
        .select_related("account", "category", "account__owner", "account__household")
    )


MIN_OFFER_CONTAINS = 3
MIN_OFFER_OTHERS = 2


def manual_rule_offer(principal, txn):
    """A rule-form prefill for a hand-set category that other rows' descriptions share.

    The count is what preview_unsaved_rule would change for a new personal rule
    with this text, this category and priority 0: same candidates, casefold
    matching and rule precedence. Another member's private rows never count.
    At most two queries.
    """
    contains = _offer_text(txn)
    if contains is None:
        return None
    person = require_person(principal)
    rows = _offer_rows(person, txn, contains)
    if len(rows) < MIN_OFFER_OTHERS:
        return None
    household_id = rows[0]["_household_id"]
    rules = _offer_rules(person, household_id)
    needle = contains.casefold()
    if any(
        rule._visible and rule.category_id == txn.category_id and rule.description_contains.casefold() == needle
        for rule in rules
    ):
        return None
    count = sum(1 for row in rows if not _offer_row_blocked(row, rules, person, household_id))
    if count < MIN_OFFER_OTHERS:
        return None
    return {
        "description_contains": contains,
        "category_name": rows[0]["_category_name"],
        "count": count,
        "url": reverse("category-rule-list")
        + "?"
        + urlencode({"description_contains": contains, "category": txn.category_id}),
    }


def _offer_text(txn):
    if (
        txn.status != Transaction.Status.ACTIVE
        or txn.category_source != Transaction.CategorySource.MANUAL
        or txn.category_id is None
        or txn.is_excluded_transfer_for_editing
    ):
        return None
    contains = (txn.description or "").strip()[:200].strip()
    return contains if len(contains) >= MIN_OFFER_CONTAINS else None


def _offer_rows(person, txn, contains):
    """Rows a personal rule in this category could change, matched like a rule matches."""
    category = (
        Category.objects.visible_to(person)
        .filter(pk=txn.category_id)
        .exclude(code__in=(Category.Code.TRANSFER, Category.Code.UNCATEGORIZED))
    )
    # Accepting an AI suggestion saves the category as manual; that path has its
    # own rule proposal.
    accepted = CategorySuggestion.objects.filter(
        transaction_id=txn.pk, category_id=txn.category_id, status=CategorySuggestion.Status.ACCEPTED
    )
    household_id = Subquery(category.values("household_id")[:1])
    rows = (
        _candidate_queryset(person)
        .select_related(None)
        .filter(Exists(category), ~Exists(accepted))
        .filter(
            Q(account__scope=Account.Scope.PRIVATE)
            | Q(account__scope=Account.Scope.HOUSEHOLD, account__household_id=household_id)
        )
        .exclude(pk=txn.pk)
        .exclude(category_id=txn.category_id)
        .annotate(_household_id=household_id, _category_name=Subquery(category.values("name")[:1]))
        .values(
            "account_id", "account__scope", "account__household_id", "description", "amount_minor",
            "_household_id", "_category_name",
        )
    )
    needle = contains.casefold()
    return [row for row in rows if needle in row["description"].casefold()]


def _offer_rules(person, household_id):
    """Visible rules (for the duplicate check) and every enabled personal rule that
    could run before a new personal rule on the viewer's private or this household's
    rows. Household rules run after all personal rules, so they never take precedence."""
    current = Membership.objects.filter(ended_at__isnull=True)
    return list(
        CategoryRule.objects.filter(
            Q(owner_person=person)
            | Q(owner_household_id=household_id)
            | Q(enabled=True, owner_person_id__in=current.filter(household_id=household_id).values("person_id"))
        )
        .select_related("category")
        .annotate(
            _visible=Q(owner_person=person) | Q(owner_household_id=household_id),
            _member=Exists(current.filter(person_id=OuterRef("owner_person_id"), household_id=household_id)),
            _cached_inactive=~Exists(current.filter(
                person_id=OuterRef("owner_person_id"), household_id=_RULE_HOUSEHOLD
            )),
        )
        .order_by("priority", "pk")
    )


def _offer_personal_rule_applies(rule, row, person, household_id):
    """rule_matches_transaction for a personal rule and an in-scope row, without
    per-owner account lookups."""
    if not rule.enabled or rule.owner_household_id or rule._cached_inactive:
        return False
    if not _rule_fields_match(rule, row["description"], row["account_id"], row["amount_minor"]):
        return False
    if row["account__scope"] == Account.Scope.HOUSEHOLD:
        # Every current member sees the household's accounts.
        return rule._member and rule.rule_household_id == household_id
    # A private row in scope is the viewer's own.
    return rule.owner_person_id == person.pk


def _offer_row_blocked(row, rules, person, household_id):
    """Whether an existing rule wins over a new priority-0 personal rule, as preview_unsaved_rule decides."""
    winner = next((rule for rule in rules if _offer_personal_rule_applies(rule, row, person, household_id)), None)
    return winner is not None and winner.priority <= 0


def _matching_queryset(person, rule, *, for_note=False):
    """The rows the rule matches now. for_note keeps rows an untracked-transfer rule already marked."""
    qs = _candidate_queryset(
        person, untracked=rule.marks_untracked_transfer, keep_marked=for_note and rule.marks_untracked_transfer
    )
    if rule.account_id:
        qs = qs.filter(account_id=rule.account_id)
    if rule.min_amount_minor is not None:
        qs = qs.filter(amount_minor__gte=rule.min_amount_minor)
    if rule.max_amount_minor is not None:
        qs = qs.filter(amount_minor__lte=rule.max_amount_minor)
    if rule.owner_household_id:
        qs = qs.filter(account__scope=Account.Scope.HOUSEHOLD, account__household_id=rule.owner_household_id)
    elif rule.owner_person_id:
        if personal_rule_is_inactive(rule):
            return qs.none()
        qs = qs.filter(account_id__in=_personal_account_ids(rule.owner_person)).filter(
            Q(account__scope=Account.Scope.PRIVATE)
            | Q(account__scope=Account.Scope.HOUSEHOLD, account__household_id=rule.rule_household_id)
        )
    # Match descriptions in Python with casefold, exactly like automatic
    # application, so preview, manual apply, and auto-apply agree (database
    # icontains folds case differently, for example STRASSE versus Straße).
    needle = rule.description_contains.casefold()
    matching_ids = [pk for pk, description in qs.values_list("pk", "description") if needle in description.casefold()]
    return qs.filter(pk__in=matching_ids)


def _rules_by_account(rows):
    by_account = {}
    owner_accounts = {}
    for txn in rows:
        if txn.account_id in by_account:
            continue
        rules = ordered_rules_for_account(txn.account)
        for rule in rules:
            if rule.owner_person_id:
                if rule.owner_person_id not in owner_accounts:
                    owner_accounts[rule.owner_person_id] = _personal_account_ids(rule.owner_person)
                rule._cached_owner_account_ids = owner_accounts[rule.owner_person_id]
        by_account[txn.account_id] = rules
    return by_account


def _winning_rows(rows, rule):
    rules_by_account = _rules_by_account(rows)
    return [txn for txn in rows if _is_winning_rule(txn, rule, rules_by_account[txn.account_id])]


def _preview_rows(person, rule, *, for_note=False):
    """Matching rows for display, with current-category labels limited to what
    the viewer can still see (a category from a household they left stays hidden)."""
    return list(
        _matching_queryset(person, rule, for_note=for_note)
        .select_related(None)
        .select_related("account", "account__owner", "account__household")
        .prefetch_related(Prefetch("category", queryset=Category.objects.visible_to(person)))
        .order_by("-transaction_date", "-pk")
    )


def preview_rule(principal, rule_id):
    person, rule = _rule_or_404(principal, rule_id)
    rows = _preview_rows(person, rule)
    matches = _winning_rows(rows, rule)
    return rule, matches


def unsaved_rule(
    principal,
    *,
    owner_kind,
    description_contains,
    account_id=None,
    min_amount_minor=None,
    max_amount_minor=None,
    category_id,
    priority=0,
):
    """A rule as save_category_rule would build it, checked the same way but never saved."""
    person = require_person(principal)
    household = current_household(person)
    if household is None:
        raise PermissionDenied(DENIED)
    ensure_household_categories(household)
    cleaned = (description_contains or "").strip()
    if not cleaned:
        raise ValidationError("Enter text to match in the description.")
    if min_amount_minor is not None and max_amount_minor is not None and min_amount_minor > max_amount_minor:
        raise ValidationError("The minimum amount must be at most the maximum.")
    category = assignable_categories(person).filter(pk=category_id).first()
    if category is None:
        raise PermissionDenied(DENIED)
    rule = CategoryRule(
        description_contains=cleaned,
        min_amount_minor=min_amount_minor,
        max_amount_minor=max_amount_minor,
        category=category,
        priority=priority,
        enabled=True,
    )
    _set_rule_owner(rule, person, household, owner_kind)
    rule.account = _visible_rule_account(person, account_id)
    _validate_rule_account(rule, person, household)
    _validate_rule_category(rule, household)
    return rule


def preview_unsaved_rule(principal, rule):
    """The transactions a not-yet-saved rule would categorize if it were saved and applied now.

    Same candidates and precedence as preview_rule. A new rule sorts after existing
    rules of equal priority, so it wins only where nothing matches earlier.
    """
    person = require_person(principal)
    matches = []
    rows = _preview_rows(person, rule)
    rules_by_account = _rules_by_account(rows)
    for txn in rows:
        if _new_rule_wins(rule, first_matching_rule(txn, rules_by_account[txn.account_id])):
            matches.append(txn)
    return matches


def _new_rule_wins(rule, winner):
    """Whether an unsaved rule beats the existing first match. Personal rules all run
    before household rules, so a household winner never blocks a personal rule and a
    personal winner always blocks a household one."""
    if winner is None:
        return True
    if bool(winner.owner_household_id) != bool(rule.owner_household_id):
        return not rule.owner_household_id
    return winner.priority > rule.priority


def _history_new_label(boundary, category, rule):
    return f"{boundary.label(category)} (rule: {rule.description_contains})"


def _rule_suffix(rule):
    return f" (rule: {rule.description_contains})"


def _linked_refunds(transactions):
    original_ids = [txn.pk for txn in transactions]
    if not original_ids:
        return []
    return list(
        Transaction.objects.filter(
            refund_link__original_id__in=original_ids,
            status=Transaction.Status.ACTIVE,
        )
    )


def _lock_transactions(person, transactions):
    lock_actor_household(person)
    graph = lock_refund_dependency_accounts({item.account_id for item in transactions})
    to_lock = list(transactions) + (_linked_refunds(transactions) if graph.has_live_links else [])
    ids = sorted({item.pk for item in to_lock})
    return list(
        Transaction.objects.select_for_update(of=("self",))
        .select_related("account", "category", "account__owner", "account__household")
        .filter(pk__in=ids, status=Transaction.Status.ACTIVE)
        .order_by("pk")
    )


def _eligible_ids(person, locked, *, untracked=False):
    return set(
        _candidate_queryset(person, untracked=untracked)
        .filter(pk__in=[item.pk for item in locked])
        .values_list("pk", flat=True)
    )


def _eligible_by_action(person, locked):
    """`(categorizable ids, markable ids)` among locked rows, in one query."""
    rows = (
        _candidate_base(person)
        .filter(_CATEGORIZABLE | _MARKABLE, pk__in=[item.pk for item in locked])
        .annotate(
            _categorizable=ExpressionWrapper(_CATEGORIZABLE, output_field=BooleanField()),
            _markable=ExpressionWrapper(_MARKABLE, output_field=BooleanField()),
        )
        .values_list("pk", "_categorizable", "_markable")
    )
    categorizable, markable_ids = set(), set()
    for pk, can_categorize, can_mark in rows:
        if can_categorize:
            categorizable.add(pk)
        if can_mark:
            markable_ids.add(pk)
    return categorizable, markable_ids


def _still_eligible(person, locked, *, untracked=False):
    """Recheck eligibility once rows are locked.

    A transfer confirmed (or a row reclassified) between the preview query and
    the lock must not be categorized or marked by the rule.
    """
    eligible_ids = _eligible_ids(person, locked, untracked=untracked)
    return [item for item in locked if item.pk in eligible_ids]


def _protected_source(txn):
    return txn.category_source in (
        Transaction.CategorySource.MANUAL,
        Transaction.CategorySource.INHERITED,
        Transaction.CategorySource.SPLIT,
    )


def _apply_to_locked(person, rule, locked, *, require_first_match=True):
    changed = []
    skipped_manual = 0
    refund_ids = set(RefundLink.objects.filter(
        refund_id__in=[txn.pk for txn in locked]
    ).values_list("refund_id", flat=True))
    rules_by_account = _rules_by_account(locked) if require_first_match else {}
    for txn in locked:
        if not rule.marks_untracked_transfer and txn.category_source in (
            Transaction.CategorySource.MANUAL, Transaction.CategorySource.SPLIT
        ):
            skipped_manual += 1
            continue
        if txn.category_source == Transaction.CategorySource.INHERITED or txn.pk in refund_ids:
            continue
        if require_first_match:
            if not _is_winning_rule(txn, rule, rules_by_account[txn.account_id]):
                continue
        elif not rule_matches_transaction(rule, txn):
            continue
        changed.append(txn)
    if not changed:
        return None, skipped_manual
    applications = _apply_automatic_rule_groups(person, {rule.pk: {"rule": rule, "rows": changed}})
    return applications[0], skipped_manual


RULE_CHANGED_SINCE_PREVIEW = "This rule changed since its preview. Check the preview and apply again."


@refund_dependency_transaction
def apply_rule(principal, rule_id, *, previewed_version=None):
    """Apply a rule to its preview matches and confirm it for automatic use.

    previewed_version is the rule's updated_at (ISO format) from the page that
    showed the preview. Only that exact version is confirmed: an edit saved
    since then must be previewed again before it applies on its own.
    """
    person, rule = _rule_or_404(principal, rule_id)
    if not rule.enabled:
        raise ValidationError("Enable the rule before applying it.")
    expected_version = previewed_version or rule.updated_at.isoformat()
    # Household lock first, as saving and toggling rules do. Saves take the
    # same lock, so the rule cannot change between this check and the write.
    lock_actor_household(person)
    person, rule = _rule_or_404(principal, rule_id)
    if not rule.enabled or rule.updated_at.isoformat() != expected_version:
        raise ValidationError(RULE_CHANGED_SINCE_PREVIEW)
    # Applying confirms the preview, so the rule now applies automatically.
    CategoryRule.objects.filter(pk=rule.pk).update(confirmed_at=timezone.now())
    preview = _winning_rows(list(_matching_queryset(person, rule).order_by("pk")), rule)
    if not preview:
        return None, 0
    # Linked refunds included: they follow their original out of their own category.
    rows = _lock_transactions(person, preview)
    previous_category_ids = category_ids_of(rows)
    locked = _still_eligible(person, rows, untracked=rule.marks_untracked_transfer)
    # Re-read the rule once rows are locked: a save that committed meanwhile
    # must not leave the old category applied under the updated rule.
    person, rule = _rule_or_404(principal, rule_id)
    if not rule.enabled:
        return None, 0
    with origin(per_row=False):
        application, skipped_manual = _apply_to_locked(person, rule, locked)
    if application is not None:
        # Budget alerts recheck on commit, as after every other category change (#798).
        # A rule that marks transfers changes what counts, not the category.
        schedule_after_category_change(
            [txn.pk for txn in locked],
            previous_category_ids=None if rule.marks_untracked_transfer else previous_category_ids,
        )
    return application, skipped_manual


def _rows_for_note(rule, rows):
    """(the rows the rule's note would be added to, how many more need it but are left out by `with_rule_note`)."""
    needing = rows_needing_line(rows, rule.note)
    targets = [txn for _rule, txn in with_rule_note((rule, txn) for txn in needing)]
    return targets, len(needing) - len(targets)


def rule_note_matches(principal, rule):
    """The existing rows the rule's note would be added to (#684): its current matches,
    plus any an untracked-transfer rule already marked, that still need the line."""
    rows, _left_out = rule_note_preview(principal, rule)
    return rows


def rule_note_preview(principal, rule):
    """`rule_note_matches` plus the number of rows left out (see `_rows_for_note`)."""
    if not rule.note:
        return [], 0
    person = require_person(principal)
    return _rows_for_note(rule, _winning_rows(_preview_rows(person, rule, for_note=True), rule))


@transaction.atomic
def apply_rule_note_to_existing(principal, rule_id, *, previewed_version, expected_token):
    """Add the rule's note to the previewed existing matches, once the member confirms.

    previewed_version is the rule's updated_at from the preview page and
    expected_token the preview_token of the rows it listed: if either moved, nothing is written.
    Returns (changed rows, bulk-edit undo record).
    """
    person, rule = _rule_or_404(principal, rule_id)
    lock_actor_household(person)
    person, rule = _rule_or_404(principal, rule_id)
    if not rule.enabled:
        raise ValidationError("Enable the rule before applying it.")
    if rule.updated_at.isoformat() != previewed_version:
        raise ValidationError(RULE_CHANGED_SINCE_PREVIEW)
    if not rule.note:
        raise ValidationError(NO_NOTE_TO_ADD)
    rows = _winning_rows(list(_matching_queryset(person, rule, for_note=True).order_by("pk")), rule)
    wanted = {txn.pk for txn in rows}
    locked = [txn for txn in _lock_transactions(person, rows) if txn.pk in wanted]
    targets, _left_out = _rows_for_note(rule, locked)
    return apply_line_to_existing(person, targets, rule.note, rule_source(rule), expected_token)


@refund_dependency_transaction
def apply_enabled_rules_to_transactions(principal, transactions):
    """Apply enabled rules to newly imported rows. Call after transfer refresh."""
    if not transactions:
        return []
    person = require_person(principal)
    # Same eligibility as preview and manual apply: active cash-flow rows that
    # are not excluded as transfers or card payments and are not refunds. A
    # category rule also skips hand-set categories; an untracked-transfer rule
    # skips investment accounts instead (#642).
    requested_ids = {item.pk for item in transactions}
    all_locked = [item for item in _lock_transactions(person, transactions) if item.pk in requested_ids]
    rules_by_account = {}
    owner_accounts = {}
    for txn in all_locked:
        # Automatic application only uses rules whose preview was confirmed.
        if txn.account_id not in rules_by_account:
            rules = ordered_rules_for_account(txn.account, confirmed_only=True)
            for rule in rules:
                if rule.owner_person_id:
                    if rule.owner_person_id not in owner_accounts:
                        owner_accounts[rule.owner_person_id] = _personal_account_ids(rule.owner_person)
                    rule._cached_owner_account_ids = owner_accounts[rule.owner_person_id]
            rules_by_account[txn.account_id] = rules
    if not any(rules_by_account.values()):
        # No rule can win, so nothing is written: skip the eligibility query,
        # which carries the whole exclusion rule (#893). Most imports end here.
        return []
    categorizable, markable_ids = _eligible_by_action(person, all_locked)
    locked = [item for item in all_locked if item.pk in categorizable or item.pk in markable_ids]
    by_rule = {}
    for txn in locked:
        winner = first_matching_rule(txn, rules_by_account[txn.account_id])
        if winner is None:
            continue
        if winner.marks_untracked_transfer:
            if txn.pk not in markable_ids:
                continue
        elif txn.pk not in categorizable or _protected_source(txn):
            continue
        bucket = by_rule.setdefault(winner.pk, {"rule": winner, "rows": []})
        bucket["rows"].append(txn)
    with origin(AuditEvent.Source.RULE, per_row=False):
        applications = _apply_automatic_rule_groups(person, by_rule)
    # Only here, for new rows: a member's own Apply never adds a rule's note to
    # existing transactions; that is apply_rule_note_to_existing's confirm step (#684).
    noted = with_rule_note(
        (payload["rule"], txn) for payload in by_rule.values() if payload["rule"].note for txn in payload["rows"]
    )
    append_note_lines(person, [(txn, rule.note, rule_source(rule)) for rule, txn in noted])
    return applications


def _apply_automatic_rule_groups(person, by_rule):
    """Persist the already locked, eligible winners with batch writes.

    Keep the same application snapshots and correction labels as manual rule
    application, so automatic applications remain fully reversible.
    """
    now = timezone.now()
    # Built here, after the caller's household and row locks, so its labels
    # follow the membership held for these writes.
    boundary = CategoryBoundary(person)
    applications = RuleApplication.objects.bulk_create([
        RuleApplication(rule=payload["rule"], applied_by=person, applied_at=now)
        for payload in by_rule.values()
    ])
    changed, marked, history, entries = [], [], [], []
    for application, payload in zip(applications, by_rule.values(), strict=True):
        rule = payload["rule"]
        for txn in payload["rows"]:
            entries.append(RuleApplicationEntry(
                application=application, transaction=txn, previous_category=txn.category,
                previous_category_source=txn.category_source, marked_untracked=rule.marks_untracked_transfer,
            ))
            if rule.marks_untracked_transfer:
                history.append(TransactionCorrectionHistory(
                    transaction=txn, actor=person, recorded_at=now,
                    field_name=TransactionCorrectionHistory.Field.UNTRACKED,
                    previous_description=untracked_history_label(False),
                    new_description=untracked_history_label(True, _rule_suffix(rule)),
                ))
                txn.untracked_transfer = True
                txn.updated_at = now
                marked.append(txn)
                continue
            previous_label = boundary.label(txn.category)
            new_label = _history_new_label(boundary, rule.category, rule)
            if previous_label != new_label:
                history.append(TransactionCorrectionHistory(
                    transaction=txn, actor=person, recorded_at=now,
                    field_name=TransactionCorrectionHistory.Field.CATEGORY,
                    previous_description=previous_label, new_description=new_label,
                ))
            txn.category = rule.category
            txn.category_source = Transaction.CategorySource.RULE
            txn.updated_at = now
            changed.append(txn)
    for application, payload in zip(applications, by_rule.values(), strict=True):
        record(person, AuditEvent.Action.RULE_APPLIED, AuditEvent.TargetType.RULE, payload["rule"].pk,
               audience=_actor_audience(person, payload["rule"]), verified=True,
               metadata={"rule_application_id": application.pk, "row_count": len(payload["rows"])})
    if changed:
        # One branch per winning rule rather than three CASE branches per row.
        # This avoids bulk_update's expression-building and SQL costs on 10k rows.
        Transaction.objects.filter(pk__in=[txn.pk for txn in changed]).update(
            category_id=Case(*[
                When(pk__in=[txn.pk for txn in payload["rows"]], then=Value(payload["rule"].category_id))
                for payload in by_rule.values()
                if not payload["rule"].marks_untracked_transfer
            ], output_field=_category_key_field()),
            category_source=Transaction.CategorySource.RULE, updated_at=now,
        )
    if marked:
        marked_ids = [txn.pk for txn in marked]
        with track_deleted_refund_counting(marked_ids, person):
            Transaction.objects.filter(pk__in=marked_ids).update(untracked_transfer=True, updated_at=now)
            # A marked purchase stops counting, so its refund links go, as on the edit page.
            drop_refund_links_to_originals(marked_ids, person)
    TransactionCorrectionHistory.objects.bulk_create(history)
    RuleApplicationEntry.objects.bulk_create(entries)
    # Most imports have no linked refunds. Query once, and preserve the existing
    # inheritance behavior for originals that do (e.g. SimpleFIN refreshes).
    originals_with_refunds = set(RefundLink.objects.filter(
        original_id__in=[txn.pk for txn in changed],
        refund__status=Transaction.Status.ACTIVE,
    ).values_list("original_id", flat=True))
    for txn in changed:
        if txn.pk in originals_with_refunds:
            restore_refund_categories(txn, person)
    return applications


@refund_dependency_transaction
def reverse_application(principal, application_id):
    person = require_person(principal)
    application = _reversible_applications(person).select_related("rule").filter(pk=application_id).first()
    if application is None:
        raise PermissionDenied(DENIED)
    if application.reversed_at is not None:
        return ReverseResult(restored=0, skipped_manual=0)
    # Only rows this person can see are reversed now. Rows hidden from them
    # (for example an account made private since) stay pending for their owner.
    entries = list(
        RuleApplicationEntry.objects.visible_to(person)
        .select_related("transaction__retired_by", "previous_category")
        .filter(application=application, reversed_at__isnull=True)
        .order_by("transaction_id")
    )
    # The row each entry's change is on now, by entry id.
    row_ids = {entry.pk: _row_holding_change(entry).pk for entry in entries}
    locked = _lock_transactions(person, [_row_holding_change(entry) for entry in entries])
    # Recheck visibility once locked: an account made private meanwhile keeps
    # its rows and their entries pending for the owner.
    visible_ids = set(
        Transaction.objects.visible_to(person).filter(pk__in=[item.pk for item in locked]).values_list("pk", flat=True)
    )
    by_id = {item.pk: item for item in locked if item.pk in visible_ids}
    # A later application supersedes this one on a row only when it changed the
    # same thing: a category, or the untracked-transfer mark (#642).
    superseded = set(
        RuleApplicationEntry.objects.filter(
            transaction_id__in=row_ids.values(),
            application_id__gt=application.pk,
            reversed_at__isnull=True,
        ).values_list("transaction_id", "marked_untracked")
    )
    remarked_ids = _marks_changed_since(application, entries, row_ids)
    now = timezone.now()
    live = [entry for entry in entries if row_ids[entry.pk] in by_id]
    # Every reachable entry is marked reversed, whatever happens to its row.
    RuleApplicationEntry.objects.filter(pk__in=[entry.pk for entry in live]).update(reversed_at=now)
    category_entries = [entry for entry in live if not entry.marked_untracked]
    category_transaction_ids = [entry.transaction_id for entry in category_entries]
    before = _categories_before(category_entries, application)
    transfer_legs = _transfer_legs(category_transaction_ids)
    following = refunds_following_each(
        RefundLink.objects.filter(original_id__in=category_transaction_ids).values_list("original_id", flat=True)
        if category_transaction_ids else [],
        person,
    )
    pending = _PendingReversal(person, CategoryBoundary(person))
    # Removing an untracked-transfer mark changes what counts, not the category.
    previous_category_ids = (
        None if any(entry.marked_untracked for entry in live) else category_ids_of(locked)
    )
    restored = 0
    skipped_manual = 0
    with origin(per_row=False):
        for entry in live:
            txn = by_id[row_ids[entry.pk]]
            entry.reversed_at = now
            if (txn.pk, entry.marked_untracked) in superseded:
                # A later rule application changed this row; reversing this older
                # one must not undo the newer category.
                skipped_manual += 1
                continue
            if entry.marked_untracked:
                if txn.pk in remarked_ids or not txn.untracked_transfer:
                    skipped_manual += 1
                else:
                    pending.unmark(txn)
                    restored += 1
                continue
            if txn.category_source in (
                Transaction.CategorySource.MANUAL,
                Transaction.CategorySource.INHERITED,
                Transaction.CategorySource.SPLIT,
            ):
                skipped_manual += 1
                continue
            previous = txn.category
            restored_category, restored_source = before[txn.pk]
            if not pending.visible(restored_category):
                # A category from a household the reverser has left: theirs no longer
                # to put back, so the row keeps its category, as a superseded row does.
                skipped_manual += 1
                continue
            txn.category = restored_category
            txn.category_source = restored_source
            pending.restore(txn.pk, previous, restored_category, restored_source)
            if txn.pk in transfer_legs:
                pending.carry(txn.pk, previous, restored_category)
            # Linked refunds follow their original, as restore_refund_categories does.
            for refund, part in following.get(txn.pk, ()):
                pending.restore_refund(refund, restored_category if part is None else part.category)
            restored += 1
        pending.flush()
    if not RuleApplicationEntry.objects.filter(application=application, reversed_at__isnull=True).exists():
        application.reversed_at = now
        application.save(update_fields=("reversed_at",))
    if entries:
        reversal = {"rule_application_id": application.pk, "row_count": restored}
        try:
            record(person, AuditEvent.Action.RULE_REVERSED, AuditEvent.TargetType.RULE, application.rule_id,
                   audience=_actor_audience(person, application.rule), metadata=reversal)
        except PermissionDenied:
            # A former household member reversing rows on their now-private account.
            record(person, AuditEvent.Action.RULE_REVERSED, AuditEvent.TargetType.RULE, application.rule_id,
                   audience={"private_owner": person}, metadata=reversal)
    if restored:
        schedule_after_category_change(
            [row_ids[entry.pk] for entry in live], previous_category_ids=previous_category_ids,
        )
    return ReverseResult(restored=restored, skipped_manual=skipped_manual)


def _row_holding_change(entry):
    """The row an application entry's change is on now.

    When SimpleFIN's row replaces a provisional file row, the untracked-transfer
    mark moves to it and the entry keeps naming the file row, so a marking entry
    follows `retired_by` (#1075). A rule's category does not move (rules run on
    the new row), so a category entry never follows.
    """
    row = entry.transaction
    if entry.marked_untracked and row.status != Transaction.Status.ACTIVE and row.retired_by is not None:
        return row.retired_by
    return row


def _marks_changed_since(application, entries, row_ids):
    """Rows whose untracked-transfer mark a member or another rule changed after this
    application marked them. Reversing must leave such a mark alone: it is no
    longer the one this application made. `row_ids` holds the row each entry's mark
    is on now; a change on the file row it replaced counts as well (#1075)."""
    now_on = {}
    for entry in entries:
        if entry.marked_untracked:
            now_on[entry.transaction_id] = now_on[row_ids[entry.pk]] = row_ids[entry.pk]
    if not now_on:
        return set()
    changed = TransactionCorrectionHistory.objects.filter(
        transaction_id__in=now_on,
        field_name=TransactionCorrectionHistory.Field.UNTRACKED,
        recorded_at__gt=application.applied_at,
    ).values_list("transaction_id", flat=True)
    return {now_on[transaction_id] for transaction_id in changed}


def _category_key_field():
    """The field a CASE expression over Transaction.category_id produces."""
    return Transaction._meta.get_field("category").target_field


def _transfer_legs(transaction_ids):
    """Rows that are a leg of any transfer pair: their snapshots may need to follow a reversal."""
    if not transaction_ids:
        return set()
    legs = set()
    for leg_a, leg_b in TransferPair.objects.filter(
        Q(leg_a_id__in=transaction_ids) | Q(leg_b_id__in=transaction_ids)
    ).values_list("leg_a_id", "leg_b_id"):
        legs.update((leg_a, leg_b))
    return legs


def _carry_into_transfer_snapshots(carries):
    """Keep marked transfers' category snapshots in step with a reversal.

    Marking a transfer records each leg's category so undoing the transfer can
    put it back. If a rule's category is reversed while the leg is marked,
    that snapshot must not bring the reversed category back later. `carries`
    holds (leg id, removed category id, restored category id); each leg is
    written once. One UPDATE per leg field covers every category change: a
    snapshot that still holds the removed category takes the restored one,
    and any other keeps its value.
    """
    by_change = {}
    for leg_id, removed_id, restored_id in carries:
        by_change.setdefault((removed_id, restored_id), []).append(leg_id)
    leg_ids = [leg_id for leg_id, _removed, _restored in carries]
    for leg_field in ("leg_a", "leg_b"):
        snapshot_field = f"{leg_field}_category_id_at_mark"
        output_field = TransferPair._meta.get_field(snapshot_field)
        TransferPair.objects.excluding_income_and_spending().filter(  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for the other excluding_income_and_spending calls in the baseline
            **{f"{leg_field}_id__in": leg_ids}
        ).update(**{snapshot_field: Cast(Case(
            *[
                When(Q(**{f"{leg_field}_id__in": ids, snapshot_field: removed_id}), then=Value(restored_id))
                for (removed_id, restored_id), ids in by_change.items()
            ],
            default=F(snapshot_field),
            output_field=output_field,
        ), output_field=output_field)})


def _category_pk(category):
    return None if category is None else category.pk


class _PendingReversal:
    """A reversal's row writes and history, written in one batch at the end.

    History rows keep the order the per-row reversal wrote them in: each row's
    own change, then its linked refunds', and an unmark's refund-counting
    signal right after it. A row written twice (a refund restored through its
    original, then through its own entry) ends with its last write, as before.
    Callers run inside origin(per_row=False), which writes no per-row audit event.
    """

    def __init__(self, person, boundary):
        self.person = person
        self.boundary = boundary
        self.writes = []
        self.current = {}
        self.unmarked = []
        self.carries = []
        self.history = []

    def visible(self, category):
        """Whether the reverser sees the category, as their category boundary decides."""
        return self.boundary.visible(category)

    def _label(self, category):
        return self.boundary.label(category)

    def _history(self, transaction_id, field_name, previous, new, refund_original_id=None):
        return TransactionCorrectionHistory(
            transaction_id=transaction_id, actor=self.person, recorded_at=timezone.now(), field_name=field_name,
            previous_description=previous, new_description=new, refund_original_id=refund_original_id,
        )

    def restore(self, transaction_id, previous, category, source):
        """Write a row's category; `previous` labels its history row."""
        self.writes.append((transaction_id, _category_pk(category), source))
        self.current[transaction_id] = category
        previous_label, new_label = self._label(previous), self._label(category)
        if previous_label != new_label:
            self.history.append(self._history(
                transaction_id, TransactionCorrectionHistory.Field.CATEGORY, previous_label, new_label,
            ))

    def restore_refund(self, refund, category):
        """Make a linked refund follow its original, as apply_inherited_category does.

        The refund holds what this batch last wrote to it (its own entry may come
        first), else what it held when read; an unchanged refund is left alone.
        """
        if not self.visible(category):
            # The boundary refuses a category the reverser cannot see: the refund keeps its own.
            return
        previous = self.current.get(refund.pk, refund.category)
        if _category_pk(previous) != _category_pk(category):
            self.restore(refund.pk, previous, category, Transaction.CategorySource.INHERITED)

    def carry(self, leg_id, removed, restored):
        self.carries.append((leg_id, _category_pk(removed), _category_pk(restored)))

    def unmark(self, txn):
        """Remove a rule's mark, as set_mark does."""
        txn.untracked_transfer = False
        self.unmarked.append(txn)
        self.history.append(self._history(
            txn.pk, TransactionCorrectionHistory.Field.UNTRACKED,
            untracked_history_label(True), untracked_history_label(False),
        ))

    def flush(self):
        stamp = timezone.now()
        signals = {}
        if self.unmarked:
            unmarked_at = {
                item.transaction_id: item.recorded_at  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
                for item in self.history if item.field_name == TransactionCorrectionHistory.Field.UNTRACKED
            }

            def collect(refund, _actor, field_name, previous, new, *, refund_original_id):
                signal = self._history(refund.pk, field_name, previous, new, refund_original_id)
                # The per-row reversal wrote the signal as its original's unmark finished,
                # before any later row's change: share the unmark's time, so history read
                # by time and key keeps that order.
                signal.recorded_at = unmarked_at.get(refund_original_id, signal.recorded_at)
                signals.setdefault(refund_original_id, []).append(signal)

            unmarked_ids = [txn.pk for txn in self.unmarked]
            # A deleted refund link's refund counts again once its original is unmarked.
            # Its neutral state depends on its own original only, so one tracker over
            # every unmark signals exactly what one tracker per row did.
            with track_deleted_refund_counting(unmarked_ids, self.person, record_history=collect):
                for txn in self.unmarked:
                    txn.updated_at = stamp
                Transaction.objects.filter(pk__in=unmarked_ids).update(untracked_transfer=False, updated_at=stamp)
        if self.writes:
            self._write_categories(stamp)
        if self.carries:
            _carry_into_transfer_snapshots(self.carries)
        history = []
        for item in self.history:
            history.append(item)
            if item.field_name == TransactionCorrectionHistory.Field.UNTRACKED:
                history.extend(signals.pop(item.transaction_id, ()))  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
        for remaining in signals.values():
            history.extend(remaining)
        TransactionCorrectionHistory.objects.bulk_create(history)
        # `current` stays: it still tells what each written row now holds.
        self.writes, self.unmarked, self.carries, self.history = [], [], [], []

    def _write_categories(self, stamp):
        last = {}
        for transaction_id, category_id, source in self.writes:
            last.pop(transaction_id, None)
            last[transaction_id] = (category_id, source)
        by_category, by_source = {}, {}
        for transaction_id, (category_id, source) in last.items():
            by_category.setdefault(category_id, []).append(transaction_id)
            by_source.setdefault(source, []).append(transaction_id)
        # One branch per restored category and source, not per row.
        Transaction.objects.filter(pk__in=list(last)).update(
            # Cast: PostgreSQL types a CASE whose branches are all NULL (every row back to
            # uncategorized) as text, which a bigint column refuses.
            category_id=Cast(Case(*[
                When(pk__in=pks, then=Value(category_id)) for category_id, pks in by_category.items()
            ], output_field=_category_key_field()), output_field=_category_key_field()),
            category_source=Case(*[
                When(pk__in=pks, then=Value(source)) for source, pks in by_source.items()
            ], output_field=Transaction._meta.get_field("category_source")),
            updated_at=stamp,
        )


def _categories_before(entries, application):
    """Each row's category before the chain of rules now being undone, in one query.

    An earlier application reversed while this one was in place could not
    restore its row then (this one superseded it), so its snapshot is the
    one to return to. Walk back through such reversals.
    """
    if not entries:
        return {}
    # Only earlier category changes form the chain; an untracked-transfer mark
    # never changed the category (#642).
    earlier = {}
    for older in (
        RuleApplicationEntry.objects.filter(
            transaction_id__in=[entry.transaction_id for entry in entries],
            application_id__lt=application.pk, marked_untracked=False,
        )
        .select_related("application", "previous_category")
        .order_by("transaction_id", "-application_id")
    ):
        earlier.setdefault(older.transaction_id, []).append(older)  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    result = {}
    for entry in entries:
        category = entry.previous_category
        source = entry.previous_category_source
        later_applied_at = application.applied_at
        for older in earlier.get(entry.transaction_id, ()):
            if older.reversed_at is None:
                break
            if older.reversed_at <= later_applied_at:
                # Undone before the later application ran, so it was not in effect.
                continue
            category = older.previous_category
            source = older.previous_category_source
            later_applied_at = older.application.applied_at
        result[entry.transaction_id] = (category, source)
    return result


def without_rules_reversed_since(rows, since):
    """Bulk-edit snapshot rows as they would read without the rules reversed after `since` (#1076).

    A snapshot taken at `since` may hold a category or an untracked-transfer mark
    that a rule had made. If that application was reversed later, reversal could
    not take it off the row, which held the bulk edit's value by then, so undo
    must not bring it back. A value a member set, or one from a rule still in
    force, is returned as stored. The caller holds the rows' locks.
    """
    categories = _categories_without_reversed(
        [item["id"] for item in rows if item["previous_category_source"] == Transaction.CategorySource.RULE], since
    )
    unmarked = _marks_of_reversed_rules([item["id"] for item in rows if item.get("previous_untracked_transfer")], since)
    result = []
    for item in rows:
        changes = {}
        if item["id"] in categories:
            category, source = categories[item["id"]]
            changes = {"previous_category_id": _category_pk(category), "previous_category_source": source}
        if item["id"] in unmarked:
            changes["previous_untracked_transfer"] = False
        result.append({**item, **changes})
    return result


def _categories_without_reversed(transaction_ids, since):
    """{row id: (category, source)} before the rule in force at `since`, for rows whose rule was reversed later."""
    if not transaction_ids:
        return {}
    in_force = {}
    for entry in (
        RuleApplicationEntry.objects.filter(
            Q(reversed_at__isnull=True) | Q(reversed_at__gt=since),
            transaction_id__in=transaction_ids, application__applied_at__lte=since, marked_untracked=False,
        )
        .select_related("application", "previous_category")
        .order_by("application_id")
    ):
        # The latest application wins, as it did on the row.
        in_force[entry.transaction_id] = entry  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attribute
    by_application = {}
    for entry in in_force.values():
        if entry.reversed_at is not None:
            by_application.setdefault(entry.application, []).append(entry)
    result = {}
    for application, entries in by_application.items():
        result.update(_categories_before(entries, application))
    return result


def _marks_of_reversed_rules(transaction_ids, since):
    """The rows whose mark at `since` was made by a rule application that was reversed later.

    `since` is just after a bulk edit cleared the mark, so the only mark history
    after the application must be that edit's own; any other means a member or
    another rule had set the mark by then. A mark on a file row SimpleFIN
    replaced is the replacing row's mark (#1075).
    """
    if not transaction_ids:
        return set()
    entries = list(
        RuleApplicationEntry.objects.filter(
            Q(transaction_id__in=transaction_ids) | Q(transaction__retired_by_id__in=transaction_ids),
            marked_untracked=True, application__applied_at__lte=since, reversed_at__gt=since,
        ).values_list("transaction_id", "transaction__retired_by_id", "application__applied_at")
    )
    if not entries:
        return set()
    changed_at = {}
    for transaction_id, recorded_at in TransactionCorrectionHistory.objects.filter(
        transaction_id__in={pk for entry in entries for pk in entry[:2] if pk is not None},
        field_name=TransactionCorrectionHistory.Field.UNTRACKED, recorded_at__lte=since,
    ).values_list("transaction_id", "recorded_at"):
        changed_at.setdefault(transaction_id, []).append(recorded_at)
    marked = set()
    for transaction_id, retired_by_id, applied_at in entries:
        row_id = retired_by_id or transaction_id
        later = [at for pk in {transaction_id, row_id} for at in changed_at.get(pk, ()) if at > applied_at]
        if len(later) == 1:
            marked.add(row_id)
    return marked


def list_visible_rules(principal):
    person = require_person(principal)
    rules = list(
        CategoryRule.objects.visible_to(person)
        .select_related("category", "account", "owner_person", "owner_household")
        .order_by("owner_household_id", "priority", "pk")
    )
    for rule in rules:
        rule.inactive = personal_rule_is_inactive(rule)
    return rules


def _pending_entries_visible_to(person):
    return RuleApplicationEntry.objects.visible_to(person).filter(reversed_at__isnull=True)


def _reversible_applications(person):
    """Applications this person may reverse.

    Any visible rule's applications, plus applications of rules they can no
    longer see that still have unreversed rows they can see: after leaving a
    household, its rule is hidden, yet only the former member can see (and so
    undo) its changes to their now-private account.
    """
    pending_ids = _pending_entries_visible_to(person).values("application_id")
    return RuleApplication.objects.filter(
        Q(pk__in=RuleApplication.objects.visible_to(person).values("pk")) | Q(pk__in=pending_ids)
    )


def list_unreachable_applications(principal):
    """Applications of rules this person cannot see that still changed their rows.

    Each item carries only the date and the number of this person's rows, never
    the hidden rule's text or category.
    """
    person = require_person(principal)
    visible_rules = CategoryRule.objects.visible_to(person).values("pk")
    pending = _pending_entries_visible_to(person).exclude(application__rule_id__in=visible_rules)
    counts = {}
    for application_id in pending.values_list("application_id", flat=True):
        counts[application_id] = counts.get(application_id, 0) + 1
    applications = list(
        RuleApplication.objects.filter(pk__in=counts, reversed_at__isnull=True).order_by("-applied_at", "-pk")
    )
    for application in applications:
        application.your_row_count = counts[application.pk]
    return applications


def list_visible_applications(principal, rule):
    person = require_person(principal)
    return list(
        RuleApplication.objects.visible_to(person)
        .filter(rule=rule)
        .select_related("applied_by")
        .order_by("-applied_at", "-pk")
    )


@dataclass(frozen=True)
class ReverseResult:
    restored: int
    skipped_manual: int
