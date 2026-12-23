"""Agent Harness App API adapter. Talks only over HTTP; never imports harness code."""

from __future__ import annotations

import time
from urllib.parse import quote, urljoin

from django.conf import settings

from .http import HarnessHttpError, json_request
from .urls import is_allowed_url
from .types import (
    APP_TOOLS_ONLY_UNSUPPORTED,
    AUTHORIZATION_REQUIRED,
    HOSTED_BACKENDS,
    LIMIT_REACHED,
    LOCAL_BACKEND,
    MODEL_PARKED,
    PROVIDER_ERROR,
    UNAVAILABLE,
    BackendInfo,
    ModelStatus,
    ProviderResult,
    UNKNOWN_BACKEND_LABEL,
    Usage,
    backend_display_name,
    map_harness_failure,
)

HOSTED_UNAVAILABLE_REASON = "Hosted backends stay unavailable until Agent Harness app-tools-only sessions land."
LOCAL_WARM_REFUSED = "The local model can't load right now."
_POLL_INITIAL_DELAY_SECONDS = 0.25
_POLL_MAX_DELAY_SECONDS = 0.6
_DEFAULT_SESSION_TIMEOUT_SECONDS = 600
# A status read that failed in transit: no branch of the poll loop matches it, so it polls again.
_NO_NEWS = {"status": "unknown"}
TOOL_BUDGET_SPENT = "The tool-call limit for this conversation has been reached."


def hosted_sessions_enabled():
    return bool(getattr(settings, "AGENT_HARNESS_HOSTED_SESSIONS", False))


class NotAHarness(HarnessHttpError):
    """The endpoint is unreachable, refused, or did not answer like an Agent Harness."""

    def __init__(self):
        super().__init__(0)


def _url(base_url, path):
    # Every request re-checks the operator allow-list, so a URL saved before it
    # changed (or a later bug) cannot reach another origin.
    url = urljoin(base_url + "/", path)
    if not is_allowed_url(url):
        raise NotAHarness()
    return url


def _is_discovery_document(payload):
    return isinstance(payload, dict) and isinstance(payload.get("api_version"), str) and bool(payload["api_version"])


def _discover_backends(base_url, token):
    # Until the unauthenticated discovery document answers, every failure looks the
    # same to the caller, so connect can't be used to tell open ports from closed ones.
    try:
        # The discovery document is public, so the App token is not sent until it answers.
        root = json_request(_url(base_url, "api/v1"), token=None, headers={})
    except HarnessHttpError:
        raise NotAHarness() from None
    if not _is_discovery_document(root):
        raise NotAHarness()
    return root, json_request(_url(base_url, "api/v1/backends"), token=token)


def discover(base_url, token):
    """The discovery document, backends and projects, for connect. Use list_backends for backends alone."""
    root, backends = _discover_backends(base_url, token)
    projects = []
    try:
        projects = json_request(_url(base_url, "api/v1/projects"), token=token)
    except HarnessHttpError:
        projects = root.get("projects") or []
    return root, backends, projects


def list_backends(base_url, token):
    _root, backends = _discover_backends(base_url, token)
    return [describe_backend(item) for item in _as_list(backends)]


def describe_backend(item):
    name = str(item.get("name") or "")
    policy = item.get("provider_policy") or {}
    policy_allowed = True
    if isinstance(policy, dict) and "allowed" in policy:
        policy_allowed = bool(policy.get("allowed"))
    logged_in = bool(item.get("logged_in", item.get("available", False)))
    harness_available = bool(item.get("available")) and policy_allowed and logged_in
    hosted = name in HOSTED_BACKENDS
    app_tools_only = bool(item.get("app_tools_only"))
    suits_background = harness_available and (not hosted or hosted_sessions_enabled())
    suits_live = harness_available and app_tools_only
    selectable = suits_live or suits_background
    if hosted and harness_available and not selectable:
        status = HOSTED_UNAVAILABLE_REASON
    elif not harness_available:
        status = str(item.get("notice") or "Unavailable")
    else:
        status = str(item.get("notice") or "Available")
    slow = name == LOCAL_BACKEND
    return BackendInfo(
        id=name,
        label=_label(name),
        available=selectable,
        logged_in=logged_in,
        supports_structured=True,
        supports_conversation=True,
        suits_live=suits_live,
        suits_background=suits_background,
        slow_to_start=slow,
        status=status,
        model=str(item.get("model") or ""),
        app_tools_only=app_tools_only,
    )


