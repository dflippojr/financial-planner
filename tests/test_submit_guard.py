"""Every POST form refuses a second send while the first is still waiting, in Chromium (#960).

The guard lives in static/js/page-actions.js. tests/test_transaction_add_double_submit.py covers the
same guard on the Add transaction form, which sets its own pending label (#800).
"""

import threading

import pytest

from finance import planning_views, savings_goal_views
from finance.models import PlannedItem, SavingsGoal
from tests.browser_support import browser, page_session  # noqa: F401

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
