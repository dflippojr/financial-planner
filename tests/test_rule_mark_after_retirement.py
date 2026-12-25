"""Reversing an untracked-transfer rule after SimpleFIN replaced a row it marked (#1075).

The mark moves to SimpleFIN's row when the provisional file row retires (#923),
while the rule's application still names the file row. Reversing removes the
mark the rule made, wherever it is now, and never one a member set.
"""

import json
from datetime import date

import pytest
from django.test import Client
from django.urls import reverse

from finance import ai_tools
from finance.cash_flow import cash_flow_report
from finance.export import collect_export_tables
from finance.ledger_counting import income_and_spending_totals
from finance.models import Account, CategoryRule, RuleApplicationEntry, Transaction
from finance.rule_services import apply_rule, reverse_application, save_category_rule
from finance.untracked_transfers import mark_untracked_transfer, unmark_untracked_transfer
from tests.properties import harness as ledger
from tests.properties.strategies import HUNTINGTON, Row

pytestmark = pytest.mark.django_db

CUTOVER = date(2026, 10, 1)
MOVE = Row(date(2026, 10, 5), -50000, "SYN BROKERAGE MOVE", "", "SYN-00001")
OTHER = Row(date(2026, 10, 6), -20000, "SYN BROKERAGE MOVE TWO", "", "SYN-00002")
WINDOW = date(2026, 10, 1), date(2026, 10, 31)
TODAY = date(2026, 11, 15)


class World:
    def __init__(self, *rows):
        self.owner = ledger.make_member()
        ledger.make_household(self.owner)
        self.account = ledger.make_account(self.owner, Account.Type.CHECKING)
        self.connection = ledger.link_simplefin(self.owner, self.account, CUTOVER)
        ledger.import_rows(self.owner, self.account, HUNTINGTON, rows or [MOVE])
        self.rule = save_category_rule(
            self.owner, owner_kind="personal", description_contains="brokerage move", account_id=None,
            min_amount_minor=None, max_amount_minor=None, category_id=None, priority=0,
            action=CategoryRule.Action.UNTRACKED_TRANSFER,
        )
        self.application, _skipped = apply_rule(self.owner, self.rule.pk)

    def file_row(self):
        return Transaction.objects.get(account=self.account, provisional_day=MOVE.day)

    def live(self):
        return Transaction.objects.get(
            account=self.account, status=Transaction.Status.ACTIVE, transaction_date=MOVE.day
        )

    def sync(self, *rows):
        ledger.sync(self.owner, self.connection, rows or [("move", MOVE)])


def _spending(owner):
    """October spending as the ledger, the Cash flow page, the chat tool and the export show it."""
    totals = income_and_spending_totals(owner, date_from=WINDOW[0], date_to=WINDOW[1])
    report = cash_flow_report(owner, date_from=WINDOW[0], date_to=WINDOW[1], today=TODAY)
    chat = json.loads(ai_tools.cash_flow_totals(
        owner, {"date_from": WINDOW[0].isoformat(), "date_to": WINDOW[1].isoformat()}
    ).text)
    counted = [row["id"] for row in collect_export_tables(owner)["transactions"]
               if row["status"] == "active" and not row["excluded_from_income_and_spending"]]
    exported = -sum(Transaction.objects.filter(pk__in=counted).values_list("amount_minor", flat=True))
    return {totals.spending_minor, report.summary.spending_minor, chat["spending_minor"], exported}


def test_reversing_removes_the_mark_from_the_row_that_replaced_the_marked_one():
    world = World()
    assert _spending(world.owner) == {0}
    world.sync()
    live = world.live()
    assert live.untracked_transfer is True
    assert live.pk != world.application.entries.get().transaction_id

    result = reverse_application(world.owner, world.application.pk)

    assert (result.restored, result.skipped_manual) == (1, 0)
    assert world.live().untracked_transfer is False
    assert _spending(world.owner) == {50000}
    world.application.refresh_from_db()
    assert world.application.reversed_at is not None
    history = live.correction_history.get(field_name="untracked")
    assert (history.previous_description, history.new_description) == (
        "Transfer (untracked account)", "Counted in income and spending"
    )
    # The file row's own record of what the rule did stays as it was.
    entry = RuleApplicationEntry.objects.get(application=world.application)
    assert entry.transaction.status == Transaction.Status.ARCHIVED
    assert entry.transaction.untracked_transfer is True


def test_the_rule_pages_reverse_button_works_once_and_then_says_reversed():
    world = World()
    world.sync()
    client = Client()
    client.force_login(world.owner.user)

    client.post(reverse("category-rule-application-reverse", args=(world.application.pk,)))

    assert world.live().untracked_transfer is False
    page = client.get(reverse("category-rule-detail", args=(world.rule.pk,))).content.decode()
    assert "Reversed" in page
    assert 'value="reverse"' not in page


def test_reversing_reaches_replaced_and_unreplaced_rows_of_one_application():
    world = World(MOVE, OTHER)
    world.sync()

    result = reverse_application(world.owner, world.application.pk)

    assert (result.restored, result.skipped_manual) == (2, 0)
    assert not Transaction.objects.filter(status=Transaction.Status.ACTIVE, untracked_transfer=True).exists()
    assert _spending(world.owner) == {70000}


def test_a_mark_a_member_set_again_before_the_replacement_stays():
    world = World()
    row = world.file_row()
    unmark_untracked_transfer(world.owner, row.pk)
    mark_untracked_transfer(world.owner, row.pk)
    world.sync()

    result = reverse_application(world.owner, world.application.pk)

    assert (result.restored, result.skipped_manual) == (0, 1)
    assert world.live().untracked_transfer is True


def test_a_mark_a_member_set_again_after_the_replacement_stays():
    world = World()
    world.sync()
    unmark_untracked_transfer(world.owner, world.live().pk)
    mark_untracked_transfer(world.owner, world.live().pk)

    result = reverse_application(world.owner, world.application.pk)

    assert (result.restored, result.skipped_manual) == (0, 1)
    assert world.live().untracked_transfer is True


def test_a_later_marking_rule_on_the_replacing_row_keeps_its_mark():
    world = World()
    world.sync()
    unmark_untracked_transfer(world.owner, world.live().pk)
    later, _skipped = apply_rule(world.owner, world.rule.pk)

    assert reverse_application(world.owner, world.application.pk).restored == 0
    assert world.live().untracked_transfer is True
    assert reverse_application(world.owner, later.pk).restored == 1
    assert world.live().untracked_transfer is False