def default_backends(backends):
    # Chat never defaults to the local model; the member chooses it (#138).
    live = [item for item in backends if item.suits_live and item.id != LOCAL_BACKEND]
    hosted_live = [item for item in live if item.id in HOSTED_BACKENDS]
    local_bg = next((item for item in backends if item.id == LOCAL_BACKEND and item.suits_background), None)
    chat = hosted_live[0].id if hosted_live else (live[0].id if live else "")
    background = local_bg.id if local_bg else next(
        (item.id for item in backends if item.suits_background),
        "",
    )
    return chat, background


def model_status(base_url, token):
    payload = json_request(_url(base_url, "api/v1/models/status"), token=token)
    rows = _as_list(payload)
    try:
        return [
            ModelStatus(
                name=str(item.get("name") or ""),
                state=str(item.get("state") or "unreachable"),
                waking_seconds=int(item.get("waking_seconds") or 0),
            )
            for item in rows
        ]
    except (AttributeError, TypeError, ValueError, OverflowError):
        # Never expose a malformed field through the conversion's exception text.
        raise HarnessHttpError(502) from None


def local_model_ready(statuses):
    local = [item for item in statuses if item.name]
    if not local:
        return False
    return any(item.state == "ready" for item in local)


# Agent Harness reports a model the GPU guard holds back as "paused" (harness/local_inference.py PAUSED).
PARKED_STATE = "paused"


def local_model_parked(statuses):
    """The GPU guard holds the local model back: none is ready and one is paused."""
    local = [item for item in statuses if item.name]
    return any(item.state == PARKED_STATE for item in local) and not local_model_ready(local)


def warm_local_model(base_url, token):
    try:
        json_request(
            _url(base_url, "api/v1/models/warm"),
            token=token,
            method="POST",
            body={},
        )
    except HarnessHttpError as exc:
        if exc.status in {401, 403}:
            return model_status(base_url, token)
        if exc.status == 409:
            raise
        raise
    return model_status(base_url, token)


def run_session(
    base_url,
    token,
    *,
    prompt,
    backend,
    project=None,
    model="",
    tools=None,
    tool_runner=None,
    on_session=None,
    sleep=None,
    monotonic=None,
    tools_only=False,
    context=None,
    end_user="",
    tool_budget=None,
    retry_poll_errors=False,
):
    payload = {
        "prompt": prompt,
        "backend": backend,
        "tools": [_tool_payload(spec) for spec in (tools or ())],
    }
    if tools_only:
        payload["tools_only"] = True
    else:
        payload["project"] = project
    if model:
        payload["model"] = model
    if context:
        payload["context"] = context
    if end_user:
        payload["end_user"] = end_user
    created = json_request(
        _url(base_url, "api/v1/sessions"),
        token=token,
        method="POST",
        body=payload,
    )
    session_id = str(created.get("id") or "")
    if not session_id:
        return _failed(created)
    if on_session is not None:
        on_session(session_id)
    return wait_for_session(
        base_url,
        token,
        session_id,
        created,
        tool_runner=tool_runner,
        sleep=sleep,
        monotonic=monotonic,
        tool_budget=tool_budget,
        retry_poll_errors=retry_poll_errors,
    )


def _login_url(base_url, end_user, backend, suffix=""):
    return _url(base_url, f"api/v1/end-users/{quote(end_user, safe='')}/logins/{quote(backend, safe='')}{suffix}")


def start_end_user_login(base_url, token, end_user, backend):
    return json_request(_login_url(base_url, end_user, backend), token=token, method="POST", body={})


