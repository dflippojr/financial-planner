"""Two merchants at the same price on one day keep what a member added to each (#1101).

A sync replaces provisional file rows by account, day and imported amount.
Among rows that share all three, those with the identical name are paired first,
then those with the same letters and digits, then those of the same merchant,
then the rest the oldest first. So when both
sources name the purchases alike, the order SimpleFIN sends them in does not move
a member's work to the other purchase. All data is synthetic.
"""

from collections import Counter
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse

from finance.category_services import assign_category
from finance.models import (
    Category,
    FundEntry,
    Receipt,
    RecurringExclusion,
    RecurringSeries,
    RecurringSeriesMember,
    SavingsGoal,
    Tag,
    Transaction,
    TransactionTag,
)
from finance.recurring_services import (
    confirm_recurring_series,
    create_manual_series,
    dismiss_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
)
from finance.transaction_services import correct_transaction
from finance.untracked_transfers import mark_untracked_transfer
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row, simplefin_payload
from tests.test_simplefin import signed_in

pytestmark = pytest.mark.django_db

GYM, POOL, CAFE = "SYN GYM", "SYN POOL", "SYN CAFE"
# Each pair has one merchant key, or none: only the whole name tells its two rows apart.
ONE_KEY = [("CHECK 1201", "CHECK 1202"), ("10011", "20022"), ("健身房", "游泳池"), ("SYN GYM A1B2C3", "SYN GYM D4E5F6")]


def charge(name, month=10):
    return Row(date(2026, month, 5), -4000, name, "", "")


class Card:
    """A shared card, linked from July, whose file rows are all provisional."""

    def __init__(self):
        self.owner, self.partner = ledger.make_member(), ledger.make_member("partner")
        self.household = ledger.make_household(self.owner, self.partner)
        self.account = ledger.make_account(self.owner, "credit_card", household=self.household)
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 7, 1))

    def file(self, *names, months=(10,)):
        """Import one file and return the ids of its rows, in its order."""
        before = set(self.rows().values_list("pk", flat=True))
        ledger.import_rows(
            self.owner, self.account, APPLE_CARD, [charge(name, month) for month in months for name in names]
        )
        return list(self.rows().exclude(pk__in=before).values_list("pk", flat=True))

    def sync(self, *names):
        """SimpleFIN sends October's rows in this order; a name's nth row keeps its id from sync to sync."""
        seen = Counter()
        items = []
        for name in names:
            seen[name] += 1
            items.append((f"{name}-{seen[name]}", charge(name)))
        ledger.sync(self.owner, self.connection, items)

    def sync_without_refresh(self, *names):
        with patch("finance.recurring_services.refresh_recurring_series", side_effect=RuntimeError("synthetic")):
            self.sync(*names)

    def rows(self):
        return Transaction.objects.filter(account=self.account, status="active").order_by("pk")

    def correct(self, pk, **change):
        row = Transaction.objects.get(pk=pk)
        fields = {"transaction_date": row.transaction_date, "description": row.description,
                  "amount": Decimal(row.amount_minor) / 100}
        correct_transaction(self.owner, row, fields | change)


@pytest.fixture
def card(db):
    return Card()


def replaced_by(*file_ids):
    """The SimpleFIN description that replaced each file row, or None while the row still counts."""
    names = dict(Transaction.objects.filter(pk__in=file_ids).values_list("pk", "retired_by__description"))
    return [names[pk] for pk in file_ids]


def names_of(transactions):
    return sorted(transactions.values_list("transaction__description", flat=True))


# What a member added to a row ------------------------------------------------


@pytest.fixture
def gym(card):
    """The gym's file row, stored before the pool's; both cost 40.00 on one day."""
    gym_id, _pool_id = card.file(GYM, POOL)
    return gym_id


def sync_the_pool_first(card):
    card.sync(POOL, GYM)
    october = card.rows().filter(transaction_date=date(2026, 10, 5))
    assert list(october.values_list("description", "import_batch__source")) == [(POOL, "simplefin"), (GYM, "simplefin")]


def test_a_hand_set_category_stays_on_its_purchase(card, gym):
    category = Category.objects.filter(household=card.household, code=Category.Code.CUSTOM).first()
    assign_category(card.owner, gym, category.pk)
    sync_the_pool_first(card)
    assert card.rows().get(category_source="manual").description == GYM


def test_a_note_stays_on_its_purchase(card, gym):
    Transaction.objects.filter(pk=gym).update(note="Synthetic note")
    sync_the_pool_first(card)
    assert card.rows().get(note="Synthetic note").description == GYM


