"""A save from a page that was opened earlier asks before it replaces a newer value. Synthetic data only."""

import logging
import re
from datetime import date
from decimal import Decimal
from html import unescape
from types import SimpleNamespace

import pytest
from django.db import connection, transaction
from django.urls import reverse

from finance import (
    budget_services,
    lifecycle_services,
    planning_services,
    rule_services,
    savings_goal_services,
    snapshot_services,
    splits,
    tag_services,
    transaction_views,
)
from finance.category_services import ensure_household_categories
from finance.lifecycle_services import leave_household
from finance.models import (
    Account,
    BalanceSnapshot,
    Budget,
    BudgetAmount,
    Category,
    CategoryRule,
    PlannedItem,
    RecurringSeries,
    SavingsGoal,
    Tag,
    Transaction,
    TransactionSplit,
)
from finance.opened_pages import WORDS
from tests.helpers import without_form_tokens
from tests.lock_races import race_two_transactions
from tests.page_forms import open_form
from tests.test_sinking_funds import (
    add_balance,
    make_account,
    make_household,
    make_item,
    make_person,
    make_transaction,
    signed_in,
)

pytestmark = pytest.mark.django_db

CHANGED = WORDS.title


def shown(response):
    """The words of a page, without tags, with single spaces."""
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", response.content.decode())).split())


@pytest.fixture
def home():
    """Two members of one household with a shared account."""
    ann, ben = make_person("ann"), make_person("ben")
    household = make_household(ann, ben)
    account = make_account(ben, name="Synthetic Joint", household=household)
    return SimpleNamespace(
        ann=ann, ben=ben, household=household, account=account,
        ann_client=signed_in(ann), ben_client=signed_in(ben),
    )


def _goal(home, **values):
    return SavingsGoal.objects.create(**{
        "owner": home.ben, "name": "Synthetic Trip", "target_amount_minor": 100_000,
        "target_date": date(2090, 4, 30), "scope": "household", "household": home.household,
    } | values)


def _stored(model, pk, *names):
    return model.objects.values_list(*names).get(pk=pk)


def _goal_case(home):
    goal = _goal(home)
    return (reverse("savings-goal-edit", args=[goal.pk]), "target_amount", {"target_amount": "2500"},
            {"name": "Synthetic Renamed"}, "$2,500.00",
            lambda: _stored(SavingsGoal, goal.pk, "name", "target_amount_minor"), ("Synthetic Trip", 250_000))


def _item_case(home):
    item = make_item(home.ben, amount=10_000, household=home.household)
    return (reverse("planned-item-edit", args=[item.pk]), "cadence", {"amount": "250"},
            {"name": "Synthetic Renamed"}, "$250.00",
            lambda: _stored(PlannedItem, item.pk, "name", "amount_minor"), (item.name, 25_000))


def _transaction(home, **values):
    return make_transaction(home.ben, home.account, **{
        "on": date(2026, 11, 3), "amount_minor": -1_037, "description": "SYNTHETIC GROCER",
    } | values)


def _amount_case(home):
    row = _transaction(home)
    return (reverse("transaction-edit", args=[row.pk]), "transaction_date", {"amount": "-77.77"},
            {"description": "Synthetic Renamed"}, "-$77.77",
            lambda: _stored(Transaction, row.pk, "description", "amount_minor"), ("SYNTHETIC GROCER", -7_777))


def _note_state(row):
    return row.note, sorted(row.tags.values_list("name", flat=True))


def _note_case(home):
    row = _transaction(home)
    return (reverse("transaction-edit", args=[row.pk]), "note", {"note": "Synthetic warranty\nuntil 2029"},
            {"new_tag": "house"}, "Synthetic warranty",
            lambda: _note_state(Transaction.objects.get(pk=row.pk)), ("Synthetic warranty\r\nuntil 2029", []))


def _tags_case(home):
    row = _transaction(home)
    tag = Tag.objects.create(household=home.household, name="Synthetic Trip Tag")
    return (reverse("transaction-edit", args=[row.pk]), "note", {"tags": tag.pk},
            {"note": "Synthetic note"}, "Newer value: Synthetic Trip Tag",
            lambda: _note_state(Transaction.objects.get(pk=row.pk)), ("", ["Synthetic Trip Tag"]))


def _balance_case(home):
    balance = add_balance(home.account, 400_000, on=date(2026, 11, 2))
    return (reverse("account-snapshot-edit", args=[home.account.pk, balance.pk]), "snapshot_date",
            {"amount": "6000"}, {"note": "Synthetic note"}, "$6,000.00",
            lambda: _stored(BalanceSnapshot, balance.pk, "note", "amount_minor"), ("", 600_000))


def _categories(home, *names):
    ensure_household_categories(home.household)
    return [Category.objects.get_or_create(household=home.household, name=name)[0] for name in names]


def _budget(home, *amounts, **values):
    """A household budget with (month, cents) amounts."""
    category, = _categories(home, "Groceries")
    budget = Budget.objects.create(**{
        "owner": home.ben, "scope": "household", "household": home.household, "category": category} | values)
    for month, amount in amounts:
        BudgetAmount.objects.create(budget=budget, effective_month=month, amount_minor=amount)
    return budget


def _budget_url(budget, month="2026-11"):
    return reverse("budget-edit", args=[budget.pk]) + f"?month={month}"


def _amounts(budget):
    return {f"{row.effective_month:%Y-%m}": row.amount_minor for row in BudgetAmount.objects.filter(budget=budget)}


def _budget_case(home):
    budget = _budget(home, (date(2026, 11, 1), 10_000))
    return (_budget_url(budget), "effective_month", {"amount": "250"}, {"amount": "150"}, "$250.00",
            lambda: (_amounts(budget),), ({"2026-11": 25_000},))


def _rule(home, **values):
    category, = _categories(home, "Groceries")
    return CategoryRule.objects.create(**{
        "owner_household": home.household, "description_contains": "SYNTHETIC GROCER", "category": category,
        "priority": 1} | values)


def _rule_case(home):
    rule = _rule(home)
    return (reverse("category-rule-detail", args=[rule.pk]), "priority", {"priority": "7"},
            {"description_contains": "SYNTHETIC MARKET"}, "Newer value: 7",
            lambda: _stored(CategoryRule, rule.pk, "description_contains", "priority"), ("SYNTHETIC GROCER", 7))


def _debt_case(home):
    loan = make_account(home.ben, name="Synthetic Loan", household=home.household, account_type=Account.Type.LOAN)
    return (reverse("account-balances", args=[loan.pk]), "apr_percent", {"apr_percent": "19.990"},
            {"minimum_payment": "35.00"}, "Newer value: 19.990",
            lambda: _stored(Account, loan.pk, "minimum_payment_minor", "apr_percent"), (None, Decimal("19.990")))


