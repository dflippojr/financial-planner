"""The GPU guard parks the local model: a clear, retryable state, never a provider error (#833).

Agent Harness's App API shows a parked model as a local model status of "paused", a 409
`gpu_held` on warm, and sessions that stay queued (harness/runner.py Runner._gpu_gate,
harness_modules/local_model/routes.py api_models_warm). Its /v1 inference endpoint answers
503 `overloaded_error` with Retry-After (harness_modules/endpoint/service.py _acquire_slot).
The fake harness's `parked` and `parked_503` modes model both; no test needs a GPU.
"""

from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from tests.fake_harness import start_fake_harness

from finance.ai.harness import failure_from_http, run_session
from finance.ai.http import MAX_RETRY_AFTER_SECONDS, HarnessHttpError, parse_retry_after
from finance.ai.types import (
    AUTHORIZATION_REQUIRED,
    LIMIT_REACHED,
    MODEL_PARKED,
    PROVIDER_ERROR,
    UNAVAILABLE,
    parked_text,
)
from finance.ai.jobs import process_due_jobs
from finance.ai.services import connect_harness, run_structured, set_defaults, set_offer_local_chat
from finance.audit_services import events_for
from finance.category_suggestion_services import queue_category_suggestions_for
from finance.models import AiConversationMessage, AiJob, AiUsageEvent
from finance.policy_services import current_policy
from finance.monthly_review import store_monthly_review
from tests.chat_helpers import ask
from tests.helpers import without_form_tokens
from tests.test_category_suggestions import make_account, make_member, make_transaction
from tests.test_monthly_review_ai import SEP, TODAY
from tests.test_monthly_review_ai import make_account as review_account
from tests.test_monthly_review_ai import make_household, make_person
from tests.test_monthly_review_ai import make_transaction as review_transaction

TOKEN = "ha-synthetic-app-token"
GENERIC_ERRORS = ("could not complete", "is unavailable", "provider_error", "overloaded_error", "synthetic")
ENDPOINT_PARKED = {"error": {"message": "the GPU is in use by a game", "type": "overloaded_error", "code": 503}}
ANTHROPIC_PARKED = {"type": "error", "error": {"type": "overloaded_error", "message": "the GPU is in use"}}


@pytest.fixture
def harness():
    state, url, server = start_fake_harness()
    try:
        yield state, url
    finally:
        server.shutdown()
        server.server_close()


def connect_local(person, url):
    connect_harness(person, base_url=url, token=TOKEN)
    set_offer_local_chat(person, True)
    set_defaults(person, chat_backend="local", background_backend="local")


def assert_no_generic_error(text):
    lowered = text.lower()
    for phrase in GENERIC_ERRORS:
        assert phrase not in lowered, phrase


# Mapping (acceptance criteria 1 and 2)


@pytest.mark.parametrize("payload", [ENDPOINT_PARKED, ANTHROPIC_PARKED, {"error": {"code": "overloaded_error"}}])
def test_parked_503_maps_to_model_parked(payload):
    assert failure_from_http(HarnessHttpError(503, payload, retry_after=180)) == MODEL_PARKED


def test_gpu_held_refusal_maps_to_model_parked():
    refusal = {"detail": "the GPU guard has the GPU", "error": {"code": "gpu_held", "retryable": False}}
    assert failure_from_http(HarnessHttpError(409, refusal)) == MODEL_PARKED


@pytest.mark.parametrize(
    "payload",
    [{}, {"error": {"type": "api_error"}}, {"error": {"code": "server_error"}}, {"detail": "overloaded_error"}],
)
def test_other_503s_stay_provider_errors(payload):
    assert failure_from_http(HarnessHttpError(503, payload, retry_after=60)) == PROVIDER_ERROR


def test_overloaded_error_on_other_statuses_is_not_parked():
    assert failure_from_http(HarnessHttpError(500, ENDPOINT_PARKED)) == PROVIDER_ERROR
    assert failure_from_http(HarnessHttpError(502, ENDPOINT_PARKED)) == PROVIDER_ERROR


