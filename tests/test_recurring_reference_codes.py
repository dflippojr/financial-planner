"""Merchants whose descriptions carry a changing reference code (#925). Synthetic data only."""

import calendar
from datetime import date
from itertools import combinations
from types import SimpleNamespace

import pytest

from finance.fund_draw_downs import apply_fund_draw_downs
from finance.funds import identity_matches
from finance.fund_services import assign_to_fund
from finance.models import Account, AlertSettings, Person, PlannedItem, RecurringSeries
from finance.recurring_services import (
    MAX_CHARGES_PER_MERCHANT,
    _display_name,
    confirm_recurring_series,
    create_manual_series,
    detect_recurring_series_with_skips,
    dismiss_recurring_series,
    merchant_key,
    refresh_recurring_series,
)
from finance.shared_words import SHARED_WORDS, SHARED_WORDS_BY_CATEGORY
from finance.unusual_spending import compute_unusual_flags
from tests.recurring_reference_helpers import AMOUNT, CODES, charge_monthly, held, key_with_codes, setup_member
from tests.test_recurring import make_person, make_transaction
from tests.test_sinking_funds import TODAY, add_balance, link_item, make_fund, make_item
from tests.test_sinking_funds import make_account as make_fund_account

# Names that mix letters and digits themselves.
MIXED_NAMES = ("7ELEVEN", "3M", "H2O", "A24", "24HR", "24HOUR", "Q45", "1800ZQXVILLE", "BEST4LESS", "SYNTHO21")


# Written out here and not read from SHARED_WORDS, so a word missing there fails.
WORDS_MANY_MERCHANTS_SHARE = {
    "months": [*calendar.month_name[1:], *calendar.month_abbr[1:], "sept"],
    "weekdays": [*calendar.day_name, *calendar.day_abbr, "tues", "thur", "thurs"],
    "company forms": """inc incorporated llc llp plc ltd limited corp corporation company gmbh pty pte pvt sarl sas srl spa
        bhd oyj aps holdings""".split(),
    "payment services": """paypal venmo zelle cashapp aplpay applepay apple gpay googlepay google samsungpay amazonpay
        amazon shoppay shopify wepay alipay wechatpay square stripe toast clover sumup zettle klarna affirm afterpay
        sezzle worldpay adyen skrill etsy ebay doordash grubhub""".split(),
    "payment words": """purchase payment debit credit directdebit directdep directdeposit billpay billpayment autopay
        autopayment recur recurr recurring preauth pymt pmt epay epayment checkcard debitcard visa mastercard amex
        contactless internet withdrawal transfer refund invoice reference""".split(),
    "kinds of place": """store shop market supermarket superstore grocery bakery butcher deli cafe coffee bar pub brewery
        restaurant bistro diner pizzeria steakhouse gas petrol station hotel motel hostel resort gym fitness studio salon
        barber spa pharmacy clinic theater theatre cinema museum parking garage laundry bookstore school library florist
        boutique mall plaza warehouse""".split(),
}


@pytest.mark.django_db
def test_charges_that_differ_only_in_a_mixed_code_give_one_key_and_one_series():
    owner, account = setup_member()
    rows = charge_monthly(owner, account, [f"SYNTHSTREAM {code}" for code in CODES])

    assert {merchant_key(row.description) for row in rows} == {"synthstream"}
    refresh_recurring_series(owner)

    series = RecurringSeries.objects.get(person=owner)
    assert (series.merchant_key, series.cadence, series.status) == ("synthstream", "monthly", "suggested")
    assert series.typical_amount_minor == AMOUNT
    assert held(series) == {row.pk for row in rows}


@pytest.mark.parametrize("description, key", [
    ("SYNTHSTREAM P3A1F2C9", "synthstream"),
    ("SYNTHSTREAM*P3A1F2C9", "synthstream"),
    ("SYNTHSTREAM P3A1-F2C9", "synthstream"),
    ("Synthstream.example/bill 4f7h2j9l Zqxville", "synthstream example bill zqxville"),
    ("SQ *SYNTH BAKERY K7Q2M4X8", "sq synth bakery"),
    ("PURCHASE SYNTHSTREAM 0412 P3A1F2C9", "purchase synthstream"),
    ("7ELEVEN 9B4D1E6A", "eleven"),
])
def test_a_code_after_the_merchants_name_is_dropped(description, key):
    assert merchant_key(description) == key