def _parts(row):
    """The stored parts as (category, cents) in their order."""
    return list(row.splits.values_list("category__name", "amount_minor"))


def _split(row, *parts):
    row.splits.all().delete()
    for position, (category, amount) in enumerate(parts):
        TransactionSplit.objects.create(transaction=row, category=category, amount_minor=amount, position=position)
    Transaction.objects.filter(pk=row.pk).update(category=None, category_source="split" if parts else "")


def _split_case(home):
    food, house = _categories(home, "Groceries", "Household")
    row = _transaction(home)
    _split(row, (food, -500), (house, -537))
    return (reverse("transaction-edit", args=[row.pk]), "part_count",
            {"part_0_amount": "-3.00", "part_1_amount": "-7.37"}, {"part_0_amount": "-6.00", "part_1_amount": "-4.37"},
            "Newer value: Groceries -$3.00, Household -$7.37",
            lambda: (_parts(row),), ([("Groceries", -300), ("Household", -737)],))


CASES = pytest.mark.parametrize("case", [
    _amount_case, _note_case, _tags_case, _goal_case, _item_case, _balance_case,
    _budget_case, _rule_case, _debt_case, _split_case,
], ids=["transaction amount", "note", "tags", "goal target", "planned item amount", "recorded balance",
        "budget amount", "rule", "debt details", "split"])


@CASES
def test_a_save_from_an_older_page_asks_and_writes_nothing(home, case):
    url, has, bens, anns, newer, stored, expected = case(home)
    page = open_form(home.ann_client, url, has)
    assert open_form(home.ben_client, url, has).send(**bens).status_code == 302
    assert stored() == expected

    answer = page.send(**anns)

    assert stored() == expected, "the older page replaced a newer value"
    assert answer.status_code == 200
    text = shown(answer)
    assert CHANGED in text
    assert newer in text
    back = page.again(answer)
    for name, value in anns.items():
        assert back.value(name) == value, "what the member typed is still in the form"


@CASES
def test_a_save_without_a_newer_value_needs_no_extra_step(home, case, caplog):
    url, has, _bens, anns, _newer, stored, _expected = case(home)
    before = stored()
    page = open_form(home.ann_client, url, has)
    assert page.send(**anns).status_code == 302
    assert stored() != before
    assert "without the mark" not in caplog.text


# Both choices, for the value Ben changed and Ann left alone.


def _question(home, case):
    """The form that came back, the name of its choice, what is stored and what Ben left there."""
    url, has, bens, anns, _newer, stored, bens_state = case(home)
    page = open_form(home.ann_client, url, has)
    open_form(home.ben_client, url, has).send(**bens)
    question = page.again(page.send(**anns))
    choices = [name for name in question.names if name.startswith("choice-")]
    fields = ["parts"] if case is _split_case else bens  # A split is asked about as a whole.
    assert choices == [f"choice-{name}" for name in fields], "only the newer value is asked about"
    assert question.value(choices[0]) is None, "nothing is chosen for the member"
    return question, choices[0], stored, bens_state


@CASES
def test_keeping_the_newer_value_saves_the_rest(home, case):
    question, choice, stored, bens_state = _question(home, case)
    assert question.send(**{choice: "keep"}).status_code == 302
    # Of the two values one is Ben's and the other Ann's.
    assert sum(value == bens for value, bens in zip(stored(), bens_state, strict=True)) == 1


# Per case: a value typed anew for a field of the question, and the value the question was about in another form.
TYPED_ANEW = {
    _amount_case: ({"amount": "-$55.55"}, {"amount": "-$9.50"}, {"amount": "-9.5"}),
    _note_case: ({"note": "Synthetic other"}, {"note": " one\ntwo "}, {"note": "one\ntwo"}),
    _tags_case: ({"tags": "house"}, {"tags": "trip"}, {"tags": "trip"}),
    _goal_case: ({"target_amount": "3500"}, {"target_amount": "1,500"}, {"target_amount": "$1500.00"}),
    _item_case: ({"amount": "350"}, {"amount": "150.0"}, {"amount": "150"}),
    _balance_case: ({"amount": "80"}, {"amount": "7,000"}, {"amount": "7000.00"}),
    _budget_case: ({"amount": "300"}, {"amount": "150"}, {"amount": "$150.00"}),
    _rule_case: ({"priority": "9"}, {"priority": "3"}, {"priority": "3"}),
    _debt_case: ({"apr_percent": "7.125"}, {"apr_percent": "18.5"}, {"apr_percent": "18.500%"}),
    _split_case: ({"part_0_amount": "-5.00", "part_1_amount": "-5.37"},
                  {"part_0_amount": "-6", "part_1_amount": "-4.37"}, {"part_0_amount": "-6.00", "part_1_amount": "-$4.37"}),
}


def _typed_question(home, case):
    """The question about a value that both members changed, what is stored, and the values of TYPED_ANEW."""
    url, has, bens, _anns, _newer, stored, bens_state = case(home)
    values = TYPED_ANEW[case]
    if case is _tags_case:
        tags = {name: Tag.objects.create(household=home.household, name=name).pk for name in ("house", "trip")}
        values = [{"tags": tags[value["tags"]]} for value in values]
    page = open_form(home.ann_client, url, has)
    open_form(home.ben_client, url, has).send(**bens)
    question = page.again(page.send(**values[1]))
    def fresh(name):
        return open_form(home.ann_client, url, has).value(name).removesuffix(".00")

    return question, _choice(question), stored, bens_state, values, fresh


@CASES
def test_keep_with_a_value_that_was_typed_anew_asks_once_more(home, case):
    question, choice, stored, bens_state, (anew, _typed, _same), _fresh = _typed_question(home, case)
    answer = question.send(**{choice: "keep"}, **anew)
    assert CHANGED in shown(answer), "the new value is gone without a word"
    assert stored() == bens_state
    again = question.again(answer)
    assert {name: again.value(name) for name in anew} == {name: str(value) for name, value in anew.items()}
    assert again.value(choice) is None
    assert again.send(**{choice: "keep"}).status_code == 302
    assert stored() == bens_state


@CASES
def test_replace_with_a_value_that_was_typed_anew_saves_it(home, case):
    question, choice, _stored_now, _bens_state, (anew, _typed, _same), fresh = _typed_question(home, case)
    assert question.send(**{choice: "replace"}, **anew).status_code == 302
    assert {name: fresh(name) for name in anew} == {name: str(value).removesuffix(".00") for name, value in anew.items()}


