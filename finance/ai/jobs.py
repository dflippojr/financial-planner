"""Background AI jobs. Run from the scheduler container, never from a web request."""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from ..audit_operations import execution, operation, outcome
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections, connection, connections, transaction
from django.db.models import Min, Q
from django.utils import timezone

from .harness import failure_from_http, local_model_parked, local_model_ready, model_status
from .http import HarnessHttpError
from .plan import plan_end_user
from .services import AiError, _token, offered_local_connection, resolve_ai, run_structured
from .types import (
    AUTHORIZATION_REQUIRED,
    LOCAL_BACKEND,
    LOGIN_REQUIRED,
    MODEL_PARKED,
    PROVIDER_ERROR,
    SHARED_CONNECTION_ID_REF,
    SHARED_LOCAL_REF,
    UNAVAILABLE,
    parked_text,
)
from ..models import AiJob, Person
from ..policy_services import may_use_ai

logger = logging.getLogger(__name__)

FEATURE_PROMPTS = {
    "structured": "Reply with a short confirmation that the structured request ran.",
    "category_suggestions": "Reply with a short confirmation that category suggestions ran.",
    "monthly_review": "Reply with a short confirmation that the monthly review ran.",
    "unusual_spending": "Reply with a short confirmation that unusual spending phrasing ran.",
}


def enqueue_job(person, *, feature, input_refs=None, backend=""):
    return enqueue_jobs(person, feature=feature, input_refs_list=[input_refs], backend=backend)[0]


def enqueue_jobs(person, *, feature, input_refs_list, backend=""):
    """Resolve the member's backend once, then insert a batch of jobs."""
    connection_row, chosen = resolve_ai(person, use_chat=False, requested_backend=backend)
    common_refs = {}
    if connection_row is not None and plan_end_user(person, connection_row, chosen):
        common_refs[SESSION_CONNECTION_KEY] = _connection_marker(connection_row)
    elif connection_row is not None and connection_row.owner_id != person.id:  # pyright: ignore[reportAttributeAccessIssue] - Django FK _id attribute pyright cannot see
        common_refs[SHARED_LOCAL_REF] = True
        common_refs[SHARED_CONNECTION_ID_REF] = connection_row.pk
        common_refs[SESSION_CONNECTION_KEY] = _connection_marker(connection_row)
        chosen = LOCAL_BACKEND
    elif backend:
        chosen = backend
    return AiJob.objects.bulk_create([AiJob(
        member=person,
        feature=feature,
        backend=chosen,
        input_refs={**(input_refs or {}), **common_refs},
        status=AiJob.Status.QUEUED,
        next_attempt_at=timezone.now(),
    ) for input_refs in input_refs_list])


ACTIVE_STATUSES = (AiJob.Status.QUEUED, AiJob.Status.WAITING_MODEL, AiJob.Status.RUNNING)
PHRASING_FEATURES = ("monthly_review", "unusual_spending")


def max_queued_phrasing_jobs():
    """Active monthly-review and unusual-spending phrasing jobs one member may hold."""
    return max(1, int(getattr(settings, "AI_JOB_MAX_QUEUED_PER_MEMBER", 12)))


@transaction.atomic
def enqueue_review_phrasing(person, *, feature, review, exclude_pk=None):
    """Queue phrasing for one review, reusing an active job for the same review and feature.

    A job that has not started yet is pointed at the review's newest generation. A job
    already running keeps going; if the review changed under it, it queues the newest
    generation when it finishes. Returns the active job, or None when the member's
    phrasing queue is full.
    """
    refs = {"monthly_review_id": review.pk, "generated_at": review.generated_at.isoformat()}
    # Serialise one member's enqueues so two regenerate requests cannot both insert.
    # Keep audit/job foreign-key checks compatible with this serialization lock.
    Person.objects.select_for_update(no_key=True).filter(pk=person.pk).first()
    active = AiJob.objects.select_for_update().filter(
        member=person, feature=feature, status__in=ACTIVE_STATUSES
    ).order_by("pk")
    if exclude_pk is not None:
        active = active.exclude(pk=exclude_pk)
    for job in active:
        if (job.input_refs or {}).get("monthly_review_id") != review.pk:
            continue
        if job.status != AiJob.Status.RUNNING and not job.harness_session_id:
            _write_if_unchanged(job, input_refs={**(job.input_refs or {}), **refs})
        return job
    queued = AiJob.objects.filter(member=person, feature__in=PHRASING_FEATURES, status__in=ACTIVE_STATUSES)
    if exclude_pk is not None:
        queued = queued.exclude(pk=exclude_pk)
    if queued.count() >= max_queued_phrasing_jobs():
        return None
    return enqueue_job(person, feature=feature, input_refs=refs)


