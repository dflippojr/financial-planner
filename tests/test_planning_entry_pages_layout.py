"""Goal plan, set-asides, fund, goal import, transaction add and edit, and account balances at phone
and desktop widths in a real browser (issue #858).

Each page opens at 390px and 1280px on synthetic seed data. The checks are the same on every page:
the main heading is visible, the document does not scroll sideways, and the page's primary form or
table is visible. Uses the shared browser fixture in browser_support.py.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from finance.models import Account, BalanceSnapshot, SavingsGoal, Transaction
from tests.browser_support import browser, check_each_page, sync_api, visit  # noqa: F401 - browser is a fixture
from tests.mobile_seed import seed_phone_data

expect = sync_api.expect

pytestmark = pytest.mark.django_db(transaction=True)

SCROLLS_JS = "() => document.documentElement.scrollWidth > document.documentElement.clientWidth"
WIDTHS = (390, 1280)


def _seed():
    """The phone seed plus a balance and two goals, one of them a dated sinking fund in checking."""
    person = seed_phone_data()
    account = Account.objects.get(name="Synthetic Checking")
    today = timezone.localdate()
    BalanceSnapshot.objects.create(
        account=account,
        snapshot_date=today.replace(day=1),
        amount_minor=480_000,
        currency="USD",
        source=BalanceSnapshot.Source.MANUAL,
    )
    SavingsGoal.objects.create(owner=person, name="Synthetic laptop", target_amount_minor=150_000, priority=1)
    fund = SavingsGoal.objects.create(
        owner=person,
        name="Synthetic car insurance with a long descriptive fund name",
        target_amount_minor=120_000,
        target_date=today + timedelta(days=200),
        linked_account=account,
        share_of_account=True,
        priority=2,
    )
    transaction = Transaction.objects.filter(account=account).order_by("pk").first()
    # name: (path, heading text, selector for the primary form or table)
    return person, {
        "goal plan": ("/planning/goals/plan/", "Funding plan", "main table"),
        "set-asides": (
            "/planning/goals/set-asides/",
            "Monthly set-asides",
            "section[aria-labelledby=pending-heading] form",
        ),
        "fund": (f"/planning/goals/{fund.pk}/fund/", f"{fund.name} fund", "aside[aria-label='Move money'] form"),
        "goal import": ("/planning/goals/import/", "Import a wishlist", "main form[enctype='multipart/form-data']"),
        "transaction add": ("/transactions/add/", "Add transaction", "main form[data-pending-label]"),
        "transaction edit": (
            f"/transactions/{transaction.pk}/edit/",
            "Correct transaction",
            "main form[method=post][data-unsaved-section=Correction]",
        ),
        "account balances": (f"/accounts/{account.pk}/balances/", "Record balance", "main table"),
    }


@pytest.fixture
def seeded(live_server, client, browser):  # noqa: F811 - the imported fixture, taken as a parameter
    person, pages = _seed()
    client.force_login(person.user)
    cookie = client.cookies["sessionid"].value
    contexts = []

    def open_context(width):
        context = browser.new_context(viewport={"width": width, "height": 900})
        contexts.append(context)
        context.add_cookies([{"name": "sessionid", "value": cookie, "url": live_server.url}])
        return context.new_page()

    yield live_server.url, pages, open_context
    for context in contexts:
        context.close()


@pytest.mark.parametrize("width", WIDTHS)
def test_heading_and_primary_content_show_without_sideways_scroll(seeded, width):
    base_url, pages, open_context = seeded
    page = open_context(width)

    def check(name, path):
        _, heading, selector = pages[name]
        visit(page, base_url, path, wait_until="load")
        expect(page.get_by_role("heading", level=1, name=heading, exact=True)).to_be_visible()
        assert not page.evaluate(SCROLLS_JS), f"scrolls sideways at {width}px"
        expect(page.locator(selector).first).to_be_visible()

    check_each_page([(name, path) for name, (path, _, _) in pages.items()], check)