@CASES
@pytest.mark.parametrize("same", [False, True], ids=["sent as shown", "in another form"])
def test_keep_with_the_value_the_question_was_about_needs_one_question(home, case, same):
    question, choice, stored, bens_state, (_anew, _typed, other), _fresh = _typed_question(home, case)
    assert question.send(**{choice: "keep"}, **(other if same else {})).status_code == 302
    assert stored() == bens_state


@CASES
def test_replacing_the_newer_value_saves_the_page_as_typed(home, case):
    question, choice, stored, bens_state = _question(home, case)
    assert question.send(**{choice: "replace"}).status_code == 302
    assert not any(value == bens for value, bens in zip(stored(), bens_state, strict=True))


@CASES
@pytest.mark.parametrize("sent", [None, "", "both"])
def test_no_choice_asks_again(home, case, sent):
    question, choice, stored, bens_state = _question(home, case)
    answer = question.send(**{choice: sent})
    assert (answer.status_code, stored()) == (200, bens_state)
    assert WORDS.unanswered in shown(answer)
    assert question.again(answer).send(**{choice: "keep"}).status_code == 302


@pytest.mark.parametrize("choice", ["keep", "replace"])
def test_a_value_that_changed_once_more_is_asked_about_again(home, choice):
    goal = _goal(home)
    url = reverse("savings-goal-edit", args=[goal.pk])
    page = open_form(home.ann_client, url, "target_amount")
    open_form(home.ben_client, url, "target_amount").send(target_amount="2500")
    question = page.again(page.send(name="Synthetic Renamed"))
    open_form(home.ben_client, url, "target_amount").send(target_amount="3100")
    answer = question.send(**{"choice-target_amount": choice})
    assert "Newer value: $3,100.00" in shown(answer)
    again = question.again(answer)
    assert again.value("target_amount") == page.value("target_amount"), "not the first newer value"
    assert _stored(SavingsGoal, goal.pk, "name", "target_amount_minor") == ("Synthetic Trip", 310_000)
    assert again.send(**{"choice-target_amount": "keep"}).status_code == 302
    assert _stored(SavingsGoal, goal.pk, "name", "target_amount_minor") == ("Synthetic Renamed", 310_000)


@CASES
def test_a_form_that_is_sent_twice_is_saved_once_without_a_question(home, case):
    url, has, _bens, anns, _newer, stored, _expected = case(home)
    page = open_form(home.ann_client, url, has)
    assert page.send(**anns).status_code == 302
    state = stored()
    assert page.send(**anns).status_code == 302
    assert stored() == state


def test_blanks_from_the_planned_item_count_as_sent(home):
    item = make_item(home.ben, start=date(2090, 3, 15), cadence="one_time", household=home.household)
    goal = _goal(home, linked_account=home.account)
    page = open_form(home.ann_client, reverse("savings-goal-edit", args=[goal.pk]), "target_amount")
    changes = {"share_of_account": "on", "funds_planned_item": item.pk, "target_amount": "", "target_date": ""}
    for _ in range(2):
        assert page.send(**changes).status_code == 302
        assert _stored(SavingsGoal, goal.pk, "target_amount_minor", "target_date") == (120_000, date(2090, 3, 15))


def test_two_tabs_of_one_member_are_asked_too(home):
    goal = _goal(home)
    url = reverse("savings-goal-edit", args=[goal.pk])
    first, second = (open_form(home.ann_client, url, "target_amount") for _ in range(2))
    assert first.send(target_amount="2500").status_code == 302
    assert CHANGED in shown(second.send(name="Synthetic Renamed"))
    # It may be their own other tab, so the words name nobody.
    assert not any(re.search(r"\b(member|someone|somebody|else)\b", words) for words in vars(WORDS).values())


def test_the_same_new_value_from_both_is_no_question(home):
    goal = _goal(home)
    url = reverse("savings-goal-edit", args=[goal.pk])
    page = open_form(home.ann_client, url, "target_amount")
    open_form(home.ben_client, url, "target_amount").send(target_amount="2500")
    assert page.send(target_amount="$2,500.00", name="Synthetic Renamed").status_code == 302
    assert _stored(SavingsGoal, goal.pk, "name", "target_amount_minor") == ("Synthetic Renamed", 250_000)


def test_archiving_is_no_change_of_the_form(home):
    goal = _goal(home)
    page = open_form(home.ann_client, reverse("savings-goal-edit", args=[goal.pk]), "target_amount")
    home.ben_client.post(reverse("savings-goal-archive", args=[goal.pk]))
    assert page.send(name="Synthetic Renamed").status_code == 302
    assert _stored(SavingsGoal, goal.pk, "name", "status") == ("Synthetic Renamed", "archived")


def test_a_refused_value_keeps_the_mark_of_the_page_that_was_opened(home):
    goal = _goal(home)
    url = reverse("savings-goal-edit", args=[goal.pk])
    page = open_form(home.ann_client, url, "target_amount")
    refused = page.again(page.send(name=""))
    assert refused.value("opened") == page.value("opened")
    open_form(home.ben_client, url, "target_amount").send(target_amount="2500")
    assert "Newer value: $2,500.00" in shown(refused.send(name="Synthetic Renamed"))


def test_dates_that_belong_together_share_one_choice(home):
    item = make_item(home.ben, household=home.household)
    url = reverse("planned-item-edit", args=[item.pk])
    page = open_form(home.ann_client, url, "cadence")
    open_form(home.ben_client, url, "cadence").send(start_date="2027-05-01", cadence="monthly")
    answer = page.send(end_date="2029-01-01")
    question = page.again(answer)
    assert [name for name in question.names if name.startswith("choice-")] == ["choice-start_date"]
    # The typed end date would go with the newer values, so it is named too.
    for line in ("Start date. Newer value: May 1, 2027", "End date. Newer value: Blank",
                 "Cadence. Newer value: Monthly"):
        assert line in shown(answer)
    assert question.send(**{"choice-start_date": "keep"}).status_code == 302
    assert _stored(PlannedItem, item.pk, "start_date", "end_date", "cadence") == (date(2027, 5, 1), None, "monthly")


# The mark


EDIT_PAGES = {
    "goal": (_goal_case, "target_amount"),
    "planned item": (_item_case, "cadence"),
    "correction": (_amount_case, "transaction_date"),
    "note and tags": (_tags_case, "note"),
    "recorded balance": (_balance_case, "snapshot_date"),
    "budget amount": (_budget_case, "effective_month"),
    "rule": (_rule_case, "priority"),
    "debt details": (_debt_case, "apr_percent"),
    "split": (_split_case, "part_count"),
}


