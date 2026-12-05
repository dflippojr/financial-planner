"""Home "this month" budget meter at phone and desktop widths in a real browser (#847).

Needs Playwright with Chromium and a compiled static/dist/app.css (CI's browser job).
"""

import pytest
from django.utils import timezone
from playwright.sync_api import expect

from finance.budget_services import save_budget
from finance.models import Budget
from tests.browser_support import browser, visit  # noqa: F401
from tests.mobile_seed import seed_phone_data

pytestmark = pytest.mark.django_db(transaction=True)

VIEWPORTS = {"phone": (390, 844), "desktop": (1440, 900)}

# Each meter's box, its bar, its pace tick and the page: nothing may spill past the card or the viewport.
GEOMETRY_JS = """() => {
  const card = document.querySelector('[data-budget-meter]').closest('.card');
  const cardBox = card.getBoundingClientRect();
  const meters = [...document.querySelectorAll('[data-budget-meter]')].map((meter) => {
    const parts = [meter, meter.querySelector('progress'), meter.querySelector('[data-pace-marker]'),
                   ...meter.querySelectorAll('p, span, a')];
    return {
      name: meter.dataset.budgetMeter,
      overflow: parts.some((el) => {
        const r = el.getBoundingClientRect();
        return r.left < cardBox.left - 0.5 || r.right > cardBox.right + 0.5;
      }),
      scroll: meter.scrollWidth > meter.clientWidth + 1,
      barWidth: meter.querySelector('progress').getBoundingClientRect().width,
    };
  });
  return {
    meters,
    pageOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
  };
}"""


@pytest.fixture
def home_page(live_server, client, browser):  # noqa: F811 - the shared fixture
    contexts = []

    def open_page(person, viewport):
        client.force_login(person.user)
        width, height = VIEWPORTS[viewport]
        context = browser.new_context(viewport={"width": width, "height": height})
        contexts.append(context)
        context.add_cookies([{"name": "sessionid", "value": client.cookies["sessionid"].value, "url": live_server.url}])
        page = context.new_page()
        visit(page, live_server.url, "/")
        return page

    yield open_page
    for context in contexts:
        context.close()


def _add_overall_budgets(person):
    month = timezone.localdate().replace(day=1)
    for scope, amount in ((Budget.Scope.PRIVATE, 250_000), (Budget.Scope.HOUSEHOLD, 1_234_567_00)):
        save_budget(person.user, {
            "scope": scope,
            "category": None,
            "amount_minor": amount,
            "effective_month": month,
            "rollover_enabled": False,
        })


def _assert_meters_fit(page, expected):
    for name in expected:
        expect(page.locator(f'[data-budget-meter="{name}"]')).to_be_visible()
        expect(page.locator(f'[data-budget-meter="{name}"] progress')).to_be_visible()
        expect(page.locator(f'[data-budget-meter="{name}"] [data-pace-line]')).to_be_visible()
    geometry = page.evaluate(GEOMETRY_JS)
    assert [meter["name"] for meter in geometry["meters"]] == expected
    for meter in geometry["meters"]:
        assert not meter["overflow"], meter
        assert not meter["scroll"], meter
        assert meter["barWidth"] > 200, meter
    assert not geometry["pageOverflow"]


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_fallback_meter_is_visible_and_fits(home_page, viewport):
    page = home_page(seed_phone_data(), viewport)

    _assert_meters_fit(page, ["fallback"])
    expect(page.locator('[data-budget-meter="fallback"]')).to_contain_text("Sum of category budgets")
    expect(page.get_by_role("link", name="Add an overall budget")).to_be_visible()


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_private_and_household_meters_are_visible_and_fit(home_page, viewport):
    person = seed_phone_data()
    _add_overall_budgets(person)
    page = home_page(person, viewport)

    _assert_meters_fit(page, ["household", "private"])
    expect(page.locator('[data-budget-meter="household"]')).to_contain_text("Household overall")
    expect(page.locator('[data-budget-meter="private"]')).to_contain_text("Private overall")