def _due_jobs(moment):
    return AiJob.objects.filter(
        Q(status__in=(AiJob.Status.QUEUED, AiJob.Status.WAITING_MODEL), next_attempt_at__lte=moment)
        | Q(status=AiJob.Status.RUNNING, updated_at__lte=_stale_running_cutoff(moment))
    )


def _process_safely(job, moment):
    try:
        return _process_one(job, moment)
    except Exception as exc:
        _isolate_job_failure(job, moment, exc)
        return False


def process_due_jobs(*, now=None):
    """Retained as a synchronous test drain through the finance.ai_jobs shim.

    Tests exercise the real claim, execution and retry paths without starting
    worker threads; the production background runner uses AiJobLane.
    """
    moment = now or timezone.now()
    jobs = _due_jobs(moment).select_related("member").order_by("pk")
    processed = 0
    for job in jobs:
        if _process_safely(job, moment):
            processed += 1
    return processed


class AiJobLane:
    """Bounded batch pool, independent of chat and the daily pass.

    The scheduler holds only worker-count IDs, never the entire queue or job
    payloads. Each worker still claims atomically before starting a session.
    Free workers go round-robin across members, fewest running jobs first, so one
    member's queue never holds every worker while another member's job waits.
    """

    def __init__(self):
        self.workers = max(1, min(3, int(settings.AI_JOB_WORKERS)))
        self.executor = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="ai-job")
        self._inflight = {}
        self._members = {}

    def tick(self, *, now=None):
        self._inflight = {pk: future for pk, future in self._inflight.items() if not future.done()}
        self._members = {pk: member_id for pk, member_id in self._members.items() if pk in self._inflight}
        available = self.workers - len(self._inflight)
        if not available:
            return
        moment = now or timezone.now()
        for pk, member_id in self._fair_picks(moment, available):
            self._members[pk] = member_id
            self._inflight[pk] = self.executor.submit(self._run, pk, moment)

    def _fair_picks(self, moment, available):
        held = {}
        for member_id in self._members.values():
            held[member_id] = held.get(member_id, 0) + 1
        due = _due_jobs(moment).exclude(pk__in=self._inflight)
        # Waiting-model jobs move their next attempt to the current poll time.
        # Oldest-due ordering lets other jobs progress while that model sleeps.
        members = due.values("member_id").annotate(first=Min("next_attempt_at"), first_pk=Min("pk")).values_list(
            "member_id", "first", "first_pk"
        )
        ranked = sorted(members, key=lambda item: (held.get(item[0], 0), item[1], item[2]))
        # Taking at most `available` per member keeps the scheduler bounded by worker count.
        queues = {
            member_id: list(
                due.filter(member_id=member_id).order_by("next_attempt_at", "pk").values_list("pk", flat=True)[:available]
            )
            for member_id, _first, _pk in ranked[:available]
        }
        picks = []
        while len(picks) < available and any(queues.values()):
            for member_id, queue in queues.items():
                if queue and len(picks) < available:
                    picks.append((queue.pop(0), member_id))
        return picks

    @staticmethod
    def _run(pk, moment):
        close_old_connections()
        try:
            job = AiJob.objects.select_related("member").filter(pk=pk).first()
            if job is not None:
                _process_safely(job, moment)
        except Exception as exc:
            logger.error("AI job could not be stored (%s).", type(exc).__name__)
        finally:
            connections.close_all()

    def close(self):
        self.executor.shutdown(wait=True)


def in_quiet_window(moment=None):
    window = (getattr(settings, "AI_LOCAL_QUIET_WINDOW", "") or "").strip()
    if not window or "-" not in window:
        return False
    start_text, end_text = window.split("-", 1)
    start = _parse_hhmm(start_text)
    end = _parse_hhmm(end_text)
    if start is None or end is None:
        return False
    current = (moment or timezone.localtime()).time()
    current_minutes = current.hour * 60 + current.minute
    if start <= end:
        return start <= current_minutes < end
    return current_minutes >= start or current_minutes < end


