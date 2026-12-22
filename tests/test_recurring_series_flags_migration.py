"""The typed-name flag's migration adds it and reverses without losing a row.

Synthetic data only.
"""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

BEFORE = [("finance", "0101_remove_confirmed_series_without_charges")]
AFTER = [("finance", "0102_recurring_series_name_typed")]
NAMES = ["Synthetic Typed Gym", "Synthetic Derived Stream"]


def _migrate(target):
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


def _columns(table="finance_recurringseries"):
    with connection.cursor() as cursor:
        return {column.name for column in connection.introspection.get_table_description(cursor, table)}


def _count(table):
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM {connection.ops.quote_name(table)}")  # noqa: S608 - a fixed table name, quoted
        return cursor.fetchone()[0]


def _seed(apps):
    user = apps.get_model("auth", "User").objects.create(username="synthetic-builder")
    person = apps.get_model("finance", "Person").objects.create(user=user, display_name="Synthetic Builder")
    for index, name in enumerate(NAMES):
        apps.get_model("finance", "RecurringSeries").objects.create(
            person=person, merchant_key=name.lower(), display_name=name, cadence="monthly",
            typical_amount_minor=-1234, currency="USD", status="confirmed", confidence="low",
            reasons=["synthetic reason"], fingerprint=f"{index}" * 64,
        )


def _rows(apps):
    return sorted(apps.get_model("finance", "RecurringSeries").objects.values_list("display_name", "typical_amount_minor"))


@pytest.mark.django_db(transaction=True)
def test_the_typed_name_flag_migrates_forward_and_back_with_rows_in_place():
    head = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        before = _migrate(BEFORE)
        _seed(before)
        expected = _rows(before)
        assert "name_typed" not in _columns()

        after = _migrate(AFTER)
        Series = after.get_model("finance", "RecurringSeries")
        assert _rows(after) == expected
        # Rows from before the flag count as named from their charges.
        assert list(Series.objects.values_list("name_typed", flat=True)) == [False, False]
        Series.objects.filter(display_name=NAMES[0]).update(name_typed=True)

        back = _migrate(BEFORE)
        assert "name_typed" not in _columns()
        assert _rows(back) == expected

        again = _migrate(AFTER)
        assert _rows(again) == expected
        assert not again.get_model("finance", "RecurringSeries").objects.filter(name_typed=True).exists()
    finally:
        MigrationExecutor(connection).migrate(head)


@pytest.mark.django_db(transaction=True)
def test_the_typed_name_flag_goes_back_from_head_with_series_and_charges_in_place():
    from finance.models import Account, RecurringSeries
    from finance.recurring_services import create_manual_series, refresh_recurring_series
    from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person

    head = MigrationExecutor(connection).loader.graph.leaf_nodes()
    owner = make_person("owner")
    builder = make_person("builder")
    household = make_household(owner, builder)
    joint = make_account(
        owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    rows = add_monthly_charges(owner, joint, description="Synthetic Zqx Gym", amount_minor=-4321, count=3)
    series = create_manual_series(builder, NAMES[0], RecurringSeries.Cadence.MONTHLY, [row.pk for row in rows])
    refresh_recurring_series(builder)
    assert RecurringSeries.objects.get(pk=series.pk).name_typed is True
    assert RecurringSeries.objects.get(pk=series.pk).members.count() == 3
    counts = (_count("finance_recurringseries"), _count("finance_recurringseriesmember"))
    try:
        _migrate(BEFORE)
        assert "name_typed" not in _columns()
        assert (_count("finance_recurringseries"), _count("finance_recurringseriesmember")) == counts

        after = _migrate(head)
        assert (_count("finance_recurringseries"), _count("finance_recurringseriesmember")) == counts
        # Coming back, every row starts as named from its charges.
        assert not after.get_model("finance", "RecurringSeries").objects.filter(name_typed=True).exists()
    finally:
        MigrationExecutor(connection).migrate(head)