def test_a_tag_stays_on_its_purchase(card, gym):
    tag = Tag.objects.create(name="synthetic-tag", household=card.household)
    TransactionTag.objects.create(transaction_id=gym, tag=tag)
    sync_the_pool_first(card)
    assert names_of(TransactionTag.objects.filter(transaction__in=card.rows())) == [GYM]


def test_a_receipt_stays_on_its_purchase(card, gym):
    Receipt.objects.create(transaction_id=gym, original_name="synthetic.png", stored_name="a" * 32,
                           content_type=Receipt.ContentType.PNG, size_bytes=1, uploaded_by=card.owner)
    sync_the_pool_first(card)
    assert names_of(Receipt.objects) == [GYM]


def test_a_fund_entry_stays_on_its_purchase(card, gym):
    fund = SavingsGoal.objects.create(name="Synthetic fund", target_amount_minor=4000, owner=card.owner,
                                      scope="household", household=card.household)
    FundEntry.objects.create(goal=fund, kind="draw_down", reason="planned", amount_minor=-4000,
                             entry_date=date(2026, 10, 5), occurrence_date=date(2026, 10, 5), transaction_id=gym)
    sync_the_pool_first(card)
    assert names_of(FundEntry.objects) == [GYM]


def test_a_corrected_amount_stays_on_its_purchase(card, gym):
    card.correct(gym, amount=Decimal("-45.00"))
    sync_the_pool_first(card)
    assert card.rows().get(amount_minor=-4500).description == GYM


def test_an_untracked_transfer_mark_stays_on_its_purchase(card, gym):
    mark_untracked_transfer(card.owner, gym)
    sync_the_pool_first(card)
    assert card.rows().get(untracked_transfer=True).description == GYM


def test_a_charge_put_in_a_bill_by_hand_stays_in_it(card, gym):
    bill = create_manual_series(card.owner, "Gym", "monthly", [*card.file(GYM, months=(8, 9)), gym])
    sync_the_pool_first(card)
    assert names_of(RecurringSeriesMember.objects.filter(series=bill)) == [GYM] * 3


def test_a_charge_removed_from_a_bill_stays_out_of_it(card, gym):
    bill = create_manual_series(card.owner, "Gym", "monthly", [*card.file(GYM, months=(8, 9)), gym])
    remove_recurring_member(card.owner, bill.pk, gym)
    sync_the_pool_first(card)
    assert names_of(RecurringExclusion.objects) == [GYM]


def test_a_dismissed_suggestion_keeps_its_own_charge(card, gym):
    card.file(GYM, months=(7, 8, 9))
    refresh_recurring_series(card.owner)
    dismissed = RecurringSeries.objects.get(person=card.owner)
    dismiss_recurring_series(card.owner, dismissed.pk)
    sync_the_pool_first(card)
    assert names_of(RecurringSeriesMember.objects.filter(series=dismissed)) == [GYM] * 4


# An action between the sync and the refresh (_follow_replaced_charges) -------


@pytest.mark.parametrize("member", ["owner", "partner"])
@pytest.mark.parametrize("action", ["dismiss", "remove"])
def test_an_action_before_the_refresh_follows_the_bills_own_charge(card, member, action):
    person = getattr(card, member)
    card.file(GYM, POOL, months=(7, 8, 9, 10))
    refresh_recurring_series(person)
    bill = RecurringSeries.objects.get(person=person, display_name=GYM)
    card.sync_without_refresh(POOL, GYM)
    held = RecurringSeriesMember.objects.filter(series=bill).order_by("transaction__transaction_date")
    # The bill still holds the replaced file row, so the action has a charge to follow.
    assert held.last().transaction.retired_by is not None

    if action == "dismiss":
        dismiss_recurring_series(person, bill.pk)
    else:
        confirm_recurring_series(person, bill.pk)
        remove_recurring_member(person, bill.pk, held.first().transaction_id)

    left = 4 if action == "dismiss" else 3
    assert names_of(held) == [GYM] * left
    assert not held.filter(transaction__status="archived").exists()


# The order of the match ------------------------------------------------------


def test_rows_of_one_merchant_pair_first_and_the_rest_the_oldest_first(card):
    rows = card.file(GYM, POOL, CAFE, "SYN BAKERY")
    card.sync("SYNBAKE ONLINE", CAFE, "SYNSWIM CLUB", GYM)
    # The gym and the cafe keep their names; of the others the pool's row is the older one.
    assert replaced_by(*rows) == [GYM, "SYNBAKE ONLINE", CAFE, "SYNSWIM CLUB"]