def submit_end_user_code(base_url, token, end_user, backend, attempt_id, code):
    # The pasted code goes straight into this one request; nothing here keeps or logs it.
    return json_request(
        _login_url(base_url, end_user, backend, f"/{quote(attempt_id, safe='')}/code"),
        token=token,
        method="POST",
        body={"code": code},
    )


def end_user_login_state(base_url, token, end_user, backend):
    return json_request(_login_url(base_url, end_user, backend), token=token)


def unlink_end_user_login(base_url, token, end_user, backend):
    return json_request(_login_url(base_url, end_user, backend), token=token, method="DELETE")


def send_session_message(
    base_url,
    token,
    session_id,
    content,
    *,
    tool_runner=None,
    sleep=None,
    monotonic=None,
    tool_budget=None,
    retry_poll_errors=False,
):
    json_request(
        _url(base_url, f"api/v1/sessions/{session_id}/messages"),
        token=token,
        method="POST",
        body={"content": content},
    )
    return wait_for_session(
        base_url,
        token,
        session_id,
        tool_runner=tool_runner,
        sleep=sleep,
        monotonic=monotonic,
        tool_budget=tool_budget,
        retry_poll_errors=retry_poll_errors,
    )


def add_session_context(base_url, token, session_id, context):
    json_request(
        _url(base_url, f"api/v1/sessions/{session_id}/context"),
        token=token,
        method="POST",
        body={"context": context},
    )


def wait_for_session(
    base_url,
    token,
    session_id,
    session=None,
    *,
    tool_runner=None,
    sleep=None,
    monotonic=None,
    tool_budget=None,
    retry_poll_errors=False,
):
    """Poll a session to its end, answering its app tool calls, until the session timeout.

    tool_budget, when given, returns how many more tool calls the caller allows. With
    retry_poll_errors, a transport error or 5xx on a status read is polled again until the
    deadline instead of ending the wait: it says nothing about the session itself (#965).
    """
    sleeper = time.sleep if sleep is None else sleep
    clock = time.monotonic if monotonic is None else monotonic
    timeout = int(getattr(settings, "AGENT_HARNESS_SESSION_TIMEOUT_SECONDS", _DEFAULT_SESSION_TIMEOUT_SECONDS))
    deadline = clock() + timeout
    delay = _POLL_INITIAL_DELAY_SECONDS
    path = f"api/v1/sessions/{session_id}"

    def read_status():
        url = _url(base_url, path)  # Outside the retry: a URL off the allow-list never becomes allowed.
        try:
            return json_request(url, token=token)
        except HarnessHttpError as exc:
            if retry_poll_errors and (exc.status == 0 or exc.status >= 500):
                return _NO_NEWS
            raise

    current = session if session is not None else read_status()
    while True:
        status = str(current.get("status") or "")
        if status in {"done", "failed", "cancelled"}:
            return _result_from_session(current)
        if status == "waiting_app" and tool_runner is not None:
            answered = _answer_tool_calls(
                base_url, token, session_id, tool_runner, deadline=deadline, clock=clock, tool_budget=tool_budget,
            )
            if answered:
                delay = _POLL_INITIAL_DELAY_SECONDS
        if clock() >= deadline:
            return ProviderResult(ok=False, failure_code=UNAVAILABLE, session_id=session_id, session_open=True)
        sleeper(delay)
        delay = min(delay * 2, _POLL_MAX_DELAY_SECONDS)
        current = read_status()


def _answer_tool_calls(base_url, token, session_id, tool_runner, *, deadline=None, clock=None, tool_budget=None):
    """Answer one batch of pending calls. Returns how many were answered.

    The batch stops at the session deadline, and calls beyond the remaining tool
    budget are refused without running, so one oversized batch cannot outlast the
    session or the conversation's tool limit.
    """
    pending = _as_list(
        json_request(
            _url(base_url, f"api/v1/sessions/{session_id}/tool_calls?status=pending"),
            token=token,
        )
    )
    remaining = None if tool_budget is None else max(0, int(tool_budget()))
    answered = 0
    for call in pending:
        if deadline is not None and clock is not None and clock() >= deadline:
            break
        call_id = str(call.get("call_id") or call.get("id") or "")
        if remaining is not None and remaining <= 0:
            output, ok = TOOL_BUDGET_SPENT, False
        else:
            name = str(call.get("name") or "")
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            output, ok = tool_runner(name, args)
            if remaining is not None:
                remaining -= 1
        json_request(
            _url(base_url, f"api/v1/sessions/{session_id}/tool_calls/{call_id}"),
            token=token,
            method="POST",
            body={"output": output, "ok": ok},
        )
        answered += 1
    return answered


