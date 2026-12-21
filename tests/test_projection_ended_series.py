"""Projections leave out a recurring series that may have ended (#975)."""

from datetime import date

import pytest

from finance.models import RecurringSeries, RecurringSeriesMember
from finance.planning_services import projected_months_for
from tests.test_projection import make_account, make_household, make_person, make_transaction


TODAY = date(2026, 12, 15)


def _monthly_series(person, account, charge_dates, *, amount_minor=-4000, name="Synthetic gym", fingerprint="e"):
    series = RecurringSeries.objects.create(
        person=person,
        merchant_key=name.lower(),
        display_name=name,
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=amount_minor,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint=fingerprint * 64,
    )
    for index, charge_date in enumerate(charge_dates):
        txn = make_transaction(
            person,
            account,
            transaction_date=charge_date,
            amount_minor=amount_minor,
            fingerprint=f"{fingerprint}{index:02d}".ljust(64, "0"),
        )
        RecurringSeriesMember.objects.create(series=series, transaction=txn)
    return series


@pytest.mark.django_db
def test_a_series_last_charged_13_months_ago_adds_nothing_to_a_12_month_projection():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    _monthly_series(owner, account, [date(2025, 10, 15), date(2025, 11, 15)])

    months = projected_months_for(owner, today=TODAY, horizon=12)

    assert sum(month.spending_minor for month in months) == 0