def _stale_running_cutoff(moment):
    timeout = int(getattr(settings, "AGENT_HARNESS_SESSION_TIMEOUT_SECONDS", 600))
    margin = int(getattr(settings, "AGENT_HARNESS_STALE_JOB_MARGIN_SECONDS", 120))
    return moment - timedelta(seconds=timeout + margin)


def _lock_qs(qs):
    if not connection.features.has_select_for_update:
        return qs
    kwargs = {}
    if connection.features.has_select_for_update_skip_locked:
        kwargs["skip_locked"] = True
    return qs.select_for_update(**kwargs)


def _job_execution(function):
    @wraps(function)
    def wrapped(job, moment):
        with operation(run_id=job.audit_run_id, job_id=job.pk, attempt=job.attempts):
            return function(job, moment)
    return wrapped


@_job_execution
def _process_one(job, moment):
    cutoff = _stale_running_cutoff(moment)
    member_connection, backend = _job_connection(job)
    session_id = _session_for(job, member_connection)
    if job.harness_session_id and not session_id:
        # Saved on an earlier connection: never resume it on this one.
        _write_if_unchanged(job, harness_session_id="")
        return False
    if job.status == AiJob.Status.RUNNING and not session_id:
        return _requeue_stale_running(job, moment, cutoff)
    if not may_use_ai(job.member):
        return _fail_if_unchanged(job, UNAVAILABLE)
    if member_connection is None:
        return _fail_if_unchanged(job, UNAVAILABLE)
    backend = job.backend or backend
    own_plan = bool(plan_end_user(job.member, member_connection, backend))
    if member_connection.owner_id != job.member_id and not own_plan:  # pyright: ignore[reportAttributeAccessIssue] - Django FK _id attribute pyright cannot see
        if backend != LOCAL_BACKEND or not member_connection.offer_local_to_household:
            return _fail_if_unchanged(job, UNAVAILABLE)
    # A job with a session id resumes that session (it may already be done), so it
    # skips the local-model readiness gate whether it is queued or stale-running.
    resuming = bool(session_id)
    if not resuming and backend == LOCAL_BACKEND:
        readiness = _local_readiness(member_connection)
        if readiness == _PARKED:
            # Not an attempt and not a failure: the GPU guard gives the model back later (#833).
            return _wait_for_parked(job, moment, None, claimed=False)
        if readiness != _READY and not in_quiet_window():
            # An asleep model is no longer parked: drop a parked code an earlier poll left.
            cleared = {"failure_code": ""} if job.failure_code == MODEL_PARKED else {}
            _write_if_unchanged(job, status=AiJob.Status.WAITING_MODEL, next_attempt_at=moment, **cleared)
            return False
    claimed = _claim_for_run(job, moment, cutoff, connection_row=member_connection, backend=backend)
    if claimed is None:
        return False
    try:
        return _run_claimed_job(claimed, moment, member_connection, backend, session_id)
    except Exception as exc:
        _isolate_job_failure(claimed, moment, exc, claimed=True)
        return False


def _run_claimed_job(job, moment, member_connection, backend, session_id):
    marker = _connection_marker(member_connection)

    def remember_session(new_id):
        job.harness_session_id = new_id
        job.input_refs = {**(job.input_refs or {}), SESSION_CONNECTION_KEY: marker}
        _write_claimed(job, harness_session_id=job.harness_session_id, input_refs=job.input_refs)

    if job.feature == "category_suggestions":
        from ..category_suggestion_services import run_category_suggestion_job

        result = run_category_suggestion_job(
            job.member,
            job,
            backend=backend,
            session_id=session_id,
            on_session=remember_session,
            connection=member_connection,
        )
    elif job.feature == "monthly_review":
        from ..monthly_review_ai import run_monthly_review_job

        result = run_monthly_review_job(
            job.member,
            job,
            backend=backend,
            session_id=session_id,
            on_session=remember_session,
            connection=member_connection,
        )
    elif job.feature == "unusual_spending":
        from ..unusual_spending_ai import run_unusual_spending_job

        result = run_unusual_spending_job(
            job.member,
            job,
            backend=backend,
            session_id=session_id,
            on_session=remember_session,
            connection=member_connection,
        )
    else:
        prompt = FEATURE_PROMPTS.get(job.feature, FEATURE_PROMPTS["structured"])
        result = run_structured(
            job.member,
            prompt,
            feature=job.feature,
            backend=backend,
            session_id=session_id,
            on_session=remember_session,
            connection=member_connection,
        )
    if result.session_id:
        job.harness_session_id = result.session_id
        job.input_refs = {**(job.input_refs or {}), SESSION_CONNECTION_KEY: marker}
        _write_claimed(job, harness_session_id=job.harness_session_id, input_refs=job.input_refs)
    if result.ok:
        job.status = AiJob.Status.SUCCEEDED
        job.result_ref = result.session_id or "ok"
        job.failure_code = ""
        job.finished_at = timezone.now()
        return _save_job_success(job)
    if result.failure_code in (AUTHORIZATION_REQUIRED, LOGIN_REQUIRED):
        _fail(job, result.failure_code)
        return True
    if result.failure_code == MODEL_PARKED:
        if not result.session_open:
            job.harness_session_id = ""
            if not session_id:
                # No session was started, so this claim spent no inference attempt.
                job.attempts = max(0, job.attempts - 1)
        return _wait_for_parked(job, moment, result.retry_after_seconds)
    if result.session_open:
        return _wait_for_open_session(job, moment, result.failure_code or UNAVAILABLE)
    job.harness_session_id = ""
    return _retry_or_fail(job, moment, result.failure_code or UNAVAILABLE)