def _result_from_session(session):
    session_id = str(session.get("id") or "")
    usage = Usage(
        prompt_tokens=_int_or_none(session.get("prompt_tokens")),
        completion_tokens=_int_or_none(session.get("completion_tokens")),
    )
    notices = _notices_from_session(session)
    if str(session.get("status") or "") == "done":
        return ProviderResult(
            ok=True,
            answer=str(session.get("answer") or ""),
            usage=usage,
            session_id=session_id,
            notices=notices,
        )
    return _failed(session, usage=usage, session_id=session_id, notices=notices)


def _failed(session, usage=None, session_id=None, notices=()):
    failure = session.get("failure") if isinstance(session.get("failure"), dict) else {}
    code = map_harness_failure(failure.get("code"))
    if str(failure.get("code") or "") == APP_TOOLS_ONLY_UNSUPPORTED:
        code = APP_TOOLS_ONLY_UNSUPPORTED
    return ProviderResult(
        ok=False,
        failure_code=code or PROVIDER_ERROR,
        usage=usage or Usage(),
        session_id=session_id or str(session.get("id") or ""),
        notices=notices,
    )


# The error type the harness's inference endpoint sends with a 503 while the GPU guard has
# the model parked (agent-harness harness_modules/endpoint/service.py _acquire_slot, _ensure_model).
PARKED_ERROR_TYPE = "overloaded_error"


def failure_from_http(exc: HarnessHttpError) -> str:
    if exc.status in {401, 403}:
        return AUTHORIZATION_REQUIRED
    if exc.status == 429:
        return LIMIT_REACHED
    payload = exc.payload
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    if exc.status == 503 and PARKED_ERROR_TYPE in (error.get("type"), error.get("code")):  # pyright: ignore[reportOptionalMemberAccess] - error is a dict here, as the lines below
        return MODEL_PARKED
    if error.get("code"):  # pyright: ignore[reportOptionalMemberAccess] - baselined under finance/ai_harness.py.py before the move (#771)
        return map_harness_failure(error.get("code"))  # pyright: ignore[reportOptionalMemberAccess] - baselined under finance/ai_harness.py.py before the move (#771)
    failure = payload.get("failure") if isinstance(payload.get("failure"), dict) else {}
    if failure.get("code"):  # pyright: ignore[reportOptionalMemberAccess] - baselined under finance/ai_harness.py.py before the move (#771)
        return map_harness_failure(failure.get("code"))  # pyright: ignore[reportOptionalMemberAccess] - baselined under finance/ai_harness.py.py before the move (#771)
    if exc.status == 0:
        return UNAVAILABLE
    return PROVIDER_ERROR


def _notices_from_session(session):
    notices = []
    for item in session.get("billing_notices") or ():
        if isinstance(item, str) and item.strip():
            notices.append(item.strip())
        elif isinstance(item, dict) and item.get("message"):
            notices.append(str(item["message"]))
    rate = session.get("rate_limit")
    if isinstance(rate, dict) and rate.get("message"):
        notices.append(str(rate["message"]))
    elif isinstance(rate, str) and rate.strip():
        notices.append(rate.strip())
    return tuple(notices)


def _tool_payload(spec):
    return {
        "name": spec.name,
        "description": spec.description,
        "parameters": spec.parameters,
    }


def _label(name):
    return backend_display_name(name, UNKNOWN_BACKEND_LABEL)


def _as_list(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("backends", "items", "projects", "tool_calls"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
