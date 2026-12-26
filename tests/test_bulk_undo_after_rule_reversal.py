"""Undoing a bulk edit after the rule under it was reversed (#1076, finding 17).

A bulk edit remembers what each row held before it. When that came from a rule
that has been reversed since, undoing the bulk edit puts back what the row held
before the rule, so neither the rule's change nor the bulk edit's remains.
"""

import json
from datetime import date

import pytest

from finance import ai_tools
from finance.bulk_edit_services import (
    ACTION_CATEGORY,
    ACTION_UNMARK_UNTRACKED,
    apply_bulk_edit,
    undo_bulk_edit,
)
from finance.cash_flow import cash_flow_report, spending_by_category_report
from finance.category_services import assign_category
from finance.export import collect_export_tables
from finance.ledger_counting import income_and_spending_totals
from finance.models import Account, Category, CategoryRule, Transaction
from finance.refund_links import link_refund
from finance.rule_services import apply_rule, reverse_application, save_category_rule, set_rule_enabled
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.properties import harness as ledger
from tests.properties.strategies import HUNTINGTON, Row
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

Source = Transaction.CategorySource
WINDOW = date(2026, 1, 1), date(2026, 1, 31)
TODAY = date(2026, 2, 15)


class World:
    def __init__(self):
        self.owner = make_person("owner")
        self.household = make_household(self.owner)
        self.row = make_transaction(
            self.owner, make_account(self.owner), amount_minor=-4000, description="SYN BROKERAGE MOVE",
        )

    def category(self, name):
        return Category.objects.get(household=self.household, name=name)

    def apply(self, *, category=None):
        """Save and apply a rule for the row: one that sets `category`, or one that marks an untracked transfer."""
        rule = save_category_rule(
            self.owner, owner_kind="personal", description_contains="brokerage move", account_id=None,
            min_amount_minor=None, max_amount_minor=None, priority=0,
            category_id=None if category is None else self.category(category).pk,
            **({} if category else {"action": CategoryRule.Action.UNTRACKED_TRANSFER}),
        )
        application, _skipped = apply_rule(self.owner, rule.pk)
        assert application is not None
        set_rule_enabled(self.owner, rule.pk, False)
        return application

    def bulk(self, action, **kwargs):
        _preview, undo = apply_bulk_edit(
            self.owner, matching=Transaction.objects.none(), transaction_ids=[self.row.pk], action=action, **kwargs,
        )
        return undo

    def bulk_category(self, name):
        return self.bulk(ACTION_CATEGORY, category_id=self.category(name).pk)

    def held(self):
        self.row.refresh_from_db()
        return self.row.category and self.row.category.name, self.row.category_source


def _spending(owner):
    """January spending as the ledger, the Cash flow page, the chat tool and the export show it."""
    totals = income_and_spending_totals(owner, date_from=WINDOW[0], date_to=WINDOW[1])
    report = cash_flow_report(owner, date_from=WINDOW[0], date_to=WINDOW[1], today=TODAY)
    chat = json.loads(ai_tools.cash_flow_totals(
        owner, {"date_from": WINDOW[0].isoformat(), "date_to": WINDOW[1].isoformat()}
    ).text)
    counted = [row["id"] for row in collect_export_tables(owner)["transactions"]
               if not row["excluded_from_income_and_spending"]]
    exported = -sum(Transaction.objects.filter(pk__in=counted).values_list("amount_minor", flat=True))
    return {totals.spending_minor, report.summary.spending_minor, chat["spending_minor"], exported}


def test_the_rules_mark_does_not_come_back():
    world = World()
    application = world.apply()
    undo = world.bulk(ACTION_UNMARK_UNTRACKED)
    reverse_application(world.owner, application.pk)

    undo_bulk_edit(world.owner, undo.pk)

    world.row.refresh_from_db()
    assert world.row.untracked_transfer is False
    assert _spending(world.owner) == {4000}


def test_the_rules_category_does_not_come_back():
    world = World()
    application = world.apply(category="Dining")
    undo = world.bulk_category("Shopping")
    reverse_application(world.owner, application.pk)

    undo_bulk_edit(world.owner, undo.pk)

    assert world.held() == (None, "")
    report = spending_by_category_report(world.owner, date_from=WINDOW[0], date_to=WINDOW[1])
    assert {item.name: item.spending_minor for item in report.rows if item.spending_minor} == {"Uncategorized": 4000}
    export = {item["id"]: item for item in collect_export_tables(world.owner)["transactions"]}
    assert export[world.row.pk]["category_id"] is None
    assert "Dining" not in ai_tools.spending_by_category(
        world.owner, {"date_from": WINDOW[0].isoformat(), "date_to": WINDOW[1].isoformat()}
    ).text


@pytest.mark.parametrize("reversed_rules", [("second",), ("first", "second"), ("second", "first"), ("first",)])
def test_stacked_rules_leave_only_what_a_standing_rule_set(reversed_rules):
    world = World()
    applications = {"first": world.apply(category="Dining"), "second": world.apply(category="Groceries")}
    undo = world.bulk_category("Shopping")
    for name in reversed_rules:
        reverse_application(world.owner, applications[name].pk)

    undo_bulk_edit(world.owner, undo.pk)

    expected = {
        ("second",): ("Dining", Source.RULE), ("first",): ("Groceries", Source.RULE),
    }.get(reversed_rules, (None, ""))
    assert world.held() == expected


