"""Every POST form refuses a second send while the first is still waiting, in Chromium (#960).

The guard lives in static/js/page-actions.js. tests/test_transaction_add_double_submit.py covers the
same guard on the Add transaction form, which sets its own pending label (#800).
"""

import threading

import pytest
from playwright.sync_api import expect

from finance import planning_views, savings_goal_views
from finance.models import ImportBatch, PlannedItem, SavingsGoal
from tests.browser_support import browser, page_session  # noqa: F401
from tests.helpers import stamp_recent_auth

pytestmark = pytest.mark.django_db(transaction=True)

DESKTOP = (1280, 800)
NAME = "SYNTHETIC DOUBLE CLICK"


class HeldSave:
    """A save that waits for release, as on a slow connection, and counts the saves that finished."""

    def __init__(self, real):
        self.release = threading.Event()
        self.real = real
        self.finished = 0

    def __call__(self, *args, **kwargs):
        self.release.wait(timeout=10)
        try:
            return self.real(*args, **kwargs)
        finally:
            self.finished += 1


def center(target):
    target.scroll_into_view_if_needed()
    box = target.bounding_box()
    assert box is not None
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def record_posts(page):
    posts = []
    page.on("request", lambda request: posts.append(request) if request.method == "POST" else None)
    return posts


ENTRIES = {
    "savings goal": (
        "/planning/goals/", "Add goal", SavingsGoal, savings_goal_views, "save_savings_goal", {"target_amount": "50.00"},
    ),
    "planned item": (
        "/planning/items/", "Add item", PlannedItem, planning_views, "save_planned_item",
        {"amount": "50.00", "start_date": "2027-01-15"},
    ),
}


@pytest.mark.parametrize("entry", ENTRIES)
def test_double_click_saves_one_row(page_session, live_requests_paused, monkeypatch, entry):  # noqa: F811
    path, button, model, views, service, fields = ENTRIES[entry]
    held = HeldSave(getattr(views, service))
    monkeypatch.setattr(views, service, held)
    context, page = page_session(DESKTOP, "light", path)
    try:
        form = page.locator("main form[method=post]").filter(has=page.locator("[name=name]"))
        form.locator("[name=name]").fill(NAME)
        for name, value in fields.items():
            form.locator(f"[name={name}]").fill(value)
        x, y = center(form.get_by_role("button", name=button))
        posts = record_posts(page)
        page.evaluate("() => { window.__beforeSave = true; }")
        # Raw mouse clicks: Playwright's click() would wait for the busy button to become enabled.
        with page.expect_request(lambda request: request.method == "POST"):
            page.mouse.click(x, y)
        page.wait_for_timeout(300)
        page.mouse.click(x, y)
        page.wait_for_timeout(300)  # time for a second POST to leave, if the page sends one
        held.release.set()
        page.wait_for_function("() => !window.__beforeSave", timeout=15000)
        page.wait_for_load_state("networkidle")
        for _ in range(50):  # a second send may still be saving after the page moved on
            if held.finished >= len(posts):
                break
            page.wait_for_timeout(100)
        with live_requests_paused():
            rows = model.objects.filter(name=NAME).count()
        assert (rows, len(posts)) == (1, 1), f"{rows} rows saved from {len(posts)} sends"
    finally:
        held.release.set()
        context.close()


def busy_forms(page):
    return page.locator("form[aria-busy=true]")


def send_and_stay(page):
    """Answer every POST with 204, which leaves the page in place, and record what was sent."""
    posts = []

    def answer(route):
        if route.request.method != "POST":
            route.continue_()
            return
        posts.append(route.request)
        route.fulfill(status=204)

    page.route("**/*", answer)
    return posts


@pytest.mark.parametrize(
    ("path", "menu", "button"),
    [
        ("/settings/data/", None, "Export data"),
        ("/settings/data/delete/", None, "Export data"),
        ("/transactions/", None, "Export CSV"),
        ("/planning/year-end/", "Export", "Spending CSV"),
    ],
)
def test_download_form_can_be_used_again(page_session, client, live_requests_paused, path, menu, button):  # noqa: F811
    context, page = page_session(DESKTOP, "light", path)
    try:
        with live_requests_paused():
            stamp_recent_auth(client)  # exports ask for a recent sign-in
        if menu:
            page.locator("summary").filter(has_text=menu).click()
        target = page.get_by_role("button", name=button)
        for _ in range(2):
            with page.expect_download(timeout=10000) as download:
                target.click()
            assert download.value.failure() is None
            expect(target).to_have_text(button)
            expect(busy_forms(page)).to_have_count(0)
    finally:
        context.close()


