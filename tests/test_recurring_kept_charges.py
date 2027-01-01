"""A bill takes its name, merchant, usual amount and reasons from the charges it keeps. Synthetic data only.

The builder's confirmed bill starts on charges of their own account and also
holds charges of a joint account. However the bill loses the first ones, every
page and alert shows the joint charges' values, for both members.
"""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.alert_ntfy import fake_transport, send_run_ntfy
from finance.alert_services import alerts_for, settings_for
from finance.lifecycle_services import archive_account, delete_account, share_account, unshare_account
from finance.models import Account, RecurringSeries, RecurringSeriesMember, Transaction
from finance.planning_services import visible_projection_inputs
from finance.recurring_services import (
    add_recurring_members,
    confirm_recurring_series,
    create_manual_series,
    dismiss_recurring_series,
    keep_cancelled_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
)
from finance.transaction_services import correct_transaction
from finance.untracked_transfers import mark_untracked_transfer
from tests.helpers import without_form_tokens
from tests.test_alerts import signed_in
from tests.test_recurring import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

NAME = "Synthetic Zqx Gym"
MERCHANT = "synthetic zqx gym"
SHOP_NAME = "Synthetic Second Shop"
AMOUNT_MINOR = -4321
JOINT_NAME = "Synthetic Joint Shop"
JOINT_MERCHANT = "synthetic joint shop"
JOINT_MINOR = -777
# The first charges' name, and their amount as a month's and a year's cost.
FIRST_VALUES = re.compile(r"zqx|43\.21|518\.52|\b4321\b", re.I)
JOINT_DAYS_AGO = {"one": (5,), "chain": (65, 35, 5)}
# The year-end page's sums of ordinary spending, by heading. Charges taken off a
# bill by hand still count there; every other part of the page is about
# something else, the bill itself under "Confirmed recurring".
YEAR_END_SPENDING = {
    "Year totals", "Income, spending, and net by month", "Spending by category", "Totals by account",
}


def _days_ago(days):
    return timezone.localdate() - timedelta(days=days)


def _hold_today(monkeypatch, day):
    noon = timezone.make_aware(datetime(day.year, day.month, day.day, 12))
    monkeypatch.setattr(timezone, "now", lambda: noon)
    assert timezone.localdate() == day


def _charge(person, account, on, amount_minor=AMOUNT_MINOR, description=NAME):
    return make_transaction(person, account, transaction_date=on, amount_minor=amount_minor, description=description)


def _world(first_account="private"):
    """The other member, the builder, the joint account and the builder's account the bill starts on."""
    other, builder = make_person("other"), make_person("builder")
    household = make_household(other, builder)
    joint = make_account(
        other, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    if first_account == "private":
        return other, builder, joint, make_account(builder, name="Synthetic Builder Card")
    lent = make_account(
        builder, name="Synthetic Builder Lent", scope=Account.Scope.HOUSEHOLD, household=household,
        share_mode=Account.ShareMode.LENT,
    )
    return other, builder, joint, lent


def _bill(builder, account, make_kept=list, *, dates=None):
    """A bill confirmed on four charges of `account`, then given the charges `make_kept` creates, by hand."""
    dates = dates or [_days_ago(ago) for ago in (112, 82, 52, 22)]
    rows = [_charge(builder, account, on) for on in dates]
    refresh_recurring_series(builder, today=dates[-1])
    series = RecurringSeries.objects.get(person=builder, display_name=NAME)
    confirm_recurring_series(builder, series.pk)
    # Made only now, so detection does not first suggest them as a bill of their own.
    if kept := make_kept():
        add_recurring_members(builder, series.pk, [row.pk for row in kept])
    return series, rows


def _joint_rows(other, joint, form):
    return [_charge(other, joint, _days_ago(ago), JOINT_MINOR, JOINT_NAME) for ago in JOINT_DAYS_AGO[form]]


def _mark(builder, _account, _series, rows):
    for row in rows:
        mark_untracked_transfer(builder, row.pk)


def _archive(builder, account, _series, _rows):
    archive_account(builder, account.pk)


def _delete(builder, account, _series, _rows):
    delete_account(builder, account.pk)


def _remove_by_hand(builder, _account, series, rows):
    for row in rows:
        remove_recurring_member(builder, series.pk, row.pk)


LOSSES = {"mark": _mark, "archive": _archive, "delete": _delete, "remove_by_hand": _remove_by_hand}


def _values(series):
    row = RecurringSeries.objects.get(pk=series.pk)
    return row.display_name, row.merchant_key, row.typical_amount_minor


def _page(person, name, **params):
    response = signed_in(person).get(reverse(name), params, follow=True)
    assert response.status_code == 200
    return without_form_tokens(response.content.decode())


def _shown_to(person):
    """Everything the pages and the projection show the person, by reader."""
    today = timezone.localdate()
    shown = {
        "recurring": _page(person, "recurring-review"),
        "year-end": _page(person, "year-end"),
        "home": _page(person, "home", scope="household"),
        "projection": str([
            (row.name, row.amount_minor) for row in visible_projection_inputs(person, today=today, scope="household")
        ]),
    }
    # The next charge falls in this month or the next one.
    following = today.replace(day=1) + timedelta(days=32)
    shown["calendar"] = "".join(
        _page(person, "bills-calendar", scope="household", year=month.year, month=month.month)
        for month in (today, following)
    )
    return shown


def _without_first_amount_in_spending(year_end):
    """The year-end page with one first charge's amount blanked in YEAR_END_SPENDING's sections and all else kept."""

    def blank(section):
        heading = re.search(r"<h2[^>]*>([^<]*)</h2>", section[0])
        return section[0].replace("43.21", "") if heading and heading[1] in YEAR_END_SPENDING else section[0]

    return re.sub(r"<section\b.*?</section>", blank, year_end, flags=re.S)


def _assert_joint_values_only(person, *, first_charges_are_own_spending=False):
    """Every reader shows the bill's joint charges and nothing of the first ones.

    With `first_charges_are_own_spending` the person still counts the first
    charges, outside the bill: their amount may show in the year-end page's
    sums of spending, which cover the last full year, and nowhere else. Their
    name and yearly cost may not show there either.
    """
    shown = _shown_to(person)
    if first_charges_are_own_spending:
        shown["year-end"] = _without_first_amount_in_spending(shown["year-end"])
    for reader, text in shown.items():
        assert FIRST_VALUES.findall(text) == [], reader
        assert JOINT_NAME in text, reader


def _check_a_bill_keeping_joint_charges(first_account, loss, form):
    other, builder, joint, account = _world(first_account)
    series, rows = _bill(builder, account, lambda: _joint_rows(other, joint, form))

    LOSSES[loss](builder, account, series, rows)
    if first_account == "lent_then_unshared" and loss != "delete":
        unshare_account(builder, account.pk)
    # Before the builder's next refresh the bill is either still theirs alone
    # or already on the joint charges.
    for reader, text in _shown_to(other).items():
        assert FIRST_VALUES.findall(text) == [], reader
    refresh_recurring_series(builder)

    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)
    _assert_joint_values_only(other)
    _assert_joint_values_only(builder, first_charges_are_own_spending=loss == "remove_by_hand")


