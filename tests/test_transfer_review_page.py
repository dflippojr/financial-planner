"""Transfers page summaries and month paging without a browser (#917)."""

from datetime import date
from unittest.mock import patch

import pytest
from django.urls import reverse

from finance.models import Account, TransferPair
from finance.templatetags.ui import amount_unsigned
from tests.test_categorization import make_account, make_household, make_person, make_transaction
from tests.test_transfer_restore import EXCLUDED_START, UNDONE_START, _client, _forms

pytestmark = pytest.mark.django_db


def _pair(owner, out_account, in_account, *, out_day, in_day, minor, status=TransferPair.Status.AUTO_MARKED, index=0):
    out_leg = make_transaction(owner, out_account, amount_minor=-minor, transaction_date=out_day, description=f"SYN OUT {index}")
    in_leg = make_transaction(owner, in_account, amount_minor=minor, transaction_date=in_day, description=f"SYN IN {index}")
    first, second = sorted((out_leg, in_leg), key=lambda leg: leg.pk)
    return TransferPair.objects.create(
        leg_a=first, leg_b=second, status=status, kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.HIGH, reasons=["synthetic reason"],
    )


@pytest.fixture
def accounts():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner, name="Synthetic Checking")
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    return owner, checking, savings


def test_amount_unsigned_drops_the_sign_but_keeps_the_currency():
    assert amount_unsigned("1,234.56 USD") == "$1,234.56"
    assert amount_unsigned("-1,234.56 USD") == "$1,234.56"
    assert amount_unsigned("12.00 EUR") == "12.00 EUR"
    assert amount_unsigned("0.00 USD") == "$0.00"


def test_pair_names_the_debit_leg_first_and_moves_its_unsigned_amount(accounts):
    owner, checking, savings = accounts
    # The credit leg is created first, so leg_a is the credit and the debit is leg_b.
    in_leg = make_transaction(owner, savings, amount_minor=25_000, transaction_date=date(2026, 3, 2), description="SYN IN")
    out_leg = make_transaction(owner, checking, amount_minor=-25_000, transaction_date=date(2026, 3, 2), description="SYN OUT")
    pair = TransferPair.objects.create(
        leg_a=in_leg, leg_b=out_leg, status=TransferPair.Status.SUGGESTED, kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.LOW, reasons=["synthetic reason"],
    )
    assert pair.from_leg == out_leg and pair.to_leg == in_leg
    assert pair.amount_moved_display == "250.00 USD"


@pytest.mark.parametrize(
    ("out_day", "in_day", "summary", "dates"),
    [
        (date(2025, 3, 2), date(2025, 3, 2), "Exact amount, same day", "Mar 2, 2025"),
        (date(2025, 3, 2), date(2025, 3, 3), "Exact amount, 1 day apart", "Mar 2\N{EN DASH}3, 2025"),
        (date(2025, 3, 30), date(2025, 4, 2), "Exact amount, 3 days apart", "Mar 30 \N{EN DASH} Apr 2, 2025"),
        (date(2025, 12, 31), date(2026, 1, 2), "Exact amount, 2 days apart", "Dec 31, 2025 \N{EN DASH} Jan 2, 2026"),
        # A later debit reads the same: the summary and dates come from the legs, in date order.
        (date(2025, 3, 5), date(2025, 3, 3), "Exact amount, 2 days apart", "Mar 3\N{EN DASH}5, 2025"),
    ],
)
def test_evidence_summary_and_dates_come_from_the_legs(accounts, out_day, in_day, summary, dates):
    owner, checking, savings = accounts
    pair = _pair(owner, checking, savings, out_day=out_day, in_day=in_day, minor=10_000)
    with patch("finance.models.ledger.timezone.localdate", return_value=date(2027, 6, 1)):
        assert pair.dates_display == dates
    assert pair.evidence_summary == summary
    assert pair.month == max(out_day, in_day).replace(day=1)


def test_dates_leave_out_this_year(accounts):
    owner, checking, savings = accounts
    pair = _pair(owner, checking, savings, out_day=date(2026, 3, 2), in_day=date(2026, 3, 4), minor=10_000)
    with patch("finance.models.ledger.timezone.localdate", return_value=date(2026, 12, 11)):
        assert pair.dates_display == "Mar 2\N{EN DASH}4"


