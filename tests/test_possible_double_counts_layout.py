"""The page of possible double counts at phone and desktop widths in a real browser (#1058).

Needs Playwright with Chromium and a compiled static/dist/app.css (bash scripts/build_css.sh).
All data is synthetic.
"""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.db import transaction
from django.utils import timezone

from finance.models import Account, ImportBatch
from finance.transaction_services import correct_transaction
from tests.browser_support import CSS, SCREEN_DIR, browser, sync_api  # noqa: F401 - browser is a fixture
from tests.mobile_seed import seed_phone_data
from tests.test_recurring_review import make_transaction

expect = sync_api.expect

pytestmark = [pytest.mark.django_db(transaction=True)]

SCROLLS_SIDEWAYS = "document.documentElement.scrollWidth > document.documentElement.clientWidth"
LONG = "Synthetic Grocery With A Much Longer Description Than Fits"


def _seed_pairs(person):
    account = Account.objects.get(name="Synthetic Checking")
    today = timezone.localdate()
    for days_ago, amount_minor, name in ((9, -4321, "Synthetic Cafe"), (4, -123456, LONG)):
        day = today - timedelta(days=days_ago)
        rows = []
        for source in (ImportBatch.Source.SIMPLEFIN, ImportBatch.Source.HUNTINGTON):
            row = make_transaction(person, account, transaction_date=day, amount_minor=amount_minor, description=name)
            ImportBatch.objects.filter(pk=row.import_batch_id).update(source=source)
            rows.append(row)
        with transaction.atomic():
            correct_transaction(person, rows[0], {
                "transaction_date": day - timedelta(days=1), "description": name, "amount": Decimal("-40.00"),
            })


@pytest.mark.parametrize("width", [390, 1280])
def test_the_page_is_reached_from_transactions_and_opens_a_copy(live_server, client, browser, width):  # noqa: F811 - the imported fixture
    assert CSS.exists(), "Build the CSS first: bash scripts/build_css.sh"
    person = seed_phone_data()
    client.force_login(person.user)
    context = browser.new_context(viewport={"width": width, "height": 900})
    try:
        context.add_cookies([
            {"name": "sessionid", "value": client.cookies["sessionid"].value, "url": live_server.url}
        ])
        page = context.new_page()

        def shot(name):
            assert page.evaluate(SCROLLS_SIDEWAYS) is False
            if SCREEN_DIR:
                Path(SCREEN_DIR).mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(Path(SCREEN_DIR) / f"possible-double-counts-{name}-{width}.png"), full_page=True)

        page.goto(live_server.url + "/transactions/")
        page.get_by_role("link", name="Find possible double counts").click()
        expect(page.get_by_text("No possible double counts.")).to_be_visible()
        shot("empty")

        _seed_pairs(person)
        page.reload()
        listed = page.get_by_role("list", name="Possible double counts", exact=True)
        expect(listed.get_by_role("link")).to_have_count(4)
        expect(listed.get_by_text("Both sources sent")).to_have_count(2)
        shot("list")

        listed.get_by_role("link", name=LONG).first.click()
        expect(page.get_by_label("Description")).to_have_value(LONG)
    finally:
        context.close()