@pytest.mark.parametrize("form", list(JOINT_DAYS_AGO))
@pytest.mark.parametrize("loss", list(LOSSES))
@pytest.mark.parametrize("first_account", ["private", "lent_then_unshared"])
def test_a_bill_keeping_joint_charges_shows_both_members_their_values(first_account, loss, form):
    _check_a_bill_keeping_joint_charges(first_account, loss, form)


# The year-end page opens on the last full year, so the date decides which of
# the first charges it sums: all four, some or none. On 1 April only one is left
# in that year, and its amount is the whole year's total too (#1145).
@pytest.mark.parametrize("form", list(JOINT_DAYS_AGO))
@pytest.mark.parametrize("day", [
    date(2027, 1, 1), date(2027, 2, 28), date(2027, 3, 1), date(2027, 4, 1),
    date(2027, 6, 30), date(2027, 7, 1), date(2027, 12, 31), date(2028, 2, 29),
], ids=str)
def test_charges_taken_off_a_bill_by_hand_stay_out_of_it_on_any_day_of_the_year(day, form, monkeypatch):
    _hold_today(monkeypatch, day)
    _check_a_bill_keeping_joint_charges("private", "remove_by_hand", form)


@pytest.mark.parametrize("form", list(JOINT_DAYS_AGO))
def test_unsharing_the_account_a_bill_started_on_takes_the_joint_values_once_its_charges_stop_counting(form):
    other, builder, joint, lent = _world("lent")
    series, rows = _bill(builder, lent, lambda: _joint_rows(other, joint, form))

    unshare_account(builder, lent.pk)
    refresh_recurring_series(builder)
    # The builder still counts their own charges, so the bill stays theirs alone.
    assert not RecurringSeries.objects.shared_with(other).filter(pk=series.pk).exists()
    _mark(builder, lent, series, rows)
    refresh_recurring_series(builder)

    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)
    _assert_joint_values_only(other)


@pytest.mark.parametrize(
    "joint_minors, today",
    [((-777, -777, -777), date(2026, 9, 1)), ((-777, -777, -999), date(2026, 7, 21))],
    ids=["missed", "price"],
)
@pytest.mark.parametrize("loss", list(LOSSES))
def test_review_alerts_and_push_notices_name_the_joint_charges_a_bill_keeps(loss, joint_minors, today, settings):
    settings.NTFY_URL = "https://ntfy.example.invalid"
    settings.NTFY_TOKEN = "tk_synthetic_ntfy_token_0000"
    fake_transport.messages.clear()
    other, builder, joint, card = _world()
    prefs = settings_for(other)
    prefs.ntfy_enabled, prefs.ntfy_topic = True, "synthetic-topic_1"
    prefs.save()
    series, rows = _bill(
        builder, card,
        lambda: [
            _charge(other, joint, date(2026, month, 20), minor, JOINT_NAME)
            for month, minor in zip((5, 6, 7), joint_minors, strict=True)
        ],
        dates=[date(2026, month, 15) for month in (1, 2, 3, 4)],
    )
    LOSSES[loss](builder, card, series, rows)

    refresh_recurring_series(builder, today=today)
    send_run_ntfy()

    titles = [
        title for title in alerts_for(other).values_list("title", flat=True)
        if "was expected" in title or "changed from" in title
    ]
    pushed = [message["title"] + message["body"] for message in fake_transport.messages]
    fake_transport.messages.clear()
    assert [text for text in titles + pushed if FIRST_VALUES.search(text)] == []
    assert titles and all(title.startswith(JOINT_NAME) for title in titles)
    if joint_minors[-1] != joint_minors[0]:
        # Push notices carry price changes only.
        assert any(JOINT_NAME in text for text in pushed)


def test_keeping_a_cancelled_bill_leaves_it_the_values_of_its_earlier_charges():
    other, builder, joint, card = _world()
    # The joint charge comes first; the cancellation lies between it and the others.
    series, _rows = _bill(
        builder, card, lambda: [_charge(other, joint, _days_ago(150), JOINT_MINOR, JOINT_NAME)]
    )
    cancelled = datetime.combine(_days_ago(130), datetime.min.time())
    RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=timezone.make_aware(cancelled))

    keep_cancelled_recurring_series(builder, series.pk)

    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)


@pytest.mark.parametrize("loss", ["mark", "archive", "delete", "remove_by_hand"])
def test_a_bill_on_two_own_accounts_follows_the_one_it_keeps_before_that_is_shared(loss):
    _other, builder, _joint, card = _world()
    second = make_account(builder, name="Synthetic Builder Second")
    series, rows = _bill(
        builder, card, lambda: [_charge(builder, second, _days_ago(5), JOINT_MINOR, JOINT_NAME)]
    )

    LOSSES[loss](builder, card, series, rows)
    refresh_recurring_series(builder)
    share_account(builder, second.pk, Account.ShareMode.LENT)

    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)


