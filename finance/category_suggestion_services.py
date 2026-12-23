"""Background AI category suggestions for uncategorized transactions."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .input_limits import MAX_DESCRIPTION_CHARS, MAX_PROMPT_CHARS, MAX_PROMPT_LINE_CHARS
from .ai.jobs import enqueue_jobs, parked_notice
from .ai.services import member_has_ai, resolve_ai, run_structured
from .ai.tools import ai_nameable_categories, visible_accounts
from .ai.types import PROVIDER_ERROR, ProviderResult
from .lifecycle_services import lock_actor_household
from .access import DENIED, require_person
from .category_services import assign_category, assignable_categories
from .ledger_counting import editing_exclusion_exists_for, exclusion_exists_for
from .models import AiJob, Category, CategoryRule, CategorySuggestion, Transaction

FEATURE = "category_suggestions"
BATCH_SIZE = 40
MIN_RULE_ACCEPTS = 3
MIN_RULE_CONTAINS = 4


def snapshot_hash(txn):
    payload = f"{txn.transaction_date.isoformat()}|{txn.amount_minor}|{txn.description}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def suggestion_is_current(suggestion, txn):
    return suggestion.snapshot_hash == snapshot_hash(txn)


def eligible_uncategorized(person, transaction_ids=None):
    query = (
        Transaction.objects.visible_to(person)
        .filter(
            status=Transaction.Status.ACTIVE,
            kind=Transaction.Kind.CASH_FLOW,
            account_id__in=visible_accounts(person).values("pk"),
        )
        .filter(category_source=Transaction.CategorySource.UNSET)
        .filter(category__isnull=True)
        .annotate(_excluded=exclusion_exists_for(person), _edit_excluded=editing_exclusion_exists_for(person))
        .filter(_edit_excluded=False)
    )
    asked = None if transaction_ids is None else list(transaction_ids)
    if asked is not None:
        query = query.filter(pk__in=asked)
    covered = _current_suggestion_txn_ids(person, asked)
    if covered:
        query = query.exclude(pk__in=covered)
    return query.order_by("pk")


def queue_category_suggestions_for(principal, transactions):
    person = require_person(principal)
    if not member_has_ai(person):
        return []
    ids = list(eligible_uncategorized(person, [item.pk for item in transactions]).values_list("pk", flat=True))
    return _enqueue_ids(person, ids)


def queue_remaining_uncategorized(principal):
    person = require_person(principal)
    if not member_has_ai(person):
        return []
    ids = list(eligible_uncategorized(person).values_list("pk", flat=True))
    return _enqueue_ids(person, ids)


def suggestions_pending(person):
    if person is None or not member_has_ai(person):
        return False
    return AiJob.objects.filter(
        member=person,
        feature=FEATURE,
        status__in=(AiJob.Status.QUEUED, AiJob.Status.WAITING_MODEL, AiJob.Status.RUNNING),
    ).exists()


def suggestions_parked(person):
    """The parked-model message while a suggestion job waits on the GPU guard, or "" (#833)."""
    if person is None or not member_has_ai(person):
        return ""
    return parked_notice(person, FEATURE, retry="suggestions will try again")


def pending_suggestions_for(person, transactions):
    if person is None:
        return {}
    ids = [txn.pk for txn in transactions]
    rows = (
        CategorySuggestion.objects.visible_to(person)
        .filter(
            status=CategorySuggestion.Status.PENDING,
            transaction_id__in=ids,
            # A former member must not see the household's current category name (#301).
            category__in=Category.objects.visible_to(person),
        )
        .select_related("category")
    )
    by_id = {}
    txns = {txn.pk: txn for txn in transactions}
    for row in rows:
        txn = txns.get(row.transaction_id)
        if txn is None or not suggestion_is_current(row, txn):
            continue
        if txn.category_id is not None or txn.category_source != Transaction.CategorySource.UNSET:
            continue
        by_id[row.transaction_id] = row
    return by_id


def proposed_rule_from_accepts(person):
    if person is None:
        return None
    accepted = list(
        CategorySuggestion.objects.visible_to(person)
        .filter(
            status=CategorySuggestion.Status.ACCEPTED,
            category__in=Category.objects.visible_to(person),
        )
        .select_related("category", "transaction")
        .order_by("-resolved_at", "-pk")[:40]
    )
    by_category = {}
    for row in accepted:
        by_category.setdefault(row.category_id, []).append(row)
    best = None
    for category_id, rows in by_category.items():
        if len(rows) < MIN_RULE_ACCEPTS:
            continue
        category = rows[0].category
        if category.code in {Category.Code.TRANSFER, Category.Code.UNCATEGORIZED}:
            continue
        contains = shared_description_contains([row.transaction.description for row in rows])
        if not contains:
            continue
        if CategoryRule.objects.visible_to(person).filter(
            description_contains=contains,
            category_id=category_id,
        ).exists():
            continue
        candidate = {
            "description_contains": contains,
            "category_id": category_id,
            "category_name": category.name,
            "count": len(rows),
            "url": reverse("category-rule-list")
            + "?"
            + urlencode({"description_contains": contains, "category": category_id}),
        }
        if best is None or candidate["count"] > best["count"]:
            best = candidate
    return best


@transaction.atomic
def accept_suggestion(principal, suggestion_id):
    person, suggestion, txn = _locked_pending(principal, suggestion_id)
    # Lock in the codebase's order (household, then transaction) and re-read,
    # so a category set by someone else since the first read is never overwritten.
    lock_actor_household(person)
    txn = Transaction.objects.select_for_update().filter(pk=txn.pk).first()
    suggestion = CategorySuggestion.objects.select_for_update().filter(pk=suggestion.pk).first()
    if (
        txn is None
        or suggestion is None
        or suggestion.status != CategorySuggestion.Status.PENDING
        or not suggestion_is_current(suggestion, txn)
    ):
        raise PermissionDenied(DENIED)
    if not _may_apply(person, txn):
        suggestion.status = CategorySuggestion.Status.REJECTED
        suggestion.resolved_at = timezone.now()
        suggestion.save(update_fields=("status", "resolved_at", "updated_at"))
        return suggestion
    assign_category(person, txn.pk, suggestion.category_id)
    suggestion.status = CategorySuggestion.Status.ACCEPTED
    suggestion.resolved_at = timezone.now()
    suggestion.save(update_fields=("status", "resolved_at", "updated_at"))
    return suggestion


def reject_suggestion(principal, suggestion_id):
    _person, suggestion, _txn = _locked_pending(principal, suggestion_id)
    now = timezone.now()
    # Conditional on still pending, so a concurrent accept is never overwritten.
    changed = CategorySuggestion.objects.filter(
        pk=suggestion.pk, status=CategorySuggestion.Status.PENDING
    ).update(status=CategorySuggestion.Status.REJECTED, resolved_at=now, updated_at=now)
    if not changed:
        raise PermissionDenied(DENIED)
    suggestion.refresh_from_db()
    return suggestion


def accept_suggestions(principal, suggestion_ids):
    accepted = []
    for suggestion_id in suggestion_ids:
        try:
            accepted.append(accept_suggestion(principal, suggestion_id))
        except PermissionDenied:
            continue
    return accepted


def run_category_suggestion_job(person, job, *, backend, session_id="", on_session=None, connection=None):
    ids = _ids_from_refs(job.input_refs)
    txns = list(eligible_uncategorized(person, ids).select_related("account"))
    if not txns:
        return ProviderResult(ok=True, answer="", session_id="skipped")
    categories = list(_suggestable_categories(person))
    if not categories:
        return ProviderResult(ok=True, answer="", session_id="skipped")
    if session_id:
        # Resuming: the answer was generated from the transactions as they were then.
        sent = (job.input_refs or {}).get("snapshots") or {}
    else:
        sent = {str(txn.pk): snapshot_hash(txn) for txn in txns}
        job.input_refs = {**(job.input_refs or {}), "snapshots": sent}
        job.save(update_fields=("input_refs", "updated_at"))
    prompt = _build_prompt(txns, categories)
    result = run_structured(
        person,
        prompt,
        feature=FEATURE,
        backend=backend,
        session_id=session_id,
        on_session=on_session,
        connection=connection,
    )
    if not result.ok:
        return result
    suggested = _parse_suggestions(result.answer)
    if suggested is None:
        # A failed attempt under the job's budget (#946). Returned, not raised: an exception
        # would keep the finished session and poll the same answer again.
        return replace(result, ok=False, answer=None, failure_code=PROVIDER_ERROR, session_open=False)
    allowed = {item.pk for item in categories}
    by_id = {txn.pk: txn for txn in txns}
    connection, resolved_backend = resolve_ai(person, use_chat=False, requested_backend=backend)
    provider = connection.kind if connection else "agent_harness"
    chosen = backend or resolved_backend
    for txn_id, category_id in suggested:
        txn = by_id.get(txn_id)
        if txn is None or category_id not in allowed:
            continue
        if sent.get(str(txn.pk)) != snapshot_hash(txn):
            continue
        _store_suggestion(person, txn, category_id, provider=provider, backend=chosen)
    return result


def shared_description_contains(descriptions):
    texts = [(item or "")[:200].strip() for item in descriptions[:BATCH_SIZE]]
    texts = [item for item in texts if item]
    if len(texts) < MIN_RULE_ACCEPTS:
        return None
    folded_texts = [item.casefold() for item in texts]
    shortest = min(texts, key=len)
    best = ""
    for start in range(len(shortest)):
        for end in range(start + MIN_RULE_CONTAINS, len(shortest) + 1):
            piece = shortest[start:end].strip()
            if len(piece) < MIN_RULE_CONTAINS:
                continue
            folded = piece.casefold()
            if len(piece) > len(best) and all(folded in item for item in folded_texts):
                best = piece
    return best or None


@transaction.atomic
def _enqueue_ids(person, ids):
    if not ids:
        return []
    in_flight = list(
        AiJob.objects.select_for_update().filter(
            member=person,
            feature=FEATURE,
            status__in=(AiJob.Status.QUEUED, AiJob.Status.WAITING_MODEL, AiJob.Status.RUNNING),
        ).order_by("pk")
    )
    already = set()
    for job in in_flight:
        already.update(_ids_from_refs(job.input_refs))
    remaining = [pk for pk in dict.fromkeys(ids) if pk not in already]
    if not remaining:
        return []
    jobs = []
    for job in in_flight:
        if job.status != AiJob.Status.QUEUED or job.harness_session_id:
            continue
        current = _ids_from_refs(job.input_refs)
        room = BATCH_SIZE - len(current)
        if room <= 0:
            continue
        added, remaining = remaining[:room], remaining[room:]
        job.input_refs = {**(job.input_refs or {}), "transaction_ids": current + added}
        job.updated_at = timezone.now()
        jobs.append(job)
        if not remaining:
            break
    AiJob.objects.bulk_update(jobs, ("input_refs", "updated_at"))
    if remaining:
        jobs.extend(enqueue_jobs(person, feature=FEATURE, input_refs_list=[
            {"transaction_ids": list(chunk)} for chunk in _chunks(remaining, BATCH_SIZE)
        ]))
    return jobs


def _top_up_queued_job(job_pk, remaining):
    """Add ids to a job only while it is still queued, so the runner never misses them."""
    with transaction.atomic():
        job = (
            AiJob.objects.select_for_update()
            .filter(pk=job_pk, status=AiJob.Status.QUEUED, harness_session_id="")
            .first()
        )
        if job is None:
            # Claimed, or a retry that will resume a session whose prompt is fixed.
            return remaining, None
        current = _ids_from_refs(job.input_refs)
        room = BATCH_SIZE - len(current)
        if room <= 0:
            return remaining, None
        added, rest = remaining[:room], remaining[room:]
        job.input_refs = {**(job.input_refs or {}), "transaction_ids": current + added}
        job.save(update_fields=("input_refs", "updated_at"))
        return rest, job


def _current_suggestion_txn_ids(person, asked=None):
    rows = CategorySuggestion.objects.filter(member=person)
    if asked is not None:
        # Loading every suggestion costs more with each past one, so a list of rows checks only those (#945).
        rows = rows.filter(transaction_id__in=asked)
    ids = []
    for row in rows.select_related("transaction"):
        if suggestion_is_current(row, row.transaction):
            ids.append(row.transaction_id)
    return ids


def _suggestable_categories(person):
    # Until household consent is complete only built-in names reach the prompt (#521).
    return assignable_categories(person).exclude(code=Category.Code.UNCATEGORIZED).filter(
        pk__in=ai_nameable_categories(person).values("pk")
    )


def _prompt_text(value, limit):
    return re.sub(r"\s+", " ", str(value or "")[:limit]).strip()


def _build_prompt(txns, categories):
    category_lines = [f"- id={item.pk} name={_prompt_text(item.name, 150)}" for item in categories]
    # Reserve space for the entire 40-row batch even with a large category list.
    category_text = ""
    for line in category_lines:
        if len(category_text) + len(line) + 1 > 6_000:
            break
        category_text += line + "\n"
    txn_lines = []
    for txn in txns[:BATCH_SIZE]:
        line = (f"- id={txn.pk} date={txn.transaction_date.isoformat()} "
                f"amount_minor={txn.amount_minor} currency={txn.currency} "
                f"description={_prompt_text(txn.description, MAX_DESCRIPTION_CHARS)}")
        txn_lines.append(line[:MAX_PROMPT_LINE_CHARS])
    return (
        "Suggest a household category for each uncategorized transaction.\n"
        "Reply with JSON only, no markdown: "
        '{"suggestions":[{"transaction_id":1,"category_id":2}]}.\n'
        'Use an existing category id from the list, or "unsure". '
        "Do not invent categories or ids.\nCategories:\n"
        + category_text + "Transactions:\n" + "\n".join(txn_lines)
    )[:MAX_PROMPT_CHARS]


def _parse_suggestions(answer):
    """The usable (transaction id, category id) pairs, or None when the answer has no suggestions list."""
    payload = _extract_json(answer)
    rows = payload.get("suggestions") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return None
    parsed = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        txn_id = _as_int(item.get("transaction_id"))
        raw_category = item.get("category_id")
        if txn_id is None:
            continue
        if isinstance(raw_category, str) and raw_category.strip().casefold() == "unsure":
            continue
        category_id = _as_int(raw_category)
        if category_id is None:
            continue
        parsed.append((txn_id, category_id))
    return parsed


def _extract_json(answer):
    text = (answer or "").strip()
    payload = _load_json(text)
    if payload is not None:
        return payload
    # The content of one closed Markdown fence is the answer, wherever the fence stands.
    parts = re.split(r"`{3,}", text)
    if len(parts) == 3:
        payload = _load_json(re.sub(r"^\w+", "", parts[1]))
        if payload is not None:
            return payload
    match = re.search(r"(\{.*\}|\[.*\])", text, flags=re.DOTALL)
    if not match:
        return None
    payload = _load_json(match.group(1))
    if isinstance(payload, list) and not any(isinstance(item, dict) for item in payload):
        # Brackets in prose, or the empty list of a cut-off object, are not a suggestions list.
        return None
    return payload


def _load_json(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):  # JSONDecodeError, integer digit limit, deep nesting
        return None


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):  # OverflowError: JSON Infinity
        return None


