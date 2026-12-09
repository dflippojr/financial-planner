"""Home "this month" budget meter (#847) and the category rows under it (#866)."""

from datetime import date
from unittest.mock import patch

import pytest
from django.urls import reverse

from finance.budget_services import dashboard_budget_summary, month_budget_cards
from finance.category_services import assign_category
from finance.models import Account, Budget
from finance.refund_links import link_refund
from finance.untracked_transfers import mark_untracked_transfer
from tests.test_budgets import (
    add_budget,
    make_account,
    make_household,
    make_person,
    make_transaction,
    signed_in,
)

OCTOBER = date(2026, 10, 1)
MID_OCTOBER = date(2026, 10, 16)

pytestmark = pytest.mark.django_db


def _spend(person, account, amount_minor, category, *, day=2, tag="a"):
    tx = make_transaction(
        person,
        account,
        amount_minor=amount_minor,
        transaction_date=date(2026, 10, day),
        fingerprint=f"{tag}{account.pk}{amount_minor}{day}".encode().hex().ljust(64, "d")[:64],
    )
    assign_category(person, tx.pk, category.pk)
    return tx


def _home(person, today):
    with patch("finance.dashboard_views.timezone.localdate", return_value=today):
        return signed_in(person).get(reverse("home")).content.decode()


def test_overall_budget_meter_shows_spent_of_total_percent_and_left():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    _spend(owner, checking, -30_000, household.categories.get(name="Groceries"))
    add_budget(owner, category=None, amount_minor=100_000, month=OCTOBER)

    summary = dashboard_budget_summary(owner.user, today=MID_OCTOBER)

    [meter] = summary.meters
    assert (meter.label, meter.fallback, meter.scope) == ("Private overall", False, Budget.Scope.PRIVATE)
    assert (meter.spent_minor, meter.amount_minor, meter.percent) == (30_000, 100_000, 30)
    assert (meter.remaining_minor, meter.over_budget) == (70_000, False)
    body = _home(owner, MID_OCTOBER)
    assert 'data-budget-meter="private"' in body
    assert "$300.00</span> of $1,000.00 · 30%" in body
    assert "$700.00 left" in body
    assert "Sum of category budgets" not in body


def test_over_budget_meter_says_over_by():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    _spend(owner, checking, -125_000, household.categories.get(name="Dining"))
    add_budget(owner, category=None, amount_minor=100_000, month=OCTOBER)

    [meter] = dashboard_budget_summary(owner.user, today=MID_OCTOBER).meters

    assert (meter.over_budget, meter.over_by_minor, meter.percent) == (True, 25_000, 100)
    body = _home(owner, MID_OCTOBER)
    assert "Over by $250.00" in body
    assert "progress-warning" in body


def test_without_an_overall_budget_one_meter_sums_category_budgets_and_links_to_add_one():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    dining = household.categories.get(name="Dining")
    _spend(owner, checking, -20_000, groceries)
    _spend(owner, checking, -5_000, dining)
    # Spending outside every category budget stays out of the fallback.
    _spend(owner, checking, -90_000, household.categories.get(name="Utilities"), tag="u")
    add_budget(owner, category=groceries, amount_minor=40_000, month=OCTOBER)
    add_budget(owner, category=dining, amount_minor=10_000, month=OCTOBER)

    [meter] = dashboard_budget_summary(owner.user, today=MID_OCTOBER).meters

    assert meter.fallback
    assert meter.caption == "Sum of category budgets"
    assert (meter.spent_minor, meter.amount_minor, meter.percent) == (25_000, 50_000, 50)
    body = _home(owner, MID_OCTOBER)
    assert 'data-budget-meter="fallback"' in body
    assert "Sum of category budgets" in body
    assert f'<a class="link" href="{reverse("budgets")}">Add an overall budget</a>' in body


def test_private_and_household_overall_budgets_get_separate_labelled_meters():
    owner = make_person("owner")
    household = make_household(owner)
    personal = make_account(owner)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    groceries = household.categories.get(name="Groceries")
    _spend(owner, personal, -10_000, groceries)
    _spend(owner, shared, -40_000, groceries, tag="s")
    add_budget(owner, category=None, amount_minor=200_000, month=OCTOBER)
    add_budget(owner, category=None, amount_minor=300_000, month=OCTOBER,
               scope=Budget.Scope.HOUSEHOLD, household=household)

    meters = {meter.scope: meter for meter in dashboard_budget_summary(owner.user, today=MID_OCTOBER).meters}

    assert set(meters) == {Budget.Scope.PRIVATE, Budget.Scope.HOUSEHOLD}
    # A private budget measures every account its owner sees; a household one shared accounts only.
    assert (meters["private"].label, meters["private"].spent_minor) == ("Private overall", 50_000)
    assert (meters["household"].label, meters["household"].spent_minor) == ("Household overall", 40_000)
    body = _home(owner, MID_OCTOBER)
    assert "Private overall" in body
    assert "Household overall" in body


