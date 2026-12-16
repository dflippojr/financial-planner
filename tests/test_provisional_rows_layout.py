"""Provisional file rows on the Transactions list and edit page in a real browser (#923).

Needs Playwright with Chromium and a compiled static/dist/app.css; skipped otherwise.
All data is synthetic.
"""

from datetime import timedelta
from pathlib import Path

import pytest
from django.utils import timezone

from finance.models import Account, ImportBatch, Transaction
from tests.browser_support import CSS, SCREEN_DIR, browser, sync_api  # noqa: F401 - browser is a fixture
from tests.mobile_seed import seed_phone_data
from tests.test_recurring_review import make_transaction

expect = sync_api.expect

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(not CSS.exists(), reason="static/dist/app.css is not built"),
]

SCROLLS_SIDEWAYS = "document.documentElement.scrollWidth > document.documentElement.clientWidth"


def _seed():
    """A plain provisional row, one SimpleFIN overtook, and a gap row to confirm, on the seeded checking account."""
    person = seed_phone_data()
    account = Account.objects.get(name="Synthetic Checking")
    today = timezone.localdate()
    rows = {}
    for name, days_ago, gap in (
        ("Synthetic Provisional Overtaken", 9, False),
        ("Synthetic Provisional Gap Row With A Longer Description", 7, True),
        ("Synthetic Provisional Waiting", 1, False),
    ):
        row = make_transaction(person, account, transaction_date=today - timedelta(days=days_ago),
                               amount_minor=-1234, description=name)
        Transaction.objects.filter(pk=row.pk).update(provisional_day=row.transaction_date, needs_gap_confirmation=gap)
        rows[name] = row
    synced = make_transaction(person, account, transaction_date=today - timedelta(days=3),
                              amount_minor=-500, description="Synthetic SimpleFIN Later")
    ImportBatch.objects.filter(pk=synced.import_batch_id).update(source=ImportBatch.Source.SIMPLEFIN)
    return person, rows


@pytest.fixture
def open_page(live_server, client, browser):  # noqa: F811 - the imported fixture
    person, rows = _seed()
    client.force_login(person.user)
    cookie = client.cookies["sessionid"].value
    contexts = []

    def go(path, width):
        context = browser.new_context(viewport={"width": width, "height": 900})
        contexts.append(context)
        context.add_cookies([{"name": "sessionid", "value": cookie, "url": live_server.url}])
        page = context.new_page()
        page.goto(live_server.url + path)
        page.wait_for_load_state("networkidle")
        return page

    go.rows = rows
    yield go
    for context in contexts:
        context.close()


def _shot(page, name):
    if SCREEN_DIR:
        Path(SCREEN_DIR).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SCREEN_DIR) / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("width", [390, 1280])
def test_the_flagged_filter_lists_the_gap_and_overtaken_rows_with_their_badges(open_page, width):
    page = open_page("/transactions/?provisional=flagged", width)
    _shot(page, f"transactions-provisional-flagged-{width}")

    main = page.locator("main")
    expect(main.get_by_text("Provisional · confirm gap")).to_be_visible()
    expect(main.get_by_text("Provisional · not matched")).to_be_visible()
    expect(main.get_by_text("Synthetic Provisional Waiting")).to_have_count(0)
    assert page.evaluate(SCROLLS_SIDEWAYS) is False


@pytest.mark.parametrize("width", [390, 1280])
def test_a_gap_row_is_confirmed_from_its_edit_page(open_page, width):
    row = open_page.rows["Synthetic Provisional Gap Row With A Longer Description"]
    page = open_page(f"/transactions/{row.pk}/edit/", width)
    _shot(page, f"transaction-edit-gap-{width}")
    expect(page.get_by_text("SimpleFIN covered")).to_be_visible()
    assert page.evaluate(SCROLLS_SIDEWAYS) is False

    page.get_by_role("button", name="Confirm this row").click()
    page.wait_for_load_state("networkidle")

    expect(page.get_by_role("button", name="Confirm this row")).to_have_count(0)
    expect(page.get_by_text("Provisional.", exact=False).first).to_be_visible()
    row.refresh_from_db()
    assert (row.needs_gap_confirmation, row.gap_confirmed_at is not None) == (False, True)
