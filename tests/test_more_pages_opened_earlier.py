"""Budget, rule, debt details and split saved from a page that was opened earlier. Synthetic data only."""

from datetime import date
from decimal import Decimal

import pytest
from django.db import transaction
from django.urls import reverse

from finance import budget_services
from finance.models import (
    Account,
    AuditEvent,
    Budget,
    BudgetAmount,
    Category,
    CategoryRule,
    RefundLink,
    Transaction,
    TransactionCorrectionHistory,
)
from finance.opened_pages import WORDS
from finance.refund_links import link_refund
from finance.refund_unlink import unlink_refund
from finance.splits import split_transaction, unsplit_transaction
from tests.helpers import without_form_tokens
from tests.page_forms import open_form
from tests.test_pages_opened_earlier import (
    CHANGED,
    _amounts,
    _budget,
    _budget_url,
    _categories,
    _choice,
    _parts,
    _rule,
    _split,
    _transaction,
    home,  # noqa: F401 - fixture
    shown,
)
from tests.test_sinking_funds import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

NOV, DEC, MARCH = date(2026, 11, 1), date(2026, 12, 1), date(2027, 3, 1)


# Budget: the amount belongs to the month that is entered


def _set_amount(budget, month, amount):
    BudgetAmount.objects.update_or_create(budget=budget, effective_month=month, defaults={"amount_minor": amount})


