"""File rows on or after a transactions-mode cut-over import as provisional (#923).

A provisional row counts like any other row until SimpleFIN sends the same
transaction: same account, same amount, same day as SimpleFIN dates it (a card
export's posted day). That SimpleFIN row always imports, and it retires
(archives) exactly one provisional row, so identical purchases match one for
one. All data is synthetic.
"""

from datetime import date

import pytest

from finance.models import Account, ImportBatch, Transaction
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, HUNTINGTON, Row

CUTOVER = date(2026, 10, 1)
SF = ImportBatch.Source.SIMPLEFIN
CARD = ImportBatch.Source.APPLE_CARD
CAFE = Row(date(2026, 10, 5), -1500, "SYN CAFE", "", "")


def _card():
    owner = ledger.make_member()
    household = ledger.make_household(owner)
    card = ledger.make_account(owner, Account.Type.CREDIT_CARD, household=household)
    connection = ledger.link_simplefin(owner, card, CUTOVER)
    return owner, card, connection


def _active(account):
    rows = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE)
    return sorted(rows.values_list("transaction_date", "amount_minor", "import_batch__source"))


def _provisional(account):
    return Transaction.objects.filter(
        account=account, status=Transaction.Status.ACTIVE, provisional_day__isnull=False
    )


def _retired(account):
    return Transaction.objects.filter(
        account=account, status=Transaction.Status.ARCHIVED, retired_by__isnull=False
    )


@pytest.mark.django_db
def test_one_simplefin_row_retires_the_matching_provisional_row():
    owner, card, connection = _card()
    imported = ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    assert imported.new_count == 1
    assert list(_provisional(card).values_list("provisional_day", flat=True)) == [CAFE.day]

    ledger.sync(owner, connection, [("cafe", CAFE)])

    assert _active(card) == [(CAFE.day, -1500, SF)]
    retired = _retired(card).get()
    assert retired.import_batch.source == CARD
    assert retired.retired_by.import_batch.source == SF
    assert retired.retired_by.status == Transaction.Status.ACTIVE


@pytest.mark.django_db
def test_two_identical_purchases_retire_against_two_simplefin_rows():
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE, CAFE])
    assert _provisional(card).count() == 2

    ledger.sync(owner, connection, [("cafe-1", CAFE), ("cafe-2", CAFE)])

    assert _active(card) == [(CAFE.day, -1500, SF), (CAFE.day, -1500, SF)]
    assert _retired(card).count() == 2
    # Each SimpleFIN row retires its own provisional row.
    assert _retired(card).values("retired_by").distinct().count() == 2


@pytest.mark.django_db
def test_two_identical_purchases_against_one_simplefin_row_leave_one_provisional():
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE, CAFE])

    ledger.sync(owner, connection, [("cafe-1", CAFE)])

    assert _active(card) == [(CAFE.day, -1500, CARD), (CAFE.day, -1500, SF)]
    assert _provisional(card).count() == 1
    assert _retired(card).count() == 1


@pytest.mark.django_db
def test_a_card_row_matches_by_its_posted_day_not_its_transaction_day():
    owner, card, connection = _card()
    posted_later = Row(date(2026, 10, 3), -1500, "SYN CAFE", "", "", posted=date(2026, 10, 5))
    ledger.import_rows(owner, card, APPLE_CARD, [posted_later])
    assert list(_provisional(card).values_list("transaction_date", "provisional_day")) == [
        (date(2026, 10, 3), date(2026, 10, 5))
    ]

    # Another purchase of the same amount, dated the transaction day: not a match.
    ledger.sync(owner, connection, [("other", Row(date(2026, 10, 3), -1500, "SYN SF OTHER", "", ""))])
    assert _provisional(card).count() == 1
    assert not _retired(card).exists()

    ledger.sync(owner, connection, [
        ("other", Row(date(2026, 10, 3), -1500, "SYN SF OTHER", "", "")),
        ("cafe", Row(date(2026, 10, 5), -1500, "SYN SF CAFE", "", "")),
    ])
    assert _active(card) == [(date(2026, 10, 3), -1500, SF), (date(2026, 10, 5), -1500, SF)]
    assert _retired(card).count() == 1


@pytest.mark.django_db
def test_a_file_imported_after_simplefin_sent_the_row_adds_nothing():
    owner, card, connection = _card()
    ledger.sync(owner, connection, [("cafe", CAFE)])

    imported = ledger.import_rows(owner, card, APPLE_CARD, [CAFE])

    assert (imported.new_count, imported.duplicate_count) == (0, 1)
    assert _active(card) == [(CAFE.day, -1500, SF)]


@pytest.mark.django_db
def test_reimporting_a_file_after_its_rows_retired_adds_nothing():
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE, CAFE])
    ledger.sync(owner, connection, [("cafe-1", CAFE), ("cafe-2", CAFE)])

    again = ledger.import_rows(owner, card, APPLE_CARD, [CAFE, CAFE])

    assert again.new_count == 0
    assert _active(card) == [(CAFE.day, -1500, SF), (CAFE.day, -1500, SF)]