@pytest.mark.parametrize("name", EDIT_PAGES)
def test_every_edit_form_carries_the_mark_of_each_field(home, name):
    case, has = EDIT_PAGES[name]
    form = open_form(home.ann_client, case(home)[0], has)
    marked = {part.partition(":")[0] for part in form.value("opened").split()}
    if name == "recorded balance":
        marked -= {"net_contribution"}  # Only the form of an investment account has it.
    if name == "split":  # One mark for all parts.
        assert marked == {"parts"}
        marked = {field for field in form.names if field.startswith("part_")}
    if name == "budget amount":  # The amount depends on the month that is entered, so each month has a mark.
        assert {mark for mark in marked if mark.startswith("from-")} == {"from-2026-11"}
        marked = {"amount"}
    # Create tag adds something, the month says where the amount goes, and the scope and category of a budget
    # are not sent: none of them is changed by the save.
    assert marked == form.names - {
        "csrfmiddlewaretoken", "opened", "new_tag", "action", "month", "effective_month",
        *({"scope", "category"} if name == "budget amount" else ()),
    }
    assert form.autocomplete == "off", "a page that is loaded again must not get its old typing back"


@pytest.mark.parametrize("name", EDIT_PAGES)
def test_an_edit_without_the_mark_is_saved_and_logged_without_values(home, name, caplog):
    case, has = EDIT_PAGES[name]
    form = open_form(home.ann_client, case(home)[0], has)
    with caplog.at_level(logging.WARNING, logger="finance.opened_pages"):
        assert form.send(opened=None).status_code == 302
    line, = [record.getMessage() for record in caplog.records if record.name == "finance.opened_pages"]
    assert re.fullmatch(r"An edit form arrived without the mark of what it showed: [a-z ]+", line)


@pytest.mark.parametrize("mark", ["x", "::: ;", "target_amount:0", "name"])
def test_a_broken_mark_counts_as_changed(home, mark):
    goal = _goal(home)
    page = open_form(home.ann_client, reverse("savings-goal-edit", args=[goal.pk]), "target_amount")
    answer = page.send(opened=mark, target_amount="2500")
    assert "Newer value: $1,000.00" in shown(answer)
    assert _stored(SavingsGoal, goal.pk, "target_amount_minor") == (100_000,)


# Records and links that the member may not see any more


@CASES
@pytest.mark.parametrize("how", ["private", "deleted", "left"])
def test_a_record_out_of_sight_answers_like_one_that_does_not_exist(home, case, how):
    url, has, _bens, anns, _newer, stored, _expected = case(home)
    before = stored()
    page = open_form(home.ann_client, url, has)
    if how == "left":
        leave_household(home.ann.user)
    else:
        for model in (SavingsGoal, PlannedItem, Budget):
            model.objects.update(scope="private", household=None)
        CategoryRule.objects.update(owner_household=None, owner_person=home.ben)
        Account.objects.update(scope="private", household=None, share_mode="")
    if how == "deleted":
        for model in (SavingsGoal, PlannedItem, BalanceSnapshot, Transaction, Budget, CategoryRule):
            model.objects.all().delete()
    if how == "deleted" and case is _debt_case:
        Account.objects.all().delete()
    answer = page.send(**anns)
    page.url = re.sub(r"\d+(?=/((edit|note-tags|split|debt-terms)/)?(\?.*)?$)", "999999", page.url)
    absent = page.send(**anns)
    assert answer.status_code == absent.status_code == 404
    assert answer.content == absent.content
    if how != "deleted":
        assert stored() == before


def _link_case(home, kind):
    """(url, a field of the form, the record, the link, how it goes out of sight)"""
    if kind == "account":
        goal = _goal(home, linked_account=home.account)
        return (reverse("savings-goal-edit", args=[goal.pk]), "target_amount", goal, "linked_account",
                lambda: Account.objects.filter(pk=home.account.pk).update(
                    scope="private", household=None, share_mode=""))
    item = make_item(home.ben, household=home.household)
    if kind == "series":
        series = RecurringSeries.objects.create(
            person=home.ann, merchant_key="k", display_name="Synthetic Stream", cadence="monthly",
            typical_amount_minor=-4_321, confidence="high", status="confirmed", reasons=[], fingerprint="a" * 64,
        )
        PlannedItem.objects.filter(pk=item.pk).update(replaces_series=series)
        item.refresh_from_db()
        return (reverse("planned-item-edit", args=[item.pk]), "cadence", item, "replaces_series",
                lambda: RecurringSeries.objects.filter(pk=series.pk).update(person=home.ben))
    if kind == "category":
        category = Category.objects.create(household=home.household, name="Synthetic Category")
        PlannedItem.objects.filter(pk=item.pk).update(category=category)
        item.refresh_from_db()
        former = make_household(make_person("cat"))
        return (reverse("planned-item-edit", args=[item.pk]), "cadence", item, "category",
                lambda: Category.objects.filter(pk=category.pk).update(household=former))
    goal = _goal(home, linked_account=home.account, share_of_account=True, funds_planned_item=item)
    changes = {"item private": {"scope": "private", "household": None}, "item income": {"kind": "income"}}[kind]
    return (reverse("savings-goal-edit", args=[goal.pk]), "target_amount", goal, "funds_planned_item",
            lambda: PlannedItem.objects.filter(pk=item.pk).update(**changes))


LINKS = pytest.mark.parametrize("kind", ["account", "item private", "item income", "series", "category"])


def _choice(question):
    return next(name for name in question.names if name.startswith("choice-"))


@LINKS
def test_a_hidden_link_and_a_removed_one_give_the_same_pages_word_for_word(home, kind):
    url, has, row, link, hide = _link_case(home, kind)
    page = open_form(home.ann_client, url, has)
    hide()
    pages = []
    for removed in (False, True):
        point = transaction.savepoint()
        if removed:
            type(row).objects.filter(pk=row.pk).update(**{link: None})
        first = page.send(name="Synthetic Renamed")
        assert WORDS.gone in shown(first)
        question = page.again(first)
        answers = [first, question.send(), question.send(**{_choice(question): "keep"}), home.ann_client.get(url)]
        pages.append([(answer.status_code, without_form_tokens(answer.content)) for answer in answers])
        transaction.savepoint_rollback(point)
    assert pages[0] == pages[1]
    assert pages[0][2][0] == 302, "the rename is saved"


