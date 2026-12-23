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


# Two different purchases of the same day and amount (#999) --------------------

BAKERY = Row(CAFE.day, CAFE.amount_minor, "SYN BAKERY", "", "")


def _descriptions(account):
    rows = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE)
    return sorted(rows.values_list("description", flat=True))


@pytest.mark.django_db
@pytest.mark.parametrize("files", [([CAFE], [BAKERY]), ([BAKERY], [CAFE]), ([CAFE], [CAFE, BAKERY])])
def test_files_that_each_hold_a_different_purchase_of_one_day_and_amount_keep_both(files):
    owner, card, _connection = _card()

    results = [ledger.import_rows(owner, card, APPLE_CARD, rows) for rows in (*files, *files)]

    assert _descriptions(card) == ["SYN BAKERY", "SYN CAFE"]
    # Each row is stored once; every repeat is reported as a duplicate.
    assert sum(result.new_count for result in results) == 2
    assert sum(result.duplicate_count for result in results) == 2 * sum(map(len, files)) - 2


@pytest.mark.django_db
@pytest.mark.parametrize("reimported", [[CAFE], [BAKERY], [CAFE, BAKERY], [BAKERY, CAFE]])
def test_a_reimport_adds_nothing_when_simplefin_retired_one_of_two_same_day_and_amount_rows(reimported):
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    ledger.import_rows(owner, card, APPLE_CARD, [BAKERY])
    ledger.sync(owner, connection, [("one", Row(CAFE.day, CAFE.amount_minor, "SYN SF ONE", "", ""))])
    assert _active(card) == [(CAFE.day, -1500, CARD), (CAFE.day, -1500, SF)]

    again = ledger.import_rows(owner, card, APPLE_CARD, reimported)

    assert (again.new_count, again.duplicate_count) == (0, len(reimported))
    assert _active(card) == [(CAFE.day, -1500, CARD), (CAFE.day, -1500, SF)]


@pytest.mark.django_db
def test_two_same_day_and_amount_rows_from_two_files_both_retire_into_the_sync():
    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    ledger.import_rows(owner, card, APPLE_CARD, [BAKERY])

    ledger.sync(owner, connection, [("cafe", CAFE), ("bakery", BAKERY)])

    assert _active(card) == [(CAFE.day, -1500, SF), (CAFE.day, -1500, SF)]
    assert _retired(card).count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize("sent", ["SYN CAFE", "SYN SF CAFE"])
@pytest.mark.parametrize("rows", [[CAFE, BAKERY], [BAKERY, CAFE]])
def test_one_simplefin_row_stands_for_only_one_file_row_even_when_it_shares_its_description(sent, rows):
    owner, card, connection = _card()
    ledger.sync(owner, connection, [("cafe", Row(CAFE.day, CAFE.amount_minor, sent, "", ""))])

    imported = ledger.import_rows(owner, card, APPLE_CARD, rows)

    assert (imported.new_count, imported.duplicate_count) == (1, 1)
    assert _active(card) == [(CAFE.day, -1500, CARD), (CAFE.day, -1500, SF)]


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
    from finance.provisional_flags import overtaken_q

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
    from finance.provisional_flags import overtaken_q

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


# What retiring a row does to what the member added (review of #923) ----------