def test_a_bill_whose_first_charges_leave_its_schedule_follows_the_ones_it_keeps():
    other, builder, joint, card = _world()
    series, rows = _bill(builder, card, lambda: _joint_rows(other, joint, "chain"))
    # Corrected dates, all still counted, but no longer a monthly schedule.
    for index, row in enumerate(rows):
        Transaction.objects.filter(pk=row.pk).update(transaction_date=_days_ago(2000 - 500 * index))

    refresh_recurring_series(builder)

    assert series.members.count() == 3
    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)


@pytest.mark.parametrize("loss", ["mark", "archive"])
def test_a_bill_left_with_a_chain_of_another_merchant_takes_that_chains_name_and_cadence(loss):
    other, builder, joint, card = _world()
    second = make_account(builder, name="Synthetic Builder Second")

    def kept():
        # A biweekly chain, and more charges of a third shop that form none.
        rows = [_charge(other, joint, _days_ago(ago), JOINT_MINOR, JOINT_NAME) for ago in (47, 33, 19, 5)]
        return rows + [_charge(builder, second, _days_ago(ago), -4400, SHOP_NAME) for ago in (400, 341, 290, 251, 205)]

    series, rows = _bill(builder, card, kept)

    LOSSES[loss](builder, card, series, rows)
    refresh_recurring_series(builder)

    stored = _stored(series)
    assert (stored["display_name"], stored["merchant_key"]) == (JOINT_NAME, JOINT_MERCHANT)
    assert stored["cadence"] == RecurringSeries.Cadence.BIWEEKLY
    _assert_a_second_refresh_changes_nothing(builder, series)


def test_a_suggestion_that_hands_its_charges_to_another_bill_follows_the_one_it_keeps():
    other, builder, joint, card = _world()
    start = date(2026, 1, 15)
    early = [_charge(builder, card, start + timedelta(days=30 * step)) for step in range(3)]
    refresh_recurring_series(builder)
    suggestion = RecurringSeries.objects.get(person=builder, display_name=NAME)
    joint_row = _charge(other, joint, date(2026, 3, 20), JOINT_MINOR, JOINT_NAME)
    add_recurring_members(builder, suggestion.pk, [joint_row.pk])
    # A confirmed bill of the same merchant holds the later charges, and one
    # chain now covers both, so the suggestion gives its detected charges up.
    later = [_charge(builder, card, start + timedelta(days=30 * step)) for step in range(3, 7)]
    bill = create_manual_series(builder, "Synthetic Typed", "monthly", [row.pk for row in later])

    refresh_recurring_series(builder)

    assert set(suggestion.members.values_list("transaction_id", flat=True)) == {joint_row.pk}
    assert bill.members.count() == len(early + later)
    assert _values(suggestion) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)


def test_a_bill_is_not_named_after_a_charge_another_bill_holds():
    other, builder, joint, card = _world()
    start = date(2026, 1, 15)
    # One merchant, written two ways: the builder's card has the longer run.
    own = [
        _charge(builder, card, start + timedelta(days=30 * step), description="SYNTHETIC ZQX GYM 0042")
        for step in range(4)
    ]
    shared = [_charge(other, joint, start + timedelta(days=30 * step)) for step in range(4, 6)]
    first = create_manual_series(builder, "Synthetic Typed", "monthly", [row.pk for row in own])
    second = create_manual_series(builder, "Synthetic Half", "monthly", [row.pk for row in shared])
    RecurringSeries.objects.filter(pk=second.pk).update(name_typed=False, display_name=NAME)

    refresh_recurring_series(builder)

    assert first.members.count() == 4 and second.members.count() == 2
    assert RecurringSeries.objects.get(pk=second.pk).display_name == NAME


def _merge_shop_into(builder, card, target, *, days=(400, 290, 205)):
    """Merge a bill of three charges of a second shop, irregular by default, into target."""
    shop = [_charge(builder, card, _days_ago(ago), -4400, SHOP_NAME) for ago in days]
    source = create_manual_series(builder, "Synthetic Source", "monthly", [row.pk for row in shop])
    merge_recurring_series(builder, source.pk, target.pk)
    return shop


def _post_remove(person, series, row):
    response = signed_in(person).post(
        reverse("recurring-review"), {"action": "remove", "series_id": series.pk, "transaction_id": row.pk}
    )
    assert response.status_code == 302


def _stored(series):
    return RecurringSeries.objects.values(
        "display_name", "merchant_key", "typical_amount_minor", "cadence", "reasons", "confidence", "fingerprint",
        "is_active", "status",
    ).get(pk=series.pk)


def _assert_a_second_refresh_changes_nothing(builder, series):
    before = _stored(series)
    refresh_recurring_series(builder)
    assert _stored(series) == before


@pytest.mark.parametrize("lost", [3, 1], ids=["not_matched", "matched_by_its_own_chain"])
@pytest.mark.parametrize("loss", ["remove_by_hand", "mark"])
def test_a_merged_bill_keeps_its_name_while_a_charge_it_keeps_carries_it(loss, lost):
    _other, builder, _joint, card = _world()
    target, rows = _bill(builder, card)
    source_rows = _merge_shop_into(builder, card, target)

    LOSSES[loss](builder, card, target, rows[:lost])
    if loss == "remove_by_hand":
        assert _values(target)[:2] == (NAME, MERCHANT)
    refresh_recurring_series(builder)

    kept = {row.pk for row in [*rows[lost:], *source_rows]}
    assert set(target.members.values_list("transaction_id", flat=True)) == kept
    # The usual amount is the median of the latest three charges it keeps.
    assert _values(target) == (NAME, MERCHANT, -4400 if lost == 3 else AMOUNT_MINOR)
    assert f"{len(kept)} occurrences" in " ".join(_stored(target)["reasons"])
    _assert_a_second_refresh_changes_nothing(builder, target)


@pytest.mark.parametrize("loss", list(LOSSES))
def test_a_merged_bill_matched_by_the_other_merchants_chain_keeps_a_name_a_kept_charge_carries(loss):
    _other, builder, _joint, card = _world()
    second = make_account(builder, name="Synthetic Builder Second")
    # Added by hand, so it stays on the bill though no chain runs through it.
    target, rows = _bill(builder, card, lambda: [_charge(builder, second, _days_ago(300))])
    shop = _merge_shop_into(builder, second, target, days=(200, 170, 140))

    LOSSES[loss](builder, card, target, rows)
    refresh_recurring_series(builder)

    assert target.members.count() == 1 + len(shop)
    assert _values(target) == (NAME, MERCHANT, -4400)
    _assert_a_second_refresh_changes_nothing(builder, target)


