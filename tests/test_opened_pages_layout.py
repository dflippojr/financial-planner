"""The question about a newer value, and the Back button, in Chromium. Synthetic data only.

Set MOBILE_SHOTS_DIR to save a screenshot of each question.
"""

import re
from datetime import date
from pathlib import Path

import pytest
from django.urls import reverse

from finance.models import Account, SavingsGoal, Transaction
from finance.opened_pages import WORDS
from tests.browser_support import SCREEN_DIR, browser, page_session, sync_api  # noqa: F401 - fixtures
from tests.test_planning_entry_pages_layout import SCROLLS_JS

expect = sync_api.expect
pytestmark = pytest.mark.django_db(transaction=True)

SAVED = re.compile(r"/planning/goals/(#.*)?$")  # The browser keeps the anchor of a followed link.
SIZES = pytest.mark.parametrize("size", [(390, 844), (1280, 900)], ids=["phone", "desktop"])


def _goal():
    account = Account.objects.get(name="Synthetic Checking")
    return SavingsGoal.objects.create(
        owner=account.owner, name="Synthetic trip", target_amount_minor=100_000, target_date=date(2090, 4, 30),
        manual_amount_minor=20_000, manual_amount_date=date(2026, 11, 1),
    )


def _shot(page, name, size):
    if SCREEN_DIR:
        Path(SCREEN_DIR).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SCREEN_DIR) / f"{name}-{size[0]}.png"), full_page=True)


@SIZES
def test_the_question_fits_and_is_answered(page_session, live_requests_paused, size):  # noqa: F811
    with live_requests_paused():
        goal = _goal()
    context, page = page_session(size, "light", reverse("savings-goal-edit", args=[goal.pk]))
    with live_requests_paused():
        SavingsGoal.objects.filter(pk=goal.pk).update(
            target_amount_minor=250_000, manual_amount_minor=35_000, manual_amount_date=date(2026, 12, 1))
    page.locator("[name=name]").fill("Synthetic trip to the coast")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_text(WORDS.title)).to_be_in_viewport()
    assert not page.evaluate(SCROLLS_JS)
    _shot(page, "question-goal", size)
    page.locator("[data-changed]").get_by_role("link", name="Target amount").click()
    question = page.get_by_role("group", name="Target amount")
    expect(question).to_be_in_viewport()
    for choice in question.locator("label").all():
        box = choice.bounding_box()
        assert box is not None and box["height"] >= 44
    question.get_by_text(WORDS.keep_one).click()
    page.get_by_role("group", name="Manual current amount").get_by_text(WORDS.replace_all).click()
    page.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_url(SAVED)
    with live_requests_paused():
        goal.refresh_from_db()
    assert (goal.name, goal.target_amount_minor, goal.manual_amount_minor, goal.manual_amount_date) == (
        "Synthetic trip to the coast", 250_000, 20_000, date(2026, 11, 1))
    context.close()


@SIZES
def test_the_question_on_the_transaction_page_is_seen_first(page_session, live_requests_paused, size):  # noqa: F811
    with live_requests_paused():
        row = Transaction.objects.filter(account__name="Synthetic Checking").order_by("pk").first()
    context, page = page_session(size, "light", reverse("transaction-edit", args=[row.pk]))
    with live_requests_paused():
        Transaction.objects.filter(pk=row.pk).update(amount_minor=-7_777)
    page.locator("[name=description]").fill("Synthetic corrected text")
    page.get_by_role("button", name="Save correction").click()
    expect(page.get_by_text(WORDS.title)).to_be_in_viewport()
    assert not page.evaluate(SCROLLS_JS)
    _shot(page, "question-transaction", size)
    page.locator("[data-changed]").get_by_role("link", name="Amount").click()
    question = page.get_by_role("group", name="Amount")
    expect(question).to_be_in_viewport()
    expect(question.get_by_text("-$77.77")).to_be_visible()
    context.close()


def test_back_never_brings_old_typing_under_a_new_mark(page_session, live_requests_paused):  # noqa: F811
    """After Back the page shows what is stored, or it still has its old mark and asks."""
    with live_requests_paused():
        goal = _goal()
    context, page = page_session((1280, 900), "light", reverse("savings-goal-edit", args=[goal.pk]))
    page.locator("[name=target_amount]").fill("1200")
    page.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_url(SAVED)
    with live_requests_paused():
        SavingsGoal.objects.filter(pk=goal.pk).update(target_amount_minor=250_000)
    page.go_back()
    page.wait_for_load_state("networkidle")
    page.locator("[name=name]").fill("Synthetic renamed")
    page.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_load_state("networkidle")
    with live_requests_paused():
        goal.refresh_from_db()
    assert goal.target_amount_minor == 250_000, "the page put back what was typed before"
    context.close()