def test_existing_status_mappings_are_unchanged():
    assert failure_from_http(HarnessHttpError(401, ENDPOINT_PARKED)) == AUTHORIZATION_REQUIRED
    assert failure_from_http(HarnessHttpError(403, {})) == AUTHORIZATION_REQUIRED
    assert failure_from_http(HarnessHttpError(429, ENDPOINT_PARKED)) == LIMIT_REACHED
    assert failure_from_http(HarnessHttpError(0, {})) == UNAVAILABLE


@pytest.mark.parametrize(
    "header,seconds",
    [
        ("180", 180),
        (" 60 ", 60),
        ("0", 0),
        (None, None),
        ("", None),
        ("-5", None),
        ("1.5", None),
        ("soon", None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("١٢", None),
        ("99999999", MAX_RETRY_AFTER_SECONDS),
        ("9" * 5000, MAX_RETRY_AFTER_SECONDS),
    ],
)
def test_retry_after_is_whole_seconds_clamped_or_dropped(header, seconds):
    assert parse_retry_after(header) == seconds


def test_session_create_503_keeps_retry_after(harness):
    state, url = harness
    state.parked_503 = True
    with pytest.raises(HarnessHttpError) as raised:
        run_session(url, TOKEN, prompt="Synthetic", backend="local", project="financial-planner")
    assert raised.value.status == 503
    assert raised.value.retry_after == 180
    assert failure_from_http(raised.value) == MODEL_PARKED


@pytest.mark.parametrize("seconds,text", [
    (180, "The local model is parked by the GPU guard; try again in about 3 minutes."),
    (61, "The local model is parked by the GPU guard; try again in about 2 minutes."),
    (1, "The local model is parked by the GPU guard; try again in about 1 minute."),
    (None, "The local model is parked by the GPU guard; try again in a few minutes."),
])
def test_parked_text(seconds, text):
    assert parked_text(seconds) == text


@pytest.mark.django_db
def test_structured_run_returns_parked_with_retry_after(harness):
    state, url = harness
    _user, person, _household = make_member("owner")
    connect_local(person, url)
    state.model_state = "ready"
    state.parked_503 = True
    state.parked_retry_after = "60"
    result = run_structured(person, "Synthetic", feature="structured")
    assert not result.ok
    assert result.failure_code == MODEL_PARKED
    assert result.retry_after_seconds == 60
    # No session started, so nothing is charged as usage (#833 decision); the audit still says why.
    assert not AiUsageEvent.objects.filter(member=person).exists()
    failed = events_for(person).filter(action="operation_outcome", metadata__operation="ai_inference",
                                       outcome="failed").get()
    assert failed.metadata["failure"] == MODEL_PARKED


# Chat (acceptance criterion 3)


def chat_page(user, conversation):
    client = Client()
    client.force_login(user)
    page = client.get(reverse("chat") + f"?c={conversation.pk}")
    assert page.status_code == 200
    return page.content.decode()


@pytest.mark.django_db
def test_chat_shows_parked_state_when_the_harness_reports_paused(harness):
    state, url = harness
    user, person, _household = make_member("owner")
    connect_local(person, url)
    state.parked = True
    conversation = ask(person, "How much did I spend?", sleep=lambda _s: None)
    error = conversation.messages.filter(role=AiConversationMessage.Role.ERROR).last()
    assert error is not None
    assert error.content == parked_text(None)
    # The parked model was seen before a session was started that would only sit queued.
    assert state.session_creates == []
    body = chat_page(user, conversation)
    assert "The local model is parked by the GPU guard; try again in a few minutes." in body
    assert_no_generic_error(error.content)
    assert "could not complete" not in body.lower()


@pytest.mark.django_db
def test_chat_shows_parked_state_with_retry_time_on_a_503(harness):
    state, url = harness
    user, person, _household = make_member("owner")
    connect_local(person, url)
    state.model_state = "ready"
    state.parked_503 = True
    state.parked_retry_after = "180"
    conversation = ask(person, "How much did I spend?", sleep=lambda _s: None)
    error = conversation.messages.filter(role=AiConversationMessage.Role.ERROR).last()
    assert error.content == "The local model is parked by the GPU guard; try again in about 3 minutes."
    body = chat_page(user, conversation)
    assert "try again in about 3 minutes" in body
    assert "could not complete" not in body.lower()
    shown = without_form_tokens(body)
    assert "Plex" not in shown and "game" not in shown


@pytest.mark.django_db
def test_chat_warm_refused_by_the_gpu_guard_says_parked(harness):
    state, url = harness
    user, person, _household = make_member("owner")
    connect_local(person, url)
    state.parked = True
    client = Client()
    client.force_login(user)
    refused = client.post(reverse("chat-warm"))
    assert refused.status_code == 409
    assert refused.json()["error"] == parked_text(None)


# Background jobs (acceptance criterion 4)


def assert_waiting_parked(job, *, attempts):
    job.refresh_from_db()
    assert job.status == AiJob.Status.WAITING_MODEL
    assert job.failure_code == MODEL_PARKED
    assert job.attempts == attempts
    assert job.finished_at is None


@pytest.mark.django_db
def test_category_suggestions_wait_while_parked_and_show_it(harness, monkeypatch):
    state, url = harness
    user, person, _household = make_member("owner")
    connect_local(person, url)
    # Even in the quiet window, a parked model is not started: it would only sit queued.
    monkeypatch.setattr("finance.ai.jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    txn = make_transaction(person, account, description="Synthetic grocer", fingerprint="7" * 64)
    state.parked = True
    queue_category_suggestions_for(person, [txn])
    job = AiJob.objects.get(member=person, feature="category_suggestions")
    process_due_jobs()
    assert_waiting_parked(job, attempts=0)
    assert state.session_creates == []
    assert timezone.now() + timedelta(seconds=240) < job.next_attempt_at
    client = Client()
    client.force_login(user)
    body = client.get(reverse("transaction-list")).content.decode()
    assert "The local model is parked by the GPU guard; suggestions will try again in about 5 minutes." in body
    assert_no_generic_error(body.split("data-ai-parked>", 1)[1].split("</div>", 1)[0])

    # The hold ends: the job runs on its normal schedule and the notice goes away.
    state.parked = False
    state.model_state = "ready"
    state.session_answer = '{"suggestions": []}'
    process_due_jobs(now=job.next_attempt_at)
    job.refresh_from_db()
    assert job.status == AiJob.Status.SUCCEEDED
    assert "parked by the GPU guard" not in client.get(reverse("transaction-list")).content.decode()


@pytest.mark.django_db
def test_category_suggestion_503_waits_for_retry_after_without_spending_an_attempt(harness, monkeypatch):
    state, url = harness
    _user, person, _household = make_member("owner")
    connect_local(person, url)
    monkeypatch.setattr("finance.ai.jobs.in_quiet_window", lambda moment=None: False)
    account = make_account(person)
    txn = make_transaction(person, account, description="Synthetic grocer", fingerprint="8" * 64)
    state.model_state = "ready"
    state.parked_503 = True
    state.parked_retry_after = "60"
    queue_category_suggestions_for(person, [txn])
    job = AiJob.objects.get(member=person, feature="category_suggestions")
    before = timezone.now()
    process_due_jobs()
    assert_waiting_parked(job, attempts=0)
    assert before + timedelta(seconds=55) <= job.next_attempt_at <= timezone.now() + timedelta(seconds=65)
    attempts = events_for(person).filter(action="operation_outcome", metadata__operation="ai_attempt")
    assert not attempts.exists()


@pytest.mark.django_db
def test_parked_job_never_fails_as_a_provider_error_after_many_polls(harness, monkeypatch, settings):
    state, url = harness
    _user, person, _household = make_member("owner")
    connect_local(person, url)
    monkeypatch.setattr("finance.ai.jobs.in_quiet_window", lambda moment=None: False)
    settings.AI_JOB_MAX_ATTEMPTS = 2
    account = make_account(person)
    txn = make_transaction(person, account, description="Synthetic grocer", fingerprint="9" * 64)
    state.model_state = "ready"
    state.parked_503 = True
    state.parked_retry_after = "1"
    queue_category_suggestions_for(person, [txn])
    job = AiJob.objects.get(member=person, feature="category_suggestions")
    moment = timezone.now()
    for _ in range(4):
        moment += timedelta(seconds=5)
        process_due_jobs(now=moment)
    assert_waiting_parked(job, attempts=0)


@pytest.mark.django_db
def test_parked_job_gives_up_only_at_the_maximum_age(harness, settings):
    state, url = harness
    _user, person, _household = make_member("owner")
    connect_local(person, url)
    account = make_account(person)
    txn = make_transaction(person, account, description="Synthetic grocer", fingerprint="6" * 64)
    state.parked = True
    queue_category_suggestions_for(person, [txn])
    job = AiJob.objects.get(member=person, feature="category_suggestions")
    settings.AI_JOB_RESUME_MAX_AGE_SECONDS = 60
    AiJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(seconds=120))
    process_due_jobs()
    job.refresh_from_db()
    assert job.status == AiJob.Status.FAILED
    assert job.failure_code == MODEL_PARKED


@pytest.mark.django_db
def test_monthly_review_phrasing_waits_while_parked_and_the_page_says_so(harness):
    state, url = harness
    owner = make_person("owner")
    make_household(owner)
    connect_local(owner, url)
    checking = review_account(owner)
    review_transaction(owner, checking, amount_minor=-1234, description="Synthetic coffee")
    review, wrote = store_monthly_review(owner, SEP, today=TODAY)
    assert wrote
    job = AiJob.objects.get(member=owner, feature="monthly_review")
    state.parked = True
    process_due_jobs()
    assert_waiting_parked(job, attempts=0)
    review.refresh_from_db()
    assert review.ai_paragraph == ""
    outcomes = events_for(owner).filter(action="operation_outcome", metadata__operation__in=("ai_job", "ai_attempt"))
    assert not outcomes.filter(outcome="failed").exists()
    client = Client()
    client.force_login(owner.user)
    body = client.get(reverse("monthly-review") + "?month=2026-09").content.decode()
    assert "The local model is parked by the GPU guard; the summary will try again in about 5 minutes." in body
    assert "Income, spending, and net" in body

    state.parked = False
    state.model_state = "ready"
    state.session_answer = (
        "Spending was 12.34 USD. The largest listed purchase was Synthetic coffee. "
        "This is a closed-month summary. Totals come from the stored facts. "
        "No other amounts are included."
    )
    process_due_jobs(now=job.next_attempt_at)
    job.refresh_from_db()
    assert job.status == AiJob.Status.SUCCEEDED
    body = client.get(reverse("monthly-review") + "?month=2026-09").content.decode()
    assert "parked by the GPU guard" not in body
    assert "12.34 USD" in body


# Review round 1


def test_retry_after_with_leading_zeroes_keeps_its_value():
    assert parse_retry_after("0000000180") == 180
    assert parse_retry_after("000") == 0


@pytest.mark.django_db
def test_chat_says_parked_when_the_guard_takes_the_gpu_after_the_session_started(harness, settings):
    state, url = harness
    user, person, _household = make_member("owner")
    connect_local(person, url)
    settings.AGENT_HARNESS_SESSION_TIMEOUT_SECONDS = 0
    state.model_state = "ready"
    state.park_after_create = True
    conversation = ask(person, "How much did I spend?", sleep=lambda _s: None)
    assert len(state.session_creates) == 1
    error = conversation.messages.filter(role=AiConversationMessage.Role.ERROR).last()
    assert error.content == parked_text(None)
    assert "is unavailable" not in chat_page(user, conversation).lower()


@pytest.mark.django_db
def test_job_keeps_its_session_and_waits_parked_when_the_guard_takes_the_gpu_later(harness, monkeypatch, settings):
    state, url = harness
    _user, person, _household = make_member("owner")
    connect_local(person, url)
    monkeypatch.setattr("finance.ai.jobs.in_quiet_window", lambda moment=None: False)
    settings.AGENT_HARNESS_SESSION_TIMEOUT_SECONDS = 0
    account = make_account(person)
    txn = make_transaction(person, account, description="Synthetic grocer", fingerprint="5" * 64)
    state.model_state = "ready"
    state.park_after_create = True
    queue_category_suggestions_for(person, [txn])
    job = AiJob.objects.get(member=person, feature="category_suggestions")
    process_due_jobs()
    assert_waiting_parked(job, attempts=1)
    assert job.harness_session_id == "ses-1"
    # The resume polls the saved session again, still parked: no new session, no new attempt.
    process_due_jobs(now=job.next_attempt_at)
    assert_waiting_parked(job, attempts=1)
    assert len(state.session_creates) == 1


# Shared-local daily cap: charged per started session, not per outcome (#833 Decisions, 2026-12-02)


def _refused_before_start(state, guest):
    state.parked = True
    result = run_structured(guest, "refused", feature="structured")
    assert result.failure_code == MODEL_PARKED and not result.session_id
    state.parked = False


def _parked_at_create(state, guest):
    state.parked_503 = True
    result = run_structured(guest, "503", feature="structured")
    assert result.failure_code == MODEL_PARKED and not result.session_id
    state.parked_503 = False


def _started_then_parked(state, guest):
    state.park_after_create = True
    result = run_structured(guest, "parked later", feature="structured")
    assert result.failure_code == MODEL_PARKED and result.session_open and result.session_id
    state.parked = False
    return result


def _started_parked_resumed(state, guest):
    started = _started_then_parked(state, guest)
    resumed = run_structured(guest, "parked later", feature="structured", session_id=started.session_id)
    assert resumed.ok


def _started_and_succeeded(state, guest):
    assert run_structured(guest, "fine", feature="structured").ok


SCENARIOS = {
    "refused before start": (_refused_before_start, True),
    "parked at create, no session id": (_parked_at_create, True),
    "started then parked": (_started_then_parked, False),
    "started, parked, resumed to success": (_started_parked_resumed, False),
    "started and succeeded": (_started_and_succeeded, False),
}


@pytest.mark.django_db
@pytest.mark.parametrize("cap", [2, 1], ids=["under the cap", "at the cap"])
@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_shared_local_cap_counts_each_started_session_once(harness, settings, scenario, cap):
    from finance.ai.services import set_offer_local_to_household, set_shared_local_use
    from tests.test_shared_local import make_member as shared_member

    state, url = harness
    _host_user, host, household = shared_member("host")
    _guest_user, guest, _ = shared_member("guest", household=household, policy=current_policy())
    connect_harness(host, base_url=url, token=TOKEN)
    set_offer_local_to_household(host, True)
    set_shared_local_use(guest, chat=True, background=True)
    settings.AGENT_HARNESS_SESSION_TIMEOUT_SECONDS = 0
    settings.AI_SHARED_LOCAL_DAILY_CAP = cap
    state.model_state = "ready"
    run, free = SCENARIOS[scenario]
    run(state, guest)
    following = run_structured(guest, "next", feature="structured")
    if cap == 2 or free:
        assert following.ok, following.failure_code
    else:
        assert following.failure_code == LIMIT_REACHED
