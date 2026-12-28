"""0111 marks no stored fund entry as the app's, and the previous release runs on its schema (#1111). Synthetic data only."""

from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from finance.fund_draw_downs import apply_fund_draw_downs
from finance.fund_services import fund_history, undo_draw_down
from finance.lifecycle_services import delete_member_data
from finance.models import FundEntry
from finance.transfer_pairing import undo_transfer_pair
from tests.test_fund_transfer_back import BILL, TODAY, Shared

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("finance", "0110_refund_link_category_before_link")]
COLUMNS = ("pk", "kind", "amount_minor", "transaction_id", "undone_at", "undone_by_id", "actor_id", "created_at")


def _previous_release():
    """FundEntry as the release before 0111 knows it, on the schema as it is now."""
    return MigrationExecutor(connection).loader.project_state(BEFORE).apps.get_model("finance", "FundEntry")


def test_an_undo_from_before_the_upgrade_is_nobodys_but_not_the_apps():
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes("finance")
    shared = Shared()
    undo_draw_down(shared.member, shared.entry)
    delete_member_data(shared.member)
    stored = list(FundEntry.objects.order_by("pk").values_list(*COLUMNS))
    try:
        MigrationExecutor(connection).migrate(BEFORE)
        with connection.cursor() as cursor:
            table = connection.introspection.get_table_description(cursor, FundEntry._meta.db_table)
        assert "by_app" not in {column.name for column in table}
    finally:
        MigrationExecutor(connection).migrate(latest)
    assert list(FundEntry.objects.order_by("pk").values_list(*COLUMNS)) == stored
    assert not FundEntry.objects.filter(by_app=True).exists()
    apply_fund_draw_downs(today=TODAY)
    assert shared.held == BILL
    assert not any(row.put_back for row in fund_history(shared.owner, shared.fund))


def test_the_previous_release_writes_on_the_new_schema():
    """After going back, its inserts leave the column out, and its undo by hand is not taken for the app's."""
    shared = Shared()
    Entry = _previous_release()
    assert "by_app" not in {field.name for field in Entry._meta.fields}
    added = Entry.objects.create(goal_id=shared.fund.pk, kind="assign", reason="manual", amount_minor=5_000,
                                 entry_date=date(2026, 12, 11), actor_id=shared.owner.pk)
    undone = Entry.objects.get(pk=shared.entry.pk)
    undone.undone_at, undone.undone_by_id = timezone.now(), shared.member.pk
    undone.save(update_fields=("undone_at", "undone_by"))
    assert dict(FundEntry.objects.filter(pk__in=(added.pk, undone.pk)).values_list("pk", "by_app")) == {
        added.pk: False, undone.pk: False
    }


def test_what_the_app_put_back_is_still_known_after_going_back_and_forward_on_the_same_schema():
    shared = Shared()
    pair = shared.member_marks(shared.savings)
    # The previous release reads and saves the row without knowing the column.
    entry = _previous_release().objects.get(pk=shared.entry.pk)
    entry.save()
    undo_transfer_pair(shared.owner, pair.pk)
    apply_fund_draw_downs(today=TODAY)
    assert shared.held == 0
