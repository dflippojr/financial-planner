"""Ledger invariants checked against generated statements, not hand-picked examples (#533).

Each property states a rule from AGENTS.md "Data and correctness" and lets
Hypothesis search synthetic exports (docs/csv-shapes.md) and SimpleFIN feeds for
a counterexample. Expected values come from the generated real-world
transactions, never from the code under test. A property that an open bug
still breaks is marked xfail(strict=True) with that bug's number, so it turns
red as soon as the bug is fixed and the marker is left behind.
"""

import csv
import io
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from hypothesis import example, given
from hypothesis import strategies as st

from finance.cash_flow import selected_accounts
from finance.refund_links import link_refund
from finance.transfer_pairing import (
    confirm_transfer_pair,
    refresh_transfer_pairs,
    restore_transfer_pair,
    set_transfer_window_days,
    transfer_matching_key,
    undo_transfer_pair,
)
from finance.csv_import.parser import Mapping
from finance.csv_import.services import undo_import_batch
from finance.export import money_decimal
from finance.lifecycle_services import change_account_share_mode, share_account
from finance.models import Account, AccountLink, ImportBatch, RefundLink, Transaction, TransferPair
from finance.simplefin_health import last_synced_days
from finance.simplefin_services import save_account_links, sync_connection
from finance.transaction_export import iter_transaction_csv
from finance.transaction_filters import visible_transaction_queryset, with_provisional_flags
from finance.transaction_services import correct_transaction
from tests.money_helpers import minor_from_decimal_string

from . import harness as ledger
from .strategies import (
    APPLE_CARD,
    CAPITAL_ONE,
    HUNTINGTON,
    MAX_MINOR,
    OFX,
    Row,
    amounts,
    feed_balances,
    feed_currencies,
    overlapping_files,
    posted_day,
    posting_lags,
    reported_balance_minor,
    rows,
    shapes,
    shifted,
    simplefin_accounts_payload,
    simplefin_epoch,
    simplefin_item,
    simplefin_payload,
)

pytestmark = [pytest.mark.property, pytest.mark.django_db]


def _key(shape, row):
    """What the ledger should hold for one source row."""
    return (row.day, row.amount_minor, "USD", shape.stored_description(row))


def _new_member_with_account(shape, username="owner"):
    owner = ledger.make_member(username)
    ledger.make_household(owner)
    return owner, ledger.make_account(owner, shape.account_type)


# 1. Reimport is idempotent.

@st.composite
def reimport_cases(draw):
    shape = draw(shapes)
    pool = draw(rows(max_size=8))
    earlier = draw(overlapping_files(pool, min_files=0, max_files=2))
    target = draw(overlapping_files(pool, min_files=1, max_files=1))[0]
    return shape, earlier, target


@given(reimport_cases())
def test_importing_the_same_file_twice_changes_nothing(case):
    shape, earlier, target = case
    with ledger.isolated():
        owner, account = _new_member_with_account(shape)
        for file in earlier:
            ledger.import_rows(owner, account, shape, file)
        ledger.import_rows(owner, account, shape, target)
        before = ledger.ledger_state(owner, [account])

        again = ledger.import_rows(owner, account, shape, target)

        assert again.new_count == 0
        assert ledger.ledger_state(owner, [account]) == before
        # The first import kept every row of the file, including identical ones.
        assert not Counter(_key(shape, row) for row in target) - before["rows"]


# 1b. Undoing files leaves what the remaining files hold (#796).

@st.composite
def undo_cases(draw):
    shape = draw(shapes)
    pool = draw(rows(max_size=6))
    files = draw(overlapping_files(pool))
    undone = draw(st.lists(st.integers(0, len(files) - 1), unique=True, max_size=len(files)))
    return shape, files, undone


@given(undo_cases())
def test_undoing_files_leaves_exactly_what_the_remaining_files_hold(case):
    shape, files, undone = case
    with ledger.isolated():
        owner, account = _new_member_with_account(shape)
        batches = [ledger.import_rows(owner, account, shape, file).batch for file in files]

        for done, index in enumerate(undone, start=1):
            undo_import_batch(owner, account.pk, batches[index].pk)

            # A row another file also holds stays, on a batch that is still
            # active; a row only undone files held is gone. Never a gap that a
            # remaining file's date range hides, and never an extra copy.
            expected = Counter()
            for position, file in enumerate(files):
                if position not in undone[:done]:
                    expected |= Counter(_key(shape, row) for row in file)
            assert ledger.content_counter([account]) == expected
            assert not Transaction.objects.filter(
                account=account, status=Transaction.Status.ACTIVE, import_batch__status=ImportBatch.Status.ARCHIVED
            ).exists()


@st.composite
def mixed_source_undo_cases(draw):
    pool = draw(rows(max_size=5))
    files = draw(overlapping_files(pool))
    # Two checking formats that store the same description, so their rows overlap.
    sources = draw(st.lists(st.sampled_from((HUNTINGTON, OFX)), min_size=len(files), max_size=len(files)))
    undone = draw(st.lists(st.integers(0, len(files) - 1), unique=True, max_size=len(files)))
    return list(zip(sources, files, strict=True)), undone


@given(mixed_source_undo_cases())
def test_no_undo_leaves_a_gap_it_did_not_name_across_sources(case):
    files, undone = case
    with ledger.isolated():
        owner, account = _new_member_with_account(HUNTINGTON)
        batches = [ledger.import_rows(owner, account, shape, file).batch for shape, file in files]
        named_days = set()

        for done, index in enumerate(undone, start=1):
            result = undo_import_batch(owner, account.pk, batches[index].pk)
            for hole in result.holes:
                assert hole.batch.status == ImportBatch.Status.ACTIVE and hole.batch.pk != batches[index].pk
                named_days.update(hole.days)

            # A row moves only to a batch of its own source. Where a remaining
            # file of the other source also holds it, the undo names the day:
            # every row a remaining file holds is active, or its day was named.
            expected = Counter()
            for position, (shape, file) in enumerate(files):
                if position not in undone[:done]:
                    expected |= Counter(_key(shape, row) for row in file)
            active = ledger.content_counter([account])
            assert not active - expected
            assert {key[0] for key in expected - active} <= named_days
            # No row is left active on an undone batch, and none changed source.
            rows_now = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE)
            assert not rows_now.exclude(import_batch__status=ImportBatch.Status.ACTIVE).exists()


# 2. Order doesn't matter.

@st.composite
def order_cases(draw):
    shape = draw(shapes)
    pool = draw(rows(max_size=6))
    files = draw(overlapping_files(pool))
    return shape, files, draw(st.permutations(files))


@given(order_cases())
def test_overlapping_files_give_the_same_ledger_in_any_order(case):
    shape, files, reordered = case
    with ledger.isolated():
        # Separate members, so a transfer can never pair one ledger's row with the other's.
        first_owner, first = _new_member_with_account(shape, "first")
        second_owner, second = _new_member_with_account(shape, "second")
        for file in files:
            ledger.import_rows(first_owner, first, shape, file)
        for file in reordered:
            ledger.import_rows(second_owner, second, shape, file)

        # A row repeated k times in one file is k transactions; the same row in
        # another file is the same transactions again, never extra ones.
        expected = Counter()
        for file in files:
            expected |= Counter(_key(shape, row) for row in file)
        assert ledger.content_counter([first]) == ledger.content_counter([second]) == expected
        assert ledger.per_account_sums([first])[first.pk] == ledger.per_account_sums([second])[second.pk]


# 3. No double counting across a SimpleFIN cut-over.

@dataclass(frozen=True)
class CutoverCase:
    shape: object
    cutover: date
    world: tuple
    csv_files: tuple
    feeds: tuple
    steps: tuple
    # (balance, currency) each feed's account object sends; either may be blank (#627, #672).
    feed_fields: tuple = ()


def _feed_row(index, row):
    # SimpleFIN describes a transaction differently from the bank's CSV, which
    # is why the cut-over, not description matching, keeps them apart.
    return replace(row, payee=f"SYN FEED N{index}", memo="")


def _card_lags(shape):
    """A card export may post a row days after its Transaction Date; other exports have one date."""
    return posting_lags if shape.has_posted_date else None