@transaction.atomic
def _save_job_success(job):
    if job.feature in PHRASING_FEATURES:
        # Use the enqueue lock before taking the job lock. An enqueue that saw
        # RUNNING must finish before we check for a newer generation; one that
        # arrives later sees SUCCEEDED and can queue it itself.
        # Connection changes may hold a job lock while checking an audit FK to
        # Person. NO KEY UPDATE lets that check commit and release the job.
        Person.objects.select_for_update(no_key=True).filter(pk=job.member_id).first()
    updated = AiJob.objects.filter(pk=job.pk, audit_run_id=job.audit_run_id, status=AiJob.Status.RUNNING).update(
        status=job.status, result_ref=job.result_ref, failure_code=job.failure_code,
        finished_at=job.finished_at, harness_session_id=job.harness_session_id, updated_at=timezone.now(),
    )
    if updated:
        if job.feature in PHRASING_FEATURES:
            _requeue_completed_phrasing(job)
        outcome_for_job(job, "ai_job")
    return bool(updated)


def _requeue_completed_phrasing(job):
    """Finish and hand off newer review facts in the same enqueue-locked transaction."""
    from ..monthly_review_ai import _requeue_if_regenerated, queue_monthly_review_phrasing
    from ..unusual_spending_ai import queue_unusual_phrasing

    queue = queue_monthly_review_phrasing if job.feature == "monthly_review" else queue_unusual_phrasing
    _requeue_if_regenerated(job.member, job, (job.input_refs or {}).get("generated_at"), queue)


def _write_claimed(job, **fields):
    """A late worker may not change a newer attempt or a finished job."""
    return bool(AiJob.objects.filter(pk=job.pk, audit_run_id=job.audit_run_id).exclude(
        status__in=(AiJob.Status.SUCCEEDED, AiJob.Status.FAILED),
    ).update(**fields, updated_at=timezone.now()))


SESSION_CONNECTION_KEY = "harness_connection"


def _job_connection(job):
    refs = job.input_refs or {}
    if refs.get(SHARED_LOCAL_REF):
        shared = offered_local_connection(job.member)
        stored_id = refs.get(SHARED_CONNECTION_ID_REF)
        if shared is None:
            return None, LOCAL_BACKEND
        if stored_id not in (None, "", shared.pk, str(shared.pk)):
            return None, LOCAL_BACKEND
        return shared, LOCAL_BACKEND
    return resolve_ai(job.member, use_chat=False, requested_backend=job.backend)


def _connection_marker(connection):
    """Identifies one connect: a reconnect, even to the same URL, gets a new marker."""
    if connection is None:
        return ""
    return f"{connection.pk}:{connection.connected_at.isoformat() if connection.connected_at else ''}"


def _session_for(job, connection):
    """The saved session id, only if it was created on the member's current connection."""
    saved = (job.harness_session_id or "").strip()
    if not saved or connection is None:
        return ""
    if (job.input_refs or {}).get(SESSION_CONNECTION_KEY) != _connection_marker(connection):
        return ""
    return saved