def test_a_goal_that_stops_being_a_fund_meanwhile_asks_the_same_with_and_without_a_hidden_item(home, monkeypatch):
    """The owner takes the goal private while it stops being a fund, after the request read it."""
    item = make_item(home.ann)  # Ben can't see it.
    account = make_account(home.ben)
    goal = _goal(home, linked_account=home.account, share_of_account=True, funds_planned_item=item)
    lock = savings_goal_services.lock_actor_household

    def lock_after_the_change(person):
        SavingsGoal.objects.filter(pk=goal.pk).update(share_of_account=False, funds_planned_item=None)
        return lock(person)

    pages = []
    for linked in (item, None):
        SavingsGoal.objects.filter(pk=goal.pk).update(share_of_account=True, funds_planned_item=linked)
        page = open_form(home.ben_client, reverse("savings-goal-edit", args=[goal.pk]), "target_amount")
        with monkeypatch.context() as patch:
            patch.setattr(savings_goal_services, "lock_actor_household", lock_after_the_change)
            answer = page.send(scope="private", linked_account=account.pk)
        pages.append((answer.status_code, without_form_tokens(answer.content)))
    assert pages[0] == pages[1]
    assert CHANGED in unescape(pages[0][1].decode())


@pytest.mark.parametrize("kind", ["account", "account of a fund", "item private", "item income", "series", "category"])
def test_a_rename_after_a_link_went_out_of_sight_is_saved_and_keeps_the_link(home, kind):
    fund = kind == "account of a fund"
    url, has, row, link, hide = _link_case(home, "account" if fund else kind)
    if fund:
        SavingsGoal.objects.filter(pk=row.pk).update(share_of_account=True)
    page = open_form(home.ann_client, url, has)
    hide()
    question = page.again(page.send(name="Synthetic Renamed"))
    answer = question.send(**{_choice(question): "keep"})
    if fund:  # A fund needs an account of its own scope, so this is refused with the reason, as on a page opened now.
        assert "A household fund needs a household account" in shown(answer)
        assert _stored(SavingsGoal, row.pk, "name", "linked_account_id") == (row.name, row.linked_account_id)
        other = make_account(home.ben, name="Synthetic Other", household=home.household)
        assert page.again(answer).send(linked_account=other.pk).status_code == 302
        assert _stored(SavingsGoal, row.pk, "name", "linked_account_id") == ("Synthetic Renamed", other.pk)
        return
    assert answer.status_code == 302
    assert _stored(type(row), row.pk, "name", f"{link}_id") == ("Synthetic Renamed", getattr(row, f"{link}_id"))


def test_a_planned_item_that_another_goal_took_asks_then_refuses_with_the_reason(home):
    item = make_item(home.ben, household=home.household)
    goal = _goal(home, linked_account=home.account, share_of_account=True, funds_planned_item=item)
    page = open_form(home.ann_client, reverse("savings-goal-edit", args=[goal.pk]), "target_amount")
    SavingsGoal.objects.filter(pk=goal.pk).update(funds_planned_item=None)
    _goal(home, name="Synthetic Taker", linked_account=home.account, share_of_account=True, funds_planned_item=item)
    answer = page.send(name="Synthetic Renamed")
    assert "Newer value: No planned item" in shown(answer)
    question = page.again(answer)
    assert "Another goal already funds" in shown(question.send(**{_choice(question): "replace"}))
    assert question.send(**{_choice(question): "keep"}).status_code == 302


def test_buy_after_that_changed_is_asked_about(home):
    first, second = _goal(home, name="Synthetic First"), _goal(home, name="Synthetic Second")
    goal = _goal(home, depends_on=first)
    url = reverse("savings-goal-edit", args=[goal.pk])
    page = open_form(home.ann_client, url, "target_amount")
    open_form(home.ben_client, url, "target_amount").send(depends_on=second.pk)
    home.ben_client.post(reverse("savings-goal-archive", args=[first.pk]))  # So the form can't offer it any more.
    answer = page.send(name="Synthetic Renamed")
    assert "Newer value: Synthetic Second" in shown(answer)
    assert WORDS.gone in shown(answer)


def test_a_choice_that_was_never_on_offer_is_still_refused(home):
    hidden = make_account(home.ben, name="Synthetic Hidden")
    goal = _goal(home)
    page = open_form(home.ann_client, reverse("savings-goal-edit", args=[goal.pk]), "target_amount")
    answer = page.send(linked_account=hidden.pk)
    assert "Select a valid choice" in shown(answer)
    assert CHANGED not in shown(answer)
    assert "Synthetic Hidden" not in answer.content.decode()


def test_a_link_that_came_into_sight_is_asked_about_before_a_blank_removes_it(home):
    account = make_account(home.ben, name="Synthetic Later")
    goal = _goal(home, linked_account=account)
    page = open_form(home.ann_client, reverse("savings-goal-edit", args=[goal.pk]), "target_amount")
    Account.objects.filter(pk=account.pk).update(scope="household", household=home.household, share_mode="co_owned")
    answer = page.send(name="Synthetic Renamed")
    assert "Newer value: Synthetic Later" in shown(answer)
    assert WORDS.gone not in shown(answer)
    question = page.again(answer)
    assert question.send(**{_choice(question): "replace"}).status_code == 302
    assert _stored(SavingsGoal, goal.pk, "name", "linked_account_id") == ("Synthetic Renamed", None)


def test_a_tag_that_was_archived_is_asked_about(home):
    row = _transaction(home)
    row.tags.add(Tag.objects.create(household=home.household, name="Synthetic Old Tag"))
    page = open_form(home.ann_client, reverse("transaction-edit", args=[row.pk]), "note")
    Tag.objects.update(is_archived=True)
    answer = page.send(note="Synthetic note")
    assert "Newer value: None" in shown(answer)
    assert page.again(answer).send(**{"choice-tags": "keep"}).status_code == 302
    assert _note_state(Transaction.objects.get(pk=row.pk)) == ("Synthetic note", ["Synthetic Old Tag"])


# A pick that can't be chosen any more is refused with its message, and never becomes a blank


