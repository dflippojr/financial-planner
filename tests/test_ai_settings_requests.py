"""The harness requests behind Settings > AI and connect (#947). Synthetic harness and token only."""

import pytest
from django.test import Client
from django.urls import reverse
from tests.fake_harness import start_fake_harness
from tests.test_ai_provider import TOKEN, make_member

from finance.ai.services import connect_harness

DISCOVERY = ("GET", "/api/v1")
BACKENDS = ("GET", "/api/v1/backends")


@pytest.fixture
def harness():
    state, url, server = start_fake_harness()
    try:
        yield state, url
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