@st.composite
def cutover_cases(draw):
    shape = draw(st.sampled_from((HUNTINGTON, CAPITAL_ONE, APPLE_CARD)))
    cutover = draw(st.dates(date(2025, 3, 1), date(2026, 8, 1)))
    world = draw(rows(min_size=1, max_size=10, unique=True, lag_strategy=_card_lags(shape),
                      day_strategy=st.integers(-45, 45).map(lambda offset: shifted(cutover, offset))))
    file_count = draw(st.integers(1, 3))
    feed_count = draw(st.integers(1, 3))
    csv_files = [[] for _ in range(file_count)]
    feeds = [[] for _ in range(feed_count)]
    for index, row in enumerate(world):
        # SimpleFIN dates a row by its posted day, so that day decides which side owns it.
        before = posted_day(row) < cutover
        # The side that owns a date always has the transaction; the other side may repeat it.
        if before or draw(st.booleans()):
            for file in draw(st.sets(st.integers(0, file_count - 1), min_size=1)):
                csv_files[file].append(row)
        if not before or draw(st.booleans()):
            for feed in draw(st.sets(st.integers(0, feed_count - 1), min_size=1)):
                feeds[feed].append((index, _feed_row(index, row)))
    operations = [("csv", i) for i in range(file_count)] + [("sync", i) for i in range(feed_count)]
    repeats = draw(st.lists(st.sampled_from(operations), max_size=2))
    steps = draw(st.permutations(operations + repeats))
    feed_fields = tuple((draw(feed_balances), draw(feed_currencies)) for _ in range(feed_count))
    return CutoverCase(shape, cutover, tuple(world), tuple(map(tuple, csv_files)), tuple(map(tuple, feeds)),
                       tuple(steps), feed_fields)


@given(cutover_cases())
def test_a_cutover_counts_each_transaction_once_in_any_mix_of_csv_and_simplefin(case):
    with ledger.isolated():
        owner = ledger.make_member()
        ledger.make_household(owner)
        account = ledger.make_account(owner, case.shape.account_type)
        connection = ledger.link_simplefin(owner, account, case.cutover)
        for kind, index in case.steps:
            if kind == "csv":
                ledger.import_rows(owner, account, case.shape, list(case.csv_files[index]))
            else:
                balance, currency = case.feed_fields[index]
                ledger.sync(owner, connection, case.feeds[index], balance=balance, currency=currency)

        # A CSV row keeps its Transaction Date; a SimpleFIN row is dated when it posted.
        expected_rows = Counter(
            (row.day, row.amount_minor, "USD", case.shape.stored_description(row))
            if posted_day(row) < case.cutover
            else (posted_day(row), row.amount_minor, "USD", _feed_row(index, row).payee)
            for index, row in enumerate(case.world)
        )
        assert ledger.content_counter([account]) == expected_rows
        expected = ledger.expected_totals([row.amount_minor for row in case.world])
        assert ledger.totals(owner, [account]) == expected
        assert ledger.report_income_and_spending(owner, [account]) == (expected.income, expected.spending)
        # A blank balance keeps the day's snapshot; the newest balance actually sent wins.
        sent = [reported_balance_minor(case.feed_fields[index][0]) for kind, index in case.steps if kind == "sync"]
        sent = [minor for minor in sent if minor is not None]
        assert ledger.simplefin_balances(account) == sent[-1:]


# Rows no ledger column can hold: a sub-cent, overflowing, infinite or
# non-numeric amount, or an id longer than the stored limit (#673).
UNSTORABLE_FIELDS = st.sampled_from((
    ("amount", "-1.005"), ("amount", "1e1000000"), ("amount", "9" * 25), ("amount", "Infinity"),
    ("amount", "SYN"), ("id", "SYN-SF-" + "X" * 300),
))


@dataclass(frozen=True)
class UnstorableRowCase:
    cutover: date
    # One tuple of (key, Row) per linked account on the connection.
    feeds: tuple
    bad_account: int
    bad_field: tuple
    bad_day: date


@st.composite
def unstorable_row_cases(draw):
    cutover = draw(st.dates(date(2025, 3, 1), date(2026, 8, 1)))
    near = st.integers(-30, 30).map(lambda offset: shifted(cutover, offset))
    world = draw(rows(min_size=1, max_size=8, unique=True, day_strategy=near))
    count = draw(st.integers(2, 3))
    owners = [draw(st.integers(0, count - 1)) for _ in world]
    feeds = tuple(
        tuple(
            (index, _feed_row(index, row))
            for index, (row, owner) in enumerate(zip(world, owners, strict=True))
            if owner == a
        )
        for a in range(count)
    )
    bad_field = draw(UNSTORABLE_FIELDS)
    bad_day = draw(near)
    return UnstorableRowCase(cutover, feeds, draw(st.integers(0, count - 1)), bad_field, bad_day)