def _pick_case(home, kind):
    """(url, a field of the form, the record, the field with the choice, the pick, a change that brings a question)"""
    if kind == "tag":
        row = _transaction(home)
        stored, pick = (Tag.objects.create(household=home.household, name=f"Synthetic {name}") for name in ("Old", "New"))
        row.tags.add(stored)
        return (reverse("transaction-edit", args=[row.pk]), "note", row, "tags", pick, {"note": "Synthetic newer note"})
    if kind in ("category", "series"):
        made = [
            Category.objects.create(household=home.household, name=f"Synthetic {name}") if kind == "category"
            else RecurringSeries.objects.create(
                person=home.ann, merchant_key=name, display_name=f"Synthetic {name}", cadence="monthly",
                typical_amount_minor=-4_321, confidence="high", status="confirmed", reasons=[], fingerprint=name * 64,
            )
            for name in ("a", "b")
        ]
        name = "category" if kind == "category" else "replaces_series"
        item = make_item(home.ann, amount=10_000, household=home.household)
        PlannedItem.objects.filter(pk=item.pk).update(**{name: made[0]})
        return reverse("planned-item-edit", args=[item.pk]), "cadence", item, name, made[1], {"amount": "250"}
    if kind == "rule category":
        stored, pick = _categories(home, "Groceries", "Synthetic New")
        rule = _rule(home, category=stored)
        return reverse("category-rule-detail", args=[rule.pk]), "priority", rule, "category", pick, {"priority": "7"}
    if kind == "rule account":
        rule = _rule(home, account=home.account)
        pick = make_account(home.ben, name="Synthetic Other", household=home.household)
        return reverse("category-rule-detail", args=[rule.pk]), "priority", rule, "account", pick, {"priority": "7"}
    items = [make_item(home.ben, name=f"Synthetic Item {n}", household=home.household) for n in range(2)]
    accounts = [home.account, make_account(home.ben, name="Synthetic Other", household=home.household)]
    goals = [_goal(home, name=f"Synthetic Goal {n}") for n in range(2)]
    fund = {"share_of_account": True, "funds_planned_item": items[0]} if kind in ("item", "fund account") else {}
    goal = _goal(home, linked_account=accounts[0], depends_on=goals[0], **fund)
    name, pick = {"account": ("linked_account", accounts[1]), "fund account": ("linked_account", accounts[1]),
                  "item": ("funds_planned_item", items[1]), "buy after": ("depends_on", goals[1])}[kind]
    return reverse("savings-goal-edit", args=[goal.pk]), "target_amount", goal, name, pick, {"priority": "7"}


def _take_away(home, pick, how):
    """The pick goes out of sight for Ann, or is deleted."""
    if how == "deleted":
        type(pick).objects.filter(pk=pick.pk).delete()
        return
    if isinstance(pick, RecurringSeries):
        hidden = {"person": home.ben}
    elif isinstance(pick, (Category, Tag)):
        hidden = {"household": make_household(make_person("cat"))}
    else:
        hidden = {"scope": "private", "household": None}
        if isinstance(pick, Account):
            hidden["share_mode"] = ""
    type(pick).objects.filter(pk=pick.pk).update(**hidden)


def _link(row, name):
    if name == "tags":
        return sorted(row.tags.values_list("pk", flat=True))
    return _stored(type(row), row.pk, f"{name}_id")[0]


PICKS = pytest.mark.parametrize("kind", ["account", "fund account", "item", "buy after", "category", "series", "tag",
                                         "rule category", "rule account"])


@PICKS
@pytest.mark.parametrize("asked", [True, False], ids=["another question", "no question"])
def test_a_pick_that_is_gone_is_refused_and_the_stored_link_stays(home, kind, asked):
    url, has, row, name, pick, bens = _pick_case(home, kind)
    stored = _link(row, name)
    page = open_form(home.ann_client, url, has)
    sent = [*stored, pick.pk] if name == "tags" else pick.pk
    pages = []
    for how in ("hidden", "deleted"):
        point = transaction.savepoint()
        _take_away(home, pick, how)
        if asked:
            assert open_form(home.ben_client, url, has).send(**bens).status_code == 302
        first = page.send(**{name: sent})
        assert "Select a valid choice" in shown(first), "the member is told"
        assert (CHANGED in shown(first)) == asked
        back = page.again(first)
        assert back.value(name) == str(stored[0] if name == "tags" else stored), "the form holds what is stored"
        last = back.send(**({_choice(back): "keep"} if asked else {}))
        assert last.status_code == 302
        assert _link(row, name) == stored, "a refused pick removed the stored link"
        # The page of a rule says when the rule was saved last.
        pages.append(re.sub(rb'"rule_version" value="[^"]*"', b"", without_form_tokens(first.content)))
        transaction.savepoint_rollback(point)
    assert pages[0] == pages[1], "hidden and deleted read the same"


def test_a_pick_that_is_gone_can_be_picked_anew(home):
    url, has, row, name, pick, bens = _pick_case(home, "account")
    third = make_account(home.ben, name="Synthetic Third", household=home.household)
    for choice in (third.pk, ""):
        page = open_form(home.ann_client, url, has)
        _take_away(home, pick, "hidden")
        open_form(home.ben_client, url, has).send(priority=str(third.pk + 10 if choice else 3))
        back = page.again(page.send(**{name: pick.pk}))
        assert back.send(**{_choice(back): "keep", name: choice}).status_code == 302
        assert _link(row, name) == (choice or None)
        Account.objects.filter(pk=pick.pk).update(scope="household", household=home.household, share_mode="co_owned")


def test_a_pick_that_is_gone_is_named_in_the_question_of_its_group(home):
    url, has, row, name, pick, _bens = _pick_case(home, "fund account")
    stored = _link(row, name)
    page = open_form(home.ann_client, url, has)
    _take_away(home, pick, "hidden")
    open_form(home.ben_client, url, has).send(funds_planned_item="")
    first = page.send(**{name: pick.pk})
    assert "Linked account. Newer value: Synthetic Joint" in shown(first)
    assert WORDS.gone in shown(first)
    back = page.again(first)
    assert back.send(**{_choice(back): "keep"}).status_code == 302
    assert _link(row, name) == stored


def test_keep_beside_a_tag_that_is_gone_needs_one_question(home):
    url, has, row, name, pick, _bens = _pick_case(home, "tag")
    stored = _link(row, name)
    third = Tag.objects.create(household=home.household, name="Synthetic Third")
    page = open_form(home.ann_client, url, has)
    _take_away(home, pick, "deleted")
    open_form(home.ben_client, url, has).send(tags=[*stored, third.pk])
    first = page.send(tags=[*stored, pick.pk])
    assert WORDS.gone in shown(first)
    assert page.again(first).send(**{"choice-tags": "keep"}).status_code == 302
    assert _link(row, name) == [*stored, third.pk]


def test_a_scope_that_is_gone_is_refused_and_the_stored_one_stays(home):
    goal = _goal(home, owner=home.ann, scope="private", household=None)
    url = reverse("savings-goal-edit", args=[goal.pk])
    page = open_form(home.ann_client, url, "target_amount")
    leave_household(home.ann.user)
    SavingsGoal.objects.filter(pk=goal.pk).update(priority=7)
    first = page.send(scope="household")
    assert "Select a valid choice" in shown(first)
    back = page.again(first)
    assert back.value("scope") == "private"
    assert back.send(**{_choice(back): "keep"}).status_code == 302