def _numbered(person, account, days, *, first=1000):
    """Gym charges that each carry their own reference number, so only one can equal a bill's name."""
    return [
        _charge(person, account, _days_ago(ago), description=f"{NAME} {first + index}")
        for index, ago in enumerate(days)
    ]


def _numbered_merged_bill(builder, first_account, second_account, lost, **merge):
    """A merged bill of four numbered gym charges, the first `lost` on their own account, and three shop charges."""
    days = (112, 82, 52, 22)
    gym = _numbered(first_account.owner, first_account, days[:lost])
    gym += _numbered(builder, second_account, days[lost:], first=1000 + lost)
    refresh_recurring_series(builder)
    target = RecurringSeries.objects.get(person=builder)
    confirm_recurring_series(builder, target.pk)
    _merge_shop_into(builder, second_account, target, **merge)
    refresh_recurring_series(builder)
    assert _values(target)[:2] == (f"{NAME} 1000", MERCHANT)
    return target, gym


def _remove_on_the_page(builder, _account, series, rows):
    for row in rows:
        # The page refreshes too, and can take a charge no chain holds off the bill first.
        if series.members.filter(transaction=row).exists():
            _post_remove(builder, series, row)


@pytest.mark.parametrize("lost", [1, 3], ids=["chain_left", "no_chain_left"])
@pytest.mark.parametrize("loss", ["page", "mark", "archive", "delete"])
def test_a_merged_bill_with_numbered_charges_stays_with_its_merchant(loss, lost):
    _other, builder, _joint, card = _world()
    second = make_account(builder, name="Synthetic Builder Second")
    target, gym = _numbered_merged_bill(builder, card, second, lost)

    lose = _remove_on_the_page if loss == "page" else LOSSES[loss]
    lose(builder, card, target, gym[:lost])
    if loss in ("page", "delete"):
        assert _values(target)[:2] == (f"{NAME} {1000 + lost}", MERCHANT)
    refresh_recurring_series(builder)

    assert target.members.count() == 4 - lost + 3
    assert _values(target)[:2] == (f"{NAME} {1000 + lost}", MERCHANT)
    _assert_a_second_refresh_changes_nothing(builder, target)

    # Three later charges of the same merchant join it.
    new = _numbered(builder, second, (-8, -38, -68), first=2000)
    refresh_recurring_series(builder)
    assert target.members.filter(transaction__in=new).count() == 3
    assert _values(target)[1] == MERCHANT
    assert _values(target)[0].startswith(NAME)
    _assert_a_second_refresh_changes_nothing(builder, target)


def test_a_merged_bill_with_numbered_charges_stays_with_its_merchant_when_an_account_is_unshared():
    other, builder, joint, card = _world()
    lent = make_account(
        other, name="Synthetic Other Lent", scope=Account.Scope.HOUSEHOLD, household=joint.household,
        share_mode=Account.ShareMode.LENT,
    )
    target, gym = _numbered_merged_bill(builder, lent, card, 1)

    unshare_account(other, lent.pk)
    refresh_recurring_series(builder)

    assert not target.members.filter(transaction=gym[0]).exists()
    assert _values(target)[:2] == (f"{NAME} 1001", MERCHANT)
    _assert_a_second_refresh_changes_nothing(builder, target)


@pytest.mark.parametrize("loss", ["page", "mark", "archive", "delete"])
def test_a_merged_bill_matched_by_the_other_merchants_chain_takes_a_new_name_from_its_own_merchant(loss):
    _other, builder, _joint, card = _world()
    second = make_account(builder, name="Synthetic Builder Second")
    target, gym = _numbered_merged_bill(builder, card, second, 4)
    # Added by hand, so they stay on the bill though no chain runs through them.
    kept = _numbered(builder, second, (333, 300), first=3000)
    add_recurring_members(builder, target.pk, [row.pk for row in kept])

    lose = _remove_on_the_page if loss == "page" else LOSSES[loss]
    lose(builder, card, target, gym)
    # The shop's charges now form the only chain.
    for ago in (175, 145, 115, 85):
        _charge(builder, second, _days_ago(ago), -4400, SHOP_NAME)
    refresh_recurring_series(builder)

    assert target.members.filter(transaction__description=SHOP_NAME).count() > 3
    assert _values(target)[:2] == (f"{NAME} 3000", MERCHANT)
    _assert_a_second_refresh_changes_nothing(builder, target)


@pytest.mark.parametrize("loss", list(LOSSES))
def test_a_bill_takes_its_name_and_merchant_from_the_same_charges(loss):
    _other, builder, _joint, card = _world()
    second = make_account(builder, name="Synthetic Builder Second")
    target, rows = _bill(builder, card)
    # Three charges of one shop, each written differently, and two of another written alike.
    shop = [
        _charge(builder, second, _days_ago(ago), -4400, f"Synthetic Ref Shop {1000 + index}")
        for index, ago in enumerate((400, 290, 205))
    ]
    alike = [_charge(builder, second, _days_ago(ago), -4400, SHOP_NAME) for ago in (350, 240)]
    add_recurring_members(builder, target.pk, [row.pk for row in shop + alike])

    LOSSES[loss](builder, card, target, rows)
    refresh_recurring_series(builder)

    assert _values(target)[:2] == ("Synthetic Ref Shop 1000", "synthetic ref shop")
    _assert_a_second_refresh_changes_nothing(builder, target)


@pytest.mark.parametrize("days", [(400, 290, 205), (200, 170, 140)], ids=["no_shop_chain", "shop_chain"])
def test_a_merge_and_the_refreshes_after_it_keep_the_name(days):
    _other, builder, _joint, card = _world()
    target, rows = _bill(builder, card)
    shop = _merge_shop_into(builder, card, target, days=days)

    refresh_recurring_series(builder)

    assert target.members.count() == len(rows) + len(shop)
    assert _values(target) == (NAME, MERCHANT, AMOUNT_MINOR)
    _assert_a_second_refresh_changes_nothing(builder, target)


