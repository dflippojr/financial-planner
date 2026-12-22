"""The harness requests behind Settings > AI and connect (#947). Synthetic harness and token only."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse
from tests.fake_harness import start_fake_harness
from tests.test_ai_provider import TOKEN, make_member

from finance.ai.harness import NotAHarness, discover, list_backends
from finance.ai.services import connect_harness, connection_for
from finance.encryption import encrypt_secret
from finance.models import AiProviderConnection

DISCOVERY = ("GET", "/api/v1")
BACKENDS = ("GET", "/api/v1/backends")
PROJECTS = ("GET", "/api/v1/projects")


@pytest.fixture
def harness():
    state, url, server = start_fake_harness()
    try:
        yield state, url
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def stub(settings):
    """An allow-listed endpoint that gives every path one reply and records each request's token."""
    reply = {"status": 200, "body": b"{}", "seen": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            reply["seen"].append((self.path, self.headers.get("Authorization")))
            self.send_response(reply["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply["body"])))
            self.end_headers()
            self.wfile.write(reply["body"])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    host, port = server.server_address
    url = f"http://{host}:{port}"
    settings.AGENT_HARNESS_ALLOWED_ORIGINS = [url]
    try:
        yield reply, url
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.django_db
def test_settings_page_makes_only_the_two_requests_it_uses(harness):
    state, url = harness
    user, person, _household = make_member("owner")
    connect_harness(person, base_url=url, token=TOKEN)
    client = Client()
    client.force_login(user)
    state.requests.clear()

    response = client.get(reverse("settings-ai"))

    assert response.status_code == 200
    assert response.context["ai_error"] == ""
    assert [item.id for item in response.context["ai_backends"]] == ["local", "claude", "codex", "cursor"]
    assert state.requests == [DISCOVERY, BACKENDS]


@pytest.mark.django_db
def test_connect_still_reads_the_project_list(harness, settings):
    state, url = harness
    # The fake's discovery document lists no projects, so this name can only come from api/v1/projects.
    settings.AGENT_HARNESS_PROJECT = "synthetic-ledger"
    state.projects = [{"name": "synthetic-ledger"}]
    _user, person, _household = make_member("owner")

    connect_harness(person, base_url=url, token=TOKEN)

    assert state.requests == [DISCOVERY, BACKENDS, PROJECTS]
    assert connection_for(person).harness_project == "synthetic-ledger"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, b'{"detail": "not found"}'),
        (401, b'{"detail": "unauthorized"}'),
        (403, b"<html>forbidden</html>"),
        (500, b"oops"),
        (200, b'{"service": "something else"}'),
        (200, b'["not", "a", "harness"]'),
        (200, b"<html>router login</html>"),
    ],
)
def test_settings_page_shows_one_message_until_discovery_answers(stub, status, body):
    reply, url = stub
    reply["status"], reply["body"] = status, body
    user, person, _household = make_member("owner")
    AiProviderConnection.objects.create(
        owner=person,
        kind=AiProviderConnection.Kind.AGENT_HARNESS,
        base_url=url,
        encrypted_token=encrypt_secret(TOKEN),
    )
    client = Client()
    client.force_login(user)

    response = client.get(reverse("settings-ai"))

    assert response.status_code == 200
    assert response.context["ai_error"] == "The AI provider list could not be loaded."
    assert reply["seen"] == [("/api/v1", None)]


@pytest.mark.parametrize(
    ("call", "after_discovery"),
    [(list_backends, ["/api/v1/backends"]), (discover, ["/api/v1/backends", "/api/v1/projects"])],
)
def test_the_token_is_sent_only_after_discovery_answers(stub, call, after_discovery):
    reply, url = stub
    reply["body"] = json.dumps({"api_version": "1"}).encode()

    call(url, TOKEN)

    assert reply["seen"] == [("/api/v1", None), *((path, f"Bearer {TOKEN}") for path in after_discovery)]


@pytest.mark.parametrize("call", [list_backends, discover])
def test_the_allowed_origins_are_checked_again_before_the_backends_request(stub, call):
    reply, url = stub
    reply["body"] = json.dumps({"api_version": "1"}).encode()

    # The origin leaves the allow-list between the two requests.
    with patch("finance.ai.harness.is_allowed_url", side_effect=[True, False]) as allowed:
        with pytest.raises(NotAHarness):
            call(url, TOKEN)

    assert [args.args[0] for args in allowed.call_args_list] == [f"{url}/api/v1", f"{url}/api/v1/backends"]
    assert reply["seen"] == [("/api/v1", None)]