def test_meter_uses_budgets_page_semantics_for_refunds_and_transfers():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    purchase = _spend(owner, checking, -50_000, groceries)
    refund = _spend(owner, checking, 8_000, groceries, day=5, tag="r")
    link_refund(owner, refund.pk, purchase.pk)
    moved = make_transaction(owner, checking, amount_minor=-70_000, transaction_date=date(2026, 10, 6),
                             fingerprint="e" * 64)
    mark_untracked_transfer(owner, moved.pk)
    add_budget(owner, category=None, amount_minor=100_000, month=OCTOBER)

    [meter] = dashboard_budget_summary(owner.user, today=MID_OCTOBER).meters
    [card] = [card for card in month_budget_cards(owner.user, OCTOBER) if card.budget.category_id is None]
    page = signed_in(owner).get(reverse("budgets") + "?month=2026-10")
    [page_card] = page.context["overall_cards"]

    assert meter.spent_minor == card.spent_minor == page_card.spent_minor == 42_000
    assert meter.remaining_minor == page_card.remaining_minor
    assert meter.percent == page_card.percent


def test_no_budgets_keeps_the_empty_state_and_shows_no_meter():
    owner = make_person("owner")
    make_household(owner)

    summary = dashboard_budget_summary(owner.user, today=MID_OCTOBER)

    assert summary.meters == []
    body = _home(owner, MID_OCTOBER)
    assert "No budgets yet." in body
    assert "data-budget-meter" not in body


def test_meter_sits_above_the_category_list():
    owner = make_person("owner")
    household = make_household(owner)
    make_account(owner)
    add_budget(owner, category=household.categories.get(name="Groceries"), amount_minor=40_000, month=OCTOBER)
    add_budget(owner, category=None, amount_minor=100_000, month=OCTOBER)

    body = _home(owner, MID_OCTOBER)

    assert body.index("data-budget-meter") < body.index('<ul class="flex flex-col gap-3 md:hidden">')
    assert "Groceries: 0 percent of budget spent" in body
    assert "Open budgets" in body


@pytest.mark.parametrize(
    ("today", "pace_minor", "pace_percent", "state", "delta"),
    [
        # Day 1 expects one day's share, not zero: 93,000 x 1 / 31.
        (date(2026, 10, 1), 3_000, 3.2, "over", 27_000),
        # The last day expects the whole month.
        (date(2026, 10, 31), 93_000, 100.0, "under", 63_000),
        # 30,000 spent by day 10 of 31 is exactly on pace.
        (date(2026, 10, 10), 30_000, 32.3, "on", 0),
    ],
)
def test_pace_is_total_times_day_over_days_in_month(today, pace_minor, pace_percent, state, delta):
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    _spend(owner, checking, -30_000, household.categories.get(name="Groceries"), day=1)
    add_budget(owner, category=None, amount_minor=93_000, month=OCTOBER)

    [meter] = dashboard_budget_summary(owner.user, today=today).meters

    assert (meter.day, meter.days_in_month) == (today.day, 31)
    assert (meter.pace_minor, meter.pace_percent) == (pace_minor, pace_percent)
    assert (meter.pace_state, meter.pace_delta_minor) == (state, delta)
    body = _home(owner, today)
    assert f"left: {pace_percent:.1f}%" in body
    if state == "on":
        assert "On pace · $300.00 expected by day 10 of 31" in body
    else:
        assert f"${delta / 100:,.2f} {state} pace · ${pace_minor / 100:,.2f} expected by day {today.day} of 31" in body


def _pace_line(body):
    return body.split("data-pace-line>", 1)[1].split("</span>", 1)[0]