def test_correcting_the_only_charge_that_carries_a_bills_name_renames_it():
    _other, builder, _joint, card = _world()
    target, rows = _bill(builder, card)
    _merge_shop_into(builder, card, target)
    _remove_by_hand(builder, card, target, rows[:3])
    refresh_recurring_series(builder)
    assert _values(target)[:2] == (NAME, MERCHANT)

    _correct(builder, rows[3])
    refresh_recurring_series(builder)

    assert target.members.count() == 4
    assert _values(target)[:2] == (SHOP_NAME, "synthetic second shop")
    _assert_a_second_refresh_changes_nothing(builder, target)


def test_a_merged_bill_is_renamed_when_a_refresh_takes_the_last_charge_of_its_name_off_it():
    _other, builder, _joint, card = _world()
    target, rows = _bill(builder, card)
    shop = _merge_shop_into(builder, card, target, days=(200, 170, 140))
    _remove_by_hand(builder, card, target, rows[:3])
    assert target.members.filter(transaction=rows[3]).exists()
    assert _values(target)[:2] == (NAME, MERCHANT)

    # Detection finds the shop's chain, and the last detected charge is outside it.
    refresh_recurring_series(builder)

    assert set(target.members.values_list("transaction_id", flat=True)) == {row.pk for row in shop}
    assert _values(target) == (SHOP_NAME, "synthetic second shop", -4400)
    _assert_a_second_refresh_changes_nothing(builder, target)


@pytest.mark.parametrize("loss", list(LOSSES))
def test_a_merged_bill_is_renamed_once_no_charge_it_keeps_carries_its_name(loss):
    _other, builder, _joint, card = _world()
    target, rows = _bill(builder, card)
    second = make_account(builder, name="Synthetic Builder Second")
    _merge_shop_into(builder, second, target)

    LOSSES[loss](builder, card, target, rows)
    refresh_recurring_series(builder)

    assert _values(target) == (SHOP_NAME, "synthetic second shop", -4400)
    _assert_a_second_refresh_changes_nothing(builder, target)


@pytest.mark.parametrize("loss", ["archive", "delete"])
def test_a_merged_bill_keeps_a_name_carried_on_another_of_its_accounts(loss):
    _other, builder, _joint, card = _world()
    second = make_account(builder, name="Synthetic Builder Second")
    target, rows = _bill(builder, card, lambda: [_charge(builder, second, _days_ago(8))])
    _merge_shop_into(builder, second, target)

    LOSSES[loss](builder, card, target, rows)
    refresh_recurring_series(builder)

    assert _values(target) == (NAME, MERCHANT, -4400)
    _assert_a_second_refresh_changes_nothing(builder, target)


def test_removing_one_charge_on_the_page_does_not_rename_a_merged_bill():
    _other, builder, _joint, card = _world()
    gym = [_charge(builder, card, _days_ago(ago)) for ago in (100, 55, 12)]
    target = create_manual_series(builder, "Synthetic Target", "monthly", [row.pk for row in gym])
    RecurringSeries.objects.filter(pk=target.pk).update(name_typed=False, display_name=NAME)
    _merge_shop_into(builder, card, target)
    refresh_recurring_series(builder)

    _post_remove(builder, target, gym[0])

    assert _values(target)[:2] == (NAME, MERCHANT)
    _assert_a_second_refresh_changes_nothing(builder, target)


def test_a_merged_bill_has_its_name_when_its_merchant_charges_again():
    _other, builder, _joint, card = _world()
    target, rows = _bill(builder, card)
    _merge_shop_into(builder, card, target)
    for row in rows[:3]:
        _post_remove(builder, target, row)
    for step in (1, 2, 3):
        _charge(builder, card, rows[3].transaction_date + timedelta(days=30 * step))

    refresh_recurring_series(builder)

    assert target.members.count() == 7
    assert _values(target) == (NAME, MERCHANT, AMOUNT_MINOR)
    _assert_a_second_refresh_changes_nothing(builder, target)


def test_a_mixed_bill_that_loses_another_members_charge_takes_its_name_anew():
    other, builder, joint, card = _world()
    target, rows = _bill(builder, card)
    _merge_shop_into(builder, card, target)
    row = _charge(other, joint, _days_ago(8), JOINT_MINOR, JOINT_NAME)
    add_recurring_members(builder, target.pk, [row.pk])
    for held in rows[:3]:
        remove_recurring_member(builder, target.pk, held.pk)
    assert _values(target)[:2] == (NAME, MERCHANT)

    mark_untracked_transfer(other, row.pk)
    refresh_recurring_series(builder)

    assert _values(target)[:2] == (SHOP_NAME, "synthetic second shop")
    _assert_a_second_refresh_changes_nothing(builder, target)


@pytest.mark.parametrize("loss", list(LOSSES))
def test_a_typed_name_stays_while_the_merchant_and_amount_follow_the_kept_charges(loss):
    other, builder, joint, card = _world()
    kept = _joint_rows(other, joint, "one")
    rows = [_charge(builder, card, _days_ago(ago)) for ago in (112, 82, 52, 22)]
    series = create_manual_series(builder, "Builder Fitness", "monthly", [row.pk for row in rows + kept])

    LOSSES[loss](builder, card, series, rows)
    refresh_recurring_series(builder)

    assert _values(series) == ("Builder Fitness", JOINT_MERCHANT, JOINT_MINOR)


@pytest.mark.parametrize("form", list(JOINT_DAYS_AGO))
def test_a_refresh_corrects_a_bill_that_lost_its_first_charges_earlier(form):
    other, builder, joint, card = _world()
    series, rows = _bill(builder, card, lambda: _joint_rows(other, joint, form))
    # As an earlier version left it: the charges are gone, their values are not.
    series.members.filter(transaction__in=rows).delete()
    _mark(builder, card, series, rows)

    refresh_recurring_series(builder)

    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)
    _assert_a_second_refresh_changes_nothing(builder, series)