REFUSED = {
    "goal": (_goal_case, "target_amount", {"name": "", "target_date": "20990-01-01", "priority": "0",
             "manual_amount": "12.345", "manual_amount_date": "2999-01-01"}),
    "planned item": (_item_case, "amount", {"name": "", "start_date": "20990-01-01", "end_date": "1999-01-01"}),
    "correction": (_amount_case, "transaction_date", {"transaction_date": "2999-01-01", "description": ""}),
    "note": (_tags_case, "note", {"note": "x" * 2001, "new_tag": "y" * 81}),
    "recorded balance": (_balance_case, "snapshot_date", {"snapshot_date": "2999-01-01", "note": "x" * 201}),
    "budget amount": (_budget_case, "effective_month", {"amount": "0", "effective_month": "2026-13"}),
    "rule": (_rule_case, "priority", {"description_contains": "", "min_amount": "12.345", "note": "x" * 2001}),
    "debt details": (_debt_case, "apr_percent", {"apr_percent": "1000000", "minimum_payment": "-1", "payment_day": "32"}),
    "split": (_split_case, "part_count", {"part_0_amount": "12.345", "part_1_amount": ""}),
}


@pytest.mark.parametrize(("name", "field"), [(name, field) for name, case in REFUSED.items() for field in case[2]])
def test_a_refused_value_comes_back_as_typed_and_is_checked_again(home, name, field):
    """The question clears the other messages, so every typed value has to reach the next check."""
    case, has, refused = REFUSED[name]
    url, _has, bens, _anns, _newer, stored, bens_state = case(home)
    page = open_form(home.ann_client, url, has)
    open_form(home.ben_client, url, has).send(**bens)
    first = page.send(**{field: refused[field]})
    assert CHANGED in shown(first)
    back = page.again(first)
    assert back.value(field) == refused[field]
    second = back.send(**{_choice(back): "replace"})
    assert second.status_code == 200
    assert 'class="errorlist' in second.content.decode()
    assert stored() == bens_state


# A page that comes back counts as having shown only what it did show


def test_a_tag_that_the_returned_page_did_not_name_is_asked_about_later(home):
    row = _transaction(home)
    url = reverse("transaction-edit", args=[row.pk])
    page = open_form(home.ann_client, url, "note")
    open_form(home.ben_client, url, "note").send(note="Synthetic newer note", new_tag="house")
    first = page.send(new_tag="house")
    assert _choice(page.again(first)) == "choice-note"
    second = page.again(first).send(**{"choice-note": "keep", "new_tag": ""})
    assert _note_state(Transaction.objects.get(pk=row.pk)) == ("Synthetic newer note", ["house"])
    assert "Newer value: house" in shown(second)
    assert page.again(second).send(**{"choice-tags": "keep"}).status_code == 302
    assert _note_state(Transaction.objects.get(pk=row.pk)) == ("Synthetic newer note", ["house"])


def test_a_date_that_the_returned_page_did_not_name_is_asked_about_later(home):
    item = make_item(home.ben, start=date(2090, 3, 15), cadence="one_time", household=home.household)
    goal = _goal(home, linked_account=home.account, share_of_account=True, funds_planned_item=item)
    url = reverse("savings-goal-edit", args=[goal.pk])
    page = open_form(home.ann_client, url, "target_amount")
    open_form(home.ben_client, url, "target_amount").send(
        target_date="2090-03-15", share_of_account=None, funds_planned_item="")
    first = page.send(target_date="")
    assert _choice(page.again(first)) == "choice-share_of_account"
    second = page.again(first).send(**{"choice-share_of_account": "keep"})
    assert _stored(SavingsGoal, goal.pk, "target_date", "share_of_account") == (date(2090, 3, 15), False)
    assert "Newer value: March 15, 2090" in shown(second)


@pytest.mark.parametrize(("choice", "tags"), [("keep", ["house", "trip"]), ("replace", ["house"])])
def test_create_tag_counts_as_the_tag_that_the_row_got_meanwhile(home, choice, tags):
    row = _transaction(home)
    trip = Tag.objects.create(household=home.household, name="trip")
    url = reverse("transaction-edit", args=[row.pk])
    page = open_form(home.ann_client, url, "note")
    open_form(home.ben_client, url, "note").send(new_tag="house", tags=trip.pk)
    question = page.again(page.send(new_tag="House"))
    assert question.send(**{"choice-tags": choice}).status_code == 302
    assert _note_state(Transaction.objects.get(pk=row.pk)) == ("", tags)


def test_a_tag_that_is_ticked_and_typed_counts_once(home):
    row = _transaction(home)
    house, trip = (Tag.objects.create(household=home.household, name=name) for name in ("house", "trip"))
    row.tags.add(house)
    page = open_form(home.ann_client, reverse("transaction-edit", args=[row.pk]), "note")
    for _ in range(2):
        assert page.send(tags=[house.pk, trip.pk], new_tag="House").status_code == 302
        assert _note_state(Transaction.objects.get(pk=row.pk)) == ("", ["house", "trip"])


def test_create_tag_still_refuses_a_name_that_the_row_does_not_have(home):
    row = _transaction(home)
    Tag.objects.create(household=home.household, name="house")
    page = open_form(home.ann_client, reverse("transaction-edit", args=[row.pk]), "note")
    assert tag_services.TAG_EXISTS in shown(page.send(new_tag="House"))
    assert _note_state(Transaction.objects.get(pk=row.pk)) == ("", [])


@pytest.mark.parametrize("between", ["nothing", "another question", "a refusal"])
def test_a_blank_date_that_was_kept_stays_blank(home, between):
    item = make_item(home.ben, start=date(2090, 3, 15), cadence="one_time", household=home.household)
    goal = _goal(home, linked_account=home.account)
    url = reverse("savings-goal-edit", args=[goal.pk])
    page = open_form(home.ann_client, url, "target_amount")
    open_form(home.ben_client, url, "target_amount").send(target_date="")
    first = page.send(share_of_account="on", funds_planned_item=item.pk)
    assert "Newer value: Blank" in shown(first)
    keep, rest = {"choice-target_date": "keep"}, {}
    if between == "another question":
        open_form(home.ben_client, url, "target_amount").send(priority="3")
        rest = {"choice-priority": "keep"}
    elif between == "a refusal":
        keep["name"], rest = "", {"name": "Synthetic Renamed"}
    answer = page.again(first).send(**keep)
    if rest:
        assert answer.status_code == 200
        answer = page.again(answer).send(**rest)
    assert answer.status_code == 302
    assert _stored(SavingsGoal, goal.pk, "target_date", "funds_planned_item_id") == (None, item.pk)


