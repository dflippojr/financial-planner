"""The recurring monthly total is the annual total / 12, rounded half-even (#507). Synthetic data only."""

from datetime import date

import pytest
from django.test import Client
from django.urls import reverse

from finance.models import RecurringSeries, monthly_from_annual_minor
from finance.recurring_services import confirmed_totals
from finance.year_end import year_end_report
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
    assert {row.series_id for row in _year_end(member).rows} == {first.pk, last.pk}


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