# #894: day 1 and the last day of 31-, 30-, 28- and 29-day months, each in both directions.
# A $300.00 budget; spending over or under what is expected by that day. The marker and the
# amounts are pinned beside the words, so only the words differ from #864.
@pytest.mark.parametrize(
    ("today", "days", "pace_minor", "pace_percent"),
    [
        (date(2026, 10, 1), 31, 967, 3.2),
        (date(2026, 10, 31), 31, 30_000, 100.0),
        (date(2026, 11, 1), 30, 1_000, 3.3),
        (date(2026, 11, 30), 30, 30_000, 100.0),
        (date(2026, 2, 1), 28, 1_071, 3.6),
        (date(2026, 2, 28), 28, 30_000, 100.0),
        (date(2028, 2, 1), 29, 1_034, 3.4),
        (date(2028, 2, 29), 29, 30_000, 100.0),
    ],
)
@pytest.mark.parametrize(("direction", "offset"), [("over", 500), ("under", -500)])
def test_pace_line_says_over_or_under_pace_with_unchanged_amounts_and_marker(
    today, days, pace_minor, pace_percent, direction, offset,
):
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    spent = pace_minor + offset
    tx = make_transaction(owner, checking, amount_minor=-spent, transaction_date=today,
                          fingerprint=f"p{today:%Y%m%d}{spent}".encode().hex().ljust(64, "d")[:64])
    assign_category(owner, tx.pk, household.categories.get(name="Groceries").pk)
    add_budget(owner, category=None, amount_minor=30_000, month=today.replace(day=1))

    [meter] = dashboard_budget_summary(owner.user, today=today).meters

    assert (meter.day, meter.days_in_month, meter.spent_minor) == (today.day, days, spent)
    assert (meter.pace_minor, meter.pace_percent, meter.pace_state, meter.pace_delta_minor) == (
        pace_minor, pace_percent, direction, 500)
    body = _home(owner, today)
    assert f'style="left: {pace_percent:.1f}%" aria-hidden="true" data-pace-marker' in body
    assert _pace_line(body) == (
        f"$5.00 {direction} pace · ${pace_minor / 100:,.2f} expected by day {today.day} of {days}")
    assert "ahead" not in _pace_line(body)
    assert "behind" not in _pace_line(body)


# Notes from the #848 analysis pass, section 5.


def test_rollover_meter_shows_the_available_total_its_percent_and_left_use():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    tx = make_transaction(owner, checking, amount_minor=-30_000, transaction_date=date(2026, 9, 10),
                          fingerprint="f" * 64)
    assign_category(owner, tx.pk, groceries.pk)
    _spend(owner, checking, -45_000, groceries)
    add_budget(owner, category=None, amount_minor=40_000, month=date(2026, 9, 1), rollover=True)

    [meter] = dashboard_budget_summary(owner.user, today=MID_OCTOBER).meters

    # $100 unspent in September carries in: $450 of $500 is under, never "$450 of $400" with no over flag.
    assert (meter.amount_minor, meter.carry_minor, meter.over_budget, meter.percent) == (50_000, 10_000, False, 90)
    body = _home(owner, MID_OCTOBER)
    assert "$450.00</span> of $500.00 · 90%" in body
    assert "Includes $100.00 carried over" in body
    assert "$50.00 left" in body


def test_meter_percent_is_the_budgets_page_percent():
    """$109 of $200 is 55% on the Budgets page; the meter must not round it to 54% (review r1)."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    _spend(owner, checking, -10_900, household.categories.get(name="Groceries"))
    add_budget(owner, category=None, amount_minor=20_000, month=OCTOBER)

    [meter] = dashboard_budget_summary(owner.user, today=MID_OCTOBER).meters
    [card] = month_budget_cards(owner.user, OCTOBER)

    assert meter.percent == card.percent == 55


def test_pace_follows_the_formula_when_carried_overspend_makes_the_total_negative():
    """A $100 budget carrying $200 of overspend allows -$100: pace is -$100 on the last day (review r1)."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    tx = make_transaction(owner, checking, amount_minor=-30_000, transaction_date=date(2026, 9, 10),
                          fingerprint="8" * 64)
    assign_category(owner, tx.pk, household.categories.get(name="Groceries").pk)
    add_budget(owner, category=None, amount_minor=10_000, month=date(2026, 9, 1), rollover=True)

    [meter] = dashboard_budget_summary(owner.user, today=date(2026, 10, 31)).meters

    assert (meter.amount_minor, meter.over_by_minor) == (-10_000, 10_000)
    assert (meter.pace_minor, meter.pace_state, meter.pace_delta_minor) == (-10_000, "over", 10_000)


