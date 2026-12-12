"""The Transfers page at phone and desktop widths in a real browser (#917).

Action labels never break inside a word, each pair shows its amount and a short
evidence summary with the full reasons behind a disclosure, a row fits in two
lines at 1440 px, and the Excluded list shows one month at a time. Needs
Playwright with Chromium (the shared browser fixture) and a compiled static/dist/app.css.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from finance.models import Account, TransferPair
from tests.browser_support import browser, sync_api  # noqa: F401 - browser is a fixture
from tests.mobile_seed import seed_phone_data
from tests.test_recurring_review import make_account, make_transaction

expect = sync_api.expect

pytestmark = pytest.mark.django_db(transaction=True)

# The six reasons refresh_transfer_pairs writes for a high-confidence pair.
REASONS = [
    "exact opposite amounts",
    "dates within 5 days",
    "both accounts visible to the same person",
    "only candidate for both legs in the window",
    "money moves in the expected direction",
    "payment or transfer wording on a leg",
]
CHECKING = "Synthetic Joint Checking"
CARD = "Synthetic Rewards Card"
LABELS = ["Undo exclusion", "Restore", "Confirm", "Not a transfer"]


def _pair(owner, out_account, in_account, *, day, minor, status, gap=0, confidence=TransferPair.Confidence.HIGH, index=0):
    out_leg = make_transaction(owner, out_account, transaction_date=day, amount_minor=-minor, description=f"Synthetic payment {index}")
    in_leg = make_transaction(owner, in_account, transaction_date=day + timedelta(days=gap), amount_minor=minor, description=f"Synthetic thank you {index}")
    undone = status == TransferPair.Status.UNDONE
    return TransferPair.objects.create(
        leg_a=out_leg, leg_b=in_leg, status=status, kind=TransferPair.Kind.CARD_PAYMENT, confidence=confidence,
        reasons=REASONS, undone_at=timezone.now() if undone else None, undone_by=owner if undone else None,
    )


def _seed():
    """A suggestion, an undone pair and auto-marked card payments in the current month and two older ones."""
    person = seed_phone_data()
    checking = Account.objects.get(name="Synthetic Checking")
    checking.name = CHECKING
    checking.save(update_fields=["name"])
    card = make_account(person, name=CARD, account_type=Account.Type.CREDIT_CARD)
    this_month = timezone.localdate().replace(day=1)
    older = (this_month - timedelta(days=1)).replace(day=1)
    oldest = (older - timedelta(days=1)).replace(day=1)
    _pair(person, checking, card, day=this_month, minor=40_000, status=TransferPair.Status.SUGGESTED,
          confidence=TransferPair.Confidence.LOW, gap=3, index=99)
    pairs = {"undone": _pair(person, checking, card, day=this_month, minor=123_456, status=TransferPair.Status.UNDONE, index=0)}
    for index in range(1, 4):
        pairs[f"current-{index}"] = _pair(person, checking, card, day=this_month, minor=10_000 + index, status=TransferPair.Status.AUTO_MARKED, gap=index - 1, index=index)
    for index in range(4, 9):
        pairs[f"older-{index}"] = _pair(person, checking, card, day=older + timedelta(days=index), minor=20_000 + index, status=TransferPair.Status.CONFIRMED, index=index)
    for index in range(9, 11):
        pairs[f"oldest-{index}"] = _pair(person, checking, card, day=oldest + timedelta(days=index), minor=30_000 + index, status=TransferPair.Status.AUTO_MARKED, index=index)
    return person, pairs, (this_month, older, oldest)


@pytest.fixture
def world(live_server, client, browser):  # noqa: F811 - pytest fixture value
    person, pairs, months = _seed()
    client.force_login(person.user)
    cookie = client.cookies["sessionid"].value
    contexts = []

    def go(path, width, *, text_scale=1):
        context = browser.new_context(viewport={"width": width, "height": 900})
        contexts.append(context)
        context.add_cookies([{"name": "sessionid", "value": cookie, "url": live_server.url}])
        page = context.new_page()
        page.goto(live_server.url + path)
        page.wait_for_load_state("networkidle")
        if text_scale != 1:
            # 200% text as a browser text-size setting applies it: the root font size, not zoom.
            page.evaluate(f"document.documentElement.style.fontSize = '{16 * text_scale}px'")
        return page

    yield go, pairs, months
    for context in contexts:
        context.close()


# For every action button: each word of its label with the number of lines it spans,
# and whether the button lies inside the viewport. A word broken into fragments spans
# more than one line (#917: "Un / do / excl / usi / on").
WORD_LINES_JS = """(labels) => [...document.querySelectorAll('main button')]
  .filter((button) => labels.includes(button.textContent.trim()))
  .map((button) => {
    const words = [];
    const walker = document.createTreeWalker(button, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const pattern = /\\S+/g;
      for (let match = pattern.exec(node.data); match; match = pattern.exec(node.data)) {
        const range = document.createRange();
        range.setStart(node, match.index);
        range.setEnd(node, match.index + match[0].length);
        const tops = new Set([...range.getClientRects()].map((rect) => Math.round(rect.top)));
        words.push([match[0], tops.size]);
      }
    }
    const box = button.getBoundingClientRect();
    return {label: button.textContent.trim(), words, inside: box.left >= 0 && box.right <= document.documentElement.clientWidth};
  })"""

SCROLLS_JS = "document.documentElement.scrollWidth > document.documentElement.clientWidth"


@pytest.mark.parametrize("text_scale", [1, 2])
@pytest.mark.parametrize("width", [320, 390, 1440, 2560])
def test_action_labels_never_break_inside_a_word(world, width, text_scale):
    go, _pairs, _months = world
    # since=0 keeps the undone pair in its Excluded row, with Restore where Undo was.
    page = go("/transfers/?since=0", width, text_scale=text_scale)
    buttons = page.evaluate(WORD_LINES_JS, LABELS)
    assert {button["label"] for button in buttons} == set(LABELS), buttons
    broken = [button for button in buttons if any(lines != 1 for _word, lines in button["words"])]
    assert not broken, broken
    outside = [button["label"] for button in buttons if not button["inside"]]
    assert not outside, f"buttons past the edge of a {width} px viewport: {outside}"
    assert not page.evaluate(SCROLLS_JS)


@pytest.mark.parametrize("width", [390, 1440])
def test_each_row_shows_the_amount_moved_beside_the_accounts(world, width):
    go, pairs, _months = world
    page = go("/transfers/?since=0", width)
    excluded = page.locator("section[aria-labelledby='transfer-excluded']")
    undone = excluded.locator(f"tr[data-pair='{pairs['undone'].pk}']")
    names = undone.locator("[data-pair-accounts]")
    expect(names).to_contain_text(CHECKING)
    expect(names).to_contain_text(CARD)
    expect(undone.locator("[data-pair-amount]:visible")).to_have_text("$1,234.56")
    suggestion = page.locator("section[aria-labelledby='transfer-suggestions'] tbody tr")
    expect(suggestion.locator("[data-pair-amount]:visible")).to_have_text("$400.00")


def test_evidence_is_a_short_summary_with_the_full_reasons_behind_a_keyboard_disclosure(world):
    go, pairs, _months = world
    page = go("/transfers/", 1440)
    same_day = page.locator(f"tr[data-pair='{pairs['current-1'].pk}']")
    two_days = page.locator(f"tr[data-pair='{pairs['current-3'].pk}']")
    expect(same_day.locator("[data-pair-summary]")).to_have_text("Exact amount, same day")
    expect(two_days.locator("[data-pair-summary]")).to_have_text("Exact amount, 2 days apart")
    reasons = two_days.get_by_text("only candidate for both legs in the window")
    expect(reasons).to_be_hidden()
    toggle = two_days.locator("summary")
    toggle.focus()
    page.keyboard.press("Enter")
    expect(reasons).to_be_visible()
    for reason in REASONS:
        expect(two_days).to_contain_text(reason)
    # On desktop the kind sits in the disclosure, so the Amount column stays narrow.
    expect(two_days.locator("details p")).to_contain_text("Credit-card payment: exact opposite amounts")


def test_confidence_shows_only_where_it_is_not_high(world):
    go, _pairs, _months = world
    page = go("/transfers/", 1440)
    suggestion = page.locator("section[aria-labelledby='transfer-suggestions'] tbody tr")
    expect(suggestion).to_have_count(1)
    expect(suggestion.get_by_text("Low confidence")).to_be_visible()
    excluded = page.locator("section[aria-labelledby='transfer-excluded']")
    expect(excluded.get_by_text("High")).to_have_count(0)
    expect(excluded.get_by_text("confidence")).to_have_count(0)


def test_a_row_fits_in_two_lines_at_1440(world):
    go, _pairs, _months = world
    page = go("/transfers/?since=0", 1440)
    heights = page.evaluate("""() => [...document.querySelectorAll('main [data-pair-text]')].map((cell) => {
      const style = getComputedStyle(cell);
      return [cell.getBoundingClientRect().height, parseFloat(style.lineHeight)];
    })""")
    assert heights
    # Line one is the accounts and amount, line two the dates and summary.
    tall = [height for height, line in heights if height > 2.6 * line]
    assert not tall, heights


# The app's font stack names Noto Sans before Arial, and Noto Sans or DejaVu Sans is the default
# sans font on many Linux desktops; both set wider than Arial (verifier, PR #918).
PAIR_HEIGHTS_JS = """() => [...document.querySelectorAll('main [data-pair-text]')].map((cell) => [
  cell.getBoundingClientRect().height, parseFloat(getComputedStyle(cell).lineHeight),
  cell.querySelector('[data-pair-accounts]').textContent.trim(),
])"""


@pytest.mark.parametrize("font", ["Noto Sans", "Liberation Sans", "DejaVu Sans"])
def test_a_row_fits_in_two_lines_at_1440_in_any_common_font(world, font):
    go, _pairs, _months = world
    page = go("/transfers/?since=0", 1440)
    # An inline style on <html>, because the page's CSP blocks add_style_tag.
    page.evaluate(
        "(f) => { document.documentElement.style.setProperty('--font-sans', `'${f}'`);"
        " document.documentElement.style.fontFamily = `'${f}'`; }",
        font,
    )
    heights = page.evaluate(PAIR_HEIGHTS_JS)
    assert heights
    tall = [(height, name) for height, line, name in heights if height > 2.6 * line]
    assert not tall, heights


def test_excluded_shows_one_month_at_a_time_with_a_count_per_month(world):
    go, pairs, (this_month, older, oldest) = world
    page = go("/transfers/", 1440)
    excluded = page.locator("section[aria-labelledby='transfer-excluded']")
    months = excluded.get_by_role("navigation", name="Excluded months")
    labels = [f"{day:%b %Y}" for day in (this_month, older, oldest)]
    expect(months.get_by_role("link")).to_have_count(3)
    for label, count in zip(labels, (3, 5, 2), strict=True):
        expect(months.get_by_role("link", name=f"{label}, {count} pairs")).to_be_visible()
    expect(months.locator("[aria-current='page']")).to_contain_text(labels[0])
    expect(excluded.locator("tbody tr")).to_have_count(3)

    months.get_by_role("link", name=f"{labels[1]}, 5 pairs").click()
    page.wait_for_load_state("networkidle")
    rows = page.locator("section[aria-labelledby='transfer-excluded'] tbody tr")
    expect(rows).to_have_count(5)
    expect(page.locator(f"tr[data-pair='{pairs['older-4'].pk}']")).to_be_visible()
    expect(page.locator(f"tr[data-pair='{pairs['current-1'].pk}']")).to_have_count(0)


def test_undo_in_an_older_month_keeps_that_month_and_every_row_in_place(world):
    go, _pairs, (_this_month, older, _oldest) = world
    page = go(f"/transfers/?month={older:%Y-%m}", 1440)
    rows = page.locator("section[aria-labelledby='transfer-excluded'] tbody tr")
    before = [rows.nth(index).get_attribute("data-pair") for index in range(rows.count())]
    assert len(before) == 5
    next_top = rows.nth(2).bounding_box()["y"]
    box = rows.nth(1).get_by_role("button", name="Undo exclusion").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    with page.expect_navigation():
        page.mouse.click(x, y)
    page.wait_for_load_state("networkidle")
    assert f"month={older:%Y-%m}" in page.url
    rows = page.locator("section[aria-labelledby='transfer-excluded'] tbody tr")
    after = [rows.nth(index).get_attribute("data-pair") for index in range(rows.count())]
    assert after == before
    assert TransferPair.objects.get(pk=int(before[1])).status == TransferPair.Status.UNDONE
    # The next row has not moved, and the spot clicked now holds Restore for the same pair (#635).
    assert abs(rows.nth(2).bounding_box()["y"] - next_top) <= 1
    under = page.evaluate(
        "([x, y]) => { const el = document.elementFromPoint(x, y).closest('button');"
        " return el && [el.textContent.trim(), el.form.pair_id.value]; }",
        [x, y],
    )
    assert under == ["Restore", before[1]]


def test_phone_line_still_names_the_kind(world):
    go, pairs, _months = world
    page = go("/transfers/", 390)
    row = page.locator(f"tr[data-pair='{pairs['current-1'].pk}']")
    expect(row.locator("span.md\\:hidden").filter(has_text="Credit-card payment")).to_be_visible()
    expect(row.locator("[data-pair-amount]:visible")).to_have_text("$100.01")
    assert not page.evaluate(SCROLLS_JS)


def test_month_default_and_labels_ignore_an_unknown_month(world):
    go, _pairs, (this_month, _older, _oldest) = world
    page = go("/transfers/?month=1999-01&since=0", 1440)
    months = page.get_by_role("navigation", name="Excluded months")
    expect(months.locator("[aria-current='page']")).to_contain_text(f"{this_month:%b %Y}")


def test_undo_that_drops_a_month_count_below_ten_moves_no_link_and_no_row(world):
    """Review r1: a count going from 10 to 9 must not narrow its link, rewrap the month row and move the rows below (#635)."""
    go, pairs, (_this_month, _older, oldest) = world
    checking = Account.objects.get(name=CHECKING)
    card = Account.objects.get(name=CARD)
    month = oldest
    for back in range(1, 4):
        month = (month - timedelta(days=1)).replace(day=1)
        count = 10 if back == 2 else 1
        for index in range(count):
            _pair(checking.owner, checking, card, day=month + timedelta(days=index), minor=40_000 + 100 * back + index,
                  status=TransferPair.Status.AUTO_MARKED, index=200 + 20 * back + index)
        if back == 2:
            ten = month
    page = go(f"/transfers/?month={ten:%Y-%m}", 390)
    nav = page.get_by_role("navigation", name="Excluded months")
    links = nav.get_by_role("link")
    expect(links).to_have_count(6)
    expect(nav.get_by_role("link", name=f"{ten:%b %Y}, 10 pairs")).to_be_visible()
    boxes = [links.nth(index).bounding_box() for index in range(6)]
    assert len({round(box["y"]) for box in boxes}) > 1, "the month links should wrap at 390 px"
    rows = page.locator("section[aria-labelledby='transfer-excluded'] tbody tr")
    next_top = rows.nth(1).bounding_box()["y"]
    with page.expect_navigation():
        rows.nth(0).get_by_role("button", name="Undo exclusion").click()
    page.wait_for_load_state("networkidle")
    expect(nav.get_by_role("link", name=f"{ten:%b %Y}, 9 pairs")).to_be_visible()
    assert [links.nth(index).bounding_box() for index in range(6)] == boxes
    assert abs(rows.nth(1).bounding_box()["y"] - next_top) <= 1
