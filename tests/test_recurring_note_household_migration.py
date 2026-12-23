"""The note-household migration keeps every series and its note, and reverses. Synthetic data only."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.test_recurring_series_flags_migration import _columns, _migrate, _seed

BEFORE = [("finance", "0103_remove_dismissed_series_without_charges")]
AFTER = [("finance", "0104_recurring_series_note_household")]


def _notes(apps):
    return sorted(apps.get_model("finance", "RecurringSeries").objects.values_list("display_name", "note"))


@pytest.mark.django_db(transaction=True)
def test_the_note_household_migrates_forward_and_back_with_series_and_notes_in_place():
    head = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        before = _migrate(BEFORE)
        _seed(before)
        before.get_model("finance", "RecurringSeries").objects.update(note="Synthetic note")
        expected = _notes(before)
        assert "note_household_id" not in _columns()

        after = _migrate(AFTER)
        assert _notes(after) == expected
        # What the bill held when an existing note was saved is not known.
        Series = after.get_model("finance", "RecurringSeries")
        assert list(Series.objects.values_list("note_household", flat=True)) == [None, None]

        back = _migrate(BEFORE)
        assert "note_household_id" not in _columns()
        assert _notes(back) == expected
    finally:
        MigrationExecutor(connection).migrate(head)
