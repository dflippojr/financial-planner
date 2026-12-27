"""The question about days an earlier SimpleFIN id already supplied, in Chromium, desktop and phone (#837).

fetch_accounts is a synthetic feed, so nothing leaves the test.
"""

from datetime import date

import pytest
from playwright.sync_api import expect

from finance.models import Account, AccountLink, Person, Transaction
from finance.simplefin_services import save_account_links, sync_connection
from tests.a11y import assert_accessible
from tests.browser_support import CSS, browser, page_session  # noqa: F401
from tests.test_simplefin import account_payload, connect_owner, posted_txn

pytestmark = pytest.mark.django_db(transaction=True)

VIEWPORTS = {"desktop": (1440, 900), "phone": (375, 667)}


def _reconnected(person, monkeypatch):
    """An account with two rows of an unlinked id; SimpleFIN now lists the same account under a new one."""
    account = Account.objects.create(name="Synthetic Back Checking", account_type=Account.Type.CHECKING, owner=person)
    history = [posted_txn(txn_id=f"sf-ui-{day}", day=day, amount="-5.00") for day in (10, 12)]
    connection = connect_owner(person, monkeypatch, account_payload(transactions=history))
    choice = {"simplefin_account_id": "CON-1:sf-checking", "account_id": account.pk, "cutover_date": date(2026, 3, 1)}
    save_account_links(person, connection.pk, [{**choice, "action": "link"}])
    sync_connection(person, connection.pk, ignore_rate_limit=True)
    again = account_payload(account_id="sf-new", transactions=[
        *({**row, "id": f"new-{row['id']}"} for row in history), posted_txn(txn_id="new-later", day=15, amount="-7.00"),
    ])
    monkeypatch.setattr("finance.simplefin_services.fetch_accounts", lambda *args, **kwargs: again)
    sync_connection(person, connection.pk, ignore_rate_limit=True)
    save_account_links(person, connection.pk, [{**choice, "action": "ignore"}])
    type(connection).objects.update(last_sync_at=None)
    return account


@pytest.mark.parametrize("viewport", VIEWPORTS)
@pytest.mark.parametrize(("answer", "cutover"), [
    ("Start after them", date(2026, 3, 13)), ("Read them again", date(2026, 3, 1)),
])
def test_the_overlap_is_shown_and_answered(page_session, monkeypatch, viewport, answer, cutover):  # noqa: F811 - pytest fixture
    account = _reconnected(Person.objects.get(user__username="synthetic_alex"), monkeypatch)
    context, page = page_session(VIEWPORTS[viewport], "light", "/settings/connections/")
    try:
        page.get_by_label("Action for Synthetic Checking").select_option("link")
        page.get_by_label("Existing account for Synthetic Checking").select_option(str(account.pk))
        page.get_by_label("Cut-over date for Synthetic Checking").fill("2026-03-01")
        page.get_by_role("button", name="Save links").click()

        question = page.get_by_role("region", name="These days were already imported")
        expect(question).to_contain_text("Synthetic Back Checking already has 2 transactions from 2026-03-10 to 2026-03-12.")
        expect(question).to_contain_text("start on 2026-03-13")
        assert not AccountLink.objects.exists()
        if CSS.exists():  # Width needs the stylesheet; CI always builds it before these tests.
            assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")
        assert_accessible(page.content())

        question.get_by_role("button", name=answer).click()
        expect(page.get_by_text("Account links saved and synced.")).to_be_visible()
        expect(page.get_by_text(f"transactions dated {cutover} or later come from this SimpleFIN link")).to_be_visible()
        amounts = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE)
        assert sorted(amounts.values_list("amount_minor", flat=True)) == [-700, -500, -500]
        assert AccountLink.objects.get().cutover_date == cutover
    finally:
        context.close()
