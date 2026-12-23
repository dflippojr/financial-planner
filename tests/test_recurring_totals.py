"""The recurring monthly total is the annual total / 12, rounded half-even (#507). Synthetic data only."""

import csv
import io
from unittest.mock import patch
from datetime import date
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse

from finance.models import Account, RecurringSeries, monthly_from_annual_minor
from finance.recurring_services import confirmed_totals
from finance.year_end import iter_csv_bytes, year_end_report
from tests.page_payload import json_script_payload
from tests.test_recurring_review import (
    TODAY,
    _page,
    _shared_bill,
    add_member,
    make_account,
    make_household,
    make_person,
    make_series,
    make_transaction,
)


@pytest.mark.parametrize(("annual", "monthly"), [(12012, 1001), (6, 0), (18, 2), (30, 2), (57057, 4755)])
def test_monthly_is_annual_over_twelve_rounded_half_even(annual, monthly):
    assert monthly_from_annual_minor(annual) == monthly


def _confirmed(owner, account, cadence, name):
    series = make_series(owner, name=name, cadence=cadence, typical_minor=-1001)
    add_member(series, make_transaction(owner, account, transaction_date=date(2025, 6, 2), amount_minor=-1001, description=name))
    return series


@pytest.mark.django_db
def test_three_quarterly_series_total_matches_the_annual_total():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = [_confirmed(owner, account, RecurringSeries.Cadence.QUARTERLY, f"Synthetic Quarterly {name}") for name in "ABC"]

    assert confirmed_totals(series) == (1001, 12012)


@pytest.mark.django_db
def test_mixed_cadence_total_agrees_on_the_page_and_the_year_end_report():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    for cadence in (RecurringSeries.Cadence.WEEKLY, RecurringSeries.Cadence.QUARTERLY, RecurringSeries.Cadence.ANNUAL):
        _confirmed(owner, account, cadence, f"Synthetic {cadence.title()}")
    # 52,052 + 4,004 + 1,001 = 57,057 a year; / 12 = 4,754.75. Flooring each
    # series (4,337 + 333 + 83) would show 4,753.
    client = Client()
    client.force_login(owner.user)

    page = client.get(reverse("recurring-review"))
    payload = json_script_payload(page.content.decode(), "recurring-chart-data")
    report = year_end_report(owner, year=2025, scope="", today=date(2026, 3, 1))

    assert (page.context["monthly_minor"], page.context["annual_minor"]) == (4755, 57057)
    assert (payload["monthly_minor"], payload["annual_minor"]) == (4755, 57057)
    assert "47.55" in page.context["monthly_display"]
    assert (report.recurring.monthly_minor, report.recurring.annual_minor) == (4755, 57057)
    assert sorted(item["monthly_minor"] for item in payload["series"]) == [83, 334, 4338]


# Two members (#862): year-end counts each household bill once, like the Recurring page.


def _year_end(person, scope=""):
    return year_end_report(person, year=2026, scope=scope, today=TODAY).recurring


def _page_totals(person):
    page = _page(person)
    return page.context["monthly_minor"], page.context["annual_minor"]


