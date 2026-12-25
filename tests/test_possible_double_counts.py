"""The read-only page of purchases that may be stored twice (#1058).

The rows are made the way they came about: the real import and sync, matching
by corrected values as they did before #1031 was fixed. All data is synthetic.
"""

import logging
import re
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import connection
from django.db.models import Max, Min
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from finance.imported_values import ImportedValues
from finance.lifecycle_services import leave_household
from finance.models import ImportBatch, Membership, Transaction
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, HUNTINGTON, Row
from tests.test_corrected_rows_after_cutover import AMOUNT, CAFE, CHANGES, CUTOVER, DATE, DAY, OLD, World
from tests.test_recurring import make_transaction

pytestmark = pytest.mark.django_db

EMPTY = "No possible double counts."
POSTED_LATER = Row(DAY, -1500, "SYN CAFE", "", "", posted=DAY + timedelta(days=2))


@pytest.fixture(params=[("credit_card", APPLE_CARD), ("checking", HUNTINGTON)], ids=["card", "checking"])
def world(request):
    return World(*request.param).link()


def _current_days(rows, *, outside=None):
    if outside is not None:
        rows = rows.exclude(transaction_date__range=outside)
    bounds = rows.aggregate(first=Min("transaction_date"), last=Max("transaction_date"))
    return (bounds["first"], bounds["last"]) if bounds["first"] else None


@contextmanager
def before_the_fix():
    """Imports, syncs and cut-overs that compare corrected values, as before #1031."""
    def nothing_corrected(_transactions):
        return ImportedValues()

    with (
        patch("finance.provisional_rows.imported_values", nothing_corrected),
        patch("finance.simplefin_file_days.imported_values", nothing_corrected),
        patch("finance.simplefin_file_days.imported_days", _current_days),
        patch("finance.simplefin_services.imported_days", _current_days),
    ):
        yield


def _signed_in(person):
    client = Client()
    client.force_login(person.user)
    return client


def _page(person, *, client=None, **query):
    client = client or _signed_in(person)
    response = client.get(reverse("possible-double-counts"), query)
    assert response.status_code == 200
    return response


def _pairs(person):
    """The pairs on the first page the member gets."""
    return [pair for pair, _copies in _page(person).context["pairs"]]


def _assert_listed_once(world):
    """The account's two active rows are one pair, and the page links to both."""
    rows = list(world.rows())
    assert sorted(row.import_batch.source == ImportBatch.Source.SIMPLEFIN for row in rows) == [False, True]
    (pair,) = _pairs(world.owner)
    assert {pair.simplefin_id, pair.file_id} == {row.pk for row in rows}
    html = _page(world.owner).content.decode()
    for row in rows:
        assert html.count(f'href="{reverse("transaction-edit", args=[row.pk])}"') == 1
    assert EMPTY not in html


def _assert_none(person):
    assert _pairs(person) == []
    assert EMPTY in _page(person).content.decode()


# Every order that could leave two rows ---------------------------------------


@CHANGES
def test_a_simplefin_row_corrected_before_the_file_came_is_listed_once(world, change):
    world.sync(CAFE)
    world.correct(change)
    with before_the_fix():
        world.file(CAFE)
    _assert_listed_once(world)


@pytest.mark.parametrize("change", [AMOUNT, AMOUNT | DATE], ids=["amount", "both"])
def test_a_provisional_row_corrected_before_the_sync_came_is_listed_once(world, change):
    world.file(CAFE)
    world.correct(change)
    with before_the_fix():
        world.sync(CAFE)
    _assert_listed_once(world)


@pytest.mark.parametrize("change", [DATE, AMOUNT | DATE], ids=["date", "both"])
def test_a_file_row_redated_before_the_link_was_made_is_listed_once(change):
    """The cut-over went by the corrected date, so SimpleFIN sent the file's day again.

    Only a checking account: a card row's day is its posted day, which a correction never changed.
    """
    world = World("checking", HUNTINGTON)
    world.file(CAFE)
    world.correct(change | {"transaction_date": date(2026, 10, 2)})
    with before_the_fix():
        world.link(date(2026, 10, 3))
        world.sync(CAFE)
    _assert_listed_once(world)


@pytest.mark.parametrize("change", [DATE, AMOUNT | DATE], ids=["date", "both"])
def test_a_simplefin_row_redated_before_the_cutover_moved_past_it_is_listed_once(world, change):
    """The cut-over could move past the day SimpleFIN sent, so a file supplied that day again."""
    world.sync(CAFE)
    world.correct(change | {"transaction_date": date(2026, 10, 20)})
    with before_the_fix():
        assert ledger.save_link(world.owner, world.connection, world.account, date(2026, 10, 10))
        # Before the cut-over a file row is compared by its description too, and the bank words it its own way.
        world.file(replace(CAFE, payee="SYN CAFE 01"))
    _assert_listed_once(world)