@pytest.mark.parametrize("description", [
    "Synthetic Gym", "SYNTH-MOBILE", "Synth & Sons, Inc.", "Synthé Café 0412", "O'Synth 12/24 #0042", "SYNTH BEEFCAFE",
    "12345", "", "...",
    # A code, but nothing before it says which merchant: it may be the name.
    "P3A1F2C9", "P3A1F2C9 SYNTHSTREAM", "PAYPAL *P3A1F2C9", "POS DEBIT P3A1F2C9", "ZQ P3A1F2C9",
    # Too short to be a code.
    "SYNTHSTREAM T2", "SYNTHSTREAM N10",
])
def test_a_description_without_a_code_after_the_name_keeps_the_key_it_had(description):
    assert merchant_key(description) == key_with_codes(description)


def test_plain_merchant_names_keep_every_word():
    assert merchant_key("Synthetic Gym") == "synthetic gym"
    assert merchant_key("SYNTH-MOBILE 0412") == "synth mobile"
    assert merchant_key("Synth & Sons, Inc.") == "synth sons inc"


@pytest.mark.parametrize("name", MIXED_NAMES)
def test_a_name_that_mixes_letters_and_digits_keeps_the_key_it_had(name):
    """Alone, before or after any word many merchants share, and behind a card processor's prefix."""
    descriptions = [name, f"SQ *{name}", f"{name} 0412 ZQXVILLE", f"THE {name} STORE"]
    for word in SHARED_WORDS:
        descriptions += [f"{name} {word}", f"{word} {name}", f"{word} 0412 {name} {word}"]
    assert [merchant_key(text) for text in descriptions] == [key_with_codes(text) for text in descriptions]


@pytest.mark.parametrize("pattern", [
    "{}", "{} STORE", "SQ *{}", "PAYPAL *{}", "POS PURCHASE {} ZQXVILLE", "{} FITNESS", "THE {} MARKET", "{} P3A1F2C9",
])
def test_two_merchants_with_mixed_names_do_not_fall_together(pattern):
    for left, right in combinations(MIXED_NAMES, 2):
        # 24HR and 24HOUR, say, were apart before; the change keeps every such pair apart.
        assert key_with_codes(pattern.format(left)) != key_with_codes(pattern.format(right))
        assert merchant_key(pattern.format(left)) != merchant_key(pattern.format(right)), (left, right)


@pytest.mark.parametrize("category, word", [
    (category, word) for category, words in WORDS_MANY_MERCHANTS_SHARE.items() for word in words
])
def test_two_mixed_names_after_a_word_many_merchants_share_keep_two_keys(category, word):
    first, second = merchant_key(f"{word} 4VEXOR"), merchant_key(f"{word} *9TARNS")
    assert first != second
    assert (first, second) == (key_with_codes(f"{word} 4VEXOR"), key_with_codes(f"{word} *9TARNS"))


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", ["PAYPAL *", "APLPAY ", "APPLE PAY ", "GOOGLE PAY ", "JANUARY "])
def test_mixed_names_after_a_shared_word_stay_two_merchants(prefix):
    owner, account = setup_member()
    AlertSettings.objects.update_or_create(person=owner, defaults={"large_transaction_minor": 50_000})
    charge_monthly(owner, account, [prefix + "4VEXOR"] * 3, amount_minor=-90_000)
    charge_monthly(owner, account, [prefix + "9TARNS"] * 3, amount_minor=-90_000, start=date(2026, 4, 15))

    refresh_recurring_series(owner)

    flags = compute_unusual_flags(owner, date(2026, 4, 1))
    assert RecurringSeries.objects.count() == 2
    assert [flag["name"] for flag in flags if flag["kind"] == "new_merchant"] == [prefix + "9TARNS"]


def test_the_shared_word_list_has_no_word_twice_and_none_too_short_to_matter():
    words = [word for category in SHARED_WORDS_BY_CATEGORY.values() for word in category.split()]
    assert len(words) == len(SHARED_WORDS)
    assert all(word.isascii() and word.isalpha() and word.islower() and len(word) >= 3 for word in words)


