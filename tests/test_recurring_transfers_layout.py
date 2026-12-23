"""Recurring and Transfers at desktop and phone widths in a real browser (issue #335, Desktop 9).

Needs Playwright with Chromium and a compiled static/dist/app.css; skipped otherwise.
"""

from datetime import timedelta
from pathlib import Path

import pytest
from django.template.defaultfilters import date as date_filter
from django.utils import timezone

from finance.models import Account, RecurringSeries, TransferPair
from finance.recurring_review import next_charge
from finance.templatetags.ui import amount_text
from tests.browser_support import CSS, SCREEN_DIR, browser, sync_api  # noqa: F401 - browser is a fixture
from tests.mobile_seed import seed_phone_data
from tests.test_recurring_review import add_member, make_account, make_series, make_transaction

expect = sync_api.expect

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(not CSS.exists(), reason="static/dist/app.css is not built"),
]

LAYOUT_JS = """() => {
  const box = (el) => { const r = el.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; };
  const side = document.querySelector('main .page-side');
  const columns = document.querySelector('main .page-columns');
  return {
    scroll: document.documentElement.scrollWidth > document.documentElement.clientWidth,
    main: box(columns.querySelector(':scope > :not(.page-side)')),
    side: box(side),
    emptyTables: [...document.querySelectorAll('main table')].filter((table) => !table.querySelector('tbody tr')).length,
  };
}"""


def _seed_review_data():
    person = seed_phone_data()
    account = Account.objects.get(name="Synthetic Checking")
    today = timezone.localdate()
    for name, cadence, minor in (
        ("Synthetic Streaming Service", RecurringSeries.Cadence.MONTHLY, -1799),
        ("Synthetic Car Insurance With A Long Name", RecurringSeries.Cadence.QUARTERLY, -64000),
    ):
        series = make_series(person, name=name, cadence=cadence, typical_minor=minor)
        for months_ago in (1, 2):
            add_member(
                series,
                make_transaction(
                    person,
                    account,
                    transaction_date=today - timedelta(days=30 * months_ago),
                    amount_minor=minor,
                    description=f"{name} {months_ago}",
                ),
            )
    savings = make_account(person, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    out_leg = make_transaction(person, account, transaction_date=today, amount_minor=-25000, description="Synthetic out")
    in_leg = make_transaction(person, savings, transaction_date=today, amount_minor=25000, description="Synthetic in")
    TransferPair.objects.create(
        leg_a=out_leg,
        leg_b=in_leg,
        status=TransferPair.Status.SUGGESTED,
        kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.LOW,
        reasons=["same amount", "same day"],
    )
    return person


@pytest.fixture
def open_page(live_server, client, browser):
    person = _seed_review_data()
    client.force_login(person.user)
    cookie = client.cookies["sessionid"].value
    contexts = []

    def go(path, width, scheme="light"):
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        contexts.append(context)
        context.add_cookies([{"name": "sessionid", "value": cookie, "url": live_server.url}])
        page = context.new_page()
        page.goto(live_server.url + path)
        page.wait_for_load_state("networkidle")
        return page

    yield go
    for context in contexts:
        context.close()


# The main column is narrowest at 1280 (about 610 px beside the 340 px side column, against 750 px at
# 1024 and 1440), so 1280 stands for the xl layout and 1440 is dropped: no breakpoint sits between them.
@pytest.mark.parametrize("path", ["/recurring/", "/transfers/"])
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_side_column_beside_lists_from_xl_and_no_sideways_scroll(open_page, path, width):
    page = open_page(path, width)
    if SCREEN_DIR:
        Path(SCREEN_DIR).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SCREEN_DIR) / f"{path.strip('/')}-{width}.png"), full_page=True)
    layout = page.evaluate(LAYOUT_JS)
    assert not layout["scroll"], layout
    assert layout["emptyTables"] == 0
    main_left, main_top, main_width, _ = layout["main"]
    side_left, side_top, side_width, _ = layout["side"]
    if width >= 1280:
        assert side_width == 340
        assert side_left >= main_left + main_width
        assert abs(side_top - main_top) <= 1
    else:
        assert abs(side_left - main_left) <= 1


