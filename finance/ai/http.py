"""JSON HTTP client that never logs credentials or raw provider bodies."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: they would carry the App token past the URL allowlist."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
# Larger than any harness or provider reply; a bigger body is refused, not buffered.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


# A Retry-After longer than this is treated as this long, so a bad header can't park a job for days.
MAX_RETRY_AFTER_SECONDS = 6 * 60 * 60


class HarnessHttpError(Exception):
    def __init__(self, status, payload=None, retry_after=None):
        self.status = status
        self.payload = payload if isinstance(payload, dict) else {}
        # Whole seconds from the response's Retry-After header, or None.
        self.retry_after = retry_after
        super().__init__("The AI provider could not be reached.")


def parse_retry_after(value):
    """Delay-seconds from a Retry-After header, clamped; None for a date, junk or nothing."""
    text = str(value or "").strip()
    if not text.isascii() or not text.isdigit():
        return None
    text = text.lstrip("0") or "0"
    if len(text) > 9:  # longer than the cap anyway; int() of a huge digit string raises
        return MAX_RETRY_AFTER_SECONDS
    return min(int(text), MAX_RETRY_AFTER_SECONDS)


def json_request(url, *, token, method="GET", body=None, timeout=30, headers=None):
    """Send one JSON request. `headers` replaces the bearer header (for x-api-key providers)."""
    headers = {"Accept": "application/json", **(headers if headers is not None else {"Authorization": f"Bearer {token}"})}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        # Callers pass operator-configured or allow-listed URLs (ai_api._base, ai_harness._url).
        request = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
        with _OPENER.open(request, timeout=timeout) as response:
            raw = _read_capped(response)
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = _read_error_payload(exc)
        retry_after = parse_retry_after(exc.headers.get("Retry-After") if exc.headers is not None else None)
        raise HarnessHttpError(exc.code, payload, retry_after) from None
    except (http.client.HTTPException, OSError, ValueError, OverflowError):
        # OSError covers URLError and timeouts. ValueError covers bad JSON and a URL
        # or header http.client refuses; its message can quote the Authorization
        # header, so it is never chained.
        raise HarnessHttpError(0, {}) from None


def _read_capped(response):
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("response body too large")
    return raw


def _read_error_payload(exc):
    try:
        raw = _read_capped(exc)
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}
