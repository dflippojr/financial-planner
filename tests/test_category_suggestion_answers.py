"""An unreadable category suggestion answer is a failed attempt, not a success (#946)."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.utils import timezone

from finance.ai_jobs import process_due_jobs
from finance.ai_types import PROVIDER_ERROR
from finance.audit_models import AuditEvent
from finance.category_suggestion_services import FEATURE, queue_category_suggestions_for
from finance.models import AiJob, CategorySuggestion
from tests.test_category_suggestions import (
    connect_ai,
    groceries,
    harness,  # noqa: F401 - harness is a fixture
    make_account,
    make_member,
    make_transaction,
    suggestion_json,
)

CANARY = "synthetic-model-text-canary"

UNREADABLE = {
    "prose": f"I would file these under Groceries. {CANARY}",
    "prose with a bracketed number": f"See row [3] for {CANARY}.",
    "empty": "",
    "cut off inside a row": '{"suggestions":[{"transaction_id":1,"category_id":2},{"transaction_id":' + f'"{CANARY}',
    "cut off after the rows": '{"suggestions":[{"transaction_id":1,"category_id":2}]',
    "cut off after an empty list": '{"suggestions":[]',
    "fenced and cut off after an empty list": '```json\n{"suggestions":[]',
    "fenced and cut off inside a row": '```json\n{"suggestions":[{"transaction_id":1,"category_id":2},{"trans',
    "fenced bare list cut off inside a row": '```json\n[{"transaction_id":1,"category_id":2},{"trans',
    "fenced bare list cut off before the closing fence": "```json\n[]",
    "closed fence around a cut-off object": '```json\n{"suggestions":[]\n```',
    "fenced prose with a bracketed number": f"```\nSee row [3] for {CANARY}.\n```",
    "prose before a fence cut off after an empty list": f"{CANARY}:\n```json\n[]",
    "prose before a closed fence around a cut-off object": f'{CANARY}:\n```json\n{{"suggestions":[]\n```',
    "prose after a closed fence around a cut-off object": f'```json\n{{"suggestions":[]\n```\n{CANARY}',
    "no suggestions list": json.dumps({"note": CANARY}),
    "suggestions is text": json.dumps({"suggestions": CANARY}),
    "suggestions is an object": json.dumps({"suggestions": {"transaction_id": 1, "category_id": 2}}),
    "suggestions is null": json.dumps({"suggestions": None}),
    "a bare JSON value": json.dumps(CANARY),
    "an integer past the digit limit": '{"suggestions":[{"transaction_id":' + "9" * 5000 + ',"category_id":2}]}',
}


@pytest.fixture
def queued(harness, db, monkeypatch):  # noqa: F811 - the imported fixture
    state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    rows = [
        make_transaction(person, account, description=f"Synthetic grocer {mark}", fingerprint=mark * 64)
        for mark in "12"
    ]
    queue_category_suggestions_for(person, rows)
    return state, AiJob.objects.get(member=person, feature=FEATURE), rows, groceries(household)


def run_due(job):
    process_due_jobs(now=job.next_attempt_at)
    job.refresh_from_db()


@pytest.mark.parametrize("answer", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_unreadable_answer_is_a_failed_attempt_that_starts_over(queued, caplog, answer):
    state, job, _rows, _category = queued
    state.session_answer = answer
    before = timezone.now()

    run_due(job)

    assert (job.status, job.failure_code, job.attempts) == (AiJob.Status.QUEUED, PROVIDER_ERROR, 1)
    assert job.next_attempt_at > before
    # A saved session would be polled again and hand back the same answer.
    assert job.harness_session_id == ""
    assert not CategorySuggestion.objects.exists()
    attempt = AuditEvent.objects.get(metadata__operation="ai_attempt")
    assert (attempt.outcome, attempt.metadata["failure"]) == ("failed", PROVIDER_ERROR)
    recorded = [*AiJob.objects.values(), *AuditEvent.objects.values()]
    assert CANARY not in str(recorded)
    assert CANARY not in caplog.text


def test_an_answer_nested_past_the_parser_limit_is_a_failed_attempt(queued, monkeypatch):
    state, job, _rows, _category = queued
    state.session_answer = '{"suggestions":[]}'
    # The depth that raises differs between Python builds, so the parser raises here itself.
    parser = SimpleNamespace(loads=Mock(side_effect=RecursionError))
    monkeypatch.setattr("finance.category_suggestion_services.json", parser)

    run_due(job)

    parser.loads.assert_called()
    assert (job.status, job.failure_code, job.attempts) == (AiJob.Status.QUEUED, PROVIDER_ERROR, 1)
    assert job.harness_session_id == ""


def test_unreadable_answers_fail_the_job_when_the_budget_is_spent(queued, settings):
    state, job, _rows, _category = queued
    settings.AI_JOB_MAX_ATTEMPTS = 2
    state.session_answer = UNREADABLE["prose"]

    run_due(job)
    assert job.status == AiJob.Status.QUEUED
    run_due(job)

    assert (job.status, job.failure_code, job.attempts) == (AiJob.Status.FAILED, PROVIDER_ERROR, 2)
    assert job.finished_at is not None
    assert len(state.session_prompts) == 2


def test_a_readable_answer_on_the_retry_succeeds(queued):
    state, job, rows, category = queued
    state.session_answer = UNREADABLE["cut off inside a row"]
    run_due(job)
    state.session_answer = suggestion_json({rows[0].pk: category.pk})

    run_due(job)

    assert (job.status, job.failure_code, job.attempts) == (AiJob.Status.SUCCEEDED, "", 2)
    assert CategorySuggestion.objects.get().transaction_id == rows[0].pk


@pytest.mark.parametrize(
    "suggestions",
    [
        lambda ids: {"suggestions": []},
        lambda ids: {"suggestions": [{"transaction_id": pk, "category_id": "unsure"} for pk in ids]},
        lambda ids: {"suggestions": [{"transaction_id": pk, "category_id": 999999} for pk in ids]},
        lambda ids: {"suggestions": ["text", 3, None, {}]},
        lambda ids: [],
        lambda ids: ["unsure", 3, None],
    ],
    ids=["empty list", "only unsure", "unknown categories", "only unusable rows", "bare empty list",
         "bare unusable values"],
)
@pytest.mark.parametrize(
    "wrap",
    [
        "%s",
        "```json\n%s\n```",
        "\n```\n%s\n```\n",
        "Here are my suggestions:\n```json\n%s\n```",
        "```json\n%s\n```\nNothing else fits.",
    ],
    ids=["plain", "json fence", "fence", "sentence before", "sentence after"],
)
def test_readable_answer_that_suggests_nothing_succeeds(queued, suggestions, wrap):
    state, job, rows, _category = queued
    state.session_answer = wrap % json.dumps(suggestions([row.pk for row in rows]))

    run_due(job)

    assert (job.status, job.failure_code, job.attempts) == (AiJob.Status.SUCCEEDED, "", 1)
    assert not CategorySuggestion.objects.exists()


@pytest.mark.parametrize("wrap", ["{}", "```json\n{}\n```"], ids=["plain", "fenced"])
@pytest.mark.parametrize("bare", [False, True], ids=["object", "bare list"])
def test_valid_list_with_some_unusable_rows_keeps_the_usable_ones(queued, wrap, bare):
    state, job, rows, category = queued
    payload = [
        "text",
        {"transaction_id": float("inf"), "category_id": category.pk},
        {"transaction_id": rows[1].pk, "category_id": "unsure"},
        {"transaction_id": rows[0].pk, "category_id": category.pk},
    ]
    state.session_answer = wrap.replace("{}", json.dumps(payload if bare else {"suggestions": payload}))

    run_due(job)

    assert (job.status, job.failure_code) == (AiJob.Status.SUCCEEDED, "")
    stored = CategorySuggestion.objects.get()
    assert (stored.transaction_id, stored.category_id) == (rows[0].pk, category.pk)