def _wait_for_open_session(job, moment, code, *, claimed=True):
    """Check the open session again later without spending an attempt, up to a maximum job age."""
    max_age = int(getattr(settings, "AI_JOB_RESUME_MAX_AGE_SECONDS", 24 * 60 * 60))
    if job.created_at <= max(moment, timezone.now()) - timedelta(seconds=max_age):
        job.harness_session_id = ""
        _fail(job, code, claimed=claimed)
        return True
    next_attempt_at = max(moment, timezone.now()) + timedelta(
        seconds=int(getattr(settings, "AI_JOB_RESUME_DELAY_SECONDS", 300))
    )
    write = _write_claimed if claimed else _write_if_unchanged
    write(job, status=AiJob.Status.QUEUED, failure_code=code,
          next_attempt_at=next_attempt_at, harness_session_id=job.harness_session_id)
    return False


def _claim_for_run(job, moment, cutoff, *, connection_row=None, backend=""):
    from ..audit_models import METADATA_ENUM_KEYS
    due = Q(status__in=(AiJob.Status.QUEUED, AiJob.Status.WAITING_MODEL), next_attempt_at__lte=moment)
    stale_resume = Q(status=AiJob.Status.RUNNING, updated_at__lte=cutoff) & ~Q(harness_session_id="")
    with transaction.atomic():
        locked = _lock_qs(AiJob.objects.filter(pk=job.pk).filter(due | stale_resume)).first()
        if locked is None:
            return None
        if locked.status == AiJob.Status.RUNNING:
            _record_recovery(locked)
        if locked.status != AiJob.Status.RUNNING:
            locked.status = AiJob.Status.RUNNING
            # Attempts count new harness sessions; resuming an open one is not a new try.
            if not (locked.harness_session_id or "").strip():
                locked.attempts += 1
                locked.audit_run_id = uuid.uuid4()
                details = {}
                if connection_row is not None:
                    details = {"connection_id": connection_row.pk, "provider": connection_row.kind,
                               "backend": backend if backend in METADATA_ENUM_KEYS["backend"] else "other",
                               "feature": locked.feature if locked.feature in METADATA_ENUM_KEYS["feature"] else "structured"}
                outcome_for_job(locked, "ai_claim", phase="started", metadata=details)
        locked.save(update_fields=("status", "attempts", "audit_run_id", "updated_at"))
        current = execution.get()
        if current is not None:
            execution.set(replace(current, run_id=locked.audit_run_id, attempt=locked.attempts))
        return locked


def _requeue_stale_running(job, moment, cutoff):
    with transaction.atomic():
        locked = _lock_qs(
            AiJob.objects.filter(
                pk=job.pk,
                status=AiJob.Status.RUNNING,
                harness_session_id="",
                updated_at__lte=cutoff,
            )
        ).first()
        if locked is None:
            return False
        _record_recovery(locked)
        return _retry_or_fail(locked, moment, locked.failure_code or UNAVAILABLE)


_READY, _PARKED, _ASLEEP = "ready", "parked", "asleep"


def _local_readiness(member_connection):
    # Failed readiness requests use the retry budget; a valid sleeping model waits
    # for the quiet window, and a parked one for the GPU guard, without spending one.
    statuses = model_status(member_connection.base_url, _token(member_connection))
    if local_model_ready(statuses):
        return _READY
    if local_model_parked(statuses):
        return _PARKED
    return _ASLEEP


def _wait_for_parked(job, moment, retry_after, *, claimed=True):
    """Wait out a GPU guard hold: queued again after its Retry-After (or the resume delay),
    without spending an attempt, up to the same maximum job age as an open session."""
    max_age = int(getattr(settings, "AI_JOB_RESUME_MAX_AGE_SECONDS", 24 * 60 * 60))
    if job.created_at <= max(moment, timezone.now()) - timedelta(seconds=max_age):
        _fail(job, MODEL_PARKED, claimed=claimed)
        return True
    delay = retry_after if retry_after is not None else int(getattr(settings, "AI_JOB_RESUME_DELAY_SECONDS", 300))
    next_attempt_at = max(moment, timezone.now()) + timedelta(seconds=max(1, int(delay)))
    write = _write_claimed if claimed else _write_if_unchanged
    write(job, status=AiJob.Status.WAITING_MODEL, failure_code=MODEL_PARKED, attempts=job.attempts,
          next_attempt_at=next_attempt_at, harness_session_id=job.harness_session_id)
    return False