@CHANGES
def test_a_row_corrected_after_both_copies_were_stored_is_listed_once(world, change):
    """Both copies came in through an earlier correction; correcting the other one too keeps one pair."""
    world.sync(CAFE)
    world.correct(change)
    with before_the_fix():
        world.file(CAFE)
    world.correct({"amount": Decimal("-11.00")}, world.rows().last())
    _assert_listed_once(world)


@CHANGES
def test_a_card_pair_is_found_by_the_day_the_charge_posted(change):
    world = World("credit_card", APPLE_CARD).link()
    world.sync(POSTED_LATER)
    world.correct(change)
    with before_the_fix():
        world.file(POSTED_LATER)
    # A provisional row keeps the posted day; one made permanent has it only in the file's own columns.
    _assert_listed_once(world)
    world.rows().update(provisional_day=None)
    _assert_listed_once(world)


def test_a_row_corrected_back_to_what_was_sent_is_still_listed(world):
    world.sync(CAFE)
    world.correct(AMOUNT)
    with before_the_fix():
        world.file(CAFE)
    world.correct({"amount": Decimal("-15.00")}, world.rows().first())
    _assert_listed_once(world)


@pytest.mark.parametrize("which", [0, 1])
def test_only_the_corrected_one_of_two_equal_purchases_is_listed(world, which):
    world.sync(CAFE, CAFE)
    with before_the_fix():
        world.correct(AMOUNT, world.rows()[which])
        corrected = world.rows()[which]
        assert world.file(CAFE, CAFE).new_count == 1
    (pair,) = _pairs(world.owner)
    assert pair.simplefin_id == corrected.pk


def test_each_row_is_in_one_pair_and_every_corrected_purchase_is_listed(world):
    world.sync(CAFE, CAFE, CAFE)
    for row in list(world.rows())[:2]:
        world.correct(AMOUNT, row)
    with before_the_fix():
        world.file(CAFE, CAFE, CAFE)
    files = world.rows().exclude(import_batch__source=ImportBatch.Source.SIMPLEFIN)
    assert files.count() == 2
    # One corrected row on each side besides: corrected rows meet uncorrected ones first.
    world.correct({"amount": Decimal("-13.00")}, files.first())

    pairs = _pairs(world.owner)

    assert len(pairs) == 3 - 1
    assert len({pk for pair in pairs for pk in (pair.simplefin_id, pair.file_id)}) == 2 * len(pairs)


# What is not a pair ----------------------------------------------------------


def _add(world, source, *, day=DAY, amount_minor=-1500, account=None):
    """A row stored directly, for states no import makes today."""
    row = make_transaction(world.owner, account or world.account, transaction_date=day, amount_minor=amount_minor,
                           description="SYN CAFE")
    ImportBatch.objects.filter(pk=row.import_batch_id).update(source=source)
    row.refresh_from_db()
    return row


FILE = ImportBatch.Source.OFX
SF = ImportBatch.Source.SIMPLEFIN


def test_two_equal_purchases_without_a_correction_are_not_listed(world):
    _add(world, SF)
    file_row = _add(world, FILE)
    _assert_none(world.owner)
    # A corrected description does not change what the ledger counts.
    world.correct({"description": "SYN RENAMED"}, file_row)
    _assert_none(world.owner)
    world.correct(AMOUNT, file_row)
    assert len(_pairs(world.owner)) == 1


@CHANGES
def test_a_purchase_that_equals_only_the_corrected_values_is_not_listed(world, change):
    world.sync(CAFE)
    world.correct(change)
    day = change.get("transaction_date", DAY)
    amount = int(change.get("amount", Decimal("-15.00")) * 100)
    assert world.file(Row(day, amount, "SYN BAKERY", "", "")).new_count == 1
    _assert_none(world.owner)


@pytest.mark.parametrize("first,second", [(SF, SF), (FILE, FILE), (SF, ImportBatch.Source.MANUAL)])
def test_a_pair_needs_one_row_from_simplefin_and_one_from_a_file(world, first, second):
    world.correct(AMOUNT, _add(world, first))
    world.correct(AMOUNT, _add(world, second))
    _assert_none(world.owner)


def test_rows_on_two_accounts_are_not_a_pair(world):
    other = ledger.make_account(world.owner, "checking", name="Synthetic Other")
    world.correct(AMOUNT, _add(world, SF))
    _add(world, FILE, account=other)
    _assert_none(world.owner)


def test_an_undone_copy_is_not_listed(world):
    world.sync(CAFE)
    world.correct(AMOUNT)
    with before_the_fix():
        batch = world.file(CAFE).batch
    assert len(_pairs(world.owner)) == 1
    world.undo(batch)
    _assert_none(world.owner)


# Who sees it -----------------------------------------------------------------


def _private_pair(owner):
    account = ledger.make_account(owner, "checking", name="Synthetic Hidden Account")
    synced, filed = (
        make_transaction(owner, account, transaction_date=DAY, amount_minor=-98765, description="SYN HIDDEN SHOP")
        for _ in range(2)
    )
    ImportBatch.objects.filter(pk=synced.import_batch_id).update(source=SF)
    ImportBatch.objects.filter(pk=filed.import_batch_id).update(source=FILE)
    correct_transaction(owner, synced, {"transaction_date": DAY, "description": synced.description,
                                        "amount": Decimal("-987.00")})
    return account