def test_known_limits_of_the_rule():
    # After a word that names a merchant, a longer mixed word reads as a code, even if it is another merchant's name.
    assert merchant_key("ZQXVILLE 7ELEVEN") == merchant_key("ZQXVILLE 24HOUR") == "zqxville"
    # A general word that is not in the list reads as a merchant's name in the same way.
    assert merchant_key("PLINTHPAY 4VEXOR") == merchant_key("PLINTHPAY 9TARNS") == "plinthpay"
    # Codes after a brand that also stands before other merchants' names stay ungrouped.
    assert merchant_key("APPLE P3A1F2C9") != merchant_key("APPLE K7Q2M4X8")
    # An accented letter ends a word, so a short accented name has no 3 letters in a row.
    assert (merchant_key("ZOÉ P3A1F2C9"), merchant_key("ZOÉ K7Q2M4X8")) == ("zo p a f c", "zo k q m x")
    # A counter that grows to 4 characters starts to read as a code.
    assert (merchant_key("SYNTHMART A99"), merchant_key("SYNTHMART A100")) == ("synthmart a", "synthmart")


@pytest.mark.django_db
def test_two_mixed_name_merchants_give_two_series():
    owner, account = setup_member()
    first = charge_monthly(owner, account, ["7ELEVEN STORE"] * 4)
    second = charge_monthly(owner, account, ["24HOUR STORE"] * 4, start=date(2026, 1, 16))

    refresh_recurring_series(owner)

    series = RecurringSeries.objects.filter(person=owner).order_by("merchant_key")
    assert [(row.merchant_key, held(row)) for row in series] == [
        ("eleven store", {row.pk for row in first}), ("hour store", {row.pk for row in second}),
    ]


def test_the_charge_cap_counts_a_merchants_coded_charges_together():
    # No two codes have the same letters, so each charge had a key of its own before.
    rows = [
        SimpleNamespace(pk=index, description=f"SYNTHSTREAM 1{chr(65 + index // 26)}2{chr(65 + index % 26)}")
        for index in range(MAX_CHARGES_PER_MERCHANT + 1)
    ]
    assert len({key_with_codes(row.description) for row in rows}) == len(rows)
    assert detect_recurring_series_with_skips(rows) == ([], ["synthstream"])


@pytest.mark.django_db
def test_a_coded_charge_is_not_a_new_merchant_in_unusual_spending():
    owner, account = setup_member()
    AlertSettings.objects.update_or_create(person=owner, defaults={"large_transaction_minor": 50_000})
    for month, code in enumerate(CODES[:4], start=1):
        make_transaction(owner, account, transaction_date=date(2026, month, 10), amount_minor=-90_000,
                         description=f"SYNTHSTREAM {code}")

    def new_merchants(month):
        flags = compute_unusual_flags(owner, date(2026, month, 1))
        return [flag["merchant_key"] for flag in flags if flag["kind"] == "new_merchant"]

    assert new_merchants(1) == ["synthstream"]
    assert new_merchants(4) == []


def test_a_funds_payment_with_a_new_code_matches_the_series_its_item_replaces():
    item = SimpleNamespace(category_id=None)
    paid = SimpleNamespace(category_id=None, description="SYNTHINSURE K7Q2M4X8")
    other = SimpleNamespace(category_id=None, description="ZQXINSURE K7Q2M4X8")
    assert identity_matches(item, paid, name_letters="", series_key=merchant_key("SYNTHINSURE P3A1F2C9"))
    assert not identity_matches(item, other, name_letters="", series_key=merchant_key("SYNTHINSURE P3A1F2C9"))


