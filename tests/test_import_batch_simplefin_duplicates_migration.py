"""Migration 0112 leaves the imports stored before it as unknown, not as "SimpleFIN stood for nothing" (#1116).

Undoing a SimpleFIN import names the rows a file had left out for it from this
record, so an older import must not look as if it had left out none. Synthetic data only.
"""

from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from finance.models import ImportBatch
from tests.properties import harness as ledger
from tests.properties.strategies import HUNTINGTON, Row

BEFORE = [("finance", "0111_fund_entry_by_app")]


@pytest.mark.django_db(transaction=True)
def test_an_import_from_before_0112_records_unknown_and_a_new_one_records_nothing_left_out():
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        owner = ledger.make_member("synthetic-0112-owner")
        account = ledger.make_account(owner, HUNTINGTON.account_type)
        old = ledger.import_rows(owner, account, HUNTINGTON, [Row(date(2026, 9, 28), -450, "SYN COFFEE", "", "SYN-1")])
        assert old.batch.simplefin_duplicates == {}

        executor.migrate(BEFORE)
        executor = MigrationExecutor(connection)
        executor.migrate(latest)

        stored = ImportBatch.objects.get(pk=old.batch.pk)
        assert stored.simplefin_duplicates is None
        assert stored.skipped_duplicates == {}
        new = ledger.import_rows(owner, account, HUNTINGTON, [Row(date(2026, 9, 29), -450, "SYN COFFEE", "", "SYN-2")])
        assert ImportBatch.objects.get(pk=new.batch.pk).simplefin_duplicates == {}
    finally:
        MigrationExecutor(connection).migrate(latest)