def test_confirm_runs_before_the_guard_and_cancel_leaves_the_form_usable(page_session, live_requests_paused):  # noqa: F811
    context, page = page_session(DESKTOP, "light", "/imports/")
    try:
        with live_requests_paused():
            assert ImportBatch.objects.exists()
        undo = page.get_by_role("button", name="Undo this import").first
        posts = send_and_stay(page)
        busy_at_dialog = []
        answers = ["dismiss", "accept"]

        def on_dialog(dialog):
            busy_at_dialog.append(len(posts))
            getattr(dialog, answers.pop(0))()

        page.on("dialog", on_dialog)
        undo.click()
        expect(busy_forms(page)).to_have_count(0)
        expect(undo).to_have_text("Undo this import")
        assert (posts, busy_at_dialog) == ([], [0])

        x, y = center(undo)
        page.mouse.click(x, y)
        expect(busy_forms(page)).to_have_count(1)
        # The send is on its way: a second click neither asks again nor posts again.
        busy_forms(page).evaluate("form => form.requestSubmit()")
        page.wait_for_timeout(300)
        assert len(posts) == 1
        assert busy_at_dialog == [0, 0]
    finally:
        context.close()


def test_page_restored_from_history_resets_a_form_without_its_own_label(page_session):  # noqa: F811
    context, page = page_session(DESKTOP, "light", "/planning/goals/")
    try:
        posts = send_and_stay(page)
        sign_out = page.locator("form[action='/sign-out/'] button")
        before = sign_out.inner_html()
        assert "<svg" in before
        for sends in (1, 2):
            sign_out.evaluate("button => button.click()")
            expect(busy_forms(page)).to_have_count(1)
            expect(sign_out).to_have_text("Working…")
            expect(sign_out).to_have_attribute("aria-disabled", "true")
            # What the browser fires when it shows the page from its back/forward cache.
            page.evaluate("() => window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
            expect(busy_forms(page)).to_have_count(0)
            assert sign_out.inner_html() == before
            assert sign_out.get_attribute("aria-disabled") is None
            assert len(posts) == sends
    finally:
        context.close()


def test_dialog_submits_stay_usable(page_session):  # noqa: F811
    context, page = page_session(DESKTOP, "light", "/planning/budgets/")
    try:
        posts = send_and_stay(page)
        dialog = page.locator("#add-budget-dialog")
        opener = page.locator("[data-open-dialog=add-budget-dialog]").first
        for _ in range(2):
            opener.click()
            # A submit button with formmethod=dialog inside the POST form.
            dialog.get_by_role("button", name="Cancel").click()
            expect(dialog).not_to_be_visible()
            expect(busy_forms(page)).to_have_count(0)
            opener.click()
            dialog.locator("form[method=dialog]").evaluate("form => form.requestSubmit()")
            expect(dialog).not_to_be_visible()
            expect(busy_forms(page)).to_have_count(0)
        assert posts == []
    finally:
        context.close()


def test_form_sent_by_script_is_left_alone(page_session):  # noqa: F811
    context, page = page_session(DESKTOP, "light", "/spending/")
    try:
        held = []
        page.route("**/notices/investment/dismiss/**", lambda route: held.append(route))
        dismiss = page.get_by_role("button", name="Dismiss the investment activity notice")
        before = dismiss.inner_html()
        dismiss.click()
        page.wait_for_timeout(300)
        # notice-dismiss.js sends this POST form with fetch and keeps its own state.
        assert len(held) == 1
        expect(busy_forms(page)).to_have_count(0)
        assert dismiss.inner_html() == before
        held[0].continue_()
        expect(page.locator("[data-investment-notice]")).to_have_count(0)
    finally:
        context.close()
