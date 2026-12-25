"""The bills calendar's past days: one read of the posted transactions, grouped by day (#1062)."""

from datetime import date

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance.bills_calendar import build_month
from finance.models import Account, Transaction
from tests.test_bills_calendar import make_account, make_household, make_person, make_transaction


def _archive(row):
    row.status = row.Status.ARCHIVED
    row.archived_at = timezone.now()
    row.save(update_fields=("status", "archived_at"))


@pytest.fixture
def ledger():
    """Two members' October rows, created out of date order so ids and dates disagree."""
    owner = make_person("owner")
    member = make_person("member")
    outsider = make_person("outsider")
    household = make_household(owner, member)
    other_household = make_household(outsider, name="Synthetic Other Household")
    shared_kwargs = {"scope": Account.Scope.HOUSEHOLD, "household": household}
    mine = make_account(owner, name="Owner Checking")
    shared = make_account(owner, name="Shared Checking", **shared_kwargs)
    lent = make_account(member, name="Lent Savings", share_mode=Account.ShareMode.LENT, **shared_kwargs)
    loan = make_account(owner, name="Shared Loan", account_type=Account.Type.LOAN, **shared_kwargs)
    closed = make_account(owner, name="Shared Closed", **shared_kwargs)
    theirs = make_account(member, name="Member Checking")
    outside = make_account(
        outsider, name="Outside Checking", scope=Account.Scope.HOUSEHOLD, household=other_household
    )

    def post(account, day, description, amount_minor=-2500, month=10):
        return make_transaction(
            account.owner,
            account,
            transaction_date=date(2026, month, day),
            amount_minor=amount_minor,
            description=description,
        )

    post(shared, 27, "Late shared")
    post(mine, 5, "Zulu mine")
    post(shared, 5, "Alpha shared", amount_minor=9_000)
    post(theirs, 5, "Hidden member row")
    post(outside, 5, "Hidden outsider row")
    post(lent, 5, "Mike lent")
    post(loan, 5, "Loan payment")
    post(mine, 5, "Alpha mine")
    post(mine, 1, "First mine")
    post(shared, 1, "First shared")
    post(closed, 5, "Closed account row")
    neutral = post(shared, 5, "Neutral activity")
    Transaction.objects.filter(pk=neutral.pk).update(kind=Transaction.Kind.INVESTMENT_ACTIVITY)
    _archive(post(shared, 5, "Archived row"))
    _archive(closed)
    post(mine, 28, "Posted on the 28th")
    post(mine, 31, "Last day mine")
    post(mine, 30, "September mine", month=9)
    post(mine, 1, "November mine", month=11)
    return {"owner": owner, "member": member, "outsider": outsider}


def _past_items(principal, *, today=date(2026, 10, 28), scope="", month=10):
    calendar = build_month(principal, year=2026, month=month, today=today, scope=scope)
    return {row.date.day: [item.name for item in row.items] for row in calendar.days if row.past and row.items}


def _posted_reads(principal, *, today, scope=""):
    """How many queries `build_month` runs in all, and how many of them read posted rows for the month's days."""
    with CaptureQueriesContext(connection) as queries:
        build_month(principal, year=2026, month=10, today=today, scope=scope)
    table = f'FROM "{Transaction._meta.db_table}"'
    reads = [
        query["sql"]
        for query in queries.captured_queries
        if table in query["sql"] and '"fingerprint"' in query["sql"] and "2026-10-" in query["sql"]
    ]
    return len(queries), len(reads)


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["", "household", "private"])
def test_the_number_of_queries_does_not_grow_with_the_days_that_passed(ledger, scope):
    early, early_reads = _posted_reads(ledger["owner"], today=date(2026, 10, 2), scope=scope)
    late, late_reads = _posted_reads(ledger["owner"], today=date(2026, 10, 28), scope=scope)

    assert (early_reads, late_reads) == (1, 1)
    assert early == late


@pytest.mark.django_db
@pytest.mark.parametrize("today", [date(2026, 10, 1), date(2026, 9, 15)])
def test_no_posted_rows_are_read_when_no_day_of_the_month_has_passed(ledger, today):
    _all, reads = _posted_reads(ledger["owner"], today=today)

    assert reads == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("who", "scope", "expected"),
    [
        (
            "owner",
            "",
            {
                1: ["First mine", "First shared"],
                5: ["Zulu mine", "Alpha shared", "Mike lent", "Loan payment", "Alpha mine"],
                27: ["Late shared"],
            },
        ),
        (
            "owner",
            "household",
            {1: ["First shared"], 5: ["Alpha shared", "Mike lent"], 27: ["Late shared"]},
        ),
        ("owner", "private", {1: ["First mine"], 5: ["Zulu mine", "Alpha mine"]}),
        (
            "member",
            "",
            {
                1: ["First shared"],
                5: ["Alpha shared", "Hidden member row", "Mike lent", "Loan payment"],
                27: ["Late shared"],
            },
        ),
        ("member", "private", {5: ["Hidden member row"]}),
        ("outsider", "", {5: ["Hidden outsider row"]}),
        ("outsider", "private", {}),
    ],
)
def test_each_past_day_lists_the_visible_posted_rows_in_id_order(ledger, who, scope, expected):
    assert _past_items(ledger[who], scope=scope) == expected


@pytest.mark.django_db
def test_a_finished_month_shows_its_last_day_and_no_neighbouring_month(ledger):
    shown = _past_items(ledger["owner"], today=date(2026, 12, 3))

    assert list(shown) == [1, 5, 27, 28, 31]
    assert shown[31] == ["Last day mine"]


@pytest.mark.django_db
def test_a_posted_row_keeps_its_amount_account_and_link(ledger):
    calendar = build_month(ledger["owner"], year=2026, month=10, today=date(2026, 10, 28), scope="household")
    row = Transaction.objects.get(description="Alpha shared")

    assert vars(calendar.days[4].items[0]) == {
        "name": "Alpha shared",
        "kind": "actual",
        "source": "actual",
        "source_id": row.pk,
        "account_id": row.account_id,
        "amount_minor": 9_000,
        "amount_display": "90.00 USD",
        "url": reverse("transaction-edit", args=[row.pk]),
        "expected": False,
    }