@pytest.mark.django_db
def test_a_checking_file_row_matches_by_its_date():
    owner = ledger.make_member()
    ledger.make_household(owner)
    checking = ledger.make_account(owner, Account.Type.CHECKING)
    connection = ledger.link_simplefin(owner, checking, CUTOVER)
    grocer = Row(date(2026, 10, 7), -2200, "SYN GROCER", "", "")
    ledger.import_rows(owner, checking, HUNTINGTON, [grocer])

    ledger.sync(owner, connection, [("grocer", grocer)])

    assert _active(checking) == [(grocer.day, -2200, SF)]
    assert _retired(checking).count() == 1


# Counting while provisional (acceptance criterion 2) -------------------------

OCTOBER = (date(2026, 10, 1), date(2026, 10, 31))
SNACK = Row(date(2026, 10, 7), -2500, "SYN SNACK", "", "")


def _october_totals(owner):
    from django.urls import reverse

    from finance.budget_services import budget_coverage
    from finance.spending_trends import spending_by_category_report
    from tests.test_simplefin import signed_in

    report = spending_by_category_report(owner, date_from=OCTOBER[0], date_to=OCTOBER[1])
    coverage = budget_coverage(owner.user, OCTOBER[0])
    home = signed_in(owner).get(reverse("home"), {
        "date_from": OCTOBER[0].isoformat(), "date_to": OCTOBER[1].isoformat(), "grouping": "month",
    })
    return {
        "categories": {row.name: row.spending_minor for row in report.rows if row.spending_minor},
        "budgeted": coverage.budgeted_minor,
        "budget_total": coverage.total_spending_minor,
        "home": home.context["report"].summary.spending_minor,
    }


@pytest.mark.django_db
def test_provisional_rows_count_in_category_spending_budgets_and_home_before_and_after_retiring():
    from finance.budget_services import save_budget
    from finance.models import Budget, Category

    owner, card, connection = _card()
    uncategorized = Category.objects.get(household=card.household, code=Category.Code.UNCATEGORIZED)
    save_budget(owner.user, {
        "scope": Budget.Scope.HOUSEHOLD, "category": uncategorized, "amount_minor": 100_000,
        "effective_month": OCTOBER[0], "rollover_enabled": False,
    })
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE, SNACK])
    expected = {"categories": {"Uncategorized": 4000}, "budgeted": 4000, "budget_total": 4000, "home": 4000}

    assert _provisional(card).count() == 2
    assert _october_totals(owner) == expected

    ledger.sync(owner, connection, [("cafe", CAFE)])

    assert _provisional(card).count() == 1
    assert _october_totals(owner) == expected


# Flags (acceptance criteria 4 and 5) -----------------------------------------


def _flagged_list(owner):
    from django.urls import reverse

    from tests.test_simplefin import signed_in

    page = signed_in(owner).get(reverse("transaction-list"), {"provisional": "flagged"})
    return [row.description for row in page.context["page"].object_list], page.content.decode()


@pytest.mark.django_db
def test_a_provisional_row_overtaken_by_a_later_simplefin_row_is_flagged_and_still_counts():
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE, SNACK])
    assert _flagged_list(owner)[0] == []

    # SimpleFIN sends 10-06, after the cafe row but before the snack row.
    ledger.sync(owner, connection, [("later", Row(date(2026, 10, 6), -100, "SYN SF LATER", "", ""))])

    descriptions, page = _flagged_list(owner)
    assert descriptions == ["SYN CAFE"]
    assert "Provisional · not matched" in page
    assert ledger.totals(owner, [card]).spending == 1500 + 2500 + 100
    from finance.provisional_rows import overtaken_q

    assert list(
        Transaction.objects.filter(overtaken_q(), account=card).values_list("transaction_date", flat=True)
    ) == [CAFE.day]