@pytest.mark.django_db
def test_two_copies_of_one_household_bill_count_once_on_year_end_and_the_page_for_each_member():
    # (a) The member holds two confirmed copies of the owner's $60/month joint
    # internet bill: May and July, then August and September. The owner's copy
    # (July to September) links them into one bill; the page keeps both as rows.
    owner, member, _outsider, linking = _shared_bill()
    shared = linking.members.first().transaction.account
    by_month = {row.transaction.transaction_date.month: row.transaction for row in linking.members.all()}
    may = make_transaction(owner, shared, transaction_date=date(2026, 5, 12), amount_minor=-6000, description="Synthetic Internet")
    first = make_series(member, name="Synthetic Internet A", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    last = make_series(member, name="Synthetic Internet C", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(first, may)
    add_member(first, by_month[7])
    add_member(last, by_month[8])
    add_member(last, by_month[9])

    for person in (owner, member):
        # Year-end first: loading the page refreshes the series.
        year_end = _year_end(person)
        assert (year_end.monthly_minor, year_end.annual_minor) == (6000, 72000)
        assert _page_totals(person) == (6000, 72000)
        year_end = _year_end(person)
        assert (year_end.monthly_minor, year_end.annual_minor) == (6000, 72000)
    # One row per counted bill, so the rows and the CSV add up to the total.
    rows = _year_end(member).rows
    assert len(rows) == 1
    assert sum(row.annual_minor for row in rows) == 72000
    exported = list(csv.DictReader(io.StringIO(b"".join(iter_csv_bytes(year_end_report(member, year=2026, today=TODAY), "recurring")).decode())))
    assert sum(Decimal(row["annual_cost"]) for row in exported) == Decimal("720.00")


@pytest.mark.django_db
def test_a_household_bill_only_the_other_member_confirmed_counts_the_same_on_year_end_and_the_page():
    # (b) Only the owner confirmed the joint bill; the member sees it on their Recurring page.
    _owner, member, _outsider, _series = _shared_bill()

    year_end = _year_end(member)
    assert (year_end.monthly_minor, year_end.annual_minor) == (6000, 72000)
    assert _page_totals(member) == (6000, 72000)
    year_end = _year_end(member, scope="household")
    assert (year_end.monthly_minor, year_end.annual_minor) == (6000, 72000)
    assert _year_end(member, scope="private").annual_minor == 0


@pytest.mark.django_db
def test_a_household_only_year_end_still_excludes_a_private_subscription():
    owner, member, _outsider, series = _shared_bill()
    copy = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for row in series.members.all():
        add_member(copy, row.transaction)
    private = make_account(member, name="Synthetic Member Private")
    streaming = make_series(member, name="Synthetic Streaming", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1500)
    for month in (7, 8, 9):
        add_member(
            streaming,
            make_transaction(
                member, private, transaction_date=date(2026, month, 20), amount_minor=-1500, description="Synthetic Streaming"
            ),
        )

    assert _page_totals(member) == (7500, 90000)
    unconfined = _year_end(member)
    assert (unconfined.monthly_minor, unconfined.annual_minor) == (7500, 90000)
    household = _year_end(member, scope="household")
    assert (household.monthly_minor, household.annual_minor) == (6000, 72000)
    assert streaming.pk not in {row.series_id for row in household.rows}
    private_only = _year_end(member, scope="private")
    assert (private_only.monthly_minor, private_only.annual_minor) == (1500, 18000)
    # The owner never sees the member's private subscription.
    assert _year_end(owner).annual_minor == 72000


@pytest.mark.django_db
def test_an_eligible_copy_keeps_a_household_bill_on_year_end_priced_by_its_newest_copy():
    # The owner's copy also holds a later charge in a joint loan account, which
    # year-end's cash-flow accounts leave out. The member's own copy sits wholly
    # in joint checking, so the bill still counts, and as the page counts it:
    # from the owner's copy, whose charge is the latest (liaison, #870 round 4).
    owner, member, _outsider, series = _shared_bill()
    household = series.members.first().transaction.account.household
    loan = make_account(
        owner, name="Synthetic Joint Loan", account_type=Account.Type.LOAN, scope=Account.Scope.HOUSEHOLD, household=household
    )
    RecurringSeries.objects.filter(pk=series.pk).update(typical_amount_minor=-7000)
    add_member(
        series,
        make_transaction(owner, loan, transaction_date=date(2026, 10, 1), amount_minor=-7000, description="Synthetic Internet"),
    )
    copy = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for row in series.members.exclude(transaction__account=loan):
        add_member(copy, row.transaction)

    year_end = _year_end(member)
    assert (year_end.monthly_minor, year_end.annual_minor) == (7000, 84000)
    assert [row.series_id for row in year_end.rows] == [series.pk]
    with patch("finance.recurring_views.refresh_recurring_series"):
        assert _page_totals(member) == (7000, 84000)


# The class (#862 review rounds 2 and 3): which copy shows and counts a household
# bill is chosen only from copies inside the report's accounts. A joint loan
# account sits outside year-end's cash-flow accounts. Every copy is the same
# $60/month bill over joint checking charges from June to September.

GRID_HOLDERS = {
    "viewer": ("viewer",),
    "other": ("other",),
    "both": ("viewer", "other"),
    "viewer twice": ("viewer", "viewer"),
    "two others": ("other", "third"),
}
GRID_POSITIONS = (
    "all in checking",
    "newest has a loan charge",
    "newest at $70 has a loan charge",
    "oldest has a loan charge",
    "bridge has a loan charge",
)
MONTHS = (6, 7, 8, 9)


def _grid_bill(holders, position):
    people = {name: make_person(name) for name in ("viewer", "other", "third", "bridger")}
    household = make_household(*people.values())
    checking = make_account(people["other"], name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    loan = make_account(
        people["other"], name="Synthetic Joint Loan", account_type=Account.Type.LOAN,
        scope=Account.Scope.HOUSEHOLD, household=household,
    )

    def charge(account, month, amount_minor=-6000):
        return make_transaction(
            people["other"], account, transaction_date=date(2026, month, 12), amount_minor=amount_minor,
            description="Synthetic Internet",
        )

    paid = {month: charge(checking, month) for month in MONTHS}
    bridged = position == "bridge has a loan charge"
    if len(holders) == 1:
        spans = [MONTHS]
    elif bridged:
        spans = [MONTHS[:2], MONTHS[2:]]  # disjoint: only the bridge links them
    else:
        spans = [MONTHS[:2], MONTHS[1:]]  # share July
    repriced = position == "newest at $70 has a loan charge"
    copies = []
    for index, (holder, span) in enumerate(zip(holders, spans, strict=True)):
        newest = index == len(holders) - 1
        copy = make_series(
            people[holder], name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY,
            typical_minor=-7000 if repriced and newest else -6000, fingerprint=f"grid-{index}",
        )
        for month in span:
            add_member(copy, paid[month])
        copies.append(copy)
    if position == "newest has a loan charge":
        add_member(copies[-1], charge(loan, 10))
    elif repriced:
        add_member(copies[-1], charge(loan, 10, amount_minor=-7000))
    elif position == "oldest has a loan charge":
        add_member(copies[0], charge(loan, 5))
    elif bridged:
        bridge = make_series(
            people["bridger"], name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000,
            fingerprint="grid-bridge",
        )
        for month in (7, 8):
            add_member(bridge, paid[month])
        add_member(bridge, charge(loan, 10))
    a_copy_in_checking = len(holders) > 1 or position == "all in checking" or bridged
    # The page prices a bill from the copy with the latest charge (#488).
    annual = (84000 if repriced else 72000) if a_copy_in_checking else 0
    return people["viewer"], annual


@pytest.mark.django_db
@pytest.mark.parametrize("position", GRID_POSITIONS)
@pytest.mark.parametrize("holders", GRID_HOLDERS)
def test_year_end_shows_and_counts_a_household_bill_once_through_a_copy_inside_its_accounts(holders, position):
    viewer, annual = _grid_bill(GRID_HOLDERS[holders], position)
    # Independent of how copies group: the bill counts once exactly when one
    # copy sits wholly in joint checking and the report includes household
    # accounts, at the price of the copy with the latest charge, $70 when the
    # newest copy was repriced. Nothing here is private.
    expected = {"": annual, "household": annual, "private": 0}
    for scope, scope_annual in expected.items():
        report = _year_end(viewer, scope=scope)
        assert (report.monthly_minor, report.annual_minor) == (scope_annual // 12, scope_annual), scope
        assert sum(row.annual_minor for row in report.rows) == scope_annual, scope
        assert len(report.rows) == (1 if scope_annual else 0), scope
    if annual:
        # Whenever an eligible copy exists, year-end matches the page on the
        # same data. The page's refresh would reshape the viewer's own copies
        # first (one person's charge belongs to one of their series), so it is
        # held back here: this compares how each view counts the same copies.
        with patch("finance.recurring_views.refresh_recurring_series"):
            page = _page_totals(viewer)
        assert page == (annual // 12, annual)


@pytest.mark.django_db
def test_year_end_prices_a_household_bill_like_the_page_when_its_newest_copy_has_a_loan_charge():
    # The owner's copy is wholly in joint checking at $60/month. The member's
    # linked copy is $70/month and its newest charge sits in a joint loan
    # account. The page prices the bill from the copy with the latest charge,
    # $70; one copy is wholly eligible, so year-end must agree.
    owner, member, _outsider, series = _shared_bill()
    household = series.members.first().transaction.account.household
    loan = make_account(
        owner, name="Synthetic Joint Loan", account_type=Account.Type.LOAN, scope=Account.Scope.HOUSEHOLD, household=household
    )
    newer = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-7000)
    add_member(newer, series.members.order_by("transaction__transaction_date").last().transaction)
    add_member(
        newer,
        make_transaction(member, loan, transaction_date=date(2026, 10, 1), amount_minor=-7000, description="Synthetic Internet"),
    )

    for person in (owner, member):
        # Both views count the same copies: the page's refresh would reshape
        # the viewer's own copies first, so it is held back.
        with patch("finance.recurring_views.refresh_recurring_series"):
            page = _page_totals(person)
        report = _year_end(person)
        assert page == (7000, 84000)
        assert (report.monthly_minor, report.annual_minor) == page
        assert sum(row.annual_minor for row in report.rows) == 84000