def _main(html):
    """The page's main part, without the form tokens that differ on every request."""
    return re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "", html[html.index("<main"):html.index("</main>")])


def test_a_member_gets_the_same_page_whether_or_not_another_member_has_a_hidden_pair(world):
    member = ledger.make_member("second")
    Membership.objects.create(person=member, household=world.account.household)
    before = [_main(_page(member, page=page).content.decode()) for page in ("1", "2")]
    list_before = _main(_transactions_page(member))

    _private_pair(world.owner)

    assert EMPTY not in _page(world.owner).content.decode()
    assert [_main(_page(member, page=page).content.decode()) for page in ("1", "2")] == before
    assert all(EMPTY in html for html in before)
    # The link to the page says nothing about what is on it.
    assert _main(_transactions_page(member)) == list_before


def _transactions_page(person):
    return _signed_in(person).get(reverse("transaction-list")).content.decode()


def test_a_pair_on_a_shared_account_is_shown_to_members_until_they_leave(world):
    member = ledger.make_member("second")
    Membership.objects.create(person=member, household=world.account.household)
    world.sync(CAFE)
    world.correct(AMOUNT)
    with before_the_fix():
        world.file(CAFE)
    assert len(_pairs(member)) == 1

    leave_household(member)

    _assert_none(member)
    assert len(_pairs(world.owner)) == 1


# The page itself -------------------------------------------------------------


def test_the_page_needs_a_signed_in_member_and_only_reads(world):
    url = reverse("possible-double-counts")
    assert Client().get(url).status_code == 302
    assert _signed_in(world.owner).post(url).status_code == 405


def test_the_page_shows_what_was_sent_and_what_each_row_says_now(world):
    world.sync(CAFE)
    world.correct(AMOUNT | DATE)
    with before_the_fix():
        world.file(CAFE)

    main = _main(_page(world.owner).content.decode())

    assert "Oct 5, 2026" in main and "Oct 4, 2026" in main
    assert "15.00" in main and "12.00" in main
    assert main.count("corrected</span>") == 1
    # Links only: no button or form that changes anything.
    listed = main[main.index('<ul class="flex flex-col gap-3"'):]
    listed = listed[:listed.rindex("</ul>")]
    assert listed.count("<a ") == 2
    assert "<form" not in listed and "<button" not in listed


def test_the_transactions_page_links_to_it(world):
    assert f'href="{reverse("possible-double-counts")}"' in _transactions_page(world.owner)


def _finance_rows():
    return {
        model._meta.label: list(model._base_manager.order_by("pk").values())
        for model in apps.get_app_config("finance").get_models()
        if model._meta.model_name != "membersession"
    }


def test_opening_the_page_changes_nothing_and_logs_nothing(world, caplog):
    world.sync(CAFE)
    world.correct(AMOUNT)
    with before_the_fix():
        world.file(CAFE)
    client = _signed_in(world.owner)
    before = _finance_rows()

    with caplog.at_level(logging.DEBUG, logger="finance"):
        _page(world.owner, client=client)

    assert _finance_rows() == before
    logged = " ".join(record.getMessage() for record in caplog.records if record.name.startswith("finance"))
    for text in ("CAFE", "15.00", "12.00", "1500", "1200"):
        assert text not in logged


def _queries(person, **query):
    with CaptureQueriesContext(connection) as queries:
        _page(person, **query)
    return len(queries)


def test_the_number_of_queries_does_not_grow_and_a_long_list_has_pages(world):
    def pair(index):
        synced = _add(world, SF, day=CUTOVER + timedelta(days=index % 25), amount_minor=-2000 - index)
        _add(world, FILE, day=synced.transaction_date, amount_minor=synced.amount_minor)
        world.correct(AMOUNT, synced)

    pair(0)
    _queries(world.owner)
    few = _queries(world.owner)
    for index in range(1, 53):
        pair(index)
    for index in range(60):
        _add(world, FILE, amount_minor=-2000 - index, day=OLD.day)

    assert _queries(world.owner) == few
    first, second = _page(world.owner), _page(world.owner, page="2")
    assert (len(first.context["pairs"]), len(second.context["pairs"])) == (50, 3)
    shown = [pair for page in (first, second) for pair, _copies in page.context["pairs"]]
    assert len(set(shown)) == 53
    assert [pair.day for pair in shown] == sorted((pair.day for pair in shown), reverse=True)


def test_a_description_is_shown_as_text(world):
    world.correct(AMOUNT | {"description": "<b>SYN</b>"}, _add(world, SF))
    _add(world, FILE)
    html = _page(world.owner).content.decode()
    assert escape("<b>SYN</b>") in html
    assert "<b>SYN</b>" not in html
    assert Transaction.objects.count() == 2