def _store_suggestion(person, txn, category_id, *, provider, backend):
    digest = snapshot_hash(txn)
    existing = CategorySuggestion.objects.filter(member=person, transaction=txn).first()
    if existing is not None and existing.snapshot_hash == digest:
        return existing
    defaults = {
        "category_id": category_id,
        "provider": provider,
        "backend": backend,
        "status": CategorySuggestion.Status.PENDING,
        "snapshot_hash": digest,
        "resolved_at": None,
    }
    if existing is None:
        return CategorySuggestion.objects.create(member=person, transaction=txn, **defaults)
    for key, value in defaults.items():
        setattr(existing, key, value)
    existing.save()
    return existing


@transaction.atomic
def _locked_pending(principal, suggestion_id):
    person = require_person(principal)
    suggestion = (
        CategorySuggestion.objects.visible_to(person)
        .select_related("transaction", "category")
        .filter(pk=suggestion_id, status=CategorySuggestion.Status.PENDING)
        .first()
    )
    if suggestion is None:
        raise PermissionDenied(DENIED)
    txn = suggestion.transaction
    if not suggestion_is_current(suggestion, txn):
        raise PermissionDenied(DENIED)
    return person, suggestion, txn


def _may_apply(person, txn):
    if txn.category_source in (
        Transaction.CategorySource.MANUAL,
        Transaction.CategorySource.RULE,
        Transaction.CategorySource.INHERITED,
        Transaction.CategorySource.SPLIT,
    ):
        return False
    if txn.category_id is not None:
        return False
    if txn.kind != Transaction.Kind.CASH_FLOW:
        return False
    if not Transaction.objects.visible_to(person).filter(pk=txn.pk, status=Transaction.Status.ACTIVE).exists():
        return False
    excluded = (
        Transaction.objects.filter(pk=txn.pk)
        .annotate(_edit_excluded=editing_exclusion_exists_for(person))
        .values_list("_edit_excluded", flat=True)
        .first()
    )
    return not excluded


def _ids_from_refs(refs):
    if not isinstance(refs, dict):
        return []
    raw = refs.get("transaction_ids") or []
    ids = []
    for item in raw:
        parsed = _as_int(item)
        if parsed is not None:
            ids.append(parsed)
    return ids


def _chunks(items, size):
    for index in range(0, len(items), size):
        yield items[index : index + size]