@pytest.mark.parametrize(("sent", "expected"), [
    (["SYNSWIM CLUB", GYM], [GYM, "SYNSWIM CLUB"]),
    ([POOL, "SYNFIT STUDIO"], ["SYNFIT STUDIO", POOL]),
])
def test_one_name_in_common_settles_both_rows(card, sent, expected):
    rows = card.file(GYM, POOL)
    card.sync(*sent)
    assert replaced_by(*rows) == expected


def test_a_general_text_in_both_sources_counts_as_one_merchant(card):
    """The known limit: nothing says that the file means the pool by it and SimpleFIN the gym."""
    rows = card.file(GYM, "POS PURCHASE")
    card.sync(POOL, "POS PURCHASE")
    assert replaced_by(*rows) == [POOL, "POS PURCHASE"]


def test_without_a_name_in_common_the_oldest_goes_first(card):
    rows = card.file(GYM, POOL)
    card.sync("SYNSWIM CLUB", "SYNFIT STUDIO")
    assert replaced_by(*rows) == ["SYNSWIM CLUB", "SYNFIT STUDIO"]


@pytest.mark.parametrize("names", ONE_KEY)
def test_rows_with_the_identical_name_pair_first(card, names):
    rows = card.file(*names)
    card.sync(*reversed(names))
    assert replaced_by(*rows) == list(names)


@pytest.mark.parametrize("names", ONE_KEY)
def test_a_note_stays_on_the_row_with_the_identical_name_on_the_pages(card, names):
    first, _second = card.file(*names)
    client = signed_in(card.owner)
    client.post(reverse("transaction-note-tags", args=(first,)), {"note": "Synthetic note"})
    feed = simplefin_payload([(name, charge(name)) for name in reversed(names)])
    with patch("finance.simplefin_services.fetch_accounts", return_value=feed):
        client.post(reverse("simplefin-sync"))
    pages = [client.get(reverse("transaction-edit", args=(pk,))) for pk in card.rows().values_list("pk", flat=True)]
    notes = {page.context["transaction"].description: page.context["note_form"]["note"].value() for page in pages}
    assert notes == {names[0]: "Synthetic note", names[1]: ""}


def test_the_identical_name_goes_before_the_merchant_and_the_merchant_before_age(card):
    rows = card.file(GYM, "CHECK 1201", "CHECK 1202", "CHECK 1203")
    card.sync("CHECK 1299", "SYNFIT STUDIO", "CHECK 1203", "CHECK 1201")
    assert replaced_by(*rows) == ["SYNFIT STUDIO", "CHECK 1201", "CHECK 1299", "CHECK 1203"]


def test_identical_names_match_one_for_one_beside_another_of_their_merchant(card):
    rows = card.file("CHECK 1201", "CHECK 1202", "CHECK 1201")
    card.sync("CHECK 1202", "CHECK 1201")
    assert replaced_by(*rows) == ["CHECK 1201", "CHECK 1202", None]


def test_spaces_do_not_make_another_name(card):
    """A card's file keeps the spaces around and inside a name; the pages show both names alike."""
    rows = card.file("CHECK  1201 ", "CHECK 1202")
    card.sync("CHECK 1202", " CHECK 1201")
    assert replaced_by(*rows) == [" CHECK 1201", "CHECK 1202"]


@pytest.mark.parametrize("sent", [("Check 1201", "Check 1202"), ("CHECK #1201", "CHECK #1202")])
def test_upper_and_lower_case_and_signs_do_not_make_another_check(card, sent):
    rows = card.file("CHECK 1201", "CHECK 1202")
    card.sync(*reversed(sent))
    assert replaced_by(*rows) == list(sent)


@pytest.mark.parametrize(("filed", "sent"), [
    # The identical name before the same letters and digits.
    (("CHECK 1201", "CHECK #1201"), ("CHECK 1201", "CHECK #1201")),
    # The same letters and digits before the merchant, where the merchant's key agrees or neither has one.
    (("CHECK 1201", "CHECK 1202"), ("CHECK 9999", "CHECK #1202")),
    (("10011", "20022"), ("#10011", "#20022")),
    # The merchant before the same letters and digits under another key: "syn mart" is not "synmart".
    (("SYNMART", "SYN MART 7"), ("SYNMART A1B2C3", "SYN-MART")),
    # The same letters and digits under another key before age.
    (("SYNMART 12", "SYNMART 34"), ("SYN-MART 12", "SYN-MART 34")),
], ids=["identical", "letters and key", "letters without a key", "merchant", "letters alone"])
def test_each_step_of_the_order_comes_before_the_next(card, filed, sent):
    rows = card.file(*filed)
    card.sync(*reversed(sent))
    assert replaced_by(*rows) == list(sent)