@pytest.mark.parametrize(("choice", "march"), [("keep", 25_000), ("replace", 15_000)])
def test_an_amount_of_another_month_that_changed_is_asked_about(home, choice, march):  # noqa: F811
    budget = _budget(home, (NOV, 10_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    _set_amount(budget, MARCH, 25_000)
    answer = page.send(effective_month="2027-03", amount="150")
    assert _amounts(budget) == {"2026-11": 10_000, "2027-03": 25_000}
    assert "Newer value: $250.00" in shown(answer)
    question = page.again(answer)
    assert (question.value("effective_month"), question.value("amount")) == ("2027-03", "150")
    assert question.send(**{"choice-amount": choice}).status_code == 302
    assert _amounts(budget) == {"2026-11": 10_000, "2027-03": march}


@pytest.mark.parametrize("newer", [None, NOV], ids=["nothing newer", "another month is newer"])
def test_an_amount_of_another_month_that_did_not_change_is_no_question(home, newer):  # noqa: F811
    budget = _budget(home, (NOV, 10_000), (MARCH, 20_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    if newer:
        _set_amount(budget, newer, 25_000)
    for _ in range(2):  # Sent twice, too.
        assert page.send(effective_month="2027-03", amount="150").status_code == 302
    assert _amounts(budget)["2027-03"] == 15_000


@pytest.mark.parametrize("month", ["2026-11", "2026-12"])
def test_an_old_amount_does_not_come_back_from_the_next_month_on(home, month):  # noqa: F811
    budget = _budget(home, (NOV, 10_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    _set_amount(budget, NOV, 25_000)
    assert "Newer value: $250.00" in shown(page.send(effective_month=month))
    assert _amounts(budget) == {"2026-11": 25_000}


def test_keeping_the_newer_amount_writes_nothing(home):  # noqa: F811
    budget = _budget(home, (NOV, 10_000))
    page = open_form(home.ann_client, _budget_url(budget, "2026-12"), "effective_month")
    _set_amount(budget, NOV, 25_000)
    events = AuditEvent.objects.count()
    question = page.again(page.send(amount="150"))
    assert question.send(**{"choice-amount": "keep"}).status_code == 302
    # December goes on following November, instead of getting an amount of its own.
    assert (_amounts(budget), AuditEvent.objects.count()) == ({"2026-11": 25_000}, events)


def test_a_question_counts_for_its_own_month_only(home):  # noqa: F811
    budget = _budget(home, (NOV, 10_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    _set_amount(budget, DEC, 25_000)
    _set_amount(budget, MARCH, 31_000)
    question = page.again(page.send(effective_month="2026-12", amount="150"))
    answer = question.send(**{"choice-amount": "replace", "effective_month": "2027-03"})
    assert "Newer value: $310.00" in shown(answer)
    assert question.again(answer).send(**{"choice-amount": "replace"}).status_code == 302
    assert _amounts(budget) == {"2026-11": 10_000, "2026-12": 25_000, "2027-03": 15_000}


@pytest.mark.parametrize("choice", ["keep", "replace"])
@pytest.mark.parametrize("rows", [[], [(MARCH, 20_000)]], ids=["no amount of its own", "an older amount"])
def test_an_answer_does_not_count_for_a_month_that_the_question_did_not_name(home, choice, rows):  # noqa: F811
    budget = _budget(home, (NOV, 10_000), *rows)
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    _set_amount(budget, NOV, 25_000)
    question = page.again(page.send(amount="150"))
    answer = question.send(**{"choice-amount": choice, "effective_month": "2027-03", "amount": "300"})
    assert answer.status_code == 302
    assert _amounts(budget) == {"2026-11": 25_000, "2027-03": 30_000}


def test_keep_beside_another_month_with_a_newer_amount_asks_about_that_one(home):  # noqa: F811
    budget = _budget(home, (NOV, 10_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    _set_amount(budget, NOV, 25_000)
    _set_amount(budget, MARCH, 31_000)
    question = page.again(page.send(amount="150"))
    answer = question.send(**{"choice-amount": "keep", "effective_month": "2027-03", "amount": "300"})
    assert "Newer value: $310.00" in shown(answer)
    march = question.again(answer)
    assert (march.value("effective_month"), march.value("amount")) == ("2027-03", "300")
    assert march.send(**{"choice-amount": "keep"}).status_code == 302
    assert _amounts(budget) == {"2026-11": 25_000, "2027-03": 31_000}


def test_an_answer_beside_a_month_that_is_refused_goes_on_with_its_own_month(home):  # noqa: F811
    budget = _budget(home, (NOV, 10_000), (MARCH, 20_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    _set_amount(budget, MARCH, 31_000)
    question = page.again(page.send(effective_month="2027-03", amount="150"))
    refused = page.again(question.send(**{"choice-amount": "keep", "effective_month": "2026-13"}))
    assert (refused.value("effective_month"), refused.value("amount")) == ("2026-13", "310")
    assert refused.send(effective_month="2027-03").status_code == 302
    assert _amounts(budget) == {"2026-11": 10_000, "2027-03": 31_000}


@pytest.mark.parametrize("choice", ["keep", "replace"])
def test_a_newer_amount_that_was_named_is_not_asked_about_again_after_another_month(home, choice):  # noqa: F811
    budget = _budget(home, (NOV, 10_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    _set_amount(budget, NOV, 25_000)
    _set_amount(budget, MARCH, 31_000)
    december = page.again(page.send(effective_month="2026-12", amount="150"))  # It takes the amount of November.
    march = december.again(december.send(**{"choice-amount": "replace", "effective_month": "2027-03"}))
    # The answer is for March. December is saved as typed, as its newer amount was named before.
    assert march.send(**{"choice-amount": choice, "effective_month": "2026-12"}).status_code == 302
    assert _amounts(budget) == {"2026-11": 25_000, "2026-12": 15_000, "2027-03": 31_000}


def test_a_refused_month_leaves_the_marks_of_the_page_that_was_opened(home):  # noqa: F811
    budget = _budget(home, (NOV, 10_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    refused = page.again(page.send(effective_month="2026-13", amount="150"))
    assert refused.value("effective_month") == "2026-13"
    _set_amount(budget, MARCH, 25_000)
    assert "Newer value: $250.00" in shown(refused.send(effective_month="2027-03"))


# Rule


def _rule_url(rule):
    return reverse("category-rule-detail", args=[rule.pk])


def test_what_a_rule_does_shares_one_question(home):  # noqa: F811
    rule = _rule(home)
    page = open_form(home.ann_client, _rule_url(rule), "priority")
    open_form(home.ben_client, _rule_url(rule), "priority").send(rule_action="untracked_transfer", category="")
    answer = page.send(priority="3")
    question = page.again(answer)
    assert _choice(question) == "choice-rule_action"
    assert "Then. Newer value: Mark as untracked transfer" in shown(answer)
    assert "Category. Newer value: None" in shown(answer)
    assert question.send(**{"choice-rule_action": "keep"}).status_code == 302
    rule.refresh_from_db()
    assert (rule.priority, rule.action, rule.category) == (3, "untracked_transfer", None)


def test_a_rule_that_was_disabled_is_not_enabled_again_without_a_question(home):  # noqa: F811
    rule = _rule(home)
    page = open_form(home.ann_client, _rule_url(rule), "priority")
    home.ben_client.post(_rule_url(rule), {"action": "disable"})
    answer = page.send(priority="3")
    assert "Newer value: Not checked" in shown(answer)
    assert not CategoryRule.objects.get(pk=rule.pk).enabled
    assert page.again(answer).send(**{"choice-enabled": "keep"}).status_code == 302
    rule.refresh_from_db()
    assert (rule.priority, rule.enabled) == (3, False)


def test_a_rule_note_with_extra_spaces_sent_twice_is_no_question(home):  # noqa: F811
    rule = _rule(home)
    page = open_form(home.ann_client, _rule_url(rule), "priority")
    assert [page.send(note="Synthetic   note").status_code for _ in range(2)] == [302, 302]
    assert CategoryRule.objects.get(pk=rule.pk).note == "Synthetic note"


def test_a_rule_reads_the_same_with_a_hidden_account_and_with_none(home):  # noqa: F811
    hidden = make_account(home.ben, name="Synthetic Hidden")
    rule = _rule(home, description_contains="SYNTHETIC NOWHERE")
    home.ann_client.get(_rule_url(rule))
    pages = []
    for account in (hidden, None):
        point = transaction.savepoint()
        CategoryRule.objects.filter(pk=rule.pk).update(account=account)
        page = open_form(home.ann_client, _rule_url(rule), "priority")
        CategoryRule.objects.filter(pk=rule.pk).update(priority=7)
        first = page.send(note="Synthetic note")
        question = page.again(first)
        pages.append([without_form_tokens(page.html), without_form_tokens(first.content.decode())])
        assert "Synthetic Hidden" not in "".join(pages[-1])
        assert question.send(**{"choice-priority": "keep"}).status_code == 302
        rule.refresh_from_db()
        assert (rule.account, rule.priority, rule.note) == (account, 7, "Synthetic note")
        event = AuditEvent.objects.filter(target_type="rule").order_by("-occurred_at").first()
        assert event.changed_fields == ["note"]
        transaction.savepoint_rollback(point)
    assert pages[0] == pages[1]


def test_a_rule_whose_account_went_out_of_sight_asks_and_keeps_it(home):  # noqa: F811
    rule = _rule(home, account=home.account)
    page = open_form(home.ann_client, _rule_url(rule), "priority")
    Account.objects.filter(pk=home.account.pk).update(scope="private", household=None, share_mode="")
    answer = page.send(priority="3")
    assert WORDS.gone in shown(answer)
    assert "Newer value: Any accessible account" in shown(answer)
    assert page.again(answer).send(**{"choice-account": "keep"}).status_code == 302
    rule.refresh_from_db()
    assert (rule.priority, rule.account) == (3, home.account)


# Debt payoff details


@pytest.fixture
def card(home):  # noqa: F811
    account = make_account(home.ben, name="Synthetic Card", household=home.household,
                           account_type=Account.Type.CREDIT_CARD)
    Account.objects.filter(pk=account.pk).update(apr_percent=Decimal("19.990"), minimum_payment_minor=2_500)
    return account


def test_a_small_change_of_the_rate_counts(home, card):  # noqa: F811
    page = open_form(home.ann_client, reverse("account-balances", args=[card.pk]), "apr_percent")
    Account.objects.filter(pk=card.pk).update(apr_percent=Decimal("19.994"))
    answer = page.send(minimum_payment="30")
    assert "Newer value: 19.994" in shown(answer)
    assert page.again(answer).send(**{"choice-apr_percent": "keep"}).status_code == 302
    card.refresh_from_db()
    assert (card.apr_percent, card.minimum_payment_minor) == (Decimal("19.994"), 3_000)


@pytest.mark.parametrize("typed", ["19.99%", "19.99", "19.990"])
def test_the_same_rate_in_another_form_is_no_question(home, card, typed):  # noqa: F811
    page = open_form(home.ann_client, reverse("account-balances", args=[card.pk]), "apr_percent")
    for _ in range(2):
        assert page.send(apr_percent=typed, minimum_payment="$30").status_code == 302


def test_a_blank_that_removes_a_newer_rate_is_asked_about(home, card):  # noqa: F811
    Account.objects.filter(pk=card.pk).update(apr_percent=None)
    page = open_form(home.ann_client, reverse("account-balances", args=[card.pk]), "apr_percent")
    Account.objects.filter(pk=card.pk).update(apr_percent=Decimal("0"))
    answer = page.send(minimum_payment="30")
    assert "APR percent" in shown(answer) and "Newer value: 0.000" in shown(answer)


# Split: asked about as a whole


def _split_page(home, row):  # noqa: F811
    return open_form(home.ann_client, reverse("transaction-edit", args=[row.pk]), "part_count")


@pytest.fixture
def three(home):  # noqa: F811
    return _categories(home, "Groceries", "Household", "Dining")


def _state(row):
    row.refresh_from_db()
    return (list(row.splits.values_list("pk", "category_id", "amount_minor")), row.category_id, row.category_source,
            TransactionCorrectionHistory.objects.count(), row.updated_at)


def test_a_split_with_more_parts_is_named_whole_and_kept_untouched(home, three):  # noqa: F811
    food, house, dining = three
    row = _transaction(home)
    _split(row, (food, -500), (house, -537))
    page = _split_page(home, row)
    _split(row, (food, -300), (house, -300), (dining, -437))
    before = _state(row)
    answer = page.send(part_0_amount="-6.00", part_1_amount="-4.37")
    assert "Newer value: Groceries -$3.00, Household -$3.00, Dining -$4.37" in shown(answer)
    question = page.again(answer)
    assert (question.value("part_0_amount"), question.value("part_1_amount")) == ("-6.00", "-4.37")
    assert question.send(**{"choice-parts": "keep"}).status_code == 302
    assert _state(row) == before, "keeping writes nothing"
    assert question.send(**{"choice-parts": "replace"}).status_code == 302
    assert _parts(row) == [("Groceries", -600), ("Household", -437)]


def test_a_transaction_that_was_split_meanwhile_is_asked_about(home, three):  # noqa: F811
    food, house, _dining = three
    row = _transaction(home)
    page = _split_page(home, row)
    split_transaction(home.ben, row.pk, [(food.pk, -500), (house.pk, -537)])
    mine = {"part_0_category": house.pk, "part_0_amount": "-1", "part_1_category": food.pk, "part_1_amount": "-9.37"}
    answer = page.send(**mine)
    assert "Newer value: Groceries -$5.00, Household -$5.37" in shown(answer)
    assert _parts(row) == [("Groceries", -500), ("Household", -537)]


@pytest.mark.parametrize("choice", ["keep", "replace"])
def test_a_split_that_was_taken_back_is_asked_about(home, three, choice):  # noqa: F811
    food, house, dining = three
    row = _transaction(home)
    _split(row, (food, -500), (house, -537))
    page = _split_page(home, row)
    unsplit_transaction(home.ben, row.pk, dining.pk)
    answer = page.send(part_0_amount="-6.00", part_1_amount="-4.37")
    assert "Newer value: None" in shown(answer)
    assert page.again(answer).send(**{"choice-parts": choice}).status_code == 302
    row.refresh_from_db()
    if choice == "keep":
        assert (_parts(row), row.category) == ([], dining)
    else:
        assert (_parts(row), row.category) == ([("Groceries", -600), ("Household", -437)], None)


def test_the_order_of_the_parts_counts_and_equal_parts_are_no_question(home, three):  # noqa: F811
    food, house, _dining = three
    row = _transaction(home)
    _split(row, (food, -500), (house, -537))
    page = _split_page(home, row)
    _split(row, (house, -537), (food, -500))
    assert CHANGED in shown(page.send())
    same = {"part_0_category": house.pk, "part_0_amount": "-$5.37", "part_1_category": food.pk, "part_1_amount": "-5"}
    assert page.send(**same).status_code == 302


def test_a_category_of_a_part_that_is_gone_is_refused_until_another_is_chosen(home, three):  # noqa: F811
    food, house, dining = three
    row = _transaction(home)
    _split(row, (food, -500), (house, -537))
    page = _split_page(home, row)
    Category.objects.filter(pk=dining.pk).update(household=make_household(make_person("cat")))
    first = page.send(part_0_category=dining.pk)
    assert "Select a valid choice" in shown(first)
    second = page.again(first).send()
    assert second.status_code == 200 and "This field is required" in shown(second)
    assert _parts(row) == [("Groceries", -500), ("Household", -537)]
    assert page.again(second).send(part_0_category=house.pk).status_code == 302


def test_keep_beside_a_part_whose_category_is_gone_needs_one_question(home, three):  # noqa: F811
    food, house, dining = three
    row = _transaction(home)
    _split(row, (food, -500), (house, -537))
    page = _split_page(home, row)
    _split(row, (food, -300), (house, -737))
    Category.objects.filter(pk=dining.pk).update(household=make_household(make_person("cat")))
    answer = page.send(part_0_category=dining.pk)
    assert WORDS.gone in shown(answer)
    assert page.again(answer).send(**{"choice-parts": "keep"}).status_code == 302
    assert _parts(row) == [("Groceries", -300), ("Household", -737)]


@pytest.mark.parametrize("third", ["typed", "blank"])
def test_keep_beside_another_number_of_parts_asks_when_a_part_was_typed(home, three, third):  # noqa: F811
    food, house, dining = three
    row = _transaction(home)
    _split(row, (food, -500), (house, -537))
    page = _split_page(home, row)
    _split(row, (food, -300), (house, -737))
    question = page.again(page.send(part_0_amount="-6.00", part_1_amount="-4.37"))
    more = {"part_count": "3", "part_2_category": "", "part_2_amount": ""}
    if third == "typed":
        more |= {"part_1_amount": "-3.37", "part_2_category": dining.pk, "part_2_amount": "-1.00"}
    answer = question.send(**{"choice-parts": "keep"}, **more)
    assert (answer.status_code, CHANGED in shown(answer)) == ((200, True) if third == "typed" else (302, False))
    assert _parts(row) == [("Groceries", -300), ("Household", -737)]
    if third == "typed":
        assert question.again(answer).send(**{"choice-parts": "replace"}).status_code == 302
        assert _parts(row) == [("Groceries", -600), ("Household", -337), ("Dining", -100)]


def test_parts_with_a_category_out_of_sight_read_the_same_whichever_it_is(home, three):  # noqa: F811
    food, house, _dining = three
    former = make_household(make_person("cat"))
    hidden = [Category.objects.create(household=former, name=f"Synthetic Hidden {n}") for n in range(2)]
    row = _transaction(home)
    _split(row, (food, -500), (house, -537))
    pages = []
    for category in hidden:
        point = transaction.savepoint()
        page = _split_page(home, row)
        # Changed in place, as the page has the ids of the parts.
        row.splits.filter(position=0).update(category=category, amount_minor=-300)
        row.splits.filter(position=1).update(amount_minor=-737)
        answer = page.send(part_0_amount="-6.00", part_1_amount="-4.37")
        assert "Newer value: Uncategorized -$3.00, Household -$7.37" in shown(answer)
        assert page.again(answer).send(**{"choice-parts": "keep"}).status_code == 302
        assert _parts(row) == [(category.name, -300), ("Household", -737)], "it stays stored"
        fresh = _split_page(home, row)
        assert fresh.value("part_0_category") == "", "not the first category of the list"
        assert "This field is required" in shown(fresh.send())
        pages.append([fresh.value("opened"), without_form_tokens(answer.content)])
        assert "Synthetic Hidden" not in fresh.html + answer.content.decode()
        transaction.savepoint_rollback(point)
    assert pages[0] == pages[1]


@pytest.fixture
def purchase(home, three):  # noqa: F811
    """A split purchase with a refund on its first part."""
    food, house, _dining = three
    row = _transaction(home)
    split_transaction(home.ben, row.pk, [(food.pk, -500), (house.pk, -537)])
    refund = _transaction(home, amount_minor=100, description="SYNTHETIC REFUND", on=date(2026, 11, 5))
    link_refund(home.ben, refund.pk, row.pk, original_part_id=row.splits.first().pk)
    return row, refund


def _refund_part(refund):
    return RefundLink.objects.get(refund=refund).original_part.position


@pytest.mark.parametrize(("choice", "part"), [("keep", 1), ("replace", 0)])
def test_a_refund_that_moved_to_another_part_is_asked_about(home, purchase, choice, part):  # noqa: F811
    row, refund = purchase
    page = _split_page(home, row)
    name = f"refund_{refund.pk}_part"
    assert _split_bens(home, row).send(**{name: "1"}).status_code == 302
    answer = page.send(part_0_amount="-6.00", part_1_amount="-4.37")
    assert "Newer value: Groceries -$5.00, Household -$5.37" in shown(answer)
    assert "Newer value: Part 2" in shown(answer)
    question = page.again(answer)
    assert [field for field in question.names if field.startswith("choice-")] == ["choice-parts"], "one question"
    assert question.send(**{"choice-parts": choice}).status_code == 302
    assert _refund_part(refund) == part


def test_keep_beside_another_part_for_the_refund_asks_once_more(home, purchase):  # noqa: F811
    row, refund = purchase
    page = _split_page(home, row)
    assert _split_bens(home, row).send(part_0_amount="-3.00", part_1_amount="-7.37").status_code == 302
    question = page.again(page.send(part_0_amount="-6.00", part_1_amount="-4.37"))
    answer = question.send(**{"choice-parts": "keep", f"refund_{refund.pk}_part": "1"})
    assert CHANGED in shown(answer)
    assert question.again(answer).value(f"refund_{refund.pk}_part") == "1"
    assert (_refund_part(refund), _parts(row)) == (0, [("Groceries", -300), ("Household", -737)])
    assert question.again(answer).send(**{"choice-parts": "replace"}).status_code == 302
    assert (_refund_part(refund), _parts(row)) == (1, [("Groceries", -600), ("Household", -437)])


def _split_bens(home, row):  # noqa: F811
    return open_form(home.ben_client, reverse("transaction-edit", args=[row.pk]), "part_count")


def test_a_refund_that_was_unlinked_is_no_question(home, purchase):  # noqa: F811
    row, refund = purchase
    page = _split_page(home, row)
    unlink_refund(home.ben, refund.pk)
    assert page.send(part_0_amount="-6.00", part_1_amount="-4.37").status_code == 302


def test_a_refund_that_was_linked_meanwhile_gets_its_part_without_a_question(home, three):  # noqa: F811
    food, house, _dining = three
    row = _transaction(home)
    page = _split_page(home, row)
    refund = _transaction(home, amount_minor=100, description="SYNTHETIC REFUND", on=date(2026, 11, 5))
    link_refund(home.ben, refund.pk, row.pk)
    first = page.send(part_0_category=food.pk, part_0_amount="-5", part_1_category=house.pk, part_1_amount="-5.37")
    assert CHANGED not in shown(first)
    assert page.again(first).send(**{f"refund_{refund.pk}_part": "1"}).status_code == 302
    assert _refund_part(refund) == 1


def test_a_refund_out_of_sight_changes_no_page(home, three):  # noqa: F811
    food, house, _dining = three
    row = _transaction(home)
    split_transaction(home.ben, row.pk, [(food.pk, -500), (house.pk, -537)])
    refund = make_transaction(home.ben, make_account(home.ben, name="Synthetic Own"), on=date(2026, 11, 5),
                              amount_minor=100, description="SYNTHETIC REFUND")
    pages = []
    for linked in (True, False):
        point = transaction.savepoint()
        if linked:
            link_refund(home.ben, refund.pk, row.pk, original_part_id=row.splits.first().pk)
        page = _split_page(home, row)
        if linked:
            RefundLink.objects.update(original_part=row.splits.last())
        row.splits.filter(position=0).update(category=house)
        answer = page.send(part_0_amount="-6.00", part_1_amount="-4.37")
        pages.append([page.value("opened"), without_form_tokens(answer.content)])
        assert CHANGED in shown(answer)
        transaction.savepoint_rollback(point)
    assert pages[0] == pages[1]


def test_a_transaction_that_became_a_refund_is_refused_with_the_reason(home, three):  # noqa: F811
    """Its page has no split form any more, so there is nothing to choose."""
    food, house, _dining = three
    refund = _transaction(home, amount_minor=1_037, description="SYNTHETIC REFUND")
    page = _split_page(home, refund)
    link_refund(home.ben, refund.pk, _transaction(home, on=date(2026, 11, 1)).pk)
    answer = page.send(part_0_category=food.pk, part_0_amount="5", part_1_category=house.pk, part_1_amount="5.37")
    assert "Unlink the refund before splitting." in shown(answer)
    assert CHANGED not in shown(answer)
    assert not Transaction.objects.get(pk=refund.pk).splits.exists()


# Budget: archived after the page was opened

ARCHIVED = "This budget is archived, so the amount was not saved."


@pytest.mark.parametrize(("also_newer", "month"), [(False, "2026-11"), (True, "2026-11"), (False, "2027-03")],
                         ids=["same month", "a newer amount too", "another month"])
def test_a_budget_archived_after_the_page_was_opened_says_so_and_keeps_its_amount(home, also_newer, month):  # noqa: F811
    budget = _budget(home, (NOV, 30_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    if also_newer:
        _set_amount(budget, NOV, 25_000)
    assert home.ben_client.post(reverse("budget-archive", args=[budget.pk])).status_code == 302
    stored = _amounts(budget)
    events = AuditEvent.objects.count()

    answer = home.ann_client.get(page.send(amount="444", effective_month=month).url)

    assert ARCHIVED in shown(answer)
    assert (_amounts(budget), AuditEvent.objects.count()) == (stored, events)
    budget.refresh_from_db()
    assert budget.status == Budget.Status.ARCHIVED


def test_keeping_the_newer_amount_of_an_archived_budget_says_so_too(home):  # noqa: F811
    budget = _budget(home, (NOV, 30_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    _set_amount(budget, NOV, 25_000)
    question = page.again(page.send(amount="444"))
    home.ben_client.post(reverse("budget-archive", args=[budget.pk]))

    answer = home.ann_client.get(question.send(**{"choice-amount": "keep"}).url)

    assert ARCHIVED in shown(answer)
    assert _amounts(budget) == {"2026-11": 25_000}


def test_a_budget_archived_while_its_save_waits_says_so(home, monkeypatch):  # noqa: F811
    budget = _budget(home, (NOV, 30_000))
    page = open_form(home.ann_client, _budget_url(budget), "effective_month")
    real_lock = budget_services.lock_actor_household

    def archive_before_lock(person):
        budget_services.set_budget_archived(home.ben, Budget.objects.get(pk=budget.pk), True)
        return real_lock(person)

    monkeypatch.setattr(budget_services, "lock_actor_household", archive_before_lock)

    answer = home.ann_client.get(page.send(amount="444").url)

    assert ARCHIVED in shown(answer)
    assert _amounts(budget) == {"2026-11": 30_000}