def test_recurring_row_menu_reaches_charges_and_grouping(open_page):
    page = open_page("/recurring/", 1440)
    # Detection may rename a seeded series ("... 2"), so match on the prefix.
    name = "Synthetic Streaming Service"
    charges = page.locator("tr[id$='-charges']").filter(has_text=f"Charges in {name}")
    expect(charges).to_be_hidden()
    toggle = page.locator(f"summary[aria-label^='Actions for {name}']")
    toggle.click()
    menu = toggle.locator("xpath=..")
    expect(menu.get_by_role("button", name="Mark cancelled")).to_be_visible()
    menu.get_by_role("link", name="Show charges and reasons").click()
    expect(charges).to_be_visible()
    expect(charges.get_by_role("button", name="Remove from series").first).to_be_visible()

    if not menu.evaluate("el => el.open"):
        toggle.click()
    menu.get_by_role("link", name="Merge into another series…").click()
    page.wait_for_load_state("networkidle")
    expect(page.locator("select[name=target_id]")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth") is False


def test_transfer_suggestion_shows_both_legs_and_its_actions(open_page):
    page = open_page("/transfers/", 1440)
    row = page.locator("main tbody tr").filter(has_text="Synthetic Checking")
    expect(row).to_contain_text("Synthetic Savings")
    expect(row).to_contain_text("same amount; same day")
    expect(row.get_by_role("button", name="Confirm")).to_be_visible()
    expect(row.get_by_role("button", name="Not a transfer")).to_be_visible()
    expect(page.get_by_text("No automatic or confirmed exclusions.")).to_be_visible()


@pytest.mark.parametrize("state", ["confirmed", "suggested", "cancelled"])
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_unbroken_recurring_name_keeps_amounts_and_actions_in_view(open_page, state, width):
    page = open_page("/recurring/", width)
    series = RecurringSeries.objects.filter(display_name__startswith="Synthetic Streaming Service").get()
    name = "X" * 200
    series.display_name = name
    series.status = RecurringSeries.Status.SUGGESTED if state == "suggested" else RecurringSeries.Status.CONFIRMED
    series.cancelled_at = timezone.now() if state == "cancelled" else None
    series.save(update_fields=["display_name", "status", "cancelled_at"])
    # The transactions are unchanged, so detection preserves this valid stored name.
    page.reload()
    row = page.locator("main tbody tr").filter(has=page.get_by_text(name, exact=True)).first
    expect(row).to_be_visible()
    assert not page.evaluate(LAYOUT_JS)["scroll"]
    actions = row.locator("summary")
    expect(actions).to_be_visible()
    box = actions.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    if state == "confirmed":
        expect(row).to_contain_text("\N{MINUS SIGN}$17.99")
        actions.click()
        row.get_by_role("link", name="Show charges and reasons").click()
        expect(page.get_by_role("heading", name=f"Charges in {name}")).to_be_visible()
        assert not page.evaluate(LAYOUT_JS)["scroll"]


@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_unbroken_transfer_account_names_keep_actions_in_view(open_page, width):
    Account.objects.filter(name__in=["Synthetic Checking", "Synthetic Savings"]).update(name="X" * 150)
    page = open_page("/transfers/", width)
    assert not page.evaluate(LAYOUT_JS)["scroll"]
    for name in ("Confirm", "Not a transfer"):
        button = page.get_by_role("button", name=name, exact=True)
        expect(button).to_be_visible()
        box = button.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width


# One client rect per line of text: a label broken letter by letter has many (#635).
LABEL_LINES_JS = """(labels) => [...document.querySelectorAll('main button')]
  .filter((button) => labels.includes(button.textContent.trim()))
  .map((button) => {
    const range = document.createRange();
    range.selectNodeContents(button);
    const tops = new Set([...range.getClientRects()].map((rect) => Math.round(rect.top)));
    return [button.textContent.trim(), tops.size];
  })"""


@pytest.mark.parametrize("width", [390, 1440])
def test_undo_and_restore_labels_stay_on_one_line(open_page, width):
    """The action cells are whitespace-nowrap; the page's wrap-anywhere broke these labels letter by letter (#635)."""
    owner = Account.objects.get(name="Synthetic Checking").owner
    checking = Account.objects.get(name="Synthetic Checking")
    savings = Account.objects.get(name="Synthetic Savings")
    today = timezone.localdate()
    for index, status in enumerate((TransferPair.Status.CONFIRMED, TransferPair.Status.UNDONE)):
        out_leg = make_transaction(owner, checking, transaction_date=today, amount_minor=-31000 - index, description=f"Synthetic pair out {index}")
        in_leg = make_transaction(owner, savings, transaction_date=today, amount_minor=31000 + index, description=f"Synthetic pair in {index}")
        TransferPair.objects.create(
            leg_a=out_leg, leg_b=in_leg, status=status, kind=TransferPair.Kind.TRANSFER,
            confidence=TransferPair.Confidence.HIGH, reasons=["same amount", "same day"],
            undone_at=timezone.now() if status == TransferPair.Status.UNDONE else None,
            undone_by=owner if status == TransferPair.Status.UNDONE else None,
        )
    # since=0 reaches back over the Recently undone window, so the undone pair shows in place too.
    page = open_page("/transfers/?since=0", width)
    lines = page.evaluate(LABEL_LINES_JS, ["Undo exclusion", "Restore"])
    assert sorted(label for label, _count in lines) == ["Restore", "Restore", "Undo exclusion"], lines
    assert all(count == 1 for _label, count in lines), lines


def test_phone_confirmed_row_shows_next_charge_and_annual_cost(open_page):
    """At 390 px the Annual column is hidden, so the stacked line carries the annual cost and next date (#849)."""
    page = open_page("/recurring/", 390)
    assert not page.evaluate(LAYOUT_JS)["scroll"]
    for prefix in ("Synthetic Streaming Service", "Synthetic Car Insurance With A Long Name"):
        series = RecurringSeries.objects.filter(display_name__startswith=prefix).get()
        row = page.locator(f"tr#series-{series.pk}")
        next_line = row.locator("[data-next-charge]")
        expect(next_line).to_be_visible()
        # The seed dates follow the clock, so a month-ago charge can read as due; the date shows either way.
        expected_on = next_charge(series, today=timezone.localdate()).expected_on
        expect(next_line).to_contain_text(date_filter(expected_on))
        stacked = row.locator("span.md\\:hidden").first
        expect(stacked).to_be_visible()
        expect(stacked).to_contain_text(f"annual {amount_text(series.annual_display, 'out')}")
        overflow = row.evaluate(
            "tr => [tr, ...tr.querySelectorAll('td')].some((el) => el.scrollWidth > el.clientWidth + 1)"
            " || tr.getBoundingClientRect().right > document.documentElement.clientWidth"
        )
        assert overflow is False


@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_missed_card_keeps_mark_cancelled_in_view_and_cancels_the_series(open_page, width):
    # Seeded before the first page load, so the page's first refresh sees it (#850).
    person = RecurringSeries.objects.filter(display_name__startswith="Synthetic Streaming Service").get().person
    account = Account.objects.get(name="Synthetic Checking")
    name = "Synthetic Gym Membership " + "X" * 120
    series = make_series(person, name=name, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-4500)
    # No charge carries this name, so it stays only as one its member typed.
    RecurringSeries.objects.filter(pk=series.pk).update(name_typed=True)
    today = timezone.localdate()
    for days_ago in (130, 100):
        add_member(
            series,
            make_transaction(
                person,
                account,
                transaction_date=today - timedelta(days=days_ago),
                amount_minor=-4500,
                description=f"Synthetic Gym {days_ago}",
            ),
        )
    page = open_page("/recurring/", width)
    attention = page.locator("section[aria-labelledby='recurring-attention']")
    card = attention.locator("li").filter(has_text="Synthetic Gym Membership")
    expect(card).to_contain_text("May have ended")
    button = card.get_by_role("button", name="Mark cancelled")
    expect(button).to_be_visible()
    box = button.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    assert not page.evaluate(LAYOUT_JS)["scroll"]
    if SCREEN_DIR:
        Path(SCREEN_DIR).mkdir(parents=True, exist_ok=True)
        card.screenshot(path=str(Path(SCREEN_DIR) / f"recurring-missed-card-{width}.png"))

    button.click()
    page.wait_for_load_state("networkidle")
    expect(attention.locator("li").filter(has_text="Synthetic Gym Membership")).to_have_count(0)
    cancelled = page.locator("section[aria-labelledby='recurring-cancelled']")
    expect(cancelled).to_contain_text("Synthetic Gym Membership")
    series.refresh_from_db()
    assert series.cancelled_at is not None


def test_missed_card_status_tags_wrap_inside_the_card_at_320_with_200_percent_text(open_page):
    # Reflow at 320 CSS px with the root text doubled (WCAG 1.4.10 / 1.4.4): every
    # status on a missed card (Missed, May have ended, Missing import) wraps inside
    # the card instead of running off screen (#850).
    person = RecurringSeries.objects.filter(display_name__startswith="Synthetic Streaming Service").get().person
    account = make_account(person, name="Synthetic Gym Card")
    series = make_series(person, name="Synthetic Gym Membership", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-4500)
    # No charge carries this name, so it stays only as one its member typed.
    RecurringSeries.objects.filter(pk=series.pk).update(name_typed=True)
    today = timezone.localdate()
    for days_ago in (130, 100):
        posted = today - timedelta(days=days_ago)
        # Each import covers only its own day, so the expected date has no import: Missing import.
        add_member(
            series,
            make_transaction(
                person,
                account,
                transaction_date=posted,
                amount_minor=-4500,
                description=f"Synthetic Gym {days_ago}",
                range_start=posted,
                range_end=posted,
            ),
        )
    page = open_page("/recurring/", 320)
    page.set_viewport_size({"width": 320, "height": 667})
    page.evaluate("document.documentElement.style.fontSize = '32px'")
    card = page.locator("section[aria-labelledby='recurring-attention'] li").filter(has_text="Synthetic Gym Membership")
    tags = card.locator(".status-tag")
    expect(tags).to_have_text(["Missed", "May have ended", "Missing import"])
    width = page.evaluate("document.documentElement.clientWidth")
    for index in range(tags.count()):
        box = tags.nth(index).bounding_box()
        assert box["x"] + box["width"] <= width, (tags.nth(index).inner_text(), box, width)
    card_box = card.bounding_box()
    assert card_box["x"] + card_box["width"] <= width, (card_box, width)


@pytest.mark.parametrize("width", [390, 1280])
def test_kind_label_filter_and_menu_change_fit_and_work(open_page, width):
    """Each confirmed row shows its kind, the menu changes it and the filter narrows the list (#859)."""
    page = open_page("/recurring/", width)
    streaming = RecurringSeries.objects.filter(display_name__startswith="Synthetic Streaming Service").get()
    insurance = RecurringSeries.objects.filter(display_name__startswith="Synthetic Car Insurance").get()
    row = page.locator(f"tr#series-{streaming.pk}")
    expect(row.locator("[data-kind]")).to_have_text("Bill")

    row.get_by_label(f"Actions for {streaming.display_name}").click()
    row.get_by_role("button", name="Mark as a subscription").click()
    page.wait_for_load_state("networkidle")

    row = page.locator(f"tr#series-{streaming.pk}")
    expect(row.locator("[data-kind]")).to_have_text("Subscription")
    # The page wraps anywhere; the kind must stay one word on one line.
    assert row.locator("[data-kind]").evaluate("el => el.getClientRects().length") == 1
    assert row.locator("[data-kind]").bounding_box()["height"] < 30
    # The kind line does not push the table past its card.
    assert page.evaluate(
        "() => { const card = document.querySelector('section[aria-labelledby=recurring-confirmed]');"
        " return card.querySelector('table').getBoundingClientRect().right <= card.getBoundingClientRect().right + 1; }"
    )
    totals = page.locator("section[aria-label='Confirmed totals']")
    expect(totals.locator("[data-kind-totals='monthly']")).to_contain_text(amount_text(streaming.monthly_display, "out"))
    expect(totals.locator("[data-kind-totals='monthly']")).to_contain_text(amount_text(insurance.monthly_display, "out"))
    assert not page.evaluate(LAYOUT_JS)["scroll"]
    unfiltered_totals = totals.inner_text()
    if SCREEN_DIR:
        Path(SCREEN_DIR).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SCREEN_DIR) / f"recurring-kind-{width}.png"), full_page=True)

    filters = page.get_by_role("navigation", name="Show subscriptions or bills")
    expect(filters.get_by_role("link")).to_have_text(["All (2)", "Subscriptions (1)", "Bills (1)"])
    for link in filters.get_by_role("link").all():
        box = link.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width
        if width < 768:
            assert box["height"] >= 44
    filters.get_by_role("link", name="Subscriptions (1)").click()
    page.wait_for_load_state("networkidle")
    expect(page.locator(f"tr#series-{streaming.pk}")).to_be_visible()
    expect(page.locator(f"tr#series-{insurance.pk}")).to_have_count(0)
    expect(page.get_by_role("navigation", name="Show subscriptions or bills").locator("[aria-current]")).to_have_text(
        "Subscriptions (1)"
    )
    # The totals keep counting the bill the filter hides.
    assert page.locator("section[aria-label='Confirmed totals']").inner_text() == unfiltered_totals
    assert not page.evaluate(LAYOUT_JS)["scroll"]


