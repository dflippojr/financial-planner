"""Normalized AI provider types. Callers never see raw provider errors."""

from __future__ import annotations

from dataclasses import dataclass, field


UNAVAILABLE = "unavailable"
AUTHORIZATION_REQUIRED = "authorization_required"
LIMIT_REACHED = "limit_reached"
PROVIDER_ERROR = "provider_error"
APP_TOOLS_ONLY_UNSUPPORTED = "app_tools_only_unsupported"
LOGIN_REQUIRED = "end_user_login_required"
# The GPU guard has parked the local model (a game, a media transcode or image
# generation holds the GPU). Retryable: the model comes back when the hold ends (#833).
MODEL_PARKED = "model_parked"

FAILURE_CODES = (
    UNAVAILABLE,
    AUTHORIZATION_REQUIRED,
    LIMIT_REACHED,
    PROVIDER_ERROR,
    APP_TOOLS_ONLY_UNSUPPORTED,
    LOGIN_REQUIRED,
    MODEL_PARKED,
)

HARNESS_FAILURE_MAP = {
    "provider_unavailable": UNAVAILABLE,
    "unavailable": UNAVAILABLE,
    "provider_auth_required": AUTHORIZATION_REQUIRED,
    "authorization_required": AUTHORIZATION_REQUIRED,
    "quota_reached": LIMIT_REACHED,
    "quota_exceeded": LIMIT_REACHED,
    "rate_limited": LIMIT_REACHED,
    "limit_reached": LIMIT_REACHED,
    "provider_error": PROVIDER_ERROR,
    "app_tools_only_unsupported": APP_TOOLS_ONLY_UNSUPPORTED,
    "end_user_login_required": LOGIN_REQUIRED,
    # Agent Harness answers an App's warm request with 409 gpu_held while the guard holds the GPU.
    "gpu_held": MODEL_PARKED,
    "model_parked": MODEL_PARKED,
}

HOSTED_BACKENDS = frozenset({"claude", "codex", "cursor"})
# Backends a member can link their own subscription to, and the API-key kind each one replaces.
PLAN_BACKENDS = ("claude", "codex")
PLAN_REPLACES_API = {"claude": "anthropic_api", "codex": "openai_api"}
LOCAL_BACKEND = "local"
SHARED_LOCAL_CHOICE = "shared_local"
SHARED_LOCAL_REF = "shared_local"
SHARED_CONNECTION_ID_REF = "shared_connection_id"
ANTHROPIC_API = "anthropic_api"
OPENAI_API = "openai_api"
API_KINDS = (ANTHROPIC_API, OPENAI_API)


def map_harness_failure(code) -> str:
    if not code:
        return PROVIDER_ERROR
    return HARNESS_FAILURE_MAP.get(str(code), PROVIDER_ERROR)


PARKED_PREFIX = "The local model is parked by the GPU guard"


def parked_minutes(seconds) -> int | None:
    """Whole minutes, rounded up, for a retry delay in seconds; None when it is unknown."""
    if seconds is None:
        return None
    return max(1, -(-int(seconds) // 60))


def parked_text(seconds=None, *, retry="try again") -> str:
    """The parked-model message. Never carries the harness's own wording."""
    minutes = parked_minutes(seconds)
    if minutes is None:
        return f"{PARKED_PREFIX}; {retry} in a few minutes."
    unit = "minute" if minutes == 1 else "minutes"
    return f"{PARKED_PREFIX}; {retry} in about {minutes} {unit}."


# Shared by harness, monthly review, chat and suggestion-badge labels.
BACKEND_DISPLAY_NAMES = {
    LOCAL_BACKEND: "Local model",
    "claude": "Claude",
    "codex": "Codex",
    "cursor": "Cursor",
}
UNKNOWN_BACKEND_LABEL = "Unknown backend"


def backend_display_name(backend: str | None, empty: str) -> str:
    # Each caller passes its own empty-value fallback; unknown nonempty IDs show verbatim.
    if not backend:
        return empty
    return BACKEND_DISPLAY_NAMES.get(backend, backend)


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


@dataclass(frozen=True)
class ProviderResult:
    ok: bool
    answer: str | None = None
    usage: Usage = field(default_factory=Usage)
    failure_code: str | None = None
    session_id: str | None = None
    # True only when the harness session may still be running (a client-side
    # timeout), so a retry should resume it instead of starting a new one.
    session_open: bool = False
    # True when the harness answered 404 for a session the caller asked to resume or follow up:
    # it no longer has that session, so only a new one can answer (#965).
    session_lost: bool = False
    notices: tuple[str, ...] = ()
    # Seconds the harness asked the caller to wait (its Retry-After), when it sent one.
    retry_after_seconds: int | None = None


@dataclass(frozen=True)
class BackendInfo:
    id: str
    label: str
    available: bool
    logged_in: bool
    supports_structured: bool
    supports_conversation: bool
    suits_live: bool
    suits_background: bool
    slow_to_start: bool
    status: str
    model: str = ""
    app_tools_only: bool = False


@dataclass(frozen=True)
class ModelStatus:
    name: str
    state: str
    waking_seconds: int = 0


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict
    handler: object


@dataclass(frozen=True)
class ToolResult:
    text: str
    ok: bool = True
    figures: tuple[dict, ...] = ()
    account_ids: tuple[int, ...] = ()
    planned_item_ids: tuple[int, ...] = ()
    budget_ids: tuple[int, ...] = ()
    # Savings goals and categorization rules a lookup quoted (#662).
    goal_ids: tuple[int, ...] = ()
    rule_ids: tuple[int, ...] = ()
    # Server-computed chart specs and series (#646); the model never supplies their numbers.
    charts: tuple[dict, ...] = ()