@pytest.mark.django_db
@pytest.mark.parametrize("name, description, draws", [
    ("BEST4LESS", "SYNTHMART BEST4LESS 0412", True),
    ("Synthetic Tuition", "SYNTHETIC TUITION K7Q2M4X8", True),
    ("Tuition FALL2026", "ZQX TUITION 0412", False),
])
def test_a_fund_reads_its_items_name_in_a_description_as_before(name, description, draws):
    """No category and no replaced series, so only the item's name can match."""
    owner = make_person("owner")
    savings = make_fund_account(owner)
    checking = make_fund_account(owner, name="Synthetic Checking", account_type=Account.Type.CHECKING)
    add_balance(savings, 200_000)
    fund = make_fund(owner, savings, target=120_000)
    item = make_item(owner, amount=120_000, start=date(2026, 12, 10))
    PlannedItem.objects.filter(pk=item.pk).update(name=name)
    link_item(fund, item, linked_on=date(2026, 11, 1))
    assign_to_fund(owner, fund, 100_000, today=TODAY)
    paid = make_transaction(owner, checking, transaction_date=date(2026, 12, 11), amount_minor=-95_000,
                            description=description)

    created = apply_fund_draw_downs(today=date(2026, 12, 12))

    assert [entry.transaction_id for entry in created] == ([paid.pk] if draws else [])


def test_a_series_keeps_its_name_when_every_description_is_as_common():
    rows = [SimpleNamespace(description=f"SYNTHSTREAM {code}") for code in CODES[:3]]
    assert _display_name(rows) == "SYNTHSTREAM P3A1F2C9"
    assert _display_name(rows, "SYNTHSTREAM 9B4D1E6A") == "SYNTHSTREAM 9B4D1E6A"
    assert _display_name([*rows, rows[1]], "SYNTHSTREAM 9B4D1E6A") == "SYNTHSTREAM K7Q2M4X8"
    assert _display_name(rows, "Synthetic Other") == "SYNTHSTREAM P3A1F2C9"


@pytest.mark.django_db
def test_two_confirmed_series_of_one_merchant_both_stay_and_the_live_one_takes_new_charges():
    owner, account = setup_member()
    rows = charge_monthly(owner, account, [f"SYNTHSTREAM {code}" for code in CODES[:6]])
    older = create_manual_series(owner, "Synthetic Older", "monthly", [row.pk for row in rows[:3]])
    live = create_manual_series(owner, "Synthetic Live", "monthly", [row.pk for row in rows[3:]])
    assert older.merchant_key == live.merchant_key == "synthstream"
    new = make_transaction(owner, account, transaction_date=date(2026, 7, 15), amount_minor=AMOUNT,
                           description=f"SYNTHSTREAM {CODES[6]}")

    refresh_recurring_series(owner)

    assert set(RecurringSeries.objects.filter(person=owner)) == {older, live}
    assert held(older) == {row.pk for row in rows[:3]}
    assert held(live) == {row.pk for row in [*rows[3:], new]}
    for series, name in ((older, "Synthetic Older"), (live, "Synthetic Live")):
        series.refresh_from_db()
        assert (series.display_name, series.status, series.is_active) == (name, "confirmed", True)


@pytest.mark.django_db
def test_a_dismissed_series_stays_dismissed_when_detection_runs_again_after_the_version_change():
    owner, account = setup_member()
    charge_monthly(owner, account, [f"SYNTHSTREAM {code}" for code in CODES[:5]])
    refresh_recurring_series(owner)
    series = RecurringSeries.objects.get(person=owner)
    dismiss_recurring_series(owner, series.pk)
    Person.objects.filter(pk=owner.pk).update(recurring_inputs_signature="0" * 64)

    refresh_recurring_series(owner, only_if_changed=True)

    assert list(RecurringSeries.objects.filter(person=owner).values_list("pk", "status")) == [(series.pk, "dismissed")]


@pytest.mark.django_db
def test_a_confirmed_series_takes_the_next_charge_with_a_new_code_and_keeps_its_name():
    owner, account = setup_member()
    charge_monthly(owner, account, [f"SYNTHSTREAM {code}" for code in CODES[:4]])
    refresh_recurring_series(owner)
    series = RecurringSeries.objects.get(person=owner)
    confirm_recurring_series(owner, series.pk)
    make_transaction(owner, account, transaction_date=date(2025, 12, 15), amount_minor=AMOUNT,
                     description="SYNTHSTREAM Z9Z8Z7Z6")
    make_transaction(owner, account, transaction_date=date(2026, 5, 15), amount_minor=AMOUNT,
                     description="SYNTHSTREAM Y1Y2Y3Y4")

    refresh_recurring_series(owner)

    name = series.display_name
    series.refresh_from_db()
    assert (series.display_name, series.status, series.members.count()) == (name, "confirmed", 6)
