"""Migrate a populated synthetic database from an old state to head (#532).

Empty-database migration checks return before any data path runs, so a
migration that breaks on real rows (#391) was first tried on production. This
seeds the old schema through its historical models (tests/migration_fixtures)
and migrates forward to every leaf, then checks that rows, money and NOT NULL
columns survive. postgres.yml runs it on PostgreSQL 18; locally use
bash scripts/test_postgres.sh -m migration -rP.
"""
import time

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import F

from tests.migration_fixtures import builder

START_POINTS = {
    "0040": [("finance", "0040_saved_transaction_filter")],
    # #391's shape: 0060 runs on populated data before 0061 adds a Household column.
    "0059": [("finance", "0059_audit_operations")],
}
# 0070 deletes recurring alerts raised before sources were recorded (#520).
DELETED_ALERT_KINDS = ("recurring_price", "recurring_missed")
# 0076 deletes chat that may have quoted a row its member no longer sees (#569).
DELETED_CHAT_MEMBER = "Synthetic Drew"
# 0101 deletes a confirmed recurring series with no charges when no account of
# its owner's holds its merchant, and keeps one emptied of their own charges.
DELETED_SERIES_NAME = "Synthetic emptied"
KEPT_SERIES_NAME = "Synthetic kept gym"
# 0103 does the same for dismissed ones, and keeps one that still has charges.
DELETED_DISMISSED_NAMES = {"Synthetic box", "Synthetic dismissed stream"}
KEPT_DISMISSED_NAMES = {"Synthetic dismissed gym", "Synthetic dismissed software"}
BEFORE_DISMISSED_REPAIR = [("finance", "0102_recurring_series_name_typed")]
# The table 0105 adds, which that step back drops.
ADDED_AFTER_REPAIR = "finance_lostreplacementnotice"
# 0060 appends the restorations it makes to the correction history.
APPEND_ONLY = {"finance_transactioncorrectionhistory"}
# Money columns a migration drops after copying their values elsewhere. Each
# moved total must arrive whole; a money column dropped without an entry here
# fails the test.
MOVED_MONEY = {
    # 0071 turns each series' acknowledged price into its owner's acknowledgement (#523).
    "finance_recurringseries.acknowledged_amount_minor": "finance_recurringpriceacknowledgement.amount_minor",
}


