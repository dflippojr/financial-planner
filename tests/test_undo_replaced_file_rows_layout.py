"""The days an undo leaves uncounted, on both import pages in Chromium, desktop and phone.

fetch_accounts is a synthetic feed, so nothing leaves the test.
"""

import os
from datetime import timedelta

import pytest
from django.utils import timezone
from playwright.sync_api import expect

from finance.manual_entry_services import add_manual_transaction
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


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_the_rows_to_add_by_hand_are_listed_and_lead_to_the_form(page_session, monkeypatch, viewport):  # noqa: F811 - pytest fixture
    """A hand entry has the day and amount of another row of the file, and the account is unlinked."""
    person = Person.objects.get(user__username="synthetic_alex")
    account = Account.objects.create(name="Synthetic Undo Checking", account_type=Account.Type.CHECKING, owner=person)
    first, second = (timezone.localdate() - timedelta(days=back) for back in (6, 5))
    connection = connect_owner(person, monkeypatch, account_payload(transactions=[txn("a", first)]))
    save_account_links(person, connection.pk, [{
        "simplefin_account_id": "CON-1:sf-checking", "action": "link", "account_id": account.pk, "cutover_date": first,
    }])
    words = "SYNTHETIC " + "LONGNAME" * 9
    ledger.import_file(person, account, huntington((first, "-10.00", "SHOP"), (second, "-1234.50", words)),
                       profile="huntington")
    sync_connection(person, connection.pk, ignore_rate_limit=True)
    account.import_batches.filter(source="simplefin").update(date_range_end=first)
    add_manual_transaction(person, account.pk, transaction_date=first, amount_minor=-1000, description="Cash")
    both_days = account_payload(transactions=[txn("a", first), txn("b", second, "-1234.50")])
    monkeypatch.setattr("finance.simplefin_services.fetch_accounts", lambda *args, **kwargs: both_days)
    sync_connection(person, connection.pk, ignore_rate_limit=True)
    account.simplefin_link.delete()

    context, page = page_session(VIEWPORTS[viewport], "light", f"/accounts/{account.pk}/imports/preview/")
    try:
        before = page.get_by_text(f"Undoing this import stops 1 row dated {second}")
        expect(before).to_contain_text("Do not import that file again")
        page.on("dialog", lambda dialog: dialog.accept())
        page.get_by_role("listitem").filter(has=before).get_by_role("button", name="Undo this import").click()
        rows = page.get_by_role("region", name="Rows to add by hand")
        expect(rows).to_contain_text(f"{second}, {words} - Purchase, 1234.50 out")
        if CSS.exists():
            assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")
        assert_accessible(page.content())
        with context.expect_page() as opened:
            rows.get_by_role("link", name="Add transaction").click()
        expect(opened.value.get_by_role("heading", name="Add transaction")).to_be_visible()
        expect(rows).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_the_preview_after_unlinking_says_which_rows_are_left_out_and_why(page_session, monkeypatch, viewport):  # noqa: F811 - pytest fixture
    person = Person.objects.get(user__username="synthetic_alex")
    account = Account.objects.create(name="Synthetic Undo Checking", account_type=Account.Type.CHECKING, owner=person)
    day = timezone.localdate() - timedelta(days=5)
    connection = connect_owner(person, monkeypatch, account_payload(transactions=[txn("a", day)]))
    save_account_links(person, connection.pk, [{
        "simplefin_account_id": "CON-1:sf-checking", "action": "link", "account_id": account.pk, "cutover_date": day,
    }])
    sync_connection(person, connection.pk, ignore_rate_limit=True)
    account.simplefin_link.delete()

    context, page = page_session(VIEWPORTS[viewport], "light", "/imports/")
    try:
        page.locator("[name=account_id]").select_option(str(account.pk))
        page.locator("[name=import_profile]").select_option("huntington")
        page.locator("[name=csv_file]").set_input_files({
            "name": "activity.csv", "mimeType": "text/csv",
            "buffer": huntington((day, "-10.00", "GROCER"), (day, "-20.00", "SYNTHETIC BAKERY")),
        })
        page.locator("form", has=page.locator("[name=csv_file]")).locator("button[type=submit]").first.click()
        page.get_by_role("button", name="Preview rows").click()
        expect(page.get_by_text("No SimpleFIN link supplies this account's transactions now.")).to_be_visible()
        left_out = page.get_by_role("row").filter(has_text="GROCER")
        expect(left_out).to_contain_text("SimpleFIN already supplied a transaction of this day and amount")
        expect(page.get_by_role("row").filter(has_text="BAKERY")).not_to_contain_text("SimpleFIN")
        if CSS.exists():
            assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")
        assert_accessible(page.content())
        if os.environ.get("SHOT"):
            page.screenshot(path=f"{os.environ['SHOT']}/preview-{viewport}.png", full_page=True)
    finally:
        context.close()