def test_signs_alone_are_no_name(card):
    rows = card.file(GYM, "***")
    card.sync("---", "SYNFIT STUDIO")
    assert replaced_by(*rows) == ["---", "SYNFIT STUDIO"]


@pytest.mark.parametrize(("filed", "sent"), [
    (("CHECK 1201", "CHECK 1202"), ("CHECK 01201", "CHECK 01202")),
    (("健身房", "游泳池"), ("健身房 1", "游泳池 1")),
])
def test_names_with_other_letters_or_digits_go_by_age_when_no_key_tells_them_apart(card, filed, sent):
    """The known limit. Identical names used to go by age here as well; now only these do."""
    rows = card.file(*filed)
    card.sync(*reversed(sent))
    assert replaced_by(*rows) == list(reversed(sent))


def test_a_name_made_only_of_words_many_merchants_share_is_a_name(card):
    rows = card.file("TRADING POST", "THE COFFEE SHOP")
    card.sync("THE COFFEE SHOP", "TRADING POST")
    assert replaced_by(*rows) == ["TRADING POST", "THE COFFEE SHOP"]


def test_a_changed_reference_code_is_still_the_same_merchant(card):
    rows = card.file("SYN GYM A1B2C3", "SYN POOL D4E5F6")
    card.sync("SYN POOL 9Z8Y7X", "SYN GYM 6W5V4U")
    assert replaced_by(*rows) == ["SYN GYM 6W5V4U", "SYN POOL 9Z8Y7X"]


def test_identical_purchases_of_one_merchant_match_one_for_one(card):
    first, pool, second = card.file(GYM, POOL, GYM)
    card.sync(POOL, GYM, GYM)
    assert replaced_by(first, pool, second) == [GYM, POOL, GYM]
    sent = Transaction.objects.filter(pk__in=(first, second)).order_by("pk").values_list("retired_by_id", flat=True)
    # Two different rows, the older one first.
    assert list(sent) == sorted(set(sent)) and len(sent) == 2


def test_one_row_too_few_replaces_only_its_own_purchase(card):
    rows = card.file(GYM, POOL)
    card.sync(POOL)
    assert replaced_by(*rows) == [None, POOL]


def test_a_corrected_description_does_not_change_the_match(card):
    gym_id, pool_id = card.file(GYM, POOL)
    card.correct(gym_id, description="Synthetic first name")
    card.correct(gym_id, description=POOL)
    card.correct(pool_id, description=GYM)
    card.sync(POOL, GYM)
    assert replaced_by(gym_id, pool_id) == [GYM, POOL]


# SimpleFIN's rows of one day in two syncs ------------------------------------


@pytest.mark.parametrize("first", [GYM, POOL])
def test_two_syncs_match_like_one_when_the_names_agree(card, first):
    rows = card.file(GYM, POOL)
    card.sync(first)
    card.sync(POOL, GYM)
    assert replaced_by(*rows) == [GYM, POOL]


@pytest.mark.parametrize(("syncs", "expected"), [
    ([["SYNSWIM CLUB", GYM]], [GYM, "SYNSWIM CLUB"]),
    ([[GYM], ["SYNSWIM CLUB", GYM]], [GYM, "SYNSWIM CLUB"]),
    ([["SYNFIT STUDIO"], ["SYNFIT STUDIO", POOL]], ["SYNFIT STUDIO", POOL]),
    # The known limit: the first sync cannot know that the gym's own row is still to come.
    ([["SYNSWIM CLUB"], ["SYNSWIM CLUB", GYM]], ["SYNSWIM CLUB", GYM]),
], ids=["together", "gym first", "renamed gym first", "renamed pool first"])
def test_a_renamed_row_that_comes_before_the_other_takes_the_oldest_row(card, syncs, expected):
    rows = card.file(GYM, POOL)
    for names in syncs:
        card.sync(*names)
    assert replaced_by(*rows) == expected


def test_a_renamed_row_can_take_the_row_of_one_that_is_still_to_come(card):
    """The known limit with three merchants; by age alone the pool would have kept its row and the cafe lost its own."""
    rows = card.file(GYM, POOL, CAFE)
    card.sync(CAFE, "SYNSWIM CLUB")
    assert replaced_by(*rows) == ["SYNSWIM CLUB", None, CAFE]
    card.sync(CAFE, "SYNSWIM CLUB", GYM)
    assert replaced_by(*rows) == ["SYNSWIM CLUB", GYM, CAFE]