@pytest.mark.parametrize("width", [390, 1280])
def test_a_cancelled_row_shows_its_kind_and_its_menu_changes_it(open_page, width):
    """A cancelled series is still confirmed: its row shows the kind and its menu changes it (#859)."""
    insurance = RecurringSeries.objects.filter(display_name__startswith="Synthetic Car Insurance").get()
    RecurringSeries.objects.filter(pk=insurance.pk).update(cancelled_at=timezone.now())
    page = open_page("/recurring/", width)
    section = page.locator("section[aria-labelledby='recurring-cancelled']")
    row = section.locator("tr").filter(has_text=insurance.display_name)
    expect(row.locator("[data-kind]")).to_have_text("Bill")

    row.get_by_label(f"Actions for {insurance.display_name}").click()
    row.get_by_role("button", name="Mark as a subscription").click()
    page.wait_for_load_state("networkidle")

    row = page.locator("section[aria-labelledby='recurring-cancelled'] tr").filter(has_text=insurance.display_name)
    expect(row.locator("[data-kind]")).to_have_text("Subscription")
    assert row.locator("[data-kind]").evaluate("el => el.getClientRects().length") == 1
    assert page.evaluate(
        "() => { const card = document.querySelector('section[aria-labelledby=recurring-cancelled]');"
        " return card.querySelector('table').getBoundingClientRect().right <= card.getBoundingClientRect().right + 1; }"
    )
    # A cancelled series stays out of the totals and the filter counts, whatever its kind.
    filters = page.get_by_role("navigation", name="Show subscriptions or bills")
    expect(filters.get_by_role("link")).to_have_text(["All (1)", "Subscriptions (0)", "Bills (1)"])
    assert not page.evaluate(LAYOUT_JS)["scroll"]
