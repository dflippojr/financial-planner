"""The days an undo leaves uncounted, on both import pages in Chromium, desktop and phone.

fetch_accounts is a synthetic feed, so nothing leaves the test.
"""

from datetime import timedelta

import pytest
from django.utils import timezone
from playwright.sync_api import expect

from finance.models import Account, Person
from finance.simplefin_services import save_account_links, sync_connection
from tests.a11y import assert_accessible
from tests.browser_support import CSS, browser, page_session  # noqa: F401
from tests.properties import harness as ledger
from tests.test_simplefin import account_payload, connect_owner
from tests.test_simplefin_relink import huntington, txn

pytestmark = pytest.mark.django_db(transaction=True)

VIEWPORTS = {"desktop": (1440, 900), "phone": (375, 667)}


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_both_import_pages_name_the_days_and_the_result_repeats_them(page_session, monkeypatch, viewport):  # noqa: F811 - pytest fixture
    person = Person.objects.get(user__username="synthetic_alex")
    account = Account.objects.create(name="Synthetic Undo Checking", account_type=Account.Type.CHECKING, owner=person)
    days = [timezone.localdate() - timedelta(days=back) for back in range(16, 4, -1)]
    feed = [txn(f"sf-{day}", day) for day in days]
    connection = connect_owner(person, monkeypatch, account_payload(transactions=feed))
    save_account_links(person, connection.pk, [{
        "simplefin_account_id": "CON-1:sf-checking", "action": "link", "account_id": account.pk,
        "cutover_date": days[0],
    }])
    ledger.import_file(person, account, huntington(*[(day, "-10.00", "SHOP") for day in days]), profile="huntington")
    sync_connection(person, connection.pk, ignore_rate_limit=True)

    context, page = page_session(VIEWPORTS[viewport], "light", "/imports/")
    try:
        before = page.get_by_text("Undoing this import stops 12 rows dated")
        for path in ("/imports/", f"/accounts/{account.pk}/imports/preview/"):
            page.goto(page.url.split("/imports/")[0].split("/accounts/")[0] + path)
            expect(before).to_be_visible()
            expect(before).to_contain_text(f"{days[9]} and 2 more days from the Huntington Bank import")
            if CSS.exists():  # Width needs the stylesheet; CI always builds it before these tests.
                assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")
            assert_accessible(page.content())

        page.on("dialog", lambda dialog: dialog.accept())
        page.get_by_role("listitem").filter(has=before).get_by_role("button", name="Undo this import").click()
        after = page.get_by_role("alert").filter(has_text="12 rows dated")
        expect(after).to_contain_text("no longer count: the undone import had replaced them.")
        expect(after).to_contain_text("The next SimpleFIN sync brings them back.")
        if CSS.exists():
            assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")
    finally:
        context.close()