@pytest.mark.django_db
def test_retiring_carries_a_hand_set_category_note_tags_and_receipts_to_the_simplefin_row():
    from finance.category_services import assign_category
    from finance.models import Category, Receipt, Tag, TransactionTag

    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    row = _provisional(card).get()
    dining = Category.objects.filter(household=card.household, code=Category.Code.CUSTOM).first()
    assign_category(owner, row.pk, dining.pk)
    Transaction.objects.filter(pk=row.pk).update(note="Synthetic lunch note")
    tag = Tag.objects.create(name="synthetic-trip", household=card.household)
    TransactionTag.objects.create(transaction_id=row.pk, tag=tag)
    Receipt.objects.create(transaction_id=row.pk, original_name="synthetic.png", stored_name="a" * 32,
                           content_type=Receipt.ContentType.PNG, size_bytes=1, uploaded_by=owner)
    from finance.spending_trends import spending_by_category_report

    def by_category():
        report = spending_by_category_report(owner, date_from=OCTOBER[0], date_to=OCTOBER[1])
        return {r.name: r.spending_minor for r in report.rows if r.spending_minor}

    before = by_category()
    assert before == {dining.name: 1500}

    ledger.sync(owner, connection, [("cafe", CAFE)])

    synced = Transaction.objects.get(account=card, status=Transaction.Status.ACTIVE)
    assert synced.import_batch.source == SF
    assert (synced.category_id, synced.category_source, synced.note) == (dining.pk, "manual", "Synthetic lunch note")
    assert list(synced.tags.values_list("name", flat=True)) == ["synthetic-trip"]
    assert Receipt.objects.get().transaction_id == synced.pk
    assert by_category() == before


@pytest.mark.django_db
def test_retiring_a_refunded_original_drops_its_refund_link_and_keeps_net_cash_flow():
    from finance.refund_links import link_refund

    owner, card, connection = _card()
    refund = Row(date(2026, 9, 20), 500, "SYN REFUND", "", "")
    # The refund predates the cut-over, so it stays; its original is provisional.
    ledger.import_rows(owner, card, APPLE_CARD, [refund, CAFE])
    original = _provisional(card).get()
    refund_row = Transaction.objects.get(account=card, provisional_day__isnull=True, status="active")
    link_refund(owner, refund_row.pk, original.pk)
    assert ledger.totals(owner, [card]).spending == 1500 - 500

    ledger.sync(owner, connection, [("cafe", CAFE)])

    # The link goes with the retired original, as undo drops it, so the refund
    # counts as income again: net is unchanged, spending and income each move
    # by the refund. Carrying the link to the SimpleFIN row is an open question on #923.
    assert not _provisional(card).exists()
    assert ledger.totals(owner, [card]) == ledger.Totals(income=500, spending=1500, net=-1000)


@pytest.mark.django_db
def test_retiring_a_provisional_card_payment_leg_leaves_household_cash_flow_neutral():
    owner, card, connection = _card()
    checking = ledger.make_account(owner, Account.Type.CHECKING, name="Synthetic Checking",
                                   household=card.household)
    payment_day = date(2026, 10, 5)
    ledger.import_rows(owner, checking, HUNTINGTON, [Row(payment_day, -5000, "SYN CARD PAYMENT", "", "")])
    ledger.import_rows(owner, card, APPLE_CARD, [Row(payment_day, 5000, "SYN PAYMENT THANK YOU", "", "")])
    assert ledger.totals(owner, [checking, card]).spending == 0

    ledger.sync(owner, connection, [("pay", Row(payment_day, 5000, "SYN SF PAYMENT", "", ""))])

    assert _active(card) == [(payment_day, 5000, SF)]
    assert ledger.totals(owner, [checking, card]) == ledger.expected_totals([])


@pytest.mark.django_db
def test_deleting_an_account_with_a_retired_row_removes_both():
    from finance.lifecycle_services import delete_account

    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    ledger.sync(owner, connection, [("cafe", CAFE)])
    assert _retired(card).count() == 1
    card_id = card.pk

    delete_account(owner, card_id)

    assert not Transaction.objects.filter(account_id=card_id).exists()


@pytest.mark.django_db
def test_unlinking_the_account_makes_its_provisional_rows_permanent():
    from finance.simplefin_services import save_account_links

    owner, card, connection = _card()
    ledger.import_rows(owner, card, APPLE_CARD, [CAFE])
    assert _provisional(card).count() == 1

    save_account_links(owner, connection.pk, [{"simplefin_account_id": "CON-1:sf-checking", "action": "ignore"}])

    row = Transaction.objects.get(account=card, status=Transaction.Status.ACTIVE)
    assert (row.provisional_day, row.needs_gap_confirmation) == (None, False)
