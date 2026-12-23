"""The full chat page ends a turn whose conversation is gone (#951), and local model polling is bounded."""

import pytest
from playwright.sync_api import expect

from finance.ai_services import set_defaults, set_offer_local_chat
from finance.chat_services import delete_conversation, send_message
from tests.browser_support import browser, page_session  # noqa: F401
from tests.test_ai_popover_layout import open_popover, popover_session, stored  # noqa: F401
from tests.test_chat import harness  # noqa: F401
from tests.test_chat_markdown_layout import _member

WAITING = "Working on it. Answers can take a minute."
GONE = "That conversation is no longer available."
STILL_LOADING = "Local model: still loading in the background"
# Keep in step with MAX_STATUS_POLLS in static/js/chat-local.js.
MAX_STATUS_POLLS = 90


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("viewport", "scheme"),
    [((390, 844), "light"), ((1440, 900), "dark")],
    ids=["phone", "desktop"],
)
def test_pending_turn_whose_conversation_is_gone_stops_waiting(
    page_session,  # noqa: F811
    harness,  # noqa: F811
    viewport,
    scheme,
):
    _state, url = harness
    context, page = page_session(viewport, scheme, "/")
    try:
        person = _member(url)
        conversation = send_message(person, "How did spending go?")
        page.goto(page.url.split("?")[0].rstrip("/") + f"/chat/?c={conversation.pk}")
        page.locator("main [data-chat-turn-url] [data-chat-thinking]").wait_for(
            state="visible"
        )
        expect(page.locator("main [data-chat-turn-body]")).to_have_text(WAITING)
        delete_conversation(person, conversation.pk)
        # The next poll answers 404 for the deleted conversation.
        expect(page.locator("main [data-chat-turn-body]")).to_have_text(GONE)
        expect(page.locator("main [data-chat-thinking]")).to_be_hidden()
        expect(page.locator("main article[aria-busy]")).to_have_count(0)
        expect(
            page.get_by_role("link", name="Start a new conversation")
        ).to_be_visible()
    finally:
        context.close()


@pytest.mark.django_db(transaction=True)
def test_local_model_status_polling_stops_after_its_bound(page_session, harness):  # noqa: F811
    state, url = harness
    context, page = page_session((1440, 900), "light", "/")
    try:
        person = _member(url)
        set_defaults(person, chat_backend="local", background_backend="local")
        set_offer_local_chat(person, True)
        state.model_state = "sleeping"  # the fake harness never finishes loading it
        status_requests = []
        page.on(
            "request",
            lambda request: (
                status_requests.append(request.url)
                if "/chat/status/" in request.url
                else None
            ),
        )
        # Fake timers let the test run the page's two-second poll for minutes without waiting.
        page.clock.install()
        page.goto(page.url.split("?")[0].rstrip("/") + "/chat/")
        status = page.locator("#chat-local-status")
        page.locator("textarea[data-chat-warm]").fill("Hi")
        expect(status).to_contain_text("Loading the local model")
        page.clock.run_for(5 * 60 * 1000)
        page.wait_for_timeout(2000)  # let the answers to the polls that fired arrive
        polls = len(status_requests)
        assert 0 < polls <= MAX_STATUS_POLLS, (
            f"{polls} status polls in five minutes; the bound is {MAX_STATUS_POLLS}"
        )
        expect(status).to_have_text(STILL_LOADING)
        expect(page.locator("#chat-local-cancel")).to_be_hidden()
        page.clock.run_for(5 * 60 * 1000)
        page.wait_for_timeout(2000)
        assert len(status_requests) == polls, (
            "status polling continued after it stopped"
        )
    finally:
        context.close()


def test_popover_pending_turn_whose_conversation_is_gone_closes_as_before(
    popover_session,  # noqa: F811
):
    context, page, person = popover_session()
    try:
        page.clock.install()
        open_popover(page)
        page.locator("#ai-popover textarea").fill("Synthetic income question")
        page.locator("#ai-popover-form").get_by_role("button", name="Send").click()
        expect(page.locator("#ai-popover [data-chat-turn-url]")).to_have_count(1)
        delete_conversation(person, stored(page)["conversationId"])
        page.clock.fast_forward(2000)  # the turn's poll now answers 404
        expect(page.locator("#ai-popover")).to_be_hidden()
        expect(page.locator("#ai-popover [data-chat-turn-url]")).to_have_count(0)
        expect(page.locator("[data-pop-status]")).to_have_text(GONE)
        assert stored(page) is None  # unavailable() clears the saved conversation
    finally:
        context.close()