def _scalar(sql, params=()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def _rows(sql):
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall()


def _counts():
    tables = set(connection.introspection.table_names()) - {"django_migrations"}
    quote = connection.ops.quote_name
    return {table: _scalar(f"SELECT COUNT(*) FROM {quote(table)}") for table in sorted(tables)}  # noqa: S608 - identifiers come from the schema and are quoted by quote_name; no values


def _money_columns(apps):
    return {
        f"{model._meta.db_table}.{field.column}"
        for model in apps.get_app_config("finance").get_models()
        for field in model._meta.concrete_fields if field.name.endswith("_minor")
    }


def _total(key):
    table, column = (connection.ops.quote_name(part) for part in key.split("."))
    return _rows(f"SELECT COUNT({column}), SUM({column}) FROM {table}")  # noqa: S608 - identifiers come from the schema and are quoted by quote_name; no values


def _money_queries(apps, kept):
    """One SQL query per money column in kept, grouped by account where the table has one."""
    quote = connection.ops.quote_name
    queries = {}
    for model in apps.get_app_config("finance").get_models():
        table = quote(model._meta.db_table)
        columns = {field.name: field.column for field in model._meta.concrete_fields}
        group = columns.get("account")
        for name, column in columns.items():
            if not name.endswith("_minor") or f"{model._meta.db_table}.{column}" not in kept:
                continue
            if group:
                sql = (f"SELECT {quote(group)}, COUNT({quote(column)}), SUM({quote(column)}) FROM {table} "  # noqa: S608 - quoted schema identifiers only
                       f"GROUP BY {quote(group)} ORDER BY {quote(group)}")
            else:
                sql = f"SELECT COUNT({quote(column)}), SUM({quote(column)}) FROM {table}"  # noqa: S608 - identifiers come from the schema and are quoted by quote_name; no values
            queries[f"{model._meta.db_table}.{column}"] = sql
    return queries


def _money(queries):
    return {key: _rows(sql) for key, sql in queries.items()}


def _became_not_null(old_apps, new_apps):
    """(table, column) pairs that are NOT NULL at head but were nullable or absent at the start."""
    became = []
    for model in new_apps.get_app_config("finance").get_models():
        try:
            old = old_apps.get_model("finance", model.__name__)
            old_fields = {field.column: field for field in old._meta.concrete_fields}
        except LookupError:
            continue  # A table created after the start has no old rows to check.
        for field in model._meta.concrete_fields:
            previous = old_fields.get(field.column)
            if not field.null and (previous is None or previous.null):
                became.append((model._meta.db_table, field.column))
    return became


def _column_is_nullable(table, column):
    if connection.vendor != "postgresql":
        return None
    return _scalar(
        "SELECT is_nullable FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
        (table, column),
    ) == "YES"


@pytest.mark.migration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("start", sorted(START_POINTS))
def test_populated_database_migrates_to_head(start):
    target = START_POINTS[start]
    executor = MigrationExecutor(connection)
    head = executor.loader.graph.leaf_nodes()
    new_apps = executor.loader.project_state(head).apps
    try:
        executor.migrate(target)
        old_apps = executor.loader.project_state(target).apps
        began = time.monotonic()
        summary = builder.build(old_apps)
        built = time.monotonic()
        assert summary["transactions"] >= 2000
        assert summary["weak_auto_marked"] > 0

        dropped = _money_columns(old_apps) - _money_columns(new_apps)
        assert dropped == set(MOVED_MONEY), "declare where each dropped money column went in MOVED_MONEY"
        money_queries = _money_queries(old_apps, _money_columns(new_apps))
        counts, money = _counts(), _money(money_queries)
        moved = {key: _total(key) for key in MOVED_MONEY}
        assert all(count for ((count, _),) in moved.values()), "seed a value in every moved money column"
        deleted_alerts = old_apps.get_model("finance", "Alert").objects.filter(kind__in=DELETED_ALERT_KINDS).count()
        assert deleted_alerts > 0
        chats = old_apps.get_model("finance", "AiConversation").objects.filter(
            member__display_name=DELETED_CHAT_MEMBER
        )
        deleted_chats = chats.count()
        deleted_chat_messages = old_apps.get_model("finance", "AiConversationMessage").objects.filter(
            conversation__in=chats
        ).count()
        assert deleted_chats > 0
        OldSeries = old_apps.get_model("finance", "RecurringSeries")
        merchants = list(OldSeries.objects.values_list("display_name", "merchant_key"))
        deleted_confirmed = OldSeries.objects.filter(
            display_name=DELETED_SERIES_NAME, status="confirmed", members__isnull=True
        )
        deleted_dismissed = OldSeries.objects.filter(
            display_name__in=DELETED_DISMISSED_NAMES, status="dismissed", members__isnull=True
        )
        assert deleted_dismissed.count() == len(DELETED_DISMISSED_NAMES)
        deleted_rows = deleted_confirmed | deleted_dismissed
        deleted_series = deleted_rows.count()
        deleted_series_minor = sum(deleted_rows.values_list("typical_amount_minor", flat=True))
        assert deleted_confirmed.exists()
        # Its usual amount leaves the series' money total with it.
        series_money = "finance_recurringseries.typical_amount_minor"
        ((series_count, series_sum),) = money[series_money]
        money = dict(money, **{series_money: [(series_count - deleted_series, series_sum - deleted_series_minor)]})
        # 0079 (#642) must leave every rule's category as it was.
        rule_categories = dict(old_apps.get_model("finance", "CategoryRule").objects.values_list("pk", "category_id"))
        assert rule_categories

        executor = MigrationExecutor(connection)
        executor.migrate(head)
        migrated = time.monotonic()
        print(f"start {target[0][1]}: {summary}; built in {built - began:.1f}s, migrated in {migrated - built:.1f}s")

        names = set(new_apps.get_model("finance", "RecurringSeries").objects.filter(
            status="dismissed"
        ).values_list("display_name", flat=True))
        assert names == KEPT_DISMISSED_NAMES
        after = _counts()
        expected = dict(counts, finance_alert=counts["finance_alert"] - deleted_alerts,
                        finance_aiconversation=counts["finance_aiconversation"] - deleted_chats,
                        finance_aiconversationmessage=counts["finance_aiconversationmessage"] - deleted_chat_messages,
                        finance_recurringseries=counts["finance_recurringseries"] - deleted_series)
        for table, count in expected.items():
            if table in APPEND_ONLY:
                assert after[table] >= count, table
            else:
                assert after[table] == count, table
        assert _money(money_queries) == money
        # 0096 adds provenance storage without guessing identities for old history.
        assert not new_apps.get_model("finance", "DeletedRefundLink").objects.exists()
        assert not new_apps.get_model("finance", "TransactionCorrectionHistory").objects.filter(
            refund_original_id__isnull=False
        ).exists()
        # 0110 (#1091) stores a refund's category from before its link, and guesses nothing for old links.
        links = new_apps.get_model("finance", "RefundLink")
        assert links.objects.exists()
        assert not links.objects.exclude(category_id_before_link=None, category_source_before_link=None).exists()
        assert {key: _total(target) for key, target in MOVED_MONEY.items()} == moved
        assert not new_apps.get_model("finance", "RecurringSeries").objects.filter(
            display_name=DELETED_SERIES_NAME
        ).exists()
        assert new_apps.get_model("finance", "RecurringSeries").objects.filter(
            display_name=KEPT_SERIES_NAME, members__isnull=True
        ).exists()
        # 0102 records no typed name: every existing series counts as named
        # from its charges.
        assert new_apps.get_model("finance", "RecurringSeries").objects.exists()
        assert not new_apps.get_model("finance", "RecurringSeries").objects.filter(name_typed=True).exists()
        # 0098 (#954) marks every existing batch's follow-up finished, active
        # and archived alike, so the daily pass never reprocesses history.
        Batch = new_apps.get_model("finance", "ImportBatch")
        assert Batch.objects.filter(status="archived").exists()
        assert not Batch.objects.filter(followup_finished_at__isnull=True).exists()
        assert not Batch.objects.exclude(followup_finished_at=F("imported_at")).exists()

        became = _became_not_null(old_apps, new_apps)
        assert became, "expected at least one column to become NOT NULL after the start"
        for table, column in became:
            quote = connection.ops.quote_name
            null_count = _scalar(f"SELECT COUNT(*) FROM {quote(table)} WHERE {quote(column)} IS NULL")  # noqa: S608 - identifiers come from the schema and are quoted by quote_name; no values
            assert null_count == 0, (table, column)
            assert _column_is_nullable(table, column) is not True, (table, column)

        # 0079 (#642) marks nothing: no row is an untracked transfer, and every
        # existing rule still sets the category it set before.
        assert not new_apps.get_model("finance", "Transaction").objects.filter(untracked_transfer=True).exists()
        Rule = new_apps.get_model("finance", "CategoryRule")
        assert set(Rule.objects.values_list("action", flat=True)) == {"categorize"}
        assert dict(Rule.objects.values_list("pk", "category_id")) == rule_categories
        assert not Rule.objects.filter(scope_household__isnull=False).exists()
        assert not new_apps.get_model("finance", "RuleApplicationEntry").objects.filter(marked_untracked=True).exists()

        # The data migrations on the way did their jobs on populated rows.
        Pair = new_apps.get_model("finance", "TransferPair")
        assert not Pair.objects.filter(status="auto_marked", leg_a__description="Synthetic plain move").exists()
        assert Pair.objects.filter(status="auto_marked", kind="card_payment").exists()
        # 0109 (#1067): when a member confirmed a stored pair is not known, so no pair gets a time.
        assert Pair.objects.filter(status="confirmed").exists()
        assert not Pair.objects.filter(decided_at__isnull=False).exists()
        Person = new_apps.get_model("finance", "Person")
        assert Person.objects.filter(privacy_policy_dismissed_version__isnull=False).count() == 1
        assert not new_apps.get_model("finance", "Budget").objects.filter(rollover_started_month__year__lt=2000).exists()
        # 0097 (#859): confirmed series get the default kind from their charges' dominant
        # category; no series is marked as a member's choice, and others stay bills.
        Series = new_apps.get_model("finance", "RecurringSeries")
        assert dict(Series.objects.values_list("display_name", "kind")) == {
            "Synthetic streaming": "bill",
            "Synthetic software": "subscription",
            "Synthetic gym": "bill",
            # 0101 keeps this one: its owner's own card holds its merchant.
            "Synthetic kept gym": "bill",
            # 0103 keeps these two dismissed ones and removes the others.
            "Synthetic dismissed gym": "bill",
            "Synthetic dismissed software": "bill",
            "Synthetic coded": "bill",
        }
        assert not Series.objects.filter(kind_set_at__isnull=False).exists()
        # 0113 (#1070): nobody has answered for a cadence yet.
        assert not Series.objects.filter(cadence_answered_on__isnull=False).exists()
        assert not Series.objects.filter(cadence_chosen_on__isnull=False).exists()
        assert not Series.objects.filter(cadence_declined__isnull=False).exists()
        assert not Series.objects.filter(cadence_misfit_from__isnull=False).exists()
        # 0106 (#925) drops the changing code from the one merchant that has it, and no other.
        old_merchants = {name: key for name, key in merchants if name not in DELETED_DISMISSED_NAMES | {DELETED_SERIES_NAME}}
        assert old_merchants["Synthetic coded"] == "synthetic coded p a f c"
        assert dict(Series.objects.values_list("display_name", "merchant_key")) == {
            **old_merchants, "Synthetic coded": "synthetic coded",
        }
        # Conversations from before #569 record every household plan and budget their member could see.
        quoted = {
            row.member.display_name: (row.used_planned_item_ids, row.used_budget_ids)
            for row in new_apps.get_model("finance", "AiConversation").objects.select_related("member")
        }
        household_rows = [
            sorted(new_apps.get_model("finance", name).objects.filter(
                scope="household", household__name="Synthetic Home"
            ).values_list("pk", flat=True))
            for name in ("PlannedItem", "Budget")
        ]
        assert all(household_rows)
        assert quoted == {
            "Synthetic Alex": tuple(household_rows),
            "Synthetic Blair": tuple(household_rows),
            "Synthetic Casey": ([], []),
        }

        # 0111 (#1111): its table is newer than the start, so its rows join here, go back past it and come forward.
        fund_entries = builder.add_fund_entries(new_apps)
        # 0103 goes back and forward again on the same rows and changes nothing more.
        settled, settled_money = _counts(), _money(money_queries)
        # 0105's table is new and empty, and going back drops only that one.
        assert settled[ADDED_AFTER_REPAIR] == 0
        before_added = {table: count for table, count in settled.items() if table != ADDED_AFTER_REPAIR}
        for step, step_counts in ((BEFORE_DISMISSED_REPAIR, before_added), (head, settled)):
            MigrationExecutor(connection).migrate(step)
            assert (_counts(), _money(money_queries)) == (step_counts, settled_money)
        assert Series.objects.get(display_name="Synthetic coded").merchant_key == "synthetic coded"
        assert len(fund_entries) == 5 and builder.fund_entry_facts(new_apps) == fund_entries
        # The app put nothing back before 0111, so it marks no stored entry as the app's.
        assert not new_apps.get_model("finance", "FundEntry").objects.filter(by_app=True).exists()
        print(f"fund entries through 0111: {len(fund_entries)} kept, 0 marked as the app's")
    finally:
        MigrationExecutor(connection).migrate(head)
