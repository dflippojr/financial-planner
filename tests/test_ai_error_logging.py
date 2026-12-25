"""Failed AI tools and background lanes log the tool or step and the error type, and nothing else (#949).

Every test reads what the console handler of settings.LOGGING writes, so the
line is checked after the configured level, logger tree and redacting formatter.
All data is synthetic. The planted texts are not shapes the formatter redacts,
so a leak cannot hide behind a redaction.
"""

import io
import logging
import threading
from unittest.mock import Mock

import pytest
from django.db import DatabaseError
from django.utils import timezone

from finance import background
from finance.ai import jobs, tools
from finance.ai.types import ToolResult, ToolSpec
from finance.chat import runner
from finance.chat.services import send_message
from finance.log_redaction import RedactingFormatter
from finance.models import AiConversationMessage, AiJob
from tests.test_chat import harness as harness_fixture  # noqa: F401 - harness is a fixture
from tests.test_chat import make_member
from tests.test_chat_background import NO_SLEEP, _connected_client, _InlineExecutor, _pending_turn, _StopAfter

MESSAGE = "password=SYN-message-4821"
ARGUMENT = "password=SYN-argument-4822"
PROMPT = "password=SYN-prompt-4823"
ANSWER = "password=SYN-answer-4824"
JOB_DATA = "password=SYN-job-4825"
PLANTED = (MESSAGE, ARGUMENT, PROMPT, ANSWER, JOB_DATA)


@pytest.fixture
def console(monkeypatch):
    """What the configured console handler writes, as a function returning its lines."""
    handler = logging.getHandlerByName("console")
    assert isinstance(handler, logging.StreamHandler)
    assert isinstance(handler.formatter, RedactingFormatter)
    output = io.StringIO()
    monkeypatch.setattr(handler, "stream", output)
    return lambda: output.getvalue().splitlines()


def _raise(error):
    def broken(*_args, **_kwargs):
        raise error(MESSAGE)

    return broken


def _assert_only_line(lines, logger_name, text):
    assert len(lines) == 1, lines
    assert lines[0].endswith(f" ERROR {logger_name}: {text}"), lines
    assert not [planted for planted in PLANTED if planted in lines[0]]


def _run_broken_tool(monkeypatch, handler, name="synthetic_lookup"):
    monkeypatch.setattr(tools, "may_use_ai", lambda _person: True)
    spec = ToolSpec(name="synthetic_lookup", description="", parameters={}, handler=handler)
    return tools.run_tool(None, (spec,), name, {"q": ARGUMENT})


@pytest.mark.parametrize("error", [TypeError, DatabaseError])
def test_a_failed_tool_logs_its_name_and_the_error_type_only(console, monkeypatch, error):
    def handler(_person, args):
        raise error(f"{MESSAGE} {args['q']}")

    result = _run_broken_tool(monkeypatch, handler)

    # What the model sees is unchanged.
    assert result == ToolResult(text="That tool could not run.", ok=False)
    _assert_only_line(console(), "finance.ai.tools", f"AI tool synthetic_lookup failed ({error.__name__}).")


def test_a_tool_that_answers_or_does_not_exist_logs_nothing(console, monkeypatch):
    assert _run_broken_tool(monkeypatch, lambda _person, _args: ANSWER).ok
    # The name comes from the model, so an unknown one is not written to the log.
    assert _run_broken_tool(monkeypatch, _raise(TypeError), name=PROMPT).text == "Unknown tool."
    assert console() == []


@pytest.mark.django_db
def test_a_failed_chat_turn_logs_the_error_type_only(harness, console, monkeypatch):
    _state, _client, person, _household = _connected_client(harness)
    conversation = send_message(person, PROMPT)
    turn = _pending_turn(conversation)
    AiConversationMessage.objects.create(
        conversation=conversation, role=AiConversationMessage.Role.ASSISTANT, content=ANSWER
    )
    monkeypatch.setattr(runner, "answer_turn", _raise(TypeError))

    runner.process_pending_turns(**NO_SLEEP)

    turn.refresh_from_db()
    assert turn.status == AiConversationMessage.Status.FAILED
    assert turn.content == "The AI backend could not complete that question."
    _assert_only_line(console(), "finance.chat.runner", "Chat turn execution failed (TypeError).")


@pytest.mark.django_db
def test_a_chat_turn_that_cannot_be_stored_logs_the_error_type_and_frees_its_worker(harness, console, monkeypatch):
    _state, _client, person, _household = _connected_client(harness)
    send_message(person, PROMPT)
    lane = runner.ChatLane(executor=_InlineExecutor(), workers=1)
    monkeypatch.setattr(runner, "run_claimed_turn", _raise(DatabaseError))

    lane.tick()

    assert lane._busy() == 0
    _assert_only_line(console(), "finance.chat.runner", "Chat turn could not be stored (DatabaseError).")


def test_a_failed_chat_poll_logs_the_error_type_and_the_lane_goes_on(console, monkeypatch):
    lane = runner.ChatLane(executor=_InlineExecutor(), workers=1)
    monkeypatch.setattr(runner, "close_old_connections", Mock())
    ticks = Mock(side_effect=[TypeError(MESSAGE), None])
    monkeypatch.setattr(lane, "tick", ticks)

    lane.run_forever(_StopAfter(2))

    assert ticks.call_count == 2
    _assert_only_line(console(), "finance.chat.runner", "Chat lane poll failed (TypeError).")


def test_a_failed_job_poll_logs_the_error_type_and_the_lane_goes_on(console, monkeypatch):
    stop = threading.Event()
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            stop.set()

    lane = Mock(tick=Mock(side_effect=[TypeError(MESSAGE), None]))
    monkeypatch.setattr(background, "AiJobLane", lambda: lane)
    monkeypatch.setattr(background, "close_old_connections", Mock())
    monkeypatch.setattr(background.connections, "close_all", Mock())

    background.run_ai_jobs(Mock(is_set=stop.is_set, wait=wait))

    assert lane.tick.call_count == 2
    _assert_only_line(console(), "finance.background", "AI job poll failed (TypeError).")


@pytest.mark.django_db
def test_a_job_that_cannot_be_stored_logs_the_error_type_only(console, monkeypatch):
    # This direct worker call runs inside pytest's wrapping transaction.
    monkeypatch.setattr(jobs, "close_old_connections", Mock())
    monkeypatch.setattr(jobs.connections, "close_all", Mock())
    _user, person, _household = make_member("job-owner")
    job = AiJob.objects.create(member=person, feature="structured", input_refs={"prompt": JOB_DATA})
    monkeypatch.setattr(jobs, "_process_safely", _raise(DatabaseError))

    jobs.AiJobLane._run(job.pk, timezone.now())

    _assert_only_line(console(), "finance.ai.jobs", "AI job could not be stored (DatabaseError).")
