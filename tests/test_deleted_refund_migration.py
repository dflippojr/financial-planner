"""0096 preserves populated rows, reads named legacy history, and reverses cleanly."""

from datetime import date
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from finance.models import DeletedRefundLink, Transaction, TransactionCorrectionHistory
from tests.test_categorization import make_account, make_household, make_person
from tests.test_refund_totals import _totals

BEFORE = [("finance", "0095_transfer_pair_undone_by")]


def make_transaction(old_apps, owner, account, *, amount_minor):
    """One imported row, written through the 0095 models: later migrations add ImportBatch columns (#954)."""
    batch = old_apps.get_model("finance", "ImportBatch").objects.create(
        account_id=account.pk, imported_by_id=owner.pk, source="huntington", source_file_sha256="b" * 64,
        date_range_start=date(2026, 1, 1), date_range_end=date(2026, 1, 31),
    )
    return old_apps.get_model("finance", "Transaction").objects.create(
        account_id=account.pk, import_batch=batch, transaction_date=date(2026, 1, 2), amount_minor=amount_minor,
        description="Synthetic row", kind="cash_flow", source_row_number=2,
        fingerprint=f"{account.pk}-{amount_minor}".encode().hex().ljust(64, "a")[:64],
        original_fields={"Synthetic Amount": str(amount_minor)},
    )


@pytest.mark.migration
@pytest.mark.django_db(transaction=True)
def test_0096_sqlmigrate_adds_nullable_history_identity_without_a_validated_check():
    from django.db.backends.postgresql.base import DatabaseWrapper

    output = StringIO()
    call_command("sqlmigrate", "finance", "0096", stdout=output)
    additions = [line for line in output.getvalue().splitlines() if 'ADD COLUMN "refund_original_id"' in line]
    assert len(additions) == 1
    assert "NULL" in additions[0]
    assert "CHECK" not in additions[0].upper(), additions[0]

    # Inspect PostgreSQL's actual backend field DDL without opening a connection.
    postgres = DatabaseWrapper({"ENGINE": "django.db.backends.postgresql", "NAME": "synthetic"})
    state = MigrationExecutor(connection).loader.project_state([("finance", "0096_deleted_refund_provenance")])
    history = state.apps.get_model("finance", "TransactionCorrectionHistory")
    for model in (history, TransactionCorrectionHistory):
        field = model._meta.get_field("refund_original_id")
        assert field.get_internal_type() == "BigIntegerField"
        assert field.null
        assert field.db_parameters(postgres)["check"] is None


@pytest.mark.migration
@pytest.mark.django_db(transaction=True)
def test_0096_populated_upgrade_and_rollback_preserve_money_and_classify_old_history():
    executor = MigrationExecutor(connection)
    head = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate(BEFORE)
        old_apps = executor.loader.project_state(BEFORE).apps
        old_history = old_apps.get_model("finance", "TransactionCorrectionHistory")
        owner = make_person("owner")
        make_household(owner)
        checking = make_account(owner)
        card = make_account(owner, name="Synthetic Refunds")
        original = make_transaction(old_apps, owner, checking, amount_minor=-5000)
        Transaction.objects.filter(pk=original.pk).update(untracked_transfer=True)
        named = make_transaction(old_apps, owner, card, amount_minor=2000)
        unnamed = make_transaction(old_apps, owner, card, amount_minor=1500)
        old_history.objects.create(
            transaction_id=named.pk, actor_id=owner.pk, field_name="refund_link",
            previous_description=f"linked (original transaction #{original.pk})", new_description="unlinked",
        )
        old_history.objects.create(
            transaction_id=unnamed.pk, actor_id=owner.pk, field_name="refund_link",
            previous_description="linked", new_description="unlinked",
        )
        money = list(Transaction.objects.order_by("pk").values_list("pk", "amount_minor", "currency"))
        history_columns = tuple(field.attname for field in old_history._meta.concrete_fields)
        history_rows = list(old_history.objects.order_by("pk").values_list(*history_columns))

        MigrationExecutor(connection).migrate(head)

        assert list(Transaction.objects.order_by("pk").values_list("pk", "amount_minor", "currency")) == money
        assert list(TransactionCorrectionHistory.objects.order_by("pk").values_list(*history_columns)) == history_rows
        assert not TransactionCorrectionHistory.objects.filter(refund_original_id__isnull=False).exists()
        assert not DeletedRefundLink.objects.exists()
        output = StringIO()
        call_command("repair_refund_links", stdout=output)
        assert output.getvalue().endswith("Ambiguous historical refunds left as income: 1.\n")
        assert list(DeletedRefundLink.objects.values_list("refund_id", "original_id")) == [(named.pk, original.pk)]
        assert _totals(owner) == (1500, 0)
        repaired_history_rows = list(TransactionCorrectionHistory.objects.order_by("pk").values_list(*history_columns))
        assert repaired_history_rows[:len(history_rows)] == history_rows
        assert len(repaired_history_rows) == len(history_rows) + 1
        print("0095 -> 0096: 3 USD transaction rows and 2 history rows preserved; named refund neutral, ambiguous count 1")

        MigrationExecutor(connection).migrate(BEFORE)

        assert "finance_deletedrefundlink" not in connection.introspection.table_names()
        assert list(Transaction.objects.order_by("pk").values_list("pk", "amount_minor", "currency")) == money
        assert list(old_history.objects.order_by("pk").values_list(*history_columns)) == repaired_history_rows
        print("0096 -> 0095: provenance schema removed; all transaction amounts, currencies and history rows preserved")

        MigrationExecutor(connection).migrate(head)
        call_command("repair_refund_links", stdout=StringIO())
        assert _totals(owner) == (1500, 0)
        print("0095 -> 0096 again: named legacy history repaired again; ambiguous refund remains income")
    finally:
        MigrationExecutor(connection).migrate(head)