def _correct(actor, row, *, on=None, description="Plain Words"):
    correct_transaction(actor, Transaction.objects.get(pk=row.pk), {
        "transaction_date": on or row.transaction_date,
        "description": description,
        "amount": Decimal(row.amount_minor) / 100,
    })


def _irregular_joint_rows(other, joint):
    return [_charge(other, joint, _days_ago(ago), JOINT_MINOR, JOINT_NAME) for ago in (400, 290, 205)]


@pytest.mark.parametrize("carrier", ["detected", "added_by_hand"])
@pytest.mark.parametrize("loss", ["remove_by_hand", "mark"])
def test_a_bill_is_renamed_when_the_last_charge_with_its_name_is_corrected_and_a_new_chain_matches(loss, carrier):
    other, builder, joint, card = _world()
    second = make_account(builder, name="Synthetic Builder Second")
    rows = [_charge(builder, card, _days_ago(ago)) for ago in (112, 82, 52)]
    if carrier == "detected":
        last = _charge(builder, second, _days_ago(22))
    refresh_recurring_series(builder)
    series = RecurringSeries.objects.get(person=builder, display_name=NAME)
    confirm_recurring_series(builder, series.pk)
    if carrier == "added_by_hand":
        last = _charge(builder, second, _days_ago(333))
        add_recurring_members(builder, series.pk, [last.pk])
    add_recurring_members(builder, series.pk, [row.pk for row in _irregular_joint_rows(other, joint)])
    LOSSES[loss](builder, card, series, rows)
    refresh_recurring_series(builder)
    # The last charge still carries the name.
    assert _values(series)[:2] == (NAME, MERCHANT)

    _correct(builder, last)
    share_account(builder, second.pk, Account.ShareMode.LENT)
    add_recurring_members(builder, series.pk, [row.pk for row in _joint_rows(other, joint, "chain")])
    refresh_recurring_series(builder)

    assert series.members.filter(transaction=last).exists() == (carrier == "added_by_hand")
    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)
    if carrier == "added_by_hand":
        # Otherwise the bill still holds it and is not shared.
        remove_recurring_member(builder, series.pk, last.pk)
    # The last charge itself, with its amount, leaves the shared pages.
    unshare_account(builder, second.pk)
    refresh_recurring_series(builder)
    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)
    _assert_joint_values_only(other)
    _assert_a_second_refresh_changes_nothing(builder, series)


def test_a_bill_is_renamed_when_charges_with_corrected_descriptions_leave_its_schedule():
    other, builder, joint, lent = _world("lent")
    series, rows = _bill(builder, lent, lambda: _joint_rows(other, joint, "chain"))
    for index, row in enumerate(rows):
        _correct(builder, row, on=_days_ago(2000 - 500 * index))

    refresh_recurring_series(builder)

    assert series.members.count() == 3
    assert _values(series) == (JOINT_NAME, JOINT_MERCHANT, JOINT_MINOR)
    unshare_account(builder, lent.pk)
    refresh_recurring_series(builder)
    _assert_joint_values_only(other)


SHOP_MERCHANT = "synthetic second shop"
# The other member's charge that a bill loses is its latest, 22 days ago.
CANCELLED_DAYS_AGO = 40


def _keep_cancelled(builder, series):
    cancelled = datetime.combine(_days_ago(CANCELLED_DAYS_AGO), datetime.min.time())
    RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=timezone.make_aware(cancelled))
    keep_cancelled_recurring_series(builder, series.pk)


# How a bill loses one charge of another member's account.
OTHERS_LOSSES = {
    "page": lambda other, builder, series, row: _post_remove(builder, series, row),
    "keep_cancelled": lambda other, builder, series, row: _keep_cancelled(builder, series),
    "mark": lambda other, builder, series, row: mark_untracked_transfer(other, row.pk),
    "archive": lambda other, builder, series, row: archive_account(other, row.account_id),
    "delete": lambda other, builder, series, row: delete_account(other, row.account_id),
    "unshare": lambda other, builder, series, row: unshare_account(other, row.account_id),
}
every_others_loss = pytest.mark.parametrize("loss", list(OTHERS_LOSSES))


def _lent_world():
    """The other member, the builder, an account the other member lends and the builder's own card."""
    other, builder, joint, card = _world()
    lent = make_account(
        other, name="Synthetic Other Lent", scope=Account.Scope.HOUSEHOLD, household=joint.household,
        share_mode=Account.ShareMode.LENT,
    )
    return other, builder, lent, card


def _hand_made_bill(builder, rows, *, name=NAME, merchant=MERCHANT):
    """A bill of exactly rows whose name and cadence count as taken from its charges, as on a merged bill."""
    bill = create_manual_series(builder, "Synthetic Bill", "monthly", [row.pk for row in rows])
    RecurringSeries.objects.filter(pk=bill.pk).update(
        name_typed=False, display_name=name, merchant_key=merchant, reasons=[]
    )
    return bill


def _lose_and_check(loss, other, builder, bill, lost, name, merchant):
    """The bill has the name right after the loss, or after the refresh that takes the charge off, and keeps it."""
    OTHERS_LOSSES[loss](other, builder, bill, lost)
    if loss in ("page", "keep_cancelled", "delete"):
        assert _values(bill)[:2] == (name, merchant)
    refresh_recurring_series(builder)
    assert not bill.members.filter(transaction=lost.pk).exists()
    assert _values(bill)[:2] == (name, merchant)
    _assert_a_second_refresh_changes_nothing(builder, bill)


@pytest.mark.parametrize("loss", ["page", "mark", "archive", "delete"])
def test_a_matching_chain_names_a_merged_bill_that_loses_a_joint_charge(loss):
    other, builder, joint, card = _world()
    first = _charge(other, joint, _days_ago(112))
    gym = [_charge(builder, card, _days_ago(ago)) for ago in (82, 52, 22)]
    refresh_recurring_series(builder)
    bill = RecurringSeries.objects.get(person=builder)
    confirm_recurring_series(builder, bill.pk)
    _merge_shop_into(builder, card, bill)
    refresh_recurring_series(builder)
    assert _values(bill) == (NAME, MERCHANT, AMOUNT_MINOR)

    if loss == "page":
        _post_remove(builder, bill, first)
    elif loss == "mark":
        mark_untracked_transfer(other, first.pk)
    elif loss == "archive":
        archive_account(other, joint.pk)
    else:
        delete_account(other, joint.pk)
    refresh_recurring_series(builder)

    # Three gym charges, 30 days apart, are still on the bill.
    assert bill.members.filter(transaction__in=gym).count() == 3
    assert _values(bill)[:2] == (NAME, MERCHANT)


