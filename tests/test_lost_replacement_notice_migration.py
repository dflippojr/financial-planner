"""0108 leaves notices already waiting in place, and they give no reason (#1057). Synthetic data only."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from finance.models import LostReplacementNotice
from tests.test_recurring_planned_item_notice import _bill_on, _plan

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("finance", "0107_recurring_series_shared_words")]


def test_a_waiting_notice_survives_the_upgrade_and_gives_no_reason():
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes("finance")
    _owner, builder, _series, _rows = _bill_on("joint")
    item = _plan(builder, None)
    waiting = LostReplacementNotice.objects.create(person=builder, planned_item=item, own_private_item=True)
    try:
        # The version before 0108 has the row without the column.
        MigrationExecutor(connection).migrate(BEFORE)
        with connection.cursor() as cursor:
            columns = {
                column.name for column in connection.introspection.get_table_description(
                    cursor, LostReplacementNotice._meta.db_table
                )
            }
        assert "own_private_item" not in columns
    finally:
        MigrationExecutor(connection).migrate(latest)

    (upgraded,) = LostReplacementNotice.objects.all()
    assert (upgraded.pk, upgraded.person_id, upgraded.planned_item_id, upgraded.created_at) == (
        waiting.pk, builder.pk, item.pk, waiting.created_at
    )
    assert upgraded.own_private_item is False