def _excluded(html):
    start = html.index(EXCLUDED_START)
    return html[start:html.index(UNDONE_START, start)]


def _month_world(accounts):
    owner, checking, savings = accounts
    march = [_pair(owner, checking, savings, out_day=date(2026, 3, d), in_day=date(2026, 3, d), minor=10_000 + d, index=d) for d in (2, 5)]
    # Listed under April: its later leg is in April.
    april = [_pair(owner, checking, savings, out_day=date(2026, 3, 30), in_day=date(2026, 4, 1), minor=20_000, index=30)]
    return owner, march, april


def test_excluded_defaults_to_the_newest_month_and_lists_every_month_with_its_count(accounts):
    owner, march, april = _month_world(accounts)
    html = _client(owner).get(reverse("transfer-review")).content.decode()
    section = _excluded(html)
    assert [pk for pk, _action in _forms(section)] == [april[0].pk]
    assert 'aria-label="Apr 2026, 1 pair"' in section and 'aria-current="page"' in section
    assert 'aria-label="Mar 2026, 2 pairs"' in section
    # The side panel still counts every excluded pair.
    assert '<dt>Excluded</dt><dd class="text-right tabular-nums">3</dd>' in html
    march_html = _excluded(_client(owner).get(reverse("transfer-review"), {"month": "2026-03"}).content.decode())
    # Creation order within the month, newest first, as before (#635).
    assert [pk for pk, _action in _forms(march_html)] == [march[1].pk, march[0].pk]


@pytest.mark.parametrize("month", ["2026-13", "1999-01", "2026-3", "x", "２０２６-03"])
def test_an_unknown_or_malformed_month_shows_the_newest(accounts, month):
    owner, _march, april = _month_world(accounts)
    section = _excluded(_client(owner).get(reverse("transfer-review"), {"month": month}).content.decode())
    assert [pk for pk, _action in _forms(section)] == [april[0].pk]


def test_an_action_returns_to_the_month_it_was_taken_in(accounts):
    owner, march, _april = _month_world(accounts)
    client = _client(owner)
    url = reverse("transfer-review") + "?month=2026-03"
    response = client.post(url, {"action": "undo", "pair_id": march[1].pk})
    assert response.status_code == 302
    assert "month=2026-03" in response["Location"] and "since=" in response["Location"]
    section = _excluded(client.get(response["Location"]).content.decode())
    assert _forms(section) == [(march[1].pk, "restore"), (march[0].pk, "undo")]
    # A malformed month never reaches the redirect.
    response = client.post(reverse("transfer-review") + "?month=evil%0d", {"action": "restore", "pair_id": march[1].pk})
    assert "month=" not in response["Location"]


def test_month_links_count_only_pairs_the_viewer_can_see(accounts):
    owner, checking, savings = accounts
    _pair(owner, checking, savings, out_day=date(2026, 3, 2), in_day=date(2026, 3, 2), minor=10_000)
    other = make_person("other")
    make_household(other)
    other_checking = make_account(other, name="Synthetic Other Checking")
    other_savings = make_account(other, name="Synthetic Other Savings", account_type=Account.Type.SAVINGS)
    _pair(other, other_checking, other_savings, out_day=date(2026, 5, 2), in_day=date(2026, 5, 2), minor=99_000, index=9)
    section = _excluded(_client(owner).get(reverse("transfer-review")).content.decode())
    assert "May 2026" not in section
    assert 'aria-label="Mar 2026, 1 pair"' in section


def test_an_action_from_the_default_view_pins_the_month_it_showed(accounts):
    """With no month in the address, the redirect still names the month shown, so a month
    that reappears after Restore cannot replace the rows under the cursor (#917)."""
    owner, march, april = _month_world(accounts)
    client = _client(owner)
    page = client.get(reverse("transfer-review")).content.decode()
    assert 'name="month" value="2026-04"' in _excluded(page)
    response = client.post(reverse("transfer-review"), {"action": "undo", "pair_id": april[0].pk, "month": "2026-04"})
    assert "month=2026-04" in response["Location"]
    section = _excluded(client.get(response["Location"]).content.decode())
    assert _forms(section) == [(april[0].pk, "restore")]
