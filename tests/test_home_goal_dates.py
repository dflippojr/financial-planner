"""Home's savings goal table: target date, remaining amount and percent saved (#861)."""

import re
from datetime import date
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse

from finance.models import SavingsGoal
from tests.test_projection import make_household, make_person

HOME_QUERY = {"date_from": "2026-09-01", "date_to": "2026-10-01", "grouping": "month", "horizon": "3"}


def goal_section(html):
    match = re.search(r'<section aria-labelledby="scenario-goals-heading".*?</section>', html, re.S)
    assert match, "savings goal section missing"
    return match.group(0)


def table_rows(section):
    headers = [re.sub(r"<[^>]+>|\s+", " ", cell).strip() for cell in re.findall(r"<th[^>]*>(.*?)</th>", section, re.S)]
    body_match = re.search(r"<tbody>(.*?)</tbody>", section, re.S)
    assert body_match, "goal table body missing"
    body = body_match.group(1)
    rows = [
        [re.sub(r"<[^>]+>", "", cell).strip() for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        for row in re.findall(r"<tr>(.*?)</tr>", body, re.S)
    ]
    return headers, rows


def make_world():
    owner = make_person("owner")
    partner = make_person("partner")
    household = make_household(owner, partner)
    SavingsGoal.objects.create(
        owner=owner,
        name="Synthetic emergency",
        target_amount_minor=100000,
        target_date=date(2026, 12, 15),
        manual_amount_minor=12345,
        manual_amount_date=date(2026, 10, 1),
    )
    SavingsGoal.objects.create(
        owner=owner,
        scope=SavingsGoal.Scope.HOUSEHOLD,
        household=household,
        name="Synthetic shared trip",
        target_amount_minor=50000,
        target_date=date(2027, 3, 1),
        manual_amount_minor=50000,
        manual_amount_date=date(2026, 10, 1),
    )
    return owner, partner


def home_html(person):
    client = Client()
    client.force_login(person.user)
    page = client.get(reverse("home"), HOME_QUERY)
    assert page.status_code == 200
    return page.content.decode()


@pytest.mark.django_db
@patch("finance.dashboard_views.timezone.localdate", return_value=date(2026, 10, 1))
def test_home_goal_table_shows_target_remaining_and_percent(_localdate):
    owner, _partner = make_world()
    section = goal_section(home_html(owner))
    headers, rows = table_rows(section)
    assert headers == ["Goal", "Target date", "Remaining", "Saved"]
    assert rows == [
        ["Synthetic emergency", "2026-12-15", "$876.55", "12%"],
        ["Synthetic shared trip", "2027-03-01", "$0.00", "100%"],
    ]
    assert "Baseline date" not in section
    assert "Scenario date" not in section
    assert "under the baseline and the scenario" not in section


@pytest.mark.django_db
@patch("finance.dashboard_views.timezone.localdate", return_value=date(2026, 10, 1))
def test_home_goal_table_hides_another_members_private_goal(_localdate):
    _owner, partner = make_world()
    html = home_html(partner)
    _headers, rows = table_rows(goal_section(html))
    assert rows == [["Synthetic shared trip", "2027-03-01", "$0.00", "100%"]]
    assert "Synthetic emergency" not in html
    assert "$876.55" not in html