def parked_notice(person, feature, *, retry, review_id=None):
    """The parked-model message for a member's job that waits on the GPU guard, or ""."""
    jobs = AiJob.objects.filter(
        member=person, feature=feature, status=AiJob.Status.WAITING_MODEL, failure_code=MODEL_PARKED,
    ).order_by("next_attempt_at", "pk")
    for job in jobs:
        if review_id is not None and (job.input_refs or {}).get("monthly_review_id") != review_id:
            continue
        seconds = max(0, (job.next_attempt_at - timezone.now()).total_seconds()) if job.next_attempt_at else None
        return parked_text(seconds, retry=retry)
    return ""


def _isolate_job_failure(job, moment, exc, *, claimed=False):
    if not claimed and job.status in (AiJob.Status.SUCCEEDED, AiJob.Status.FAILED):
        return
    if claimed:
        run_id = job.audit_run_id
        try:
            job.refresh_from_db()
        except Exception:
            return
        if job.audit_run_id != run_id or job.status in (AiJob.Status.SUCCEEDED, AiJob.Status.FAILED):
            return
    # Before claim, retain the original status/timestamp for conditional writes.
    # Refreshing here would let a losing worker spend another worker's budget.
    if isinstance(exc, AiError):
        code = exc.failure_code or PROVIDER_ERROR
    elif isinstance(exc, HarnessHttpError):
        code = failure_from_http(exc)
    else:
        code = PROVIDER_ERROR
    if code == AUTHORIZATION_REQUIRED:
        _fail(job, code, claimed=claimed)
    elif code == MODEL_PARKED:
        retry_after = exc.retry_after if isinstance(exc, HarnessHttpError) else getattr(exc, "retry_after_seconds", None)
        _wait_for_parked(job, moment, retry_after, claimed=claimed)
    elif job.harness_session_id:
        _wait_for_open_session(job, moment, code, claimed=claimed)
    else:
        _retry_or_fail(job, moment, code, claimed=claimed)


@transaction.atomic
def _retry_or_fail(job, moment, code, *, claimed=True):
    # Failed readiness/connection work spends the same budget as new sessions.
    # A claimed inference already spent its attempt in _claim_for_run.
    if not claimed or job.attempts == 0:
        job.attempts += 1
    if job.attempts < int(getattr(settings, "AI_JOB_MAX_ATTEMPTS", 5)):
        delay = min(2 ** job.attempts, 32) * 60
        # Measured from now: a session wait can outlast the poll that started it.
        next_attempt_at = max(moment, timezone.now()) + timedelta(seconds=delay)
        write = _write_claimed if claimed else _write_if_unchanged
        if write(job, status=AiJob.Status.QUEUED, attempts=job.attempts, failure_code=code,
                 next_attempt_at=next_attempt_at, harness_session_id=job.harness_session_id):
            outcome_for_job(job, "ai_attempt", phase="failed", code=code)
        return False
    _fail(job, code, claimed=claimed)
    return True


def _write_if_unchanged(job, **fields):
    """Update a job this runner has not claimed, only if nobody changed it since it was read."""
    fields["updated_at"] = timezone.now()
    return bool(
        AiJob.objects.filter(pk=job.pk, status=job.status, updated_at=job.updated_at).update(**fields)
    )


def _fail_if_unchanged(job, code):
    return _fail(job, code, claimed=False)


@transaction.atomic
def _fail(job, code, *, claimed=True):
    write = _write_claimed if claimed else _write_if_unchanged
    changed = write(job, status=AiJob.Status.FAILED, failure_code=code, attempts=job.attempts,
                    finished_at=timezone.now(), harness_session_id=job.harness_session_id)
    if changed:
        outcome_for_job(job, "ai_job", phase="failed", code=code)
    return changed


def _parse_hhmm(text):
    parts = text.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return None
    return hour * 60 + minute


def outcome_for_job(job, name, *, phase="succeeded", code=None, metadata=None):
    from ..audit_models import METADATA_ENUM_KEYS

    details = dict(metadata or {})
    if code is not None:
        details["failure"] = code if code in METADATA_ENUM_KEYS["failure"] else PROVIDER_ERROR
    with operation(run_id=job.audit_run_id, job_id=job.pk, attempt=job.attempts):
        outcome(job.member, name, job.pk, phase=phase, metadata=details)


def _record_recovery(job):
    # Recovery is a new worker claim, not another inference. Keep the saved
    # inference attempt stable and explicitly link this distinct recovery UUID.
    with operation(job_id=job.pk, attempt=job.attempts):
        outcome(job.member, "ai_recovery", job.pk, phase="started",
                metadata={"operation_id": str(job.audit_run_id), "failure": "stale"})