@pytest.mark.parametrize(
    "shop_days",
    [(400, 290, 205), (230, 200, 170), (260, 230, 200, 170), (290, 260, 230, 200, 170)],
    ids=["no_shop_chain", "as_long", "longer", "much_longer"],
)
@every_others_loss
def test_a_chain_of_its_own_merchant_names_a_merged_bill_however_long_the_other_chain_is(loss, shop_days):
    other, builder, lent, card = _lent_world()
    gym = [_charge(builder, card, _days_ago(ago)) for ago in (112, 82, 52)]
    lost = _charge(other, lent, _days_ago(22))
    refresh_recurring_series(builder)
    bill = RecurringSeries.objects.get(person=builder)
    confirm_recurring_series(builder, bill.pk)
    shop = _merge_shop_into(builder, card, bill, days=shop_days)
    refresh_recurring_series(builder)
    assert _values(bill)[:2] == (NAME, MERCHANT)

    _lose_and_check(loss, other, builder, bill, lost, NAME, MERCHANT)

    assert bill.members.count() == len(gym) + len(shop)
    assert _stored(bill)["cadence"] == RecurringSeries.Cadence.MONTHLY


@every_others_loss
def test_two_charges_of_its_own_merchant_on_schedule_name_a_bill_without_a_longer_chain(loss):
    other, builder, lent, card = _lent_world()
    rows = [_charge(builder, card, _days_ago(ago)) for ago in (82, 52)]
    rows += [_charge(builder, card, _days_ago(ago), -4400, SHOP_NAME) for ago in (400, 290, 205)]
    lost = _charge(other, lent, _days_ago(22), JOINT_MINOR, JOINT_NAME)
    bill = _hand_made_bill(builder, [*rows, lost])

    _lose_and_check(loss, other, builder, bill, lost, NAME, MERCHANT)


@every_others_loss
def test_the_longest_chain_names_a_bill_that_keeps_no_charge_of_its_own_merchant(loss):
    other, builder, lent, card = _lent_world()
    # A third shop has the most charges, but they form no chain.
    rows = [_charge(builder, card, _days_ago(ago), -900, "Synthetic Third Shop") for ago in (700, 641, 590, 551, 505)]
    rows += [_charge(builder, card, _days_ago(ago), -4400, SHOP_NAME) for ago in (230, 200, 170, 140)]
    rows += [_charge(builder, card, _days_ago(ago), JOINT_MINOR, JOINT_NAME) for ago in (440, 410, 380)]
    lost = _charge(other, lent, _days_ago(22))
    bill = _hand_made_bill(builder, [*rows, lost])

    _lose_and_check(loss, other, builder, bill, lost, SHOP_NAME, SHOP_MERCHANT)


@every_others_loss
def test_the_most_common_merchant_names_a_bill_with_no_chain(loss):
    other, builder, lent, card = _lent_world()
    rows = [_charge(builder, card, _days_ago(ago)) for ago in (330, 71)]
    rows += [_charge(builder, card, _days_ago(ago), -4400, SHOP_NAME) for ago in (400, 290, 205)]
    lost = _charge(other, lent, _days_ago(22))
    bill = _hand_made_bill(builder, [*rows, lost])

    _lose_and_check(loss, other, builder, bill, lost, SHOP_NAME, SHOP_MERCHANT)


@pytest.mark.parametrize("dismissed", [False, True])
@every_others_loss
def test_the_longest_matching_chain_names_a_bill_next_to_a_dismissed_run(loss, dismissed):
    other, builder, lent, card = _lent_world()
    if dismissed:
        for ago in (262, 232, 202, 172):
            _charge(builder, card, _days_ago(ago))
        refresh_recurring_series(builder)
        dismiss_recurring_series(builder, RecurringSeries.objects.get(person=builder).pk)
    rows = [_charge(builder, card, _days_ago(ago)) for ago in (112, 82)]
    rows += [_charge(builder, card, _days_ago(ago), -4400, SHOP_NAME) for ago in (300, 270, 240)]
    lost = _charge(other, lent, _days_ago(5), JOINT_MINOR, JOINT_NAME)
    bill = _hand_made_bill(builder, [*rows, lost])

    # Two charges are only a possible chain; the shop's three are a full one.
    _lose_and_check(loss, other, builder, bill, lost, SHOP_NAME, SHOP_MERCHANT)
    assert bill.members.count() == 5


def test_the_longest_chain_gives_a_bill_its_spelling_next_to_a_dismissed_run():
    _other, builder, _joint, card = _world()
    for ago in (262, 232, 202, 172):
        _charge(builder, card, _days_ago(ago))
    refresh_recurring_series(builder)
    dismiss_recurring_series(builder, RecurringSeries.objects.get(person=builder).pk)
    # One merchant, spelled two ways at two prices: two charges after the dismissed run, and three.
    rows = [_charge(builder, card, _days_ago(ago)) for ago in (112, 82)]
    rows += [_charge(builder, card, _days_ago(ago), -9900, NAME.upper()) for ago in (75, 45, 15)]
    bill = _hand_made_bill(builder, rows)

    refresh_recurring_series(builder)

    assert bill.members.count() == 5
    assert _values(bill)[:2] == (NAME.upper(), MERCHANT)
    _assert_a_second_refresh_changes_nothing(builder, bill)


@every_others_loss
def test_the_chain_that_names_a_bill_gives_it_its_cadence(loss):
    other, builder, lent, card = _lent_world()
    rows = [_charge(builder, card, _days_ago(ago), -4400, SHOP_NAME) for ago in (92, 78, 64, 50)]
    lost = _charge(other, lent, _days_ago(22))
    bill = _hand_made_bill(builder, [*rows, lost])

    _lose_and_check(loss, other, builder, bill, lost, SHOP_NAME, SHOP_MERCHANT)

    assert _stored(bill)["cadence"] == RecurringSeries.Cadence.BIWEEKLY