def _rollover_dining(owner, household, checking):
    """$50 unspent in September carries into a $100 rollover budget; $140 spent in October."""
    dining = household.categories.get(name="Dining")
    tx = make_transaction(owner, checking, amount_minor=-5_000, transaction_date=date(2026, 9, 10),
                          fingerprint="9" * 64)
    assign_category(owner, tx.pk, dining.pk)
    _spend(owner, checking, -14_000, dining)
    add_budget(owner, category=dining, amount_minor=10_000, month=date(2026, 9, 1), rollover=True)
    return dining


def test_phone_category_rows_and_attention_rows_show_spent_of_the_available_total():
    """#866 criteria 1 and 2: "of" is the month's available total, in amount_text format."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    _rollover_dining(owner, household, checking)

    body = _home(owner, MID_OCTOBER)

    # $140 of $150 (a $100 budget with $50 carried in) is 93%: close, not over, as the bar says.
    assert '<span class="tabular-nums">$140.00 of $150.00</span>' in body
    attention = body.split("Needs attention", 1)[1]
    assert "Dining is close to its limit" in attention
    assert "$140.00 of $150.00" in attention
    assert "140.00 USD of" not in body
    assert "of $100.00" not in body


def test_over_budget_phone_row_and_attention_row_use_amount_text():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    dining = household.categories.get(name="Dining")
    _spend(owner, checking, -12_500, dining)
    add_budget(owner, category=dining, amount_minor=10_000, month=OCTOBER)

    body = _home(owner, MID_OCTOBER)

    assert "$125.00 of $100.00 · Over by $25.00</span>" in body
    attention = body.split("Needs attention", 1)[1]
    assert "Dining is over budget" in attention
    assert "$125.00 of $100.00" in attention
    assert "USD of" not in body and "Over by 25.00 USD" not in body


def test_budgets_page_category_and_overall_rows_show_spent_of_the_available_total():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    _rollover_dining(owner, household, checking)
    # Overall: $1,000 a month with rollover from September, where $50 was spent: $950 carries in.
    add_budget(owner, category=None, amount_minor=100_000, month=date(2026, 9, 1), rollover=True)

    body = signed_in(owner).get(reverse("budgets"), {"month": "2026-10"}).content.decode()

    # Phone category row and desktop Needs attention: $140 of $150, never of the plain $100.
    assert body.count("\N{MINUS SIGN}$140.00 of $150.00</span>") == 2
    assert "$140.00 of $100.00" not in body
    # Overall cards, phone and desktop: $140 of $1,950.
    assert body.count("of $1,950.00</span>") == 2
    assert "of $1,000.00" not in body
    # The desktop table's Budget column keeps the plain amount with its carried note.
    assert "$100.00</span>\n</td>" in body
    assert "$50.00</span> carried" in body


def test_fallback_counts_a_category_with_private_and_household_budgets_once_private_wins():
    """#866 criterion 3: a private budget already measures household accounts, so the household one drops out."""
    owner = make_person("owner")
    household = make_household(owner)
    personal = make_account(owner)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    groceries = household.categories.get(name="Groceries")
    dining = household.categories.get(name="Dining")
    _spend(owner, personal, -10_000, groceries)
    _spend(owner, shared, -40_000, groceries, tag="s")
    _spend(owner, shared, -6_000, dining, tag="d")
    add_budget(owner, category=groceries, amount_minor=80_000, month=OCTOBER)
    add_budget(owner, category=groceries, amount_minor=30_000, month=OCTOBER,
               scope=Budget.Scope.HOUSEHOLD, household=household)
    # A household-only category still counts.
    add_budget(owner, category=dining, amount_minor=20_000, month=OCTOBER,
               scope=Budget.Scope.HOUSEHOLD, household=household)

    summary = dashboard_budget_summary(owner.user, today=MID_OCTOBER)
    [meter] = summary.meters

    # Private Groceries ($500 of $800) plus household Dining ($60 of $200); household Groceries drops out.
    assert (meter.spent_minor, meter.amount_minor) == (56_000, 100_000)
    # The per-budget list keeps all three budgets.
    assert summary.count == 3
    # Household Groceries is over ($400 of $300), but the private budget counts for the category: no note.
    assert summary.over_count == 1
    assert meter.over_category_count == 0
    assert "data-over-note" not in _home(owner, MID_OCTOBER)


