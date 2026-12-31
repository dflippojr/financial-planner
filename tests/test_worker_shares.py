"""On several workers the long tests start first, and each worker's database is complete (#1141)."""

from collections import Counter
from dataclasses import dataclass

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.conftest import LONG_TESTS, long_tests_first


@dataclass(frozen=True)
class Item:
    nodeid: str


def _shares(items, workers):
    """What xdist's worksteal gives each worker at the start: runs of the list, a rest going to the last ones."""
    shares, start = [], 0
    for remaining in range(workers, 0, -1):
        size = (len(items) - start) // remaining
        shares.append(items[start:start + size])
        start += size
    return shares


@pytest.mark.parametrize("workers", [2, 3, 4])
@pytest.mark.parametrize(("short", "long"), [(100, 0), (101, 6), (3, 7), (0, 9), (1, 1), (0, 0)])
def test_every_test_stays_once_and_the_long_ones_lead_the_shares(short, long, workers):
    names = [f"{LONG_TESTS[index % len(LONG_TESTS)]}[{index}]" for index in range(long)]
    items = [Item(f"tests/test_other.py::test_{index}") for index in range(short)] + [Item(name) for name in names]

    ordered = long_tests_first(items, workers)

    assert Counter(ordered) == Counter(items)
    shares = _shares([item.nodeid in names for item in ordered], workers)
    for share in shares:
        assert share == sorted(share, reverse=True), "a short test comes before a long one"
    if short >= long * workers:
        counts = [sum(share) for share in shares]
        assert max(counts) - min(counts) <= 1


def test_the_longest_come_first():
    items = [Item(name) for name in reversed(LONG_TESTS)]

    assert [share[0].nodeid for share in _shares(long_tests_first(items, 4), 4)] == list(LONG_TESTS[:4])


@pytest.mark.django_db
def test_the_test_database_has_every_migration():
    """Also when it is a copy of the one that another worker migrated."""
    executor = MigrationExecutor(connection)

    assert executor.migration_plan(executor.loader.graph.leaf_nodes()) == []