@pytest.mark.django_db
def test_a_gap_row_needs_confirmation_and_confirming_it_keeps_it_retirable():
    from django.urls import reverse

    from finance.models import AuditEvent
    from tests.test_simplefin import signed_in

    owner, card, connection = _card()
    ledger.sync(owner, connection, [
        ("early", Row(date(2026, 10, 2), -100, "SYN SF EARLY", "", "")),
        ("late", Row(date(2026, 10, 9), -200, "SYN SF LATE", "", "")),
    ])
    imported = ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    assert imported.new_count == 1
    row = Transaction.objects.get(import_batch=imported.batch)
    assert (row.provisional_day, row.needs_gap_confirmation) == (CAFE.day, True)
    descriptions, page = _flagged_list(owner)
    assert descriptions == ["SYN CAFE"]
    assert "Provisional · confirm gap" in page

    response = signed_in(owner).post(reverse("transaction-confirm-gap", args=(row.pk,)))

    assert response.status_code == 302
    row.refresh_from_db()
    assert (row.status, row.provisional_day, row.needs_gap_confirmation) == ("active", CAFE.day, False)
    assert row.gap_confirmed_at is not None
    assert AuditEvent.objects.filter(target_type="transaction", target_id=str(row.pk), action="record_edited").exists()
    # A confirmed gap row has no flag left to show.
    assert _flagged_list(owner)[0] == []

    ledger.sync(owner, connection, [
        ("early", Row(date(2026, 10, 2), -100, "SYN SF EARLY", "", "")),
        ("cafe", CAFE),
        ("late", Row(date(2026, 10, 9), -200, "SYN SF LATE", "", "")),
    ])

    row.refresh_from_db()
    assert row.status == Transaction.Status.ARCHIVED and row.retired_by is not None
    assert ledger.totals(owner, [card]).spending == 100 + 1500 + 200


@pytest.mark.django_db
def test_a_member_who_cannot_see_the_account_cannot_confirm_its_gap_row():
    from django.core.exceptions import PermissionDenied

    from finance.provisional_rows import confirm_gap_row

    owner, card, connection = _card()
    ledger.sync(owner, connection, [("late", Row(date(2026, 10, 9), -200, "SYN SF LATE", "", ""))])
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    row = Transaction.objects.get(account=card, needs_gap_confirmation=True)
    stranger = ledger.make_member("stranger")
    ledger.make_household(stranger)

    with pytest.raises(PermissionDenied):
        confirm_gap_row(stranger, row.pk)

    row.refresh_from_db()
    assert row.needs_gap_confirmation is True


# The #743 recovery case under the new rule (acceptance criterion 7) ----------


@pytest.mark.django_db
def test_a_file_that_filled_a_failing_links_days_retires_into_the_recovered_sync():
    from tests.test_csv_failing_link import _read_with_bank_error, _sync_payload

    owner, card, connection = _card()
    synced = [("a", Row(date(2026, 10, 2), -1100, "SYN SF COFFEE", "", ""))]
    ledger.sync(owner, connection, synced)
    _sync_payload(owner, connection, _read_with_bank_error())
    # The file covers 10-02 (already synced) through 10-08 while the link is failing.
    gap_rows = [
        Row(date(2026, 10, 2), -1100, "SYN COFFEE", "", ""),
        Row(date(2026, 10, 4), -300, "SYN GAP ONE", "", "", posted=date(2026, 10, 5)),
        Row(date(2026, 10, 6), -400, "SYN GAP TWO", "", ""),
        Row(date(2026, 10, 8), -700, "SYN NEVER SENT", "", ""),
    ]
    imported = ledger.import_rows(owner, card, APPLE_CARD, gap_rows)
    assert (imported.new_count, imported.duplicate_count) == (3, 1)
    assert imported.batch.owns_simplefin_through is None

    # The link recovers and SimpleFIN backfills two of the three days, then a later one.
    ledger.sync(owner, connection, synced + [
        ("g1", Row(date(2026, 10, 5), -300, "SYN SF GAP ONE", "", "")),
        ("g2", Row(date(2026, 10, 6), -400, "SYN SF GAP TWO", "", "")),
        ("c", Row(date(2026, 10, 10), -500, "SYN SF LATER", "", "")),
    ])

    assert _active(card) == [
        (date(2026, 10, 2), -1100, SF), (date(2026, 10, 5), -300, SF), (date(2026, 10, 6), -400, SF),
        (date(2026, 10, 8), -700, CARD), (date(2026, 10, 10), -500, SF),
    ]
    assert _retired(card).count() == 2
    from finance.provisional_rows import overtaken_q

    assert list(Transaction.objects.filter(overtaken_q(), account=card).values_list("description", flat=True)) == [
        "SYN NEVER SENT"
    ]
    assert ledger.totals(owner, [card]).spending == 1100 + 300 + 400 + 700 + 500


@pytest.mark.django_db
def test_a_row_on_a_day_simplefin_sent_other_rows_for_is_provisional_not_a_gap_row():
    """Only a day with no SimpleFIN row is a gap; here the row is overtaken at once and flagged."""
    owner, card, connection = _card()
    ledger.sync(owner, connection, [
        ("same-day", Row(CAFE.day, -100, "SYN SF SAME DAY", "", "")),
        ("late", Row(date(2026, 10, 9), -200, "SYN SF LATE", "", "")),
    ])

    imported = ledger.import_rows(owner, card, APPLE_CARD, [CAFE])

    row = Transaction.objects.get(import_batch=imported.batch)
    assert (row.provisional_day, row.needs_gap_confirmation) == (CAFE.day, False)
    assert _flagged_list(owner)[0] == ["SYN CAFE"]