def test_a_kept_blank_date_can_still_be_typed_over(home):
    goal = _goal(home)
    url = reverse("savings-goal-edit", args=[goal.pk])
    page = open_form(home.ann_client, url, "target_amount")
    open_form(home.ben_client, url, "target_amount").send(target_date="")
    refused = page.again(page.send(name="Synthetic Renamed")).send(**{"choice-target_date": "keep", "name": ""})
    assert page.again(refused).send(name="Synthetic Renamed", target_date="2091-01-01").status_code == 302
    assert _stored(SavingsGoal, goal.pk, "target_date") == (date(2091, 1, 1),)


def test_a_negative_zero_sent_twice_is_no_question(home):
    balance = add_balance(home.account, 4_000, on=date(2026, 11, 2))
    page = open_form(home.ann_client, reverse("account-snapshot-edit", args=[home.account.pk, balance.pk]),
                     "snapshot_date")
    assert [page.send(amount="-0").status_code for _ in range(2)] == [302, 302]


# Tags and categories of a household that the member is not in


def test_tags_the_member_cannot_see_stay_stored_and_do_not_count(home):
    row = _transaction(home)
    former = make_household(make_person("cat"))
    tag = Tag.objects.create(household=former, name="Synthetic Former Tag")
    house = Tag.objects.create(household=home.household, name="house")
    url = reverse("transaction-edit", args=[row.pk])
    home.ann_client.get(url)  # The first visit creates the household's categories; both halves need the same ids.
    pages = []
    for tagged in (True, False):
        point = transaction.savepoint()
        row.tags.set([tag] if tagged else [])
        page = open_form(home.ann_client, url, "note")
        fresh = page.send(opened="x", note="Synthetic note")
        open_form(home.ben_client, url, "note").send(note="Synthetic newer note", tags=house.pk)
        first = page.send(note="Synthetic typed note")
        question = page.again(first)
        last = question.send(**{"choice-note": "keep", "choice-tags": "replace"})
        answers = [home.ann_client.get(url), fresh, first, question.send(), last, home.ann_client.get(url)]
        pages.append([without_form_tokens(page.html.encode())]
                     + [(answer.status_code, without_form_tokens(answer.content)) for answer in answers])
        assert last.status_code == 302
        assert _note_state(Transaction.objects.get(pk=row.pk)) == (
            "Synthetic newer note", [tag.name] if tagged else [])
        transaction.savepoint_rollback(point)
    assert pages[0] == pages[1]


def test_a_note_from_a_page_of_the_former_household_keeps_its_tag_stored(home):
    account = make_account(home.ann)
    row = make_transaction(home.ann, account, on=date(2026, 11, 3), amount_minor=-500)
    row.tags.add(Tag.objects.create(household=home.household, name="house"))
    url = reverse("transaction-edit", args=[row.pk])
    page = open_form(home.ann_client, url, "note")
    leave_household(home.ann.user)
    answer = page.send(note="Synthetic note")
    if answer.status_code == 200:
        answer = page.again(answer).send(**{"choice-tags": "keep"})
    assert answer.status_code == 302
    assert _note_state(Transaction.objects.get(pk=row.pk)) == ("Synthetic note", ["house"])
    assert open_form(home.ann_client, url, "note").send(note="Synthetic second").status_code == 302
    assert _note_state(Transaction.objects.get(pk=row.pk)) == ("Synthetic second", ["house"])


def test_a_category_of_the_former_household_stays_until_the_item_moves(home):
    category = Category.objects.create(household=home.household, name="Synthetic Category")
    item = make_item(home.ann, category=category)
    url = reverse("planned-item-edit", args=[item.pk])
    leave_household(home.ann.user)
    make_household(home.ann)
    assert open_form(home.ann_client, url, "cadence").send(name="Synthetic Renamed").status_code == 302
    assert _stored(PlannedItem, item.pk, "name", "category_id") == ("Synthetic Renamed", category.pk)
    # Another scope chooses its category anew.
    assert open_form(home.ann_client, url, "cadence").send(scope="household").status_code == 302
    assert _stored(PlannedItem, item.pk, "scope", "category_id") == ("household", None)


# Under the locks


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("case", "pause"), [
    (_goal_case, (savings_goal_services, "save_changed_columns")),
    (_item_case, (planning_services, "save_changed_columns")),
    (_amount_case, (transaction_views, "correct_transaction")),
    (_note_case, (tag_services, "current_household")),
    (_balance_case, (snapshot_services, "_apply_manual_fields")),
    (_budget_case, (budget_services, "save_changed_columns")),
    (_rule_case, (rule_services, "snapshot")),
    (_debt_case, (lifecycle_services, "append_event")),
    (_split_case, (splits, "_replace_splits")),
], ids=["goal", "planned item", "transaction", "note", "balance", "budget", "rule", "debt details", "split"])
def test_a_save_that_waited_for_the_locks_asks(home, case, pause):
    """Ann's save starts before Ben's is stored, so only the look under the locks can see his value."""
    if connection.vendor != "postgresql":
        pytest.skip("row locks need PostgreSQL")
    url, has, bens, anns, newer, stored, expected = case(home)
    anns_page, bens_page = open_form(home.ann_client, url, has), open_form(home.ben_client, url, has)
    answers = {}
    errors = race_two_transactions(
        lambda: answers.update(ben=bens_page.send(**bens)), lambda: answers.update(ann=anns_page.send(**anns)), *pause,
    )
    assert errors == {"first": None, "competing": None}
    assert (answers["ben"].status_code, answers["ann"].status_code) == (302, 200)
    assert stored() == expected
    assert newer in shown(answers["ann"])


@pytest.mark.django_db(transaction=True)
def test_a_form_sent_twice_at_the_same_moment_is_saved_without_a_question(home):
    if connection.vendor != "postgresql":
        pytest.skip("row locks need PostgreSQL")
    row = _transaction(home)
    page = open_form(home.ann_client, reverse("transaction-edit", args=[row.pk]), "note")
    answers = []

    def send():
        answers.append(page.send(note="Synthetic note", new_tag="house").status_code)

    errors = race_two_transactions(send, send, tag_services, "add_tag")
    assert (errors, answers) == ({"first": None, "competing": None}, [302, 302])
    assert _note_state(Transaction.objects.get(pk=row.pk)) == ("Synthetic note", ["house"])