def _feed_with_unstorable_row(case):
    feeds = []
    for a, items in enumerate(case.feeds):
        transactions = [simplefin_item(key, row) for key, row in items]
        if a == case.bad_account:
            bad = {"id": "SYN-SF-BAD", "posted": simplefin_epoch(case.bad_day), "amount": "-1.00",
                   "description": "SYN BAD ROW"}
            field, value = case.bad_field
            bad[field] = value
            transactions.insert(len(transactions) // 2, bad)
        feeds.append((f"sf-acct-{a}", transactions))
    return simplefin_accounts_payload(feeds)


@given(unstorable_row_cases())
def test_one_accounts_unstorable_row_never_blocks_the_other_accounts_on_its_connection(case):
    """An unstorable row skips only its own account, and only when it is on or after the cut-over (#673)."""
    with ledger.isolated():
        owner = ledger.make_member()
        ledger.make_household(owner)
        accounts = [
            ledger.make_account(owner, Account.Type.CHECKING, name=f"Synthetic Account N{a}")
            for a in range(len(case.feeds))
        ]
        payload = _feed_with_unstorable_row(case)
        connection = ledger.claim_simplefin(owner)
        with patch("finance.simplefin_services.fetch_accounts", return_value=payload):
            save_account_links(owner, connection.pk, [
                {"simplefin_account_id": f"CON-1:sf-acct-{a}", "action": "link",
                 "account_id": account.pk, "cutover_date": case.cutover}
                for a, account in enumerate(accounts)
            ])
            result = sync_connection(owner, connection.pk, ignore_rate_limit=True)

        bad_counts = case.bad_day >= case.cutover
        for a, account in enumerate(accounts):
            expected = Counter(
                (posted_day(row), row.amount_minor, "USD", row.payee)
                for _, row in case.feeds[a] if posted_day(row) >= case.cutover
            )
            if a == case.bad_account and bad_counts:
                expected = Counter()
            assert ledger.content_counter([account]) == expected
        connection.refresh_from_db()
        bad_name = accounts[case.bad_account].name
        if bad_counts:
            assert [message.split(":")[0] for message in result["unconverted"]] == [f"Skipped {bad_name}"]
            assert f"Skipped {bad_name}:" in connection.last_sync_result
        else:
            assert result["unconverted"] == []
            assert "Skipped" not in connection.last_sync_result


@dataclass(frozen=True)
class FailingLinkCase:
    shape: object
    cutover: date
    last_synced: date
    absent: bool
    world: tuple
    csv_files: tuple
    steps: tuple
    # Rows after every file's days, which only a recovered feed sees (#743).
    later: tuple = ()
    recover: bool = False


# A world row is dated at most 45 days after the cut-over and posts at most 6
# days later, so a row from here on is after every day a file covers.
AFTER_THE_FILES = 52


@st.composite
def failing_link_cases(draw):
    """A link that synced through some day and then failed, and bank files that fill the gap (#735).

    The feed holds every row posted from the cut-over through `last_synced`;
    later rows reach the ledger only through a file, as provisional rows (#923).
    Files may repeat any row, including ones the feed already supplied, and
    arrive in any order. Then the link may recover (#743): its feed holds every
    world row from the cut-over on, the gap rows included, and later rows no
    file has.
    """
    shape = draw(st.sampled_from((HUNTINGTON, CAPITAL_ONE, APPLE_CARD)))
    cutover = draw(st.dates(date(2025, 3, 1), date(2026, 8, 1)))
    last_synced = shifted(cutover, draw(st.integers(-1, 30)))
    # The days either side of each boundary are where an off-by-one would show.
    boundaries = st.sampled_from([shifted(cutover, -1), cutover, last_synced, shifted(last_synced, 1)])
    days = st.one_of(boundaries, st.integers(-20, 45).map(lambda offset: shifted(cutover, offset)))
    # Two amounts come up often, so different rows of one day and amount do too (#999).
    world = draw(rows(min_size=1, max_size=10, unique=True, lag_strategy=_card_lags(shape), day_strategy=days,
                      amount_strategy=st.one_of(st.sampled_from((-1500, 1500)), amounts)))
    file_count = draw(st.integers(1, 3))
    csv_files = [[] for _ in range(file_count)]
    for row in world:
        fed = cutover <= posted_day(row) <= last_synced
        if not fed or draw(st.booleans()):
            for file in draw(st.sets(st.integers(0, file_count - 1), min_size=1)):
                csv_files[file].append(row)
    steps = draw(st.permutations(list(range(file_count)) + draw(st.lists(st.integers(0, file_count - 1),
                                                                         max_size=2))))
    later = draw(rows(max_size=3, unique=True, lag_strategy=_card_lags(shape),
                      day_strategy=st.integers(AFTER_THE_FILES, 70).map(lambda offset: shifted(cutover, offset))))
    recover = draw(st.booleans())
    return FailingLinkCase(shape, cutover, last_synced, draw(st.booleans()), tuple(world),
                           tuple(map(tuple, csv_files)), tuple(steps), tuple(later) if recover else (), recover)


def _failing_read(absent):
    """A read whose bank reports a sign-in error, or that no longer lists the linked account."""
    payload = simplefin_payload([])
    if absent:
        payload["accounts"][0]["id"] = "sf-other"
    else:
        payload["errlist"].append({"code": "con.auth", "conn_id": "CON-1", "msg": "Synthetic sign-in required."})
    return payload


@given(failing_link_cases())
# The day after the last synced row is the first a file supplies; the last synced day's row is a duplicate.
@example(FailingLinkCase(HUNTINGTON, date(2026, 3, 1), date(2026, 3, 5), False,
                         (Row(date(2026, 3, 5), -2500, "SYN GROCER N0", "", "SYN-00000", None),
                          Row(date(2026, 3, 6), -1200, "SYN CAFE N1", "", "SYN-00001", None)),
                         ((Row(date(2026, 3, 5), -2500, "SYN GROCER N0", "", "SYN-00000", None),
                           Row(date(2026, 3, 6), -1200, "SYN CAFE N1", "", "SYN-00001", None)),), (0,)))
# Gap then recover (#743, #923): the feed's copy of the 03-06 gap row retires the file's, and its later row lands.
@example(FailingLinkCase(HUNTINGTON, date(2026, 3, 1), date(2026, 3, 5), False,
                         (Row(date(2026, 3, 5), -2500, "SYN GROCER N0", "", "SYN-00000", None),
                          Row(date(2026, 3, 6), -1200, "SYN CAFE N1", "", "SYN-00001", None)),
                         ((Row(date(2026, 3, 6), -1200, "SYN CAFE N1", "", "SYN-00001", None),),), (0,),
                         (Row(date(2026, 4, 22), -700, "SYN SHOP N0 LATER", "", "SYN-00000-L", None),), True))
# Two files each hold one real row of the same day and amount (#999): only the payee tells them apart.
@example(FailingLinkCase(HUNTINGTON, date(2025, 3, 1), date(2025, 3, 1), False,
                         (*(Row(date(2025, 2, 28), 1, f"SYN A N{index}", "", f"SYN-{index:05d}", None)
                            for index in (0, 1, 3, 4)),
                          Row(date(2025, 3, 2), 1, "SYN A N2", "", "SYN-00002", None),
                          Row(date(2025, 3, 2), 1, "SYN A N7", "", "SYN-00007", None)),
                         ((*(Row(date(2025, 2, 28), 1, f"SYN A N{index}", "", f"SYN-{index:05d}", None)
                             for index in (0, 1, 3, 4)),
                           Row(date(2025, 3, 2), 1, "SYN A N2", "", "SYN-00002", None)),
                          (Row(date(2025, 3, 2), 1, "SYN A N7", "", "SYN-00007", None),)), (0, 1)))
def test_files_fill_a_failing_links_gap_and_count_each_transaction_once(case):
    with ledger.isolated():
        owner, account = _new_member_with_account(case.shape)
        connection = ledger.link_simplefin(owner, account, case.cutover)
        fed = [(index, _feed_row(index, row)) for index, row in enumerate(case.world)
               if case.cutover <= posted_day(row) <= case.last_synced]
        ledger.sync(owner, connection, fed)
        with patch("finance.simplefin_services.fetch_accounts", return_value=_failing_read(case.absent)):
            sync_connection(owner, connection.pk, ignore_rate_limit=True)
        for index in case.steps:
            ledger.import_rows(owner, account, case.shape, list(case.csv_files[index]))
        later = [(f"L{index}", _feed_row(f"L{index}", row)) for index, row in enumerate(case.later)]
        if case.recover:
            # The link recovers and SimpleFIN backfills every day from the cut-over (#743).
            backfill = [(index, _feed_row(index, row)) for index, row in enumerate(case.world)
                        if posted_day(row) >= case.cutover]
            ledger.sync(owner, connection, backfill + later)

        # The feed owns its days; a file owns the days before the cut-over, and
        # the days after the feed stopped until it recovers. The recovered feed
        # sends every day from the cut-over, and each of its rows retires the
        # file's provisional copy (#923).
        def from_feed(row):
            return case.cutover <= posted_day(row) and (case.recover or posted_day(row) <= case.last_synced)

        expected_rows = Counter(
            (posted_day(row), row.amount_minor, "USD", _feed_row(index, row).payee)
            if from_feed(row)
            else (row.day, row.amount_minor, "USD", case.shape.stored_description(row))
            for index, row in enumerate(case.world)
        )
        expected_rows.update((posted_day(row), row.amount_minor, "USD", row.payee) for _key, row in later)
        assert ledger.content_counter([account]) == expected_rows
        amounts = [row.amount_minor for row in (*case.world, *case.later)]
        assert ledger.totals(owner, [account]) == ledger.expected_totals(amounts)


@dataclass(frozen=True)
class CappedCase:
    shape: object
    cutover: date
    sync_at: datetime
    world: tuple
    steps: tuple


@st.composite
def capped_first_sync_cases(draw):
    """A link whose first sync may come more than Bridge's 90 days after its cut-over (#640)."""
    shape = draw(st.sampled_from((HUNTINGTON, CAPITAL_ONE, APPLE_CARD)))
    cutover = draw(st.dates(date(2025, 3, 1), date(2026, 6, 1)))
    sync_day = shifted(cutover, draw(st.integers(10, 150)))
    sync_at = datetime.combine(sync_day, time(), tzinfo=UTC) + timedelta(seconds=draw(st.integers(0, 86399)))
    # Every row has posted before the sync day, so an uncapped window holds it.
    world = draw(rows(min_size=1, max_size=10, unique=True, lag_strategy=_card_lags(shape),
                      day_strategy=st.dates(shifted(cutover, -20), shifted(sync_day, -7))))
    # The first sync, then a full bank export and maybe another sync, in any order.
    steps = ("sync", *draw(st.permutations(["csv", *draw(st.sampled_from(([], ["sync"])))])))
    return CappedCase(shape, cutover, sync_at, tuple(world), steps)


@given(capped_first_sync_cases())
# Bridge serves from 07:00:01 New York time on the cut-over day itself (review of #734).
@example(CappedCase(HUNTINGTON, date(2026, 3, 1), datetime(2026, 5, 30, 12, tzinfo=UTC),
                    (Row(date(2026, 3, 1), -2500, "SYN GROCER N0", "", "SYN-00000", None),), ("sync", "csv")))
def test_a_capped_first_sync_leaves_its_unfetched_days_to_a_csv_and_counts_each_transaction_once(case):
    with ledger.isolated():
        owner = ledger.make_member()
        ledger.make_household(owner)
        account = ledger.make_account(owner, case.shape.account_type)
        connection = ledger.link_simplefin(owner, account, case.cutover)
        feed = [(index, _feed_row(index, row)) for index, row in enumerate(case.world)]
        first = None
        for step in case.steps:
            if step == "csv":
                ledger.import_rows(owner, account, case.shape, list(case.world))
            else:
                served = ledger.sync_with_bridge_cap(owner, connection, feed, now=case.sync_at)
                first = served if first is None else first

        # SimpleFIN owns the days from the first whole day it served; a CSV the
        # rest. A capped window starts partway through a day, even when that day
        # is the cut-over, so that day is left to a CSV.
        first_served, capped = first
        served_from = timezone.localtime(datetime.fromtimestamp(first_served, tz=UTC)).date()
        boundary = served_from + timedelta(days=1) if capped else case.cutover
        assert AccountLink.objects.get(account=account).cutover_date == boundary
        synced = ImportBatch.objects.filter(
            account=account, source=ImportBatch.Source.SIMPLEFIN, status=ImportBatch.Status.ACTIVE,
        ).order_by("date_range_start")
        assert not synced.filter(date_range_start__lt=boundary).exists()
        # A capped batch remembers the day the link asked from (the missing-import warning reads it).
        assert synced.first().requested_from == (case.cutover if capped else None)
        expected_rows = Counter(
            (row.day, row.amount_minor, "USD", case.shape.stored_description(row))
            if posted_day(row) < boundary
            else (posted_day(row), row.amount_minor, "USD", _feed_row(index, row).payee)
            for index, row in enumerate(case.world)
        )
        assert ledger.content_counter([account]) == expected_rows
        assert ledger.totals(owner, [account]) == ledger.expected_totals([row.amount_minor for row in case.world])


@st.composite
def default_cutover_cases(draw):
    """Rows already exported to a CSV, and later rows only the feed has, around a blank cut-over."""
    shape = draw(st.sampled_from((HUNTINGTON, CAPITAL_ONE, APPLE_CARD)))
    start = draw(st.dates(date(2025, 3, 1), date(2026, 8, 1)))
    exported = draw(rows(min_size=1, max_size=6, unique=True, lag_strategy=_card_lags(shape),
                         day_strategy=st.integers(0, 30).map(lambda offset: shifted(start, offset))))
    # A transaction the export missed happens after every exported row, by either date.
    after = max(posted_day(row) for row in exported)
    later = draw(rows(min_size=0, max_size=4, lag_strategy=_card_lags(shape),
                      day_strategy=st.integers(1, 30).map(lambda offset: shifted(after, offset))))
    later = [replace(row, payee=f"{row.payee} L{index}", source_id=f"SYN-L{index:05d}")
             for index, row in enumerate(later)]
    return shape, exported, later


@given(default_cutover_cases())
def test_a_blank_cutover_after_a_csv_import_counts_each_transaction_once(case):
    shape, exported, later = case
    with ledger.isolated():
        owner = ledger.make_member()
        ledger.make_household(owner)
        account = ledger.make_account(owner, shape.account_type)
        ledger.import_rows(owner, account, shape, exported)
        connection = ledger.link_simplefin(owner, account, None)
        world = [*exported, *later]
        ledger.sync(owner, connection, [(index, _feed_row(index, row)) for index, row in enumerate(world)])

        expected_rows = Counter(_key(shape, row) for row in exported) + Counter(
            (posted_day(row), row.amount_minor, "USD", _feed_row(len(exported) + index, row).payee)
            for index, row in enumerate(later)
        )
        assert ledger.content_counter([account]) == expected_rows
        assert ledger.totals(owner, [account]) == ledger.expected_totals([row.amount_minor for row in world])


# An account that comes back under a new SimpleFIN id (#837).

@dataclass(frozen=True)
class RelinkCase:
    world: tuple
    # Which transactions the old id sent before the bank reconnected.
    old: frozenset
    # The new link's cut-over, or None for a blank date.
    cutover: date | None
    # The order each sync of the new id lists its transactions in.
    orders: tuple


@st.composite
def relink_cases(draw):
    """Few days, amounts and one description, so equal purchases of one day are common."""
    start = draw(st.dates(date(2025, 3, 1), date(2026, 8, 1)))
    near = st.integers(0, 5).map(lambda offset: shifted(start, offset))
    world = draw(rows(min_size=1, max_size=8, day_strategy=near, amount_strategy=st.sampled_from((-500, -1200, 500))))
    indexes = range(len(world))
    old = draw(st.frozensets(st.sampled_from(indexes), min_size=1))
    orders = draw(st.lists(st.permutations(indexes), min_size=1, max_size=3))
    return RelinkCase(tuple(world), old, draw(st.one_of(st.none(), near)), tuple(map(tuple, orders)))


@given(relink_cases())
def test_a_new_simplefin_id_counts_each_transaction_once(case):
    def feed(prefix, indexes):
        return [simplefin_item(f"{prefix}-{index}", replace(case.world[index], payee="SYN FEED")) for index in indexes]

    def sync(remote_id, items):
        payload = simplefin_accounts_payload([(remote_id, items)])
        with patch("finance.simplefin_services.fetch_accounts", return_value=payload):
            sync_connection(owner, connection.pk, ignore_rate_limit=True)

    def link(remote_id, cutover, action="link"):
        save_account_links(owner, connection.pk, [{
            "simplefin_account_id": f"CON-1:{remote_id}", "action": action, "account_id": account.pk,
            "cutover_date": cutover,
        }])

    def held():
        return Counter(ledger.active_rows([account]).values_list("transaction_date", "amount_minor"))

    with ledger.isolated():
        owner, account = _new_member_with_account(HUNTINGTON)
        connection = ledger.claim_simplefin(owner)
        link("sf-old", min(row.day for row in case.world))
        sync("sf-old", feed("OLD", sorted(case.old)))
        link("sf-old", None, action="ignore")
        link("sf-new", case.cutover)
        for order in case.orders:
            sync("sf-new", feed("NEW", order))

        starts = case.cutover or shifted(max(case.world[index].day for index in case.old), 1)
        assert held() == Counter(
            (row.day, row.amount_minor) for index, row in enumerate(case.world) if index in case.old or row.day >= starts
        )
        # A file of every row, described the bank's way, adds only what neither id supplied.
        ledger.import_rows(owner, account, HUNTINGTON, list(case.world))
        assert held() == Counter((row.day, row.amount_minor) for row in case.world)


@st.composite
def cutover_edit_cases(draw):
    """CSV imports, syncs, cut-over saves and undos in any order, including before the first link (#671, #923).

    The steps reach both ways a cut-over could overlap rows already stored: a
    link saved with an explicit cut-over earlier than rows a CSV imported, and
    an existing link's cut-over moved later than rows a sync imported. Files
    and feeds may each hold any of the transactions, on either side of any
    cut-over, so a file's rows after the cut-over import as provisional and a
    sync retires them (#923). An undo removes one active file or SimpleFIN
    batch, picked by its position among them.
    """
    shape = draw(st.sampled_from((HUNTINGTON, CAPITAL_ONE, APPLE_CARD)))
    anchor = draw(st.dates(date(2025, 3, 1), date(2026, 8, 1)))
    near = st.integers(-30, 30).map(lambda offset: shifted(anchor, offset))
    world = draw(rows(min_size=1, max_size=8, unique=True, lag_strategy=_card_lags(shape), day_strategy=near))
    indexes = st.lists(st.integers(0, len(world) - 1), min_size=1, max_size=len(world), unique=True)
    csv_files = draw(st.lists(indexes, min_size=1, max_size=2))
    feeds = draw(st.lists(indexes, min_size=1, max_size=2))
    # None is a blank cut-over: a new link defaults it, an existing one keeps it.
    cutovers = draw(st.lists(st.one_of(st.none(), near), min_size=1, max_size=3))
    undos = draw(st.lists(st.integers(0, 3), max_size=2))
    operations = ([("csv", i) for i in range(len(csv_files))] + [("sync", i) for i in range(len(feeds))]
                  + [("link", cutover) for cutover in cutovers] + [("undo", pick) for pick in undos])
    steps = draw(st.permutations(operations))
    return shape, tuple(world), csv_files, feeds, tuple(steps)


def _undo_one_batch(owner, account, pick):
    """Undo the active file or SimpleFIN batch at position `pick` (modulo how many there are), if any."""
    batches = list(
        ImportBatch.objects.filter(account=account, status=ImportBatch.Status.ACTIVE)
        .exclude(source=ImportBatch.Source.MANUAL)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if batches:
        undo_import_batch(owner, account.pk, batches[pick % len(batches)])


@given(cutover_edit_cases())
@example((HUNTINGTON, (Row(date(2026, 3, 12), -2500, "SYN GROCER N0", "", "SYN-00000"),), [[0]], [[0]],
          (("csv", 0), ("link", date(2026, 3, 1)), ("sync", 0))))
@example((HUNTINGTON, (Row(date(2026, 3, 12), -2500, "SYN GROCER N0", "", "SYN-00000"),), [[0]], [[0]],
          (("link", date(2026, 3, 1)), ("sync", 0), ("link", date(2026, 4, 1)), ("csv", 0))))
# #923: a provisional file row, then the sync that retires it, then undoing the
# file batch, a resync and a reimport.
@example((APPLE_CARD, (Row(date(2026, 3, 12), -2500, "SYN GROCER N0", "", "SYN-00000"),), [[0]], [[0]],
          (("link", date(2026, 3, 1)), ("csv", 0), ("sync", 0), ("undo", 0), ("sync", 0), ("csv", 0))))
# #923: undoing the SimpleFIN batch that retired a provisional row, then reimporting the file.
@example((HUNTINGTON, (Row(date(2026, 3, 12), -2500, "SYN GROCER N0", "", "SYN-00000"),), [[0]], [[0]],
          (("link", date(2026, 3, 1)), ("csv", 0), ("sync", 0), ("undo", 1), ("csv", 0), ("sync", 0))))
def test_no_order_of_imports_syncs_cutover_edits_and_undos_counts_a_transaction_twice(case):
    shape, world, csv_files, feeds, steps = case
    with ledger.isolated():
        owner = ledger.make_member()
        ledger.make_household(owner)
        account = ledger.make_account(owner, shape.account_type)
        connection = ledger.claim_simplefin(owner)
        linked = False
        for kind, value in steps:
            if kind == "csv":
                ledger.import_rows(owner, account, shape, [world[i] for i in csv_files[value]])
            elif kind == "link":
                linked = ledger.save_link(owner, connection, account, value) or linked
            elif kind == "undo":
                _undo_one_batch(owner, account, value)
            elif linked:
                ledger.sync(owner, connection, [(i, _feed_row(i, world[i])) for i in feeds[value]])

        # Each transaction is stored at most once: from a file (provisional or
        # not) or from the feed, never both; a sync retires the provisional copy.
        index_of = {(row.day, row.amount_minor, "USD", shape.stored_description(row)): i
                    for i, row in enumerate(world)}
        index_of |= {(posted_day(row), row.amount_minor, "USD", _feed_row(i, row).payee): i
                     for i, row in enumerate(world)}
        stored = ledger.content_counter([account])
        assert set(stored) <= set(index_of)
        per_transaction = Counter()
        for key, count in stored.items():
            per_transaction[index_of[key]] += count
        assert all(count == 1 for count in per_transaction.values()), per_transaction


# 3b. A correction never makes a purchase count twice, and never hides another one (#1031).

@st.composite
def correction_cases(draw):
    """The steps of `cutover_edit_cases` with date and amount corrections among them.

    Few days and amounts, for the purchases and the corrections alike, so
    equal purchases, and corrections that make one purchase look like another,
    come up often.
    """
    shape = draw(st.sampled_from((HUNTINGTON, CAPITAL_ONE, APPLE_CARD)))
    anchor = draw(st.dates(date(2025, 3, 1), date(2026, 8, 1)))
    near = st.integers(-3, 3).map(lambda offset: shifted(anchor, offset))
    sizes = st.sampled_from((-1500, -1200))
    world = draw(rows(min_size=1, max_size=5, unique=True, lag_strategy=_card_lags(shape), day_strategy=near,
                      amount_strategy=sizes))
    indexes = st.lists(st.integers(0, len(world) - 1), min_size=1, max_size=len(world), unique=True)
    csv_files = draw(st.lists(indexes, min_size=1, max_size=2))
    feeds = draw(st.lists(indexes, min_size=1, max_size=2))
    corrections = draw(st.lists(st.tuples(st.integers(0, 4), near, sizes), min_size=1, max_size=3))
    operations = ([("csv", i) for i in range(len(csv_files))] + [("sync", i) for i in range(len(feeds))]
                  + [("link", cutover) for cutover in draw(st.lists(st.one_of(st.none(), near), max_size=2))]
                  + [("undo", pick) for pick in draw(st.lists(st.integers(0, 3), max_size=1))]
                  + [("correct", correction) for correction in corrections])
    first_cutover = draw(st.one_of(st.none(), near))
    return shape, tuple(world), csv_files, feeds, (("link", first_cutover), *draw(st.permutations(operations)))


def _correct_one_row(owner, account, pick, day, amount_minor):
    """Give the active row at position `pick` (modulo how many there are) another date and amount, if any."""
    stored = list(ledger.active_rows([account]).order_by("pk"))
    if stored:
        row = stored[pick % len(stored)]
        correct_transaction(owner, row, {"transaction_date": day, "description": row.description,
                                         "amount": Decimal(amount_minor) / 100})


SYN_CAFE = Row(date(2026, 3, 12), -1500, "SYN CAFE N0", "", "SYN-00000")
CORRECTED_AMOUNT = ("correct", (0, SYN_CAFE.day, -1200))
CORRECTED_DATE = ("correct", (0, date(2026, 3, 11), -1500))


@given(correction_cases())
@example((HUNTINGTON, (SYN_CAFE,), [[0]], [[0]],
          (("link", date(2026, 3, 1)), ("sync", 0), CORRECTED_AMOUNT, ("csv", 0))))
@example((HUNTINGTON, (SYN_CAFE,), [[0]], [[0]],
          (("link", date(2026, 3, 1)), ("sync", 0), CORRECTED_DATE, ("csv", 0))))
@example((HUNTINGTON, (SYN_CAFE,), [[0]], [[0]],
          (("link", date(2026, 3, 1)), ("csv", 0), CORRECTED_AMOUNT, ("sync", 0))))
# The link comes after the correction, so its default cut-over must follow the imported day.
@example((HUNTINGTON, (SYN_CAFE,), [[0]], [[0]],
          (("csv", 0), ("correct", (0, date(2026, 3, 9), -1500)), ("link", None), ("sync", 0))))
def test_no_correction_makes_a_purchase_count_twice_or_hides_another(case):
    shape, world, csv_files, feeds, steps = case
    # What a source sent, by the description it used: a correction here never changes the description.
    sent = {shape.stored_description(row): (posted_day(row), row.amount_minor) for row in world}
    sent |= {_feed_row(i, row).payee: (posted_day(row), row.amount_minor) for i, row in enumerate(world)}
    real = Counter((posted_day(row), row.amount_minor) for row in world)
    with ledger.isolated():
        owner = ledger.make_member()
        ledger.make_household(owner)
        account = ledger.make_account(owner, shape.account_type)
        connection = ledger.claim_simplefin(owner)
        linked = False

        def counted():
            """The active rows per (day, amount) their source sent."""
            return Counter(sent[text] for text in ledger.active_rows([account]).values_list("description", flat=True))

        for kind, value in steps:
            if kind == "csv":
                ledger.import_rows(owner, account, shape, [world[i] for i in csv_files[value]])
            elif kind == "link":
                linked = ledger.save_link(owner, connection, account, value) or linked
            elif kind == "undo":
                _undo_one_batch(owner, account, value)
            elif kind == "correct":
                _correct_one_row(owner, account, *value)
            elif linked:
                ledger.sync(owner, connection, [(i, _feed_row(i, world[i])) for i in feeds[value]])
            # Purchases of one day and amount are matched one for one, so they are counted together.
            assert not counted() - real, kind

        # A file with every purchase brings in each one still missing, and no more.
        ledger.import_rows(owner, account, shape, list(world))
        assert counted() == real


# 3c. The labels on file rows and the last synced day follow what SimpleFIN sent, whatever a member redates (#1044, #1047).

@st.composite
def redate_cases(draw):
    """Files, syncs and new dates for SimpleFIN's rows in any order, on a linked account and few days."""
    shape = draw(st.sampled_from((HUNTINGTON, CAPITAL_ONE, APPLE_CARD)))
    anchor = draw(st.dates(date(2025, 3, 1), date(2026, 8, 1)))
    near = st.integers(-3, 3).map(lambda offset: shifted(anchor, offset))
    world = draw(rows(min_size=2, max_size=6, unique=True, lag_strategy=_card_lags(shape), day_strategy=near,
                      amount_strategy=st.sampled_from((-1500, -1200))))
    indexes = st.lists(st.integers(0, len(world) - 1), min_size=1, max_size=len(world), unique=True)
    operations = ([("csv", picks) for picks in draw(st.lists(indexes, min_size=1, max_size=2))]
                  + [("sync", picks) for picks in draw(st.lists(indexes, min_size=1, max_size=2))]
                  + [("redate", redate) for redate in draw(
                      st.lists(st.tuples(st.integers(0, 4), near), min_size=1, max_size=3))])
    return shape, tuple(world), shifted(anchor, -4), tuple(draw(st.permutations(operations)))


def _labels_after(shape, world, cutover, steps):
    """The last synced day and each file row's (description, provisional day, gap, not matched) after `steps`."""
    with ledger.isolated():
        owner, account = _new_member_with_account(shape)
        connection = ledger.link_simplefin(owner, account, cutover)
        for kind, value in steps:
            if kind == "csv":
                ledger.import_rows(owner, account, shape, [world[i] for i in value])
            elif kind == "sync":
                ledger.sync(owner, connection, [(i, _feed_row(i, world[i])) for i in value])
            else:
                pick, day = value
                sent = list(ledger.active_rows([account]).filter(
                    import_batch__source=ImportBatch.Source.SIMPLEFIN).order_by("pk"))
                if sent:
                    row = sent[pick % len(sent)]
                    correct_transaction(owner, row, {"transaction_date": day, "description": row.description,
                                                     "amount": Decimal(row.amount_minor) / 100})
        rows_with_flags = with_provisional_flags(
            ledger.active_rows([account]).exclude(import_batch__source=ImportBatch.Source.SIMPLEFIN))
        return last_synced_days({account.pk}).get(account.pk), sorted(
            (row.description, row.provisional_day, row.needs_gap_confirmation, row.provisional_overtaken)
            for row in rows_with_flags
        )


SYN_BAKERY = Row(date(2026, 3, 12), -700, "SYN BAKERY N1", "", "SYN-00001")
SYN_BOOKS = Row(date(2026, 3, 14), -900, "SYN BOOKS N2", "", "SYN-00002")


@given(redate_cases())
@example((HUNTINGTON, (SYN_CAFE, SYN_BAKERY, SYN_BOOKS), date(2026, 3, 1),
          (("sync", [0, 2]), ("redate", (0, date(2026, 3, 13))), ("csv", [1]))))
@example((HUNTINGTON, (SYN_CAFE, SYN_BAKERY), date(2026, 3, 1),
          (("csv", [1]), ("sync", [0]), ("redate", (0, date(2026, 3, 13))))))
def test_redating_a_simplefin_row_changes_no_label_on_a_file_row(case):
    shape, world, cutover, steps = case
    untouched = tuple(step for step in steps if step[0] != "redate")
    assert _labels_after(shape, world, cutover, steps) == _labels_after(shape, world, cutover, untouched)


# 4. Transfers net to zero; a refund never reduces spending that was never counted.

ACCOUNT_SHAPES = {"checking": HUNTINGTON, "savings": HUNTINGTON, "card": CAPITAL_ONE}
ACCOUNT_TYPES = {"checking": Account.Type.CHECKING, "savings": Account.Type.SAVINGS, "card": Account.Type.CREDIT_CARD}


@dataclass(frozen=True)
class Transfer:
    source: str
    target: str
    amount_minor: int
    day: date
    lag: int

    def legs(self):
        out_name = "SYN CARD PAYMENT" if self.target == "card" else f"SYN TRANSFER TO {self.target.upper()}"
        return (
            (self.source, Row(self.day, -self.amount_minor, out_name, "", "")),
            (self.target, Row(shifted(self.day, self.lag), self.amount_minor,
                              f"SYN TRANSFER FROM {self.source.upper()}", "", "")),
        )


@st.composite
def transfer_cases(draw):
    sizes = draw(st.lists(st.integers(1, MAX_MINOR), min_size=1, max_size=4, unique=True))
    transfers = []
    for size in sizes:
        source, target = draw(st.permutations(tuple(ACCOUNT_SHAPES)))[:2]
        day = draw(st.dates(date(2026, 1, 1), date(2026, 8, 31)))
        # Within the default five-day matching window.
        transfers.append(Transfer(source, target, size, day, draw(st.integers(0, 3))))
    # Ordinary activity never shares an absolute amount with a transfer or with
    # other ordinary activity, so the intended pairs are the only possible matches.
    background = draw(rows(min_size=0, max_size=6))
    distinct = draw(st.lists(st.integers(1, MAX_MINOR).filter(lambda size: size not in sizes),
                             min_size=len(background), max_size=len(background), unique=True))
    background = [replace(row, amount_minor=size if row.amount_minor > 0 else -size)
                  for row, size in zip(background, distinct, strict=True)]
    placed = [(draw(st.sampled_from(tuple(ACCOUNT_SHAPES))), row) for row in background]
    return tuple(transfers), tuple(placed)


def _household_ledger(owner, placed_rows):
    """Household accounts for checking, savings and card, each imported from its own export."""
    household = ledger.make_household(owner)
    accounts = {
        key: ledger.make_account(owner, ACCOUNT_TYPES[key], name=f"Synthetic {key.title()}", household=household)
        for key in ACCOUNT_SHAPES
    }
    for key, shape in ACCOUNT_SHAPES.items():
        file = [replace(row, source_id=f"SYN-{i:05d}") for i, (where, row) in enumerate(placed_rows) if where == key]
        ledger.import_rows(owner, accounts[key], shape, file)
    for pair in TransferPair.objects.filter(status=TransferPair.Status.SUGGESTED):
        confirm_transfer_pair(owner, pair.pk)
    return accounts


@given(transfer_cases())
def test_matched_transfers_and_card_payments_add_nothing_to_household_cash_flow(case):
    transfers, background = case
    legs = [leg for transfer in transfers for leg in transfer.legs()]
    with ledger.isolated():
        owner = ledger.make_member()
        _household_ledger(owner, list(background) + legs)

        assert TransferPair.objects.excluding_income_and_spending().count() == len(transfers)
        expected = ledger.expected_totals([row.amount_minor for _where, row in background])
        household = selected_accounts(owner, scope=Account.Scope.HOUSEHOLD, cash_flow_only=True)
        assert ledger.totals(owner, household) == expected
        assert ledger.totals(owner) == expected
        assert ledger.report_income_and_spending(owner, household) == (expected.income, expected.spending)


@given(transfer_cases(), st.data())
def test_undoing_then_restoring_transfers_leaves_every_total_where_it_was(case, data):
    """Undo then Restore (#635) puts every pair back, in any order, for every scope."""
    transfers, background = case
    legs = [leg for transfer in transfers for leg in transfer.legs()]
    with ledger.isolated():
        owner = ledger.make_member()
        _household_ledger(owner, list(background) + legs)
        pairs = list(TransferPair.objects.excluding_income_and_spending().order_by("pk").values_list("pk", flat=True))
        assert len(pairs) == len(transfers)
        scopes = ("", Account.Scope.HOUSEHOLD, Account.Scope.PRIVATE)

        def every_total():
            return {
                scope: (
                    ledger.totals(owner, selected_accounts(owner, scope=scope, cash_flow_only=True)),
                    ledger.report_income_and_spending(owner, selected_accounts(owner, scope=scope, cash_flow_only=True)),
                )
                for scope in scopes
            }

        before = every_total()
        undone = data.draw(st.lists(st.sampled_from(pairs), min_size=1, unique=True), label="undone")
        restored = data.draw(st.permutations(undone), label="restored")
        for pair_id in undone:
            undo_transfer_pair(owner, pair_id)
        assert TransferPair.objects.excluding_income_and_spending().count() == len(pairs) - len(undone)
        for pair_id in restored:
            restore_transfer_pair(owner, pair_id)

        assert TransferPair.objects.excluding_income_and_spending().count() == len(pairs)
        assert every_total() == before


@given(transfer_cases(), st.lists(st.integers(0, 4), min_size=1, max_size=3))
@example(((Transfer("checking", "savings", 50000, date(2026, 1, 1), 3),), ()), [0])
def test_narrowing_the_match_window_and_putting_it_back_changes_no_total(case, windows):
    """A pair the app un-paired returns with the status it had (#1067), whatever windows came between."""
    transfers, background = case
    legs = [leg for transfer in transfers for leg in transfer.legs()]
    with ledger.isolated():
        owner = ledger.make_member()
        _household_ledger(owner, list(background) + legs)

        def settled():
            pairs = TransferPair.objects.excluding_income_and_spending().order_by("pk")
            household = selected_accounts(owner, scope=Account.Scope.HOUSEHOLD, cash_flow_only=True)
            return (list(pairs.values_list("pk", "status", "reasons")), ledger.totals(owner),
                    ledger.report_income_and_spending(owner, household))

        before = settled()
        assert len(before[0]) == len(transfers)
        for days in windows:
            set_transfer_window_days(owner, days)
        set_transfer_window_days(owner, 5)

        assert settled() == before


LOOKALIKE = st.tuples(
    st.integers(0, 3), st.sampled_from((-1, 1)), st.integers(-5, 8), st.sampled_from(tuple(ACCOUNT_SHAPES)),
    st.sampled_from(("SYN RENT CHEQUE", "SYN TRANSFER")),
)


def _correct_amount(owner, pk, amount_minor):
    """Correct a row's amount as its edit page does, with the refresh that follows."""
    row = Transaction.objects.get(pk=pk)
    previous = transfer_matching_key(row)
    correct_transaction(owner, row, {"transaction_date": row.transaction_date, "description": row.description,
                                     "amount": Decimal(amount_minor) / 100})
    refresh_transfer_pairs(owner, transaction_ids=[pk], previous_keys=[previous])


@given(transfer_cases(), st.lists(LOOKALIKE, min_size=1, max_size=4), st.data())
def test_a_taken_back_change_leaves_the_same_rows_paired_among_equal_amounts(case, lookalikes, data):
    """Rows of the same amount arrive later; typos and windows come and go; no guess outlives them (#1067)."""
    transfers, _background = case
    with ledger.isolated():
        owner = ledger.make_member()
        accounts = _household_ledger(owner, [leg for transfer in transfers for leg in transfer.legs()])
        for number, (index, sign, offset, where, name) in enumerate(lookalikes):
            like = transfers[index % len(transfers)]
            row = Row(shifted(like.day, offset), sign * like.amount_minor, f"{name} {number}", "", f"SYN-9{number:04d}")
            ledger.import_rows(owner, accounts[where], ACCOUNT_SHAPES[where], [row])
        for _round in range(len(lookalikes)):
            for pair in TransferPair.objects.filter(status=TransferPair.Status.SUGGESTED):
                confirm_transfer_pair(owner, pair.pk)
            refresh_transfer_pairs(owner)

        def settled():
            pairs = TransferPair.objects.excluding_income_and_spending().order_by("pk")
            return list(pairs.values_list("pk", "status", "reasons")), ledger.totals(owner)

        before = settled()
        amounts = dict(ledger.active_rows(accounts.values()).values_list("pk", "amount_minor"))
        mistyped = data.draw(st.lists(st.sampled_from(sorted(amounts)), max_size=4, unique=True), label="mistyped")
        for number, pk in enumerate(mistyped):
            _correct_amount(owner, pk, (1 if amounts[pk] > 0 else -1) * (MAX_MINOR + 1 + number))
        for days in data.draw(st.lists(st.integers(0, 4), max_size=2), label="windows"):
            set_transfer_window_days(owner, days)
        put_back = [*mistyped, None]
        for pk in data.draw(st.permutations(put_back), label="put back"):
            if pk is None:
                set_transfer_window_days(owner, 5)
            else:
                _correct_amount(owner, pk, amounts[pk])

        assert settled() == before
        refresh_transfer_pairs(owner)
        assert settled() == before


@st.composite
def refund_cases(draw):
    transfer = draw(st.integers(1, MAX_MINOR))
    other = st.integers(1, MAX_MINOR).filter(lambda size: size != transfer)
    purchases = draw(st.lists(other, min_size=1, max_size=4))
    refunds = draw(st.lists(other, min_size=1, max_size=3))
    # Index len(purchases) picks the outgoing transfer leg, which totals already exclude.
    originals = draw(st.lists(st.integers(0, len(purchases)), min_size=len(refunds), max_size=len(refunds)))
    return transfer, tuple(purchases), tuple(zip(refunds, originals, strict=True))


@given(refund_cases())
# The shrunk counterexample from #506: a 0.01 refund linked to the excluded
# 0.02 transfer leg erased 0.01 of counted spending.
@example((2, (1,), ((1, 1),)))
def test_a_refund_reduces_spending_only_when_its_original_was_counted(case):
    transfer, purchases, refunds = case
    day = date(2026, 8, 10)
    checking = [Row(day, -transfer, "SYN TRANSFER TO SAVINGS", "", "")]
    checking += [Row(day, -size, f"SYN PURCHASE N{i}", "", "") for i, size in enumerate(purchases)]
    checking += [Row(day, size, f"SYN REFUND N{i}", "", "") for i, (size, _original) in enumerate(refunds)]
    savings = [Row(day, transfer, "SYN TRANSFER FROM CHECKING", "", "")]
    with ledger.isolated():
        owner = ledger.make_member()
        accounts = _household_ledger(owner, [("checking", row) for row in checking] + [("savings", row) for row in savings])
        assert TransferPair.objects.excluding_income_and_spending().count() == 1

        by_description = dict(ledger.active_rows([accounts["checking"]]).values_list("description", "pk"))
        originals = [by_description[f"SYN PURCHASE N{i}"] for i in range(len(purchases))]
        originals.append(by_description["SYN TRANSFER TO SAVINGS"])
        for i, (_size, original) in enumerate(refunds):
            try:
                link_refund(owner, by_description[f"SYN REFUND N{i}"], originals[original])
            except (PermissionDenied, ValidationError):
                pass

        # A refund of a counted purchase reduces spending, below zero when
        # refunds exceed purchases (a net refund). One aimed at the excluded
        # transfer leg must be refused, so it stays income.
        income = sum(size for size, original in refunds if original == len(purchases))
        spending = sum(purchases) - sum(size for size, original in refunds if original < len(purchases))
        household = selected_accounts(owner, scope=Account.Scope.HOUSEHOLD, cash_flow_only=True)
        assert ledger.totals(owner, household) == ledger.Totals(income, spending, income - spending)


# How a private savings leg joins the household after the links exist (#579). The
# last case stands for an account shared before the rule ran on a share, which
# only a later share-mode change can repair.
SHARE_AFTER_LINKING = (None, "share", "share_lent", "share_then_change_mode", "shared_earlier_then_change_mode")


def _share_savings_after_linking(owner, savings, household, how):
    if how == "shared_earlier_then_change_mode":
        Account.objects.filter(pk=savings.pk).update(
            scope=Account.Scope.HOUSEHOLD, household=household, share_mode=Account.ShareMode.CO_OWNED
        )
    elif how == "share_lent":
        share_account(owner, savings.pk, Account.ShareMode.LENT)
    elif how is not None:
        share_account(owner, savings.pk, Account.ShareMode.CO_OWNED)
    if how in ("share_then_change_mode", "shared_earlier_then_change_mode"):
        change_account_share_mode(owner, savings.pk, Account.ShareMode.LENT)


@st.composite
def later_exclusion_cases(draw):
    transfer = draw(st.integers(1, MAX_MINOR))
    other = st.integers(1, MAX_MINOR).filter(lambda size: size != transfer)
    kept = draw(st.lists(other, min_size=0, max_size=3))
    undone = draw(st.lists(other, min_size=0, max_size=3))
    refunds = draw(st.lists(other, min_size=1, max_size=3))
    # Indexes run over the kept purchases, then the undone ones, then the outgoing transfer leg.
    originals = draw(st.lists(st.integers(0, len(kept) + len(undone)), min_size=len(refunds), max_size=len(refunds)))
    # Whether the second member, rather than the owner, links each refund.
    by_member = draw(st.lists(st.booleans(), min_size=len(refunds), max_size=len(refunds)))
    # With transfer wording the pair is auto-marked at import; without it the owner confirms it.
    wording = draw(st.booleans())
    # A private savings leg makes the pair excluded for its owner only (#570, option a).
    private = draw(st.booleans())
    # Refunds linked after the pairing instead of before it.
    late = draw(st.booleans())
    # The pair is undone at the end, which brings back the links it dropped but not those it deleted.
    unpair = draw(st.booleans())
    # The private savings leg is shared after the links, which ends in the household case (#579).
    share = draw(st.sampled_from(SHARE_AFTER_LINKING)) if private else None
    refund_cases = tuple(zip(refunds, originals, by_member, strict=True))
    return transfer, tuple(kept), tuple(undone), refund_cases, wording, private, late, unpair, share


@given(later_exclusion_cases())
# A private-leg pair drops the owner's link, and undoing the pair must bring it back.
@example((2, (), (), ((1, 0, False),), False, True, False, True, None))
@example((2, (), (), ((1, 0, True),), True, True, True, True, None))
# The scenario in #579: the member links, the pair is marked, the owner shares the savings leg.
@example((2, (), (), ((1, 0, True),), True, True, False, False, "share"))
@example((2, (), (), ((1, 0, True),), True, True, False, False, "shared_earlier_then_change_mode"))
def test_a_refund_stops_reducing_spending_when_its_original_stops_counting(case):
    """The original becomes a transfer leg or its import is undone, before or after the link (#570).

    With a private savings leg only its owner sees the pair, so only the owner
    stops counting the transfer and its refunds; the other member and the
    household scope count both, whichever member linked the refund and when.
    Undoing the pair then restores the owner's dropped links, so the owner
    counts the private leg pair as the member does plus the savings deposit.
    Sharing the savings leg after the links, or changing its share mode, ends
    as if it had been a household account all along (#579).
    """
    transfer, kept, undone, refunds, wording, private, late, unpair, share = case
    day = date(2026, 8, 10)
    out_name, in_name = ("SYN TRANSFER TO SAVINGS", "SYN TRANSFER FROM CHECKING") if wording else ("SYN MOVE OUT", "SYN MOVE IN")
    undone_rows = [Row(day, -size, f"SYN UNDONE N{i}", "", f"SYN-U{i:04d}") for i, size in enumerate(undone)]
    checking = [Row(day, -transfer, out_name, "", "SYN-T0000")]
    checking += [Row(day, -size, f"SYN PURCHASE N{i}", "", f"SYN-P{i:04d}") for i, size in enumerate(kept)]
    checking += [Row(day, size, f"SYN REFUND N{i}", "", f"SYN-R{i:04d}") for i, (size, _o, _m) in enumerate(refunds)]
    transfer_index = len(kept) + len(undone)
    with ledger.isolated():
        owner = ledger.make_member()
        member = ledger.make_member("member")
        household = ledger.make_household(owner, member)
        accounts = {
            "checking": ledger.make_account(owner, ACCOUNT_TYPES["checking"], name="Synthetic Checking", household=household),
            "savings": ledger.make_account(
                owner, ACCOUNT_TYPES["savings"], name="Synthetic Savings", household=None if private else household
            ),
        }
        undone_import = ledger.import_rows(owner, accounts["checking"], HUNTINGTON, undone_rows)
        ledger.import_rows(owner, accounts["checking"], HUNTINGTON, checking)
        by_description = dict(ledger.active_rows([accounts["checking"]]).values_list("description", "pk"))
        originals = [by_description[f"SYN PURCHASE N{i}"] for i in range(len(kept))]
        originals += [by_description[f"SYN UNDONE N{i}"] for i in range(len(undone))]
        originals.append(by_description[out_name])

        def link_all():
            linked = set()
            for i, (_size, original, by_member_) in enumerate(refunds):
                try:
                    link_refund(member if by_member_ else owner, by_description[f"SYN REFUND N{i}"], originals[original])
                except ValidationError:
                    # Refused only to a member who already sees the transfer leg as excluded.
                    assert late and original == transfer_index and not (private and by_member_)
                else:
                    linked.add(i)
            return linked

        linked = set() if late else link_all()
        ledger.import_rows(owner, accounts["savings"], HUNTINGTON, [Row(day, transfer, in_name, "", "SYN-S0000")])
        for pair in TransferPair.objects.filter(status=TransferPair.Status.SUGGESTED):
            confirm_transfer_pair(owner, pair.pk)
        if late:
            linked = link_all()
        _share_savings_after_linking(owner, accounts["savings"], household, share)
        if undone_import is not None:
            undo_import_batch(owner, accounts["checking"].pk, undone_import.batch.pk)
        if unpair:
            undo_transfer_pair(owner, TransferPair.objects.excluding_income_and_spending().get().pk)

        assert TransferPair.objects.excluding_income_and_spending().count() == (0 if unpair else 1)
        # The owner sees the pair: only refunds of the kept purchases still reduce spending.
        income = sum(size for size, original, _m in refunds if original >= len(kept))
        spending = sum(kept) - sum(size for size, original, _m in refunds if original < len(kept))
        owner_view = ledger.Totals(income, spending, income - spending)
        private_leg = private and share is None
        if unpair and not private_leg:
            # Both members see the deposit and the transfer again; the deleted links stay deleted.
            owner_view = ledger.Totals(income + transfer, spending + transfer, income - spending)
        shared_view = owner_view
        to_transfer = [(i, size) for i, (size, original, _m) in enumerate(refunds) if original == transfer_index]
        linked_to_transfer = sum(size for i, size in to_transfer if i in linked)
        if not unpair:
            # A link dropped for the owner, or deleted for everyone, is neutral
            # while the original is a marked leg (owner decision 2026-11-29).
            neutral_income = owner_view.income - linked_to_transfer
            owner_view = ledger.Totals(neutral_income, owner_view.spending, neutral_income - owner_view.spending)
            shared_view = owner_view
        still_linked = sum(1 for _s, original, _m in refunds if original < len(kept))
        if private_leg:
            # Without the savings leg the transfer is spending, and a refund linked to it reduces it.
            income -= linked_to_transfer
            spending += transfer - linked_to_transfer
            shared_view = ledger.Totals(income, spending, income - spending)
            still_linked += sum(1 for i, _size in to_transfer if i in linked)
            if unpair:
                # The owner's dropped links count again; only the private deposit differs.
                owner_view = ledger.Totals(income + transfer, spending, income + transfer - spending)
        assert ledger.totals(owner) == owner_view
        assert ledger.totals(member) == shared_view
        for person in (owner, member):
            selected = selected_accounts(person, scope=Account.Scope.HOUSEHOLD, cash_flow_only=True)
            assert ledger.totals(person, selected) == shared_view
        assert RefundLink.objects.count() == still_linked


# 5. Exact money.

GENERIC_EXPORT_MAPPING = Mapping(
    date_column="date", description_column="description", date_format="iso", number_format="dot_none",
    amount_mode="signed", amount_column="amount_decimal", currency_column="currency",
)


@given(shapes, rows(max_size=8))
def test_amounts_survive_import_export_and_reimport_exactly(shape, source_rows):
    with ledger.isolated():
        owner, account = _new_member_with_account(shape)
        ledger.import_rows(owner, account, shape, source_rows)
        # Each source's sign convention lands as the ledger's: negative is money out.
        imported = Counter(ledger.active_rows([account]).values_list("transaction_date", "amount_minor", "currency"))
        assert imported == Counter((row.day, row.amount_minor, "USD") for row in source_rows)

        exported = b"".join(iter_transaction_csv(visible_transaction_queryset(owner).filter(account=account), owner))
        records = list(csv.DictReader(io.StringIO(exported.decode("utf-8"))))
        for record in records:
            assert Decimal(record["amount_decimal"]) * 100 == int(record["amount_minor"])
        assert Counter((date.fromisoformat(r["date"]), int(r["amount_minor"]), r["currency"]) for r in records) == imported

        copy = ledger.make_account(owner, Account.Type.CHECKING, name="Synthetic Reimport")
        ledger.import_file(owner, copy, exported, mapping=GENERIC_EXPORT_MAPPING, source=ImportBatch.Source.HUNTINGTON)
        reimported = Counter(ledger.active_rows([copy]).values_list("transaction_date", "amount_minor", "currency"))
        assert reimported == imported


@given(st.integers(-(2**63 - 1), 2**63 - 1))
def test_full_export_money_columns_round_trip_every_storable_amount(amount_minor):
    assert minor_from_decimal_string(money_decimal(amount_minor)) == amount_minor
    assert minor_from_decimal_string(format(Decimal(amount_minor) / Decimal(100), ".2f")) == amount_minor