def test_a_linked_refund_follows_its_purchase_back():
    world = World()
    refund = make_transaction(
        world.owner, world.row.account, transaction_date=date(2026, 1, 3), amount_minor=1500, description="SYN REFUND",
    )
    link_refund(world.owner, refund.pk, world.row.pk)
    application = world.apply(category="Dining")
    undo = world.bulk_category("Shopping")
    reverse_application(world.owner, application.pk)

    undo_bulk_edit(world.owner, undo.pk)

    refund.refresh_from_db()
    assert (refund.category_id, refund.category_source) == (None, Source.INHERITED)


# What undo still puts back ----------------------------------------------------


@pytest.mark.parametrize("category", [None, "Dining"], ids=["mark", "category"])
def test_a_rule_still_in_force_comes_back(category):
    world = World()
    world.apply(category=category)
    undo = world.bulk_category("Shopping") if category else world.bulk(ACTION_UNMARK_UNTRACKED)

    undo_bulk_edit(world.owner, undo.pk)

    if category:
        assert world.held() == ("Dining", Source.RULE)
    else:
        world.row.refresh_from_db()
        assert world.row.untracked_transfer is True


def test_a_mark_a_member_set_again_comes_back_though_the_rule_was_reversed():
    world = World()
    application = world.apply()
    unmark_untracked_transfer(world.owner, world.row.pk)
    mark_untracked_transfer(world.owner, world.row.pk)
    undo = world.bulk(ACTION_UNMARK_UNTRACKED)
    reverse_application(world.owner, application.pk)

    undo_bulk_edit(world.owner, undo.pk)

    world.row.refresh_from_db()
    assert world.row.untracked_transfer is True


def test_a_hand_set_category_comes_back_though_a_rule_under_it_was_reversed():
    world = World()
    application = world.apply(category="Dining")
    assign_category(world.owner, world.row.pk, world.category("Groceries").pk)
    undo = world.bulk_category("Shopping")
    reverse_application(world.owner, application.pk)

    undo_bulk_edit(world.owner, undo.pk)

    assert world.held() == ("Groceries", Source.MANUAL)


def test_a_rule_reversed_before_the_bulk_edit_changes_nothing():
    """The standing rule's category comes back; an older application already reversed is not walked into."""
    world = World()
    older = world.apply(category="Groceries")
    reverse_application(world.owner, older.pk)
    world.apply(category="Dining")
    undo = world.bulk_category("Shopping")

    undo_bulk_edit(world.owner, undo.pk)

    assert world.held() == ("Dining", Source.RULE)


def test_the_mark_of_a_row_simplefin_replaced_does_not_come_back():
    """The rule marked the file row; the bulk edit cleared the mark on SimpleFIN's row (#1075)."""
    owner = ledger.make_member()
    ledger.make_household(owner)
    account = ledger.make_account(owner, Account.Type.CHECKING)
    connection = ledger.link_simplefin(owner, account, date(2026, 10, 1))
    move = Row(date(2026, 10, 5), -4000, "SYN BROKERAGE MOVE", "", "SYN-00001")
    ledger.import_rows(owner, account, HUNTINGTON, [move])
    world = World.__new__(World)
    world.owner, world.row = owner, Transaction.objects.get(account=account)
    application = world.apply()
    ledger.sync(owner, connection, [("move", move)])
    world.row = Transaction.objects.get(account=account, status=Transaction.Status.ACTIVE)
    assert world.row.untracked_transfer is True
    undo = world.bulk(ACTION_UNMARK_UNTRACKED)
    reverse_application(owner, application.pk)

    undo_bulk_edit(owner, undo.pk)

    world.row.refresh_from_db()
    assert world.row.untracked_transfer is False


def test_the_mark_does_not_come_back_after_an_earlier_bulk_edit_was_undone():
    """Undoing the first bulk edit put the rule's mark back; that is not a member's own mark."""
    world = World()
    application = world.apply()
    undo_bulk_edit(world.owner, world.bulk(ACTION_UNMARK_UNTRACKED).pk)
    undo = world.bulk(ACTION_UNMARK_UNTRACKED)
    reverse_application(world.owner, application.pk)

    undo_bulk_edit(world.owner, undo.pk)

    world.row.refresh_from_db()
    assert world.row.untracked_transfer is False
    assert _spending(world.owner) == {4000}


def test_a_members_own_mark_comes_back_after_an_earlier_bulk_edit_was_undone():
    world = World()
    application = world.apply()
    undo_bulk_edit(world.owner, world.bulk(ACTION_UNMARK_UNTRACKED).pk)
    unmark_untracked_transfer(world.owner, world.row.pk)
    mark_untracked_transfer(world.owner, world.row.pk)
    undo = world.bulk(ACTION_UNMARK_UNTRACKED)
    reverse_application(world.owner, application.pk)

    undo_bulk_edit(world.owner, undo.pk)

    world.row.refresh_from_db()
    assert world.row.untracked_transfer is True