def test_fallback_meter_notes_how_many_categories_are_over_even_with_money_left():
    """#866 criterion 5: the sum nets categories against each other; the note does not."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    rows = (("Groceries", 12_000, 10_000), ("Dining", 11_000, 10_000), ("Utilities", 1_000, 100_000))
    for index, (name, spent, amount) in enumerate(rows):
        category = household.categories.get(name=name)
        _spend(owner, checking, -spent, category, tag=str(index))
        add_budget(owner, category=category, amount_minor=amount, month=OCTOBER)

    [meter] = dashboard_budget_summary(owner.user, today=MID_OCTOBER).meters

    assert (meter.fallback, meter.over_budget, meter.over_category_count) == (True, False, 2)
    body = _home(owner, MID_OCTOBER)
    assert "$960.00 left" in body
    assert ">2 categories over budget</p>" in body


def test_fallback_meter_note_says_one_category_and_hides_when_none_is_over():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    dining = household.categories.get(name="Dining")
    _spend(owner, checking, -5_000, groceries)
    add_budget(owner, category=groceries, amount_minor=10_000, month=OCTOBER)
    add_budget(owner, category=dining, amount_minor=10_000, month=OCTOBER)

    body = _home(owner, MID_OCTOBER)
    assert "data-over-note" not in body

    _spend(owner, checking, -15_000, dining, tag="d")
    assert ">1 category over budget</p>" in _home(owner, MID_OCTOBER)


def test_overall_meter_has_no_over_category_note():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    dining = household.categories.get(name="Dining")
    _spend(owner, checking, -15_000, dining)
    add_budget(owner, category=dining, amount_minor=10_000, month=OCTOBER)
    add_budget(owner, category=None, amount_minor=100_000, month=OCTOBER)

    assert "data-over-note" not in _home(owner, MID_OCTOBER)


@pytest.mark.parametrize("september_minor, available_minor", [(20_000, 0), (30_000, -10_000)])
def test_over_budget_categories_rank_by_over_by_ratio_with_zero_available_first(september_minor, available_minor):
    """#866 criterion 4: not by name, not by over-by amount, but over-by / available, largest first."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    dining = household.categories.get(name="Dining")
    utilities = household.categories.get(name="Utilities")
    # Utilities: $200 or $300 spent on a $100 rollover budget in September carries in $100 or $200 of
    # overspend, leaving exactly $0 or -$100 available in October; any spend there ranks first.
    tx = make_transaction(owner, checking, amount_minor=-september_minor, transaction_date=date(2026, 9, 10),
                          fingerprint="6" * 64)
    assign_category(owner, tx.pk, utilities.pk)
    add_budget(owner, category=utilities, amount_minor=10_000, month=date(2026, 9, 1), rollover=True)
    _spend(owner, checking, -100, utilities, tag="u")
    # Groceries: $20 over on $40 (ratio 1/2). Dining: $50 over on $1,000 (ratio 1/20), the larger amount.
    _spend(owner, checking, -6_000, groceries, tag="g")
    add_budget(owner, category=groceries, amount_minor=4_000, month=OCTOBER)
    _spend(owner, checking, -105_000, dining, tag="d")
    add_budget(owner, category=dining, amount_minor=100_000, month=OCTOBER)

    summary = dashboard_budget_summary(owner.user, today=MID_OCTOBER)

    assert [card.available_minor for card in summary.top_cards if card.name == "Utilities"] == [available_minor]
    assert [card.name for card in summary.top_cards] == ["Utilities", "Groceries", "Dining"]
    assert [card.name for card in summary.attention_cards] == ["Utilities", "Groceries", "Dining"]


def test_over_budget_ratio_ties_fall_back_to_name_and_rank_above_near_limit():
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    rows = (("Utilities", 9_000, 10_000), ("Groceries", 3_000, 2_000), ("Dining", 15_000, 10_000))
    for index, (name, spent, amount) in enumerate(rows):
        category = household.categories.get(name=name)
        _spend(owner, checking, -spent, category, tag=str(index))
        add_budget(owner, category=category, amount_minor=amount, month=OCTOBER)

    summary = dashboard_budget_summary(owner.user, today=MID_OCTOBER)

    # Dining and Groceries are both half over, so name order; Utilities at 90% follows.
    assert [card.name for card in summary.top_cards] == ["Dining", "Groceries", "Utilities"]