@every_others_loss
def test_two_charges_never_change_a_bills_cadence(loss):
    other, builder, lent, card = _lent_world()
    rows = [_charge(builder, card, _days_ago(ago)) for ago in (59, 52)]
    lost = _charge(other, lent, _days_ago(22))
    bill = _hand_made_bill(builder, [*rows, lost])

    _lose_and_check(loss, other, builder, bill, lost, NAME, MERCHANT)

    assert _stored(bill)["cadence"] == RecurringSeries.Cadence.MONTHLY


@pytest.mark.parametrize("typed", [True, False], ids=["name_typed", "stored_before_the_name_record"])
@every_others_loss
def test_a_bill_made_by_hand_keeps_the_cadence_its_member_chose(loss, typed):
    other, builder, lent, card = _lent_world()
    rows = [_charge(builder, card, _days_ago(ago)) for ago in (112, 82, 52)]
    lost = _charge(other, lent, _days_ago(22))
    bill = create_manual_series(builder, NAME, "quarterly", [row.pk for row in [*rows, lost]])
    RecurringSeries.objects.filter(pk=bill.pk).update(name_typed=typed)

    _lose_and_check(loss, other, builder, bill, lost, NAME, MERCHANT)

    assert _stored(bill)["cadence"] == RecurringSeries.Cadence.QUARTERLY


@every_others_loss
def test_a_bill_is_named_only_from_the_charges_it_holds(loss):
    other, builder, lent, card = _lent_world()
    # Another bill holds the three earlier gym charges; one more is on this bill.
    earlier = [_charge(builder, card, _days_ago(ago)) for ago in (142, 112, 82)]
    _hand_made_bill(builder, earlier)
    rows = [_charge(builder, card, _days_ago(52))]
    rows += [_charge(builder, card, _days_ago(ago), -4400, SHOP_NAME) for ago in (400, 333)]
    lost = _charge(other, lent, _days_ago(22))
    bill = _hand_made_bill(builder, [*rows, lost])

    # One gym charge is no chain here, so the most common merchant names the bill.
    _lose_and_check(loss, other, builder, bill, lost, SHOP_NAME, SHOP_MERCHANT)


def _irregular_shop_and_gym(builder, account):
    """One gym charge and two of the shop, none of them on a schedule."""
    rows = [_charge(builder, account, _days_ago(ago), -4400, SHOP_NAME) for ago in (400, 333)]
    return [_charge(builder, account, _days_ago(71)), *rows]


def test_adding_a_charge_names_a_bill_anew_after_a_joint_charge_stopped_counting():
    other, builder, lent, card = _lent_world()
    kept = _irregular_shop_and_gym(builder, card)
    lost = _charge(other, lent, _days_ago(22))
    bill = _hand_made_bill(builder, [*kept, lost])
    added = _charge(builder, card, _days_ago(205), -4400, SHOP_NAME)
    mark_untracked_transfer(other, lost.pk)

    add_recurring_members(builder, bill.pk, [added.pk])

    assert set(bill.members.values_list("transaction_id", flat=True)) == {row.pk for row in [*kept, added]}
    assert _values(bill)[:2] == (SHOP_NAME, SHOP_MERCHANT)


def _gym_suggestion_with_charges_added_by_hand(charger, account, builder, card):
    """A suggestion of four gym charges on account, then given charges of the builder's card by hand."""
    gym = [_charge(charger, account, _days_ago(ago)) for ago in (112, 82, 52, 22)]
    refresh_recurring_series(builder)
    suggestion = RecurringSeries.objects.get(person=builder)
    kept = _irregular_shop_and_gym(builder, card)
    add_recurring_members(builder, suggestion.pk, [row.pk for row in kept])
    assert _values(suggestion)[:2] == (NAME, MERCHANT)
    return gym, kept, suggestion


def test_a_suggestion_is_named_anew_when_joint_charges_stop_counting():
    other, builder, lent, card = _lent_world()
    gym, kept, suggestion = _gym_suggestion_with_charges_added_by_hand(other, lent, builder, card)
    for row in gym:
        mark_untracked_transfer(other, row.pk)

    refresh_recurring_series(builder)

    assert set(suggestion.members.values_list("transaction_id", flat=True)) == {row.pk for row in kept}
    assert _values(suggestion)[:2] == (SHOP_NAME, SHOP_MERCHANT)


def test_a_suggestion_is_named_anew_when_an_own_account_is_deleted():
    _other, builder, _lent, card = _lent_world()
    second = make_account(builder, name="Synthetic Builder Second")
    _gym, kept, suggestion = _gym_suggestion_with_charges_added_by_hand(builder, second, builder, card)

    delete_account(builder, second.pk)

    assert set(suggestion.members.values_list("transaction_id", flat=True)) == {row.pk for row in kept}
    assert _values(suggestion)[:2] == (SHOP_NAME, SHOP_MERCHANT)


@pytest.mark.parametrize("holder", ["other", "builder"])
def test_a_bill_whose_charges_another_bill_holds_goes_unless_they_were_the_owners_own(holder):
    other, builder, lent, card = _lent_world()
    person, account = (other, lent) if holder == "other" else (builder, card)
    gym = [_charge(person, account, _days_ago(ago)) for ago in (112, 82, 52, 22)]
    refresh_recurring_series(builder)
    first = RecurringSeries.objects.get(person=builder)
    confirm_recurring_series(builder, first.pk)
    placeholder = _irregular_shop_and_gym(builder, card)
    second = _hand_made_bill(builder, placeholder, name=SHOP_NAME, merchant=SHOP_MERCHANT)
    # Two bills holding one charge: not made by any action, but such rows can be stored.
    second.members.all().delete()
    RecurringSeriesMember.objects.create(series=second, transaction=gym[0])

    refresh_recurring_series(builder)

    assert first.members.count() == 4
    if holder == "other":
        assert not RecurringSeries.objects.filter(pk=second.pk).exists()
    else:
        second.refresh_from_db()
        assert (second.is_active, second.members.count()) == (False, 0)
