"""The Recurring page asks when a bill's charges come at another cadence, and changes nothing before the answer (#1070, #1100).

All charges are synthetic.
"""

import re
from datetime import date, timedelta
from html import unescape

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.bills_calendar import calendar_inputs
from finance.csv_import.services import undo_import_batch
from finance.export import collect_export_tables
from finance.lifecycle_services import archive_account, delete_account, leave_household, unshare_account
from finance.models import Account, ImportBatch, RecurringSeries, Transaction
from finance.planning_services import cash_flow_with_projection, visible_projection_inputs
from finance.recurring_cadence import cadence_of_latest, set_recurring_cadence, shown_reasons
from finance.recurring_review import next_expected_date
from finance.recurring_services import (
    add_recurring_members,
    settle_series,
    cancel_recurring_series,
    confirm_recurring_series,
    create_manual_series,
    keep_cancelled_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
    undo_cancel_recurring_series,
)
from finance.savings_goal_plan import build_funding_plan
from finance.untracked_transfers import mark_untracked_transfer
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row
from tests.test_alerts import signed_in
from tests.test_recurring import make_account, make_household, make_person, make_transaction
from tests.test_recurring_household_refresh import Home
from tests.test_recurring_skipped_period import add_months

pytestmark = pytest.mark.django_db

GYM = "Synthetic Gym"
PRICE = -12_000


def months(start, count, step=1):
    return [add_months(start, step * index) for index in range(count)]


def days(start, count, step):
    return [start + timedelta(days=step * index) for index in range(count)]


def member(name="owner"):
    person = make_person(name)
    make_household(person)
    return person, make_account(person)


def charge(person, account, dates, *, amount_minor=PRICE, description=GYM):
    return [
        make_transaction(person, account, transaction_date=on, amount_minor=amount_minor, description=description)
        for on in dates
    ]


def confirmed(person, account, dates, **options):
    """A confirmed bill of the charges on `dates`."""
    charge(person, account, dates, **options)
    refresh_recurring_series(person)
    return confirm_recurring_series(person, RecurringSeries.objects.get(person=person).pk)


def arrive(person, account, dates, *, each, **options):
    """The charges on `dates` arrive one by one, each with a refresh, or all before one refresh."""
    for batch in [[on] for on in dates] if each else [dates]:
        charge(person, account, batch, **options)
        refresh_recurring_series(person)


def active(person):
    return list(
        RecurringSeries.objects.filter(person=person, is_active=True)
        .exclude(status=RecurringSeries.Status.DISMISSED)
        .order_by("pk")
    )


def page(person):
    response = signed_in(person).get(reverse("recurring-review"))
    assert response.status_code == 200
    return " ".join(unescape(response.content.decode()).split())


def shown_offer(person):
    """What the offer's form on the page carries."""
    found = re.search(r'name="offered" value="([^"]+)"', page(person))
    return found[1] if found else ""


def answer(person, series, cadence, offered=None):
    """Press the offer's button for this cadence; `offered` is what an older page carried."""
    return signed_in(person).post(
        reverse("recurring-review"),
        {
            "series_id": series.pk, "action": "set_cadence", "cadence": cadence,
            "offered": shown_offer(person) if offered is None else offered,
        },
        follow=True,
    )


in_both_orders = pytest.mark.parametrize("each", [True, False], ids=["refresh per charge", "one refresh"])

# The dates at the old cadence, those at the new one after them, and the two cadences.
CHANGES = {
    "monthly to biweekly": (months(date(2026, 1, 5), 3), days(date(2026, 3, 5), 11, 14)[1:], "monthly", "biweekly"),
    "two years monthly to biweekly": (
        months(date(2024, 3, 5), 25), days(date(2026, 3, 5), 11, 14)[1:], "monthly", "biweekly",
    ),
    "monthly to weekly": (months(date(2025, 1, 5), 13), days(date(2026, 1, 5), 8, 7)[1:], "monthly", "weekly"),
    "biweekly to weekly": (days(date(2025, 9, 1), 8, 14), days(date(2025, 12, 8), 8, 7)[1:], "biweekly", "weekly"),
    "weekly to biweekly": (days(date(2025, 9, 1), 12, 7), days(date(2025, 11, 17), 9, 14)[1:], "weekly", "biweekly"),
    "monthly to quarterly": (months(date(2024, 1, 5), 12), months(date(2024, 12, 5), 5, 3)[1:], "monthly", "quarterly"),
    "quarterly to monthly": (months(date(2024, 1, 5), 6, 3), months(date(2025, 4, 5), 7)[1:], "quarterly", "monthly"),
}
EVERY = {
    "weekly": "every week", "biweekly": "every two weeks", "monthly": "every month", "quarterly": "every three months",
}
ASKS = "Count this bill every"
PER_YEAR = {"weekly": 52, "biweekly": 26, "monthly": 12, "quarterly": 4}


@in_both_orders
@pytest.mark.parametrize("change", CHANGES)
def test_the_page_asks_and_a_yes_makes_it_one_bill_at_the_new_cadence(change, each):
    old, new, was, now = CHANGES[change]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new, each=each)
    bill.refresh_from_db()
    assert bill.cadence == was  # Nothing switches before the click.
    assert f"Count {EVERY[now]}</button>" in page(person)

    assert answer(person, bill, now).status_code == 200

    (series,) = active(person)
    assert (series.pk, series.cadence, series.members.count()) == (bill.pk, now, len(old) + len(new))
    assert series.annual_minor == 12_000 * PER_YEAR[now]
    assert ASKS not in page(person)


def test_until_the_answer_the_page_says_that_the_charges_no_longer_fit():
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    person, account = member()
    confirmed(person, account, old)
    arrive(person, account, new, each=True)
    shown = page(person)
    assert "occurrences at a monthly interval" not in shown
    assert "13 charges, the latest not at a monthly interval" in shown


def test_a_person_who_says_no_is_not_asked_again_for_the_same_charges():
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new, each=False)
    assert "Keep monthly" in page(person)

    assert answer(person, bill, "monthly").status_code == 200

    assert ASKS not in page(person)
    arrive(person, account, [new[-1] + timedelta(days=14)], each=True)
    assert ASKS not in page(person)
    bill.refresh_from_db()
    assert bill.cadence == "monthly"


def test_a_monthly_bill_left_with_quarterly_charges_does_not_go_on_as_monthly_without_a_word():
    """Three quarterly bills a month apart were read as one monthly bill; the member takes the other two off (#1100)."""
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 12))
    client = signed_in(person)
    for row in list(bill.members.select_related("transaction")):
        if row.transaction.transaction_date.month % 3 != 1:
            client.post(
                reverse("recurring-review"),
                {"series_id": bill.pk, "action": "remove", "transaction_id": row.transaction_id},
            )
    bill.refresh_from_db()
    assert (bill.cadence, bill.members.count()) == ("monthly", 4)
    shown = page(person)
    assert "occurrences at a monthly interval" not in shown
    assert "Count every three months</button>" in shown

    answer(person, bill, "quarterly")

    bill.refresh_from_db()
    assert (bill.cadence, bill.annual_minor) == ("quarterly", 48_000)


# When it asks, and when it doesn't -------------------------------------------


def dates_ask(dates, current):
    return cadence_of_latest(sorted(dates), current)[0]


@pytest.mark.parametrize("start", days(date(2026, 1, 1), 40, 9))
def test_two_days_of_the_month_are_never_asked_about_as_every_two_weeks(start):
    """24 charges a year, not 26; a cadence for them is a job of its own (#1079, find 16)."""
    first = months(start.replace(day=1), 12)
    for days_apart in (13, 14, 15):
        both = sorted([*first, *(on + timedelta(days=days_apart) for on in first)])
        assert [dates_ask(both[:upto], "monthly") for upto in range(2, len(both) + 1)] == [None] * (len(both) - 1)


def test_every_four_weeks_is_not_every_month_and_a_month_end_bill_is():
    assert dates_ask(days(date(2026, 1, 5), 4, 28), "weekly") is None
    month_ends = [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 5, 1)]
    assert dates_ask(month_ends, "quarterly") == "monthly"


@in_both_orders
@pytest.mark.parametrize(
    "beside",
    [months(date(2026, 1, 19), 7), days(date(2026, 1, 13), 25, 7), months(date(2026, 1, 5), 7)],
    ids=["a second monthly one", "a weekly one", "one on the same days"],
)
def test_a_bill_that_goes_on_beside_another_one_is_not_asked_about(beside, each):
    person, account = member()
    old = months(date(2025, 7, 5), 6)
    confirmed(person, account, old)
    arrive(person, account, sorted([*months(date(2026, 1, 5), 7), *beside]), each=each)
    assert ASKS not in page(person)


def test_a_weekly_bill_beside_a_monthly_one_is_never_asked_about():
    """Between two monthly charges there are four weekly ones, which look like a change until the next monthly one."""
    person, account = member()
    confirmed(person, account, months(date(2025, 7, 5), 6))
    for on in sorted([*months(date(2026, 1, 5), 4), *days(date(2026, 1, 13), 12, 7)]):
        charge(person, account, [on])
        assert ASKS not in page(person)


def test_a_second_bill_that_starts_two_weeks_after_a_quarterly_charge_is_never_asked_about():
    """That charge, with the first of the second bill, looks like every two weeks."""
    person, account = member()
    confirmed(person, account, months(date(2025, 1, 5), 5, 3))
    for on in sorted([date(2026, 4, 5), *days(date(2026, 1, 19), 9, 14)]):
        charge(person, account, [on])
        assert ASKS not in page(person)


def test_two_biweekly_bills_a_week_apart_are_asked_about_and_a_no_leaves_them_as_they_are():
    """They leave the same charges as one weekly bill, so only the member can tell."""
    person, account = member()
    bill = confirmed(person, account, days(date(2026, 1, 5), 6, 14))
    arrive(person, account, days(date(2026, 3, 16), 9, 7)[1:], each=True)
    was = [(row.cadence, row.status, row.members.count()) for row in active(person)]
    assert "Count every week</button>" in page(person)
    answer(person, bill, "biweekly")
    assert ASKS not in page(person)
    assert [(row.cadence, row.status, row.members.count()) for row in active(person)] == was


def test_a_second_confirmed_bill_keeps_its_charges_out_of_the_offer():
    person, account = member()
    confirmed(person, account, days(date(2026, 1, 5), 6, 14))
    arrive(person, account, days(date(2026, 3, 16), 9, 7)[1:], each=True)
    second = RecurringSeries.objects.get(person=person, status=RecurringSeries.Status.SUGGESTED)
    confirm_recurring_series(person, second.pk)
    assert ASKS not in page(person)


def test_charges_that_begin_long_after_the_bill_ended_are_not_asked_about():
    person, account = member()
    confirmed(person, account, months(date(2024, 1, 5), 6))
    arrive(person, account, days(date(2026, 1, 5), 6, 14), each=True)
    assert ASKS not in page(person)


# Older pages, double taps, and after a no ------------------------------------


def asked(*, change="monthly to biweekly"):
    old, new, _was, _now = CHANGES[change]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new, each=True)
    return person, account, bill, new[-1]


def stored(bill):
    bill.refresh_from_db()
    return bill.cadence, bill.cadence_answered_on, bill.members.count()


@pytest.mark.parametrize("cadence", ["biweekly", "monthly"], ids=["yes", "no"])
def test_an_answer_from_an_older_page_changes_nothing_and_shows_the_present_offer(cadence):
    person, account, bill, last = asked()
    offered, was = shown_offer(person), stored(bill)
    charge(person, account, [last + timedelta(days=14)])

    shown = " ".join(unescape(answer(person, bill, cadence, offered).content.decode()).split())

    assert "Nothing was changed, because the bill has changed since this page was opened." in shown
    assert "The last 12 charges came every two weeks." in shown
    assert stored(bill)[:2] == was[:2] == ("monthly", None)


@pytest.mark.parametrize("cadence", ["biweekly", "monthly"], ids=["yes", "no"])
def test_a_double_tap_is_one_answer(cadence):
    person, _account, bill, last = asked()
    offered = shown_offer(person)
    answer(person, bill, cadence, offered)
    once = stored(bill)
    assert once[:2] == (cadence, last)
    assert "Nothing was changed" not in answer(person, bill, cadence, offered).content.decode()
    assert stored(bill) == once


def test_a_no_after_a_yes_from_an_older_page_does_not_undo_it():
    person, _account, bill, _last = asked()
    offered = shown_offer(person)
    answer(person, bill, "biweekly", offered)
    assert "Nothing was changed" in answer(person, bill, "monthly", offered).content.decode()
    assert stored(bill)[0] == "biweekly"


def test_after_a_no_the_row_stays_quiet_until_enough_new_charges_came():
    person, account, bill, last = asked()
    answer(person, bill, "monthly")
    seen = []
    for on in days(last, 9, 14)[1:]:
        shown = page(person)
        seen.append(ASKS in shown)
        assert "The latest charges don’t come" not in shown
        assert "3 occurrences at a monthly interval" in shown  # The bill has only its own charges now.
        charge(person, account, [on])
    # Asked again only once the charges after the answer show it by themselves.
    assert seen == [False] * 5 + [True] * 3 or seen == [False] * 6 + [True] * 2


def test_too_few_charges_for_an_offer_are_said_in_the_row():
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 6))
    keep = {date(2025, 1, 5), date(2025, 4, 5)}
    for row in list(bill.members.select_related("transaction")):
        if row.transaction.transaction_date not in keep:
            remove_recurring_member(person, bill.pk, row.transaction_id)
    shown = page(person)
    assert ASKS not in shown
    assert "The latest charges don’t come every month. You can change the cadence in the menu." in shown


# What the answer changes -----------------------------------------------------


def amounts(text):
    return re.findall(r"\$([\d,]+\.\d\d)", re.sub(r"<[^>]+>", "", text))


@pytest.mark.parametrize("change", CHANGES)
def test_the_offer_names_the_totals_that_the_page_shows_after_a_yes(change):
    person, _account, bill, _last = asked(change=change)

    def monthly_total(shown):
        return amounts(shown[shown.index("Confirmed monthly total") :])[0]

    shown = page(person)
    offer = shown[shown.index("data-cadence-offer") :]
    after, before = amounts(offer[: offer.index("<form")])
    assert before == monthly_total(shown)
    answer(person, bill, CHANGES[change][3])
    assert after == monthly_total(page(person))


def test_a_yes_moves_the_next_date_the_forecast_and_the_calendar():
    person, _account, bill, last = asked()
    today = last + timedelta(days=1)

    def seen():
        bill.refresh_from_db()
        (item,) = visible_projection_inputs(person, today=today)
        return next_expected_date(bill), item.cadence, item.start, item.amount_minor

    assert seen() == (date(2026, 8, 23), "monthly", date(2026, 8, 23), 12_000)
    answer(person, bill, "biweekly")
    due = last + timedelta(days=14)
    assert seen() == (due, "biweekly", due, 12_000)


@pytest.mark.parametrize("change", CHANGES)
def test_a_yes_holds_and_new_charges_join(change):
    old, new, _was, now = CHANGES[change]
    person, account, bill, last = asked(change=change)
    answer(person, bill, now)
    step = {"weekly": 7, "biweekly": 14}.get(now)
    later = days(last, 7, step)[1:] if step else months(last, 7, 3 if now == "quarterly" else 1)[1:]
    for on in later:
        charge(person, account, [on])
        assert ASKS not in page(person)
    (series,) = active(person)
    assert (series.pk, series.cadence, series.members.count()) == (bill.pk, now, len(old) + len(new) + 6)
    assert "occurrences at a" not in " ".join(shown_reasons(series))


FORM_SAYS = (
    "The latest charges can leave the bill and become a suggestion when they do not come at the cadence you choose."
    " Charges that you added stay. To take one out, use Remove from series next to it."
)
KEEP_SAYS = "If you keep it, the later charges become a suggestion beside the bill."


def test_the_member_sets_a_cadence_by_hand_and_back_and_the_charges_stay():
    person, _account, bill, last = asked(change="two years monthly to biweekly")
    form = signed_in(person).get(reverse("recurring-review"), {"cadence_series": bill.pk}).content.decode()
    assert "Biweekly (every two weeks)" in form
    held = 25 + 10
    assert re.search(re.escape(FORM_SAYS) + r" If you choose every two weeks, \d+ more charges join it\.", " ".join(form.split()))

    answer(person, bill, "biweekly")
    assert stored(bill) == ("biweekly", last, held)
    answer(person, bill, "monthly")
    assert stored(bill) == ("monthly", last, held)
    answer(person, bill, "quarterly")
    refresh_recurring_series(person)
    assert stored(bill) == ("quarterly", last, held)


def test_a_cadence_the_member_chose_survives_when_the_name_is_taken_anew():
    """A bill that loses another member's charges takes its name from the rest, but keeps the chosen cadence."""
    person, account = member()
    bill = confirmed(person, account, months(date(2026, 1, 5), 6))
    answer(person, bill, "quarterly")
    bill.refresh_from_db()
    settle_series(bill, anew=True)
    assert stored(bill)[0] == "quarterly"


@pytest.mark.parametrize("made", ["merged", "by hand"])
def test_a_merged_bill_and_one_made_by_hand_keep_their_cadence_until_a_click(made):
    person, account = member()
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    rows = charge(person, account, old)
    if made == "by hand":
        bill = create_manual_series(person, "My gym", "monthly", [row.pk for row in rows])
    else:
        charge(person, account, months(date(2025, 10, 20), 3), description="Synthetic Fitness Club")
        refresh_recurring_series(person)
        bill = RecurringSeries.objects.get(display_name=GYM)
        confirm_recurring_series(person, bill.pk)
        merge_recurring_series(person, RecurringSeries.objects.exclude(pk=bill.pk).get().pk, bill.pk)
    arrive(person, account, new, each=True)
    assert stored(bill)[:2] == ("monthly", None)
    answer(person, bill, "biweekly")
    assert stored(bill)[0] == "biweekly"


@pytest.mark.parametrize("cadence", ["every two weeks", "", "one_time"])
def test_an_unknown_cadence_is_refused(cadence):
    person, _account, bill, _last = asked()
    assert answer(person, bill, cadence).status_code == 404


def test_a_cancelled_or_suggested_bill_has_no_offer_and_takes_no_cadence():
    person, account, bill, last = asked()
    cancel_recurring_series(person, bill.pk)
    shown = page(person)
    assert ASKS not in shown and "cadence_series=" not in shown
    assert answer(person, bill, "biweekly", "").status_code == 404
    charge(person, account, days(last, 4, 14), description="Synthetic Pool")
    assert ASKS not in page(person)
    pool = RecurringSeries.objects.get(display_name="Synthetic Pool")
    assert answer(person, pool, "monthly", "").status_code == 404


# Two members -----------------------------------------------------------------


def shared_bill(*, partner_confirms=True):
    """A monthly bill on a joint card that both members confirmed, and that has gone biweekly."""
    old, new, _was, _now = CHANGES["two years monthly to biweekly"]
    owner, partner = make_person("owner"), make_person("partner")
    household = make_household(owner, partner)
    card = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    charge(owner, card, old)
    for person in (owner, partner) if partner_confirms else (owner,):
        refresh_recurring_series(person)
        confirm_recurring_series(person, RecurringSeries.objects.get(person=person).pk)
    charge(owner, card, new)
    copies = [RecurringSeries.objects.filter(person=person, status="confirmed").first() for person in (owner, partner)]
    return owner, partner, card, copies


by_either = pytest.mark.parametrize("by", [0, 1], ids=["owner", "partner"])


@by_either
def test_a_yes_changes_every_copy_of_a_household_bill(by):
    owner, partner, _card, copies = shared_bill()
    people = (owner, partner)
    for person in people:
        assert ASKS in page(person)
    answer(people[by], copies[by], "biweekly")
    assert stored(copies[0]) == stored(copies[1]) == ("biweekly", date(2026, 7, 23), 35)
    for person, copy in zip(people, copies, strict=True):
        assert ASKS not in page(person)
        assert [row.pk for row in active(person)] == [copy.pk]
        assert stored(copy) == ("biweekly", date(2026, 7, 23), 35)


@by_either
def test_a_no_is_only_that_members(by):
    owner, partner, _card, copies = shared_bill()
    people = (owner, partner)
    answer(people[by], copies[by], "monthly")
    assert ASKS not in page(people[by])
    assert ASKS in page(people[1 - by])
    answer(people[1 - by], copies[1 - by], "biweekly")
    assert stored(copies[0]) == stored(copies[1])


def test_an_answer_after_the_other_member_answered_changes_nothing():
    owner, partner, _card, copies = shared_bill()
    offered = shown_offer(partner)
    answer(owner, copies[0], "biweekly")
    assert "Nothing was changed" in answer(partner, copies[1], "monthly", offered).content.decode()
    assert stored(copies[1])[0] == "biweekly"


def test_a_member_who_sees_only_the_other_members_row_is_not_asked():
    owner, partner, _card, copies = shared_bill(partner_confirms=False)
    offered = shown_offer(owner)
    shown = page(partner)
    assert GYM in shown and ASKS not in shown
    assert answer(partner, copies[0], "biweekly", offered).status_code == 404
    assert stored(copies[0])[0] == "monthly"


def test_a_private_card_neither_shows_in_a_shared_bill_nor_joins_it():
    owner, partner, _card, copies = shared_bill()
    private = make_account(owner, name="Synthetic Private Card")
    before = {person: shown_offer(person) for person in (owner, partner)}
    charge(owner, private, days(date(2026, 3, 12), 8, 14))
    assert {person: shown_offer(person) for person in (owner, partner)} == before
    answer(owner, copies[0], "biweekly")
    for copy in copies:
        assert not copy.members.filter(transaction__account=private).exists()


def test_the_other_members_second_bill_stays_out_of_the_offer():
    """Only the partner confirmed the second membership; its charges are not the first one's."""
    owner, partner = make_person("owner"), make_person("partner")
    household = make_household(owner, partner)
    card = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    bill = confirmed(owner, card, days(date(2026, 1, 5), 6, 14))
    charge(owner, card, days(date(2026, 3, 16), 9, 7)[1:])
    assert ASKS in page(owner)
    refresh_recurring_series(partner)
    rows = {
        row.pk: set(row.members.values_list("transaction_id", flat=True))
        for row in RecurringSeries.objects.filter(person=partner)
    }
    mine = set(bill.members.values_list("transaction_id", flat=True))
    (second,) = [pk for pk, held in rows.items() if not held & mine]
    confirm_recurring_series(partner, second)
    assert ASKS not in page(owner)


@pytest.mark.parametrize("cadence", ["biweekly", "monthly"], ids=["yes", "no"])
def test_an_answer_holds_when_a_sync_replaces_every_charge(cadence):
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    rows = [Row(on, PRICE, GYM, "", "") for on in [*old, *new]]
    home = Home(rows[: len(old)])
    ledger.import_rows(home.people[0], home.card, APPLE_CARD, rows)
    for person in home.people:
        refresh_recurring_series(person)
    bill = home.bill(0, GYM)
    answer(home.people[0], bill, cadence)
    held = stored(bill)
    assert held[0] == cadence

    connection_rows = [row for row in rows if row.day >= date(2026, 1, 1)]
    ledger.sync(home.people[0], home.connection, [(f"s{index}", row) for index, row in enumerate(connection_rows)])

    rows = active(home.people[0])
    assert rows[0].pk == bill.pk
    synced = rows[-1].members.filter(transaction__import_batch__source=ImportBatch.Source.SIMPLEFIN).count()
    assert synced > 0
    assert stored(bill) == held
    assert ASKS not in page(home.people[0])
    # After a no the charges every two weeks are a suggestion beside the bill.
    assert [(row.cadence, row.members.count()) for row in rows[1:]] == ([] if cadence == "biweekly" else [("biweekly", 10)])


@in_both_orders
@pytest.mark.parametrize("chosen", ["weekly", "biweekly", "quarterly", "annual"])
def test_a_cadence_set_by_hand_holds_through_later_refreshes(chosen, each):
    """The charges say monthly all along; the member's word stands, and no second bill appears beside it."""
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 8))
    answer(person, bill, chosen, "")
    assert stored(bill) == (chosen, date(2025, 8, 5), 8)
    refresh_recurring_series(person)
    assert stored(bill) == (chosen, date(2025, 8, 5), 8)
    arrive(person, account, months(date(2025, 8, 5), 4)[1:], each=each)
    assert [row.pk for row in active(person)] == [bill.pk]
    assert stored(bill) == (chosen, date(2025, 8, 5), 11)


def test_three_quarterly_bills_read_as_one_monthly_one_can_be_put_right():
    """The way that docs/requirements.md describes (#1100)."""
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 12))
    assert bill.cadence == "monthly"
    others = [[], []]
    for row in bill.members.select_related("transaction").order_by("transaction__transaction_date"):
        which = (row.transaction.transaction_date.month - 1) % 3
        if which:
            others[which - 1].append(row.transaction_id)
            remove_recurring_member(person, bill.pk, row.transaction_id)
    answer(person, bill, "quarterly")
    for name, ids in zip(("Second", "Third"), others, strict=True):
        create_manual_series(person, name, "quarterly", ids)
    refresh_recurring_series(person)
    assert sorted((row.cadence, row.members.count()) for row in active(person)) == [("quarterly", 4)] * 3
    assert "$120.00" in page(person)[page(person).index("Confirmed monthly total") :][:900]


def test_the_export_carries_when_the_cadence_was_answered():
    person, _account, bill, last = asked()
    assert collect_export_tables(person)["recurring_series"][0]["cadence_answered_on"] is None
    answer(person, bill, "biweekly")
    row = next(row for row in collect_export_tables(person)["recurring_series"] if row["id"] == bill.pk)
    assert (row["cadence"], row["cadence_answered_on"], row["cadence_chosen_on"]) == ("biweekly", last, last)


def test_the_export_tells_a_kept_cadence_from_a_chosen_one():
    person, _account, bill, last = asked()
    answer(person, bill, "monthly")
    row = next(row for row in collect_export_tables(person)["recurring_series"] if row["id"] == bill.pk)
    assert (row["cadence"], row["cadence_answered_on"], row["cadence_chosen_on"]) == ("monthly", last, None)
    # The question that the no was about: ten charges, the first of them on March 5. They went beside the bill.
    said = row["cadence_declined"]["biweekly"]
    assert (said["since"], row["cadence_misfit_from"]) == ("2026-03-05", date(2026, 3, 5))
    assert (len(said["beside"]), said["beside"][-1], said["own_dates_stay"]) == (10, last.isoformat(), False)


@pytest.mark.parametrize("way", ["the offer", "by hand"])
def test_plan_cash_flow_calendar_and_savings_goals_show_the_new_cadence_at_once(way):
    """A bill read as monthly that only has its quarterly charges left (#1100)."""
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 13))
    for row in list(bill.members.select_related("transaction")):
        if row.transaction.transaction_date.month % 3 != 1:
            remove_recurring_member(person, bill.pk, row.transaction_id)
    today = date(2026, 1, 20)

    def seen():
        flow = cash_flow_with_projection(
            person, date_from=date(2025, 1, 1), date_to=today, grouping="month", today=today, horizon=12
        )
        (due,) = calendar_inputs(person, today=today)
        (planned,) = visible_projection_inputs(person, today=today)
        savings = build_funding_plan(person, today=today, horizon=12)
        return {
            "plan": (planned.cadence, planned.start, planned.amount_minor),
            "calendar": (due.cadence, due.start, due.amount_minor),
            "cash flow": [month.start.month for month in flow.projected_periods if month.spending_minor],
            "savings goals": [month.start.month for month in savings.months if month.surplus_minor],
        }

    every_month = [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 1]
    was = seen()
    assert (was["cash flow"], was["savings goals"]) == (every_month, every_month)

    if way == "the offer":
        answer(person, bill, "quarterly")
    else:
        set_recurring_cadence(person, bill.pk, "quarterly", offered=shown_offer(person))

    due = ("quarterly", date(2026, 4, 5), 12_000)
    assert seen() == {"plan": due, "calendar": due, "cash flow": [4, 7, 10, 1], "savings goals": [4, 7, 10, 1]}


@pytest.mark.parametrize("again", [False, True], ids=["taken out", "one put back by hand"])
def test_a_charge_put_back_by_hand_does_not_silence_the_offer(again):
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 10))
    newest = bill.members.order_by("-transaction__transaction_date").first().transaction_id
    remove_recurring_member(person, bill.pk, newest)
    if again:
        add_recurring_members(person, bill.pk, [newest])
    for row in list(bill.members.select_related("transaction")):
        if row.transaction.transaction_date.month % 3 != 1:
            remove_recurring_member(person, bill.pk, row.transaction_id)
    assert "Count every three months</button>" in page(person)


@pytest.mark.parametrize("first", [0, 1], ids=["owner's first", "partner's first"])
def test_a_copy_confirmed_after_a_yes_does_not_bring_the_old_cadence_back(first):
    """The partner's suggestion is older than the owner's bill in one case, and then its copy leads the bill."""
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    owner, partner = make_person("owner"), make_person("partner")
    household = make_household(owner, partner)
    card = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    charge(owner, card, old)
    for person in (owner, partner) if first == 0 else (partner, owner):
        refresh_recurring_series(person)
    bill = RecurringSeries.objects.get(person=owner)
    confirm_recurring_series(owner, bill.pk)
    charge(owner, card, new)
    answer(owner, bill, "biweekly")
    refresh_recurring_series(partner)
    copy = RecurringSeries.objects.filter(person=partner, status=RecurringSeries.Status.SUGGESTED).first()

    confirm_recurring_series(partner, copy.pk)

    copy.refresh_from_db()
    assert copy.cadence == "biweekly"
    for person in (owner, partner):
        shown = page(person)
        assert amounts(shown[shown.index("Confirmed monthly total") :])[0] == "260.00"


@in_both_orders
def test_a_second_bill_that_starts_after_a_yes_stays_its_own(each):
    person, account, bill, last = asked()
    answer(person, bill, "biweekly")
    second = months(last + timedelta(days=5), 5)
    going_on = [on for on in days(last, 12, 14)[1:] if on <= second[-1]]
    for on in sorted([*second, *going_on]) if each else [None]:
        charge(person, account, [on] if each else sorted([*second, *going_on]))
        refresh_recurring_series(person)
    # A charge of one can still be in the other, as for any two bills of one merchant at the same price.
    found = [(row.pk == bill.pk, row.status, row.cadence) for row in active(person)]
    assert found == [(True, "confirmed", "biweekly"), (False, "suggested", "monthly")]


@pytest.mark.parametrize("start", ["a yes", "Keep", "made by hand"])
def test_taking_charges_out_after_an_answer_brings_the_question_back(start):
    """The charges that are left are not the ones the member answered for (#1100)."""
    person, account = member()
    three = months(date(2025, 1, 5), 12)
    if start == "a yes":
        bill = confirmed(person, account, months(date(2024, 1, 5), 4, 3))
        arrive(person, account, three, each=True)
        answer(person, bill, "monthly")
    elif start == "Keep":
        bill = confirmed(person, account, three)
        set_recurring_cadence(person, bill.pk, "monthly")
    else:
        bill = create_manual_series(person, "My gym", "monthly", [row.pk for row in charge(person, account, three)])
    assert ASKS not in page(person)
    assert stored(bill)[0] == "monthly"

    for row in list(bill.members.select_related("transaction")):
        if row.transaction.transaction_date.month % 3 != 1:
            remove_recurring_member(person, bill.pk, row.transaction_id)

    assert "Count every three months</button>" in page(person)
    answer(person, bill, "monthly")
    shown = page(person)
    assert ASKS not in shown and "The latest charges don’t come" not in shown


def test_taking_a_charge_out_keeps_a_chosen_cadence_that_still_fits():
    person, _account, bill, last = asked()
    answer(person, bill, "biweekly")
    remove_recurring_member(person, bill.pk, bill.members.order_by("transaction__transaction_date").first().transaction_id)
    assert stored(bill)[:2] == ("biweekly", last)
    assert ASKS not in page(person)


@pytest.mark.parametrize("replaced", ["all", "some"])
@pytest.mark.parametrize("first", [0, 1], ids=["owner's first", "partner's first"])
def test_a_copy_confirmed_later_keeps_the_chosen_cadence_through_a_sync(first, replaced):
    rows = [Row(on, PRICE, GYM, "", "") for on in months(date(2026, 3, 5), 9)]
    people = [ledger.make_member("owner"), ledger.make_member("partner")]
    owner, partner = people
    card = ledger.make_account(owner, "credit_card", household=ledger.make_household(*people))
    connection = ledger.link_simplefin(owner, card, date(2026, 3, 1) if replaced == "all" else date(2026, 7, 1))
    ledger.import_rows(owner, card, APPLE_CARD, rows)
    for person in people if first == 0 else people[::-1]:
        refresh_recurring_series(person)
    bills = [RecurringSeries.objects.get(person=person) for person in people]
    confirm_recurring_series(owner, bills[0].pk)
    set_recurring_cadence(owner, bills[0].pk, "quarterly")
    confirm_recurring_series(partner, bills[1].pk)

    def seen():
        shown = [page(person) for person in people]
        return [bill.cadence for bill in active(owner) + active(partner)], [
            amounts(text[text.index("Confirmed monthly total") :])[0] for text in shown
        ]

    was = seen()
    assert was[0] == ["quarterly", "quarterly"]
    ledger.sync(owner, connection, [(f"s{index}", row) for index, row in enumerate(rows)])
    assert Transaction.objects.filter(import_batch__source=ImportBatch.Source.SIMPLEFIN, status="active").exists()
    assert seen() == was


@pytest.mark.parametrize("cadence", ["weekly", "biweekly", "quarterly", "annual"])
def test_a_cadence_set_by_hand_holds_when_a_sync_replaces_every_charge(cadence):
    """The charges say monthly, so nothing but the member's word keeps the bill as it is."""
    rows = [Row(on, PRICE, GYM, "", "") for on in months(date(2026, 1, 5), 9)]
    person = ledger.make_member("owner")
    card = ledger.make_account(person, "credit_card")
    connection = ledger.link_simplefin(person, card, date(2026, 1, 1))
    ledger.import_rows(person, card, APPLE_CARD, rows)
    refresh_recurring_series(person)
    bill = RecurringSeries.objects.get(person=person)
    confirm_recurring_series(person, bill.pk)
    set_recurring_cadence(person, bill.pk, cadence)
    held = stored(bill)

    ledger.sync(person, connection, [(f"s{index}", row) for index, row in enumerate(rows)])

    assert stored(bill) == held == (cadence, date(2026, 9, 5), 9)
    assert not bill.members.exclude(transaction__import_batch__source=ImportBatch.Source.SIMPLEFIN).exists()
    assert [row.pk for row in active(person)] == [bill.pk]


# One member's bill that covers several of another's ---------------------------


def total(person):
    shown = page(person)
    return amounts(shown[shown.index("Confirmed monthly total") :])[0]


def joint_card():
    owner, partner = make_person("owner"), make_person("partner")
    household = make_household(owner, partner)
    return owner, partner, make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)


def confirm_all(person):
    refresh_recurring_series(person)
    for series in RecurringSeries.objects.filter(person=person, status=RecurringSeries.Status.SUGGESTED):
        confirm_recurring_series(person, series.pk)
    return list(RecurringSeries.objects.filter(person=person, status=RecurringSeries.Status.CONFIRMED).order_by("pk"))


def two_biweekly_bills_that_the_partner_has_as_one():
    owner, partner, card = joint_card()
    confirmed(owner, card, days(date(2026, 1, 5), 6, 14))
    for on in days(date(2026, 3, 16), 13, 7)[1:]:
        charge(owner, card, [on])
        confirm_all(owner)
    mine, theirs = confirm_all(owner), confirm_all(partner)[0]
    assert [bill.cadence for bill in (*mine, theirs)] == ["biweekly", "biweekly", "weekly"]
    return owner, partner, mine, theirs


def split_in_three(person, bill, *, create=True):
    """What docs/requirements.md says about three quarterly bills found as one, up to the answer."""
    others = [[], []]
    for row in bill.members.select_related("transaction").order_by("transaction__transaction_date"):
        which = (row.transaction.transaction_date.month - 1) % 3
        if which:
            others[which - 1].append(row.transaction_id)
            remove_recurring_member(person, bill.pk, row.transaction_id)
    if ASKS in page(person):
        answer(person, bill, "quarterly")
    if create:
        for name, ids in zip(("Second", "Third"), others, strict=True):
            create_manual_series(person, name, "quarterly", ids)


def cadences(*people):
    return {row.pk: row.cadence for person in people for row in active(person)}


def test_no_offer_for_charges_that_the_members_other_confirmed_bill_holds():
    owner, partner, mine, theirs = two_biweekly_bills_that_the_partner_has_as_one()
    assert ASKS not in page(owner)
    assert ASKS not in page(partner)
    for person, bill in ((owner, mine[0]), (partner, theirs)):
        before = cadences(owner, partner)
        assert "Nothing was changed" not in answer(person, bill, "annual").content.decode()
        assert cadences(owner, partner) == before | {bill.pk: "annual"}


def test_a_click_changes_only_the_bill_it_was_made_on_when_the_partners_covers_several():
    owner, partner, card = joint_card()
    charge(owner, card, months(date(2025, 1, 5), 12))
    (bill,), (theirs,) = confirm_all(owner), confirm_all(partner)
    split_in_three(owner, bill)
    before = cadences(owner, partner)
    second = RecurringSeries.objects.get(display_name="Second")
    answer(owner, second, "annual")
    assert cadences(owner, partner) == before | {second.pk: "annual"}
    answer(owner, second, "annual")
    answer(partner, theirs, "weekly")
    assert cadences(owner, partner) == before | {second.pk: "annual", theirs.pk: "weekly"}


def test_keep_is_stored_for_the_answered_bill_only():
    owner, _partner, mine, _theirs = two_biweekly_bills_that_the_partner_has_as_one()
    set_recurring_cadence(owner, mine[0].pk, "biweekly")
    assert stored(mine[0])[1] is not None
    assert stored(mine[1])[1] is None


def test_a_copy_that_covers_several_bills_takes_no_cadence_from_one_of_them():
    owner, partner, card = joint_card()
    charge(owner, card, months(date(2025, 1, 5), 12))
    (bill,) = confirm_all(owner)
    split_in_three(owner, bill)
    (theirs,) = confirm_all(partner)
    assert theirs.cadence == "monthly"


def test_three_quarterly_bills_can_be_put_right_in_a_household():
    """Both members had confirmed the one monthly bill; each takes the other two bills' charges out of their copy."""
    owner, partner, card = joint_card()
    charge(owner, card, months(date(2025, 1, 5), 12))
    (bill,), (theirs,) = confirm_all(owner), confirm_all(partner)
    split_in_three(owner, bill)
    split_in_three(partner, theirs, create=False)
    assert set(cadences(owner, partner).values()) == {"quarterly"}
    assert total(owner) == total(partner) == "120.00"
    assert ASKS not in page(owner) + page(partner)


@pytest.mark.parametrize("scope", ["household", "private"])
def test_taking_a_charge_out_does_not_answer_the_question(scope):
    owner, _partner, card = joint_card()
    if scope == "private":
        card = make_account(owner, name="Synthetic Private Card")
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    bill = confirmed(owner, card, old)
    arrive(owner, card, new, each=True)
    assert (total(owner), ASKS in page(owner)) == ("120.00", True)
    remove_recurring_member(owner, bill.pk, bill.members.order_by("transaction__transaction_date").first().transaction_id)
    assert stored(bill)[:2] == ("monthly", None)
    assert (total(owner), ASKS in page(owner)) == ("120.00", True)


@pytest.mark.parametrize("first", [0, 1], ids=["owner's first", "partner's first"])
@pytest.mark.parametrize("apart", [False, True], ids=["same charges", "partner took one out"])
def test_the_offer_names_the_total_whichever_copy_leads_the_bill(first, apart):
    owner, partner, card = joint_card()
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    rows = charge(owner, card, [*old, *new[:-2]])
    people = (owner, partner) if first == 0 else (partner, owner)
    for person in people:
        refresh_recurring_series(person)
    for person in people:
        for series in RecurringSeries.objects.filter(person=person, status=RecurringSeries.Status.SUGGESTED):
            confirm_recurring_series(person, series.pk)
    rows += [make_transaction(owner, card, transaction_date=on, amount_minor=minor, description=GYM)
             for on, minor in zip(new[-2:], (-13_000, -14_000), strict=True)]
    for person in people:
        refresh_recurring_series(person)
    bills = [RecurringSeries.objects.filter(person=person, status="confirmed").first() for person in (owner, partner)]
    RecurringSeries.objects.update(cadence="monthly")
    if apart:
        remove_recurring_member(partner, bills[1].pk, rows[-2].pk)
    before = total(owner)
    shown = page(owner)
    offer = shown[shown.index("data-cadence-offer") :]
    after, now = amounts(offer[: offer.index("<form")])
    assert now == before
    answer(owner, bills[0], "biweekly")
    assert total(owner) == total(partner) == after
    assert bills[1].members.filter(transaction=rows[-2]).exists() is not apart


def test_an_offer_that_leaves_the_total_as_it_is_says_so():
    """The partner's older copy leads the bill and has the new cadence already."""
    owner, partner, card = joint_card()
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    charge(owner, card, [*old, *new])
    for person in (partner, owner):
        confirm_all(person)
    RecurringSeries.objects.filter(person=partner).update(cadence="biweekly")
    bill = RecurringSeries.objects.filter(person=owner, status="confirmed").first()
    RecurringSeries.objects.filter(person=owner).update(cadence="monthly")
    assert total(owner) == "260.00"
    shown = page(owner)
    assert "The totals already count $260.00 a month for it." in re.sub(r"<[^>]+>", "", shown)
    answer(owner, bill, "biweekly")
    assert total(owner) == "260.00"


def test_a_bill_beside_a_cancelled_one_that_the_partner_has_as_one_gets_the_line_without_an_offer():
    owner, partner, card = joint_card()
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    charge(owner, card, [*months(add_months(old[0], -3), 3), *old])
    (bill,), _theirs = confirm_all(owner), confirm_all(partner)
    later = [row.transaction_id for row in bill.members.order_by("-transaction__transaction_date")[:3]]
    for pk in later:
        remove_recurring_member(owner, bill.pk, pk)
    second = create_manual_series(owner, "Second", "monthly", later)
    RecurringSeries.objects.filter(pk=bill.pk).update(cancelled_at=timezone.now())
    arrive(owner, card, new, each=True)
    refresh_recurring_series(partner)
    assert ASKS not in page(owner) + page(partner)
    assert "data-cadence-note" in page(partner)
    assert bill.members.exists()
    before = cadences(owner, partner)
    answer(owner, second, "biweekly", "")
    assert cadences(owner, partner) == before | {second.pk: "biweekly"}


def test_a_yes_gives_the_partners_copy_every_charge_it_counted():
    owner, partner, card = joint_card()
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    charge(owner, card, old)
    (bill,), (theirs,) = confirm_all(owner), confirm_all(partner)
    arrive(owner, card, new, each=True)
    answer(owner, bill, "biweekly")
    assert stored(bill)[2] == stored(theirs)[2] == 13
    refresh_recurring_series(partner)
    assert theirs.members.filter(source="manual").count() == 13


@pytest.mark.parametrize("target", ["a suggestion", "a confirmed bill"])
def test_a_merge_keeps_a_chosen_cadence_as_it_keeps_a_chosen_kind(target):
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 8))
    set_recurring_cadence(person, bill.pk, "quarterly")
    charge(person, account, months(date(2025, 1, 20), 8), description="Synthetic Pool")
    refresh_recurring_series(person)
    pool = RecurringSeries.objects.get(display_name="Synthetic Pool")
    if target == "a confirmed bill":
        confirm_recurring_series(person, pool.pk)
    merge_recurring_series(person, bill.pk, pool.pk)
    kept = ("quarterly", date(2025, 8, 5)) if target == "a suggestion" else ("monthly", None)
    assert stored(pool) == (*kept, 16)
    refresh_recurring_series(person)
    assert stored(pool) == (*kept, 16)


def test_a_yearly_cadence_near_the_end_of_the_calendar_is_no_error():
    person, account = member()
    bill = confirmed(person, account, months(date(9999, 1, 5), 10))
    assert answer(person, bill, "annual", "").status_code == 200
    assert stored(bill)[0] == "annual"
    assert page(person)


# A copy confirmed after another member's answer ------------------------------


def one_answers_before_the_other_confirms(change="monthly to biweekly"):
    """The owner has confirmed the bill, the partner has only the suggestion, and the new charges are there."""
    owner, partner, card = joint_card()
    old, new, _was, _now = CHANGES[change]
    charge(owner, card, old)
    (bill,) = confirm_all(owner)
    refresh_recurring_series(partner)
    theirs = RecurringSeries.objects.get(person=partner)
    arrive(owner, card, new, each=True)
    return owner, partner, card, bill, theirs


def confirm_late(partner, theirs):
    refresh_recurring_series(partner)
    confirm_recurring_series(partner, theirs.pk)
    return page(partner)


def test_after_another_members_keep_a_copy_confirmed_later_is_asked_like_any_other():
    owner, partner, _card, bill, theirs = one_answers_before_the_other_confirms()
    answer(owner, bill, "monthly")
    shown = confirm_late(partner, theirs)
    assert stored(theirs)[:2] == ("monthly", None)
    assert f"{ASKS} two weeks?" in shown
    assert ASKS not in page(owner)
    answer(partner, theirs, "biweekly")
    assert {stored(copy)[0] for copy in (bill, theirs)} == {"biweekly"}


@pytest.mark.parametrize("how", ["a yes", "by hand"])
def test_after_a_choice_a_copy_confirmed_later_takes_it_and_is_not_asked(how):
    owner, partner, card = joint_card()
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    charge(owner, card, old)
    (bill,) = confirm_all(owner)
    refresh_recurring_series(partner)
    theirs = RecurringSeries.objects.get(person=partner)
    if how == "a yes":
        arrive(owner, card, new, each=True)
    answer(owner, bill, "biweekly")
    shown = confirm_late(partner, theirs)
    assert stored(theirs)[:2] == stored(bill)[:2] == ("biweekly", max(new if how == "a yes" else old))
    assert ASKS not in shown


def test_after_a_yes_and_a_later_keep_the_copy_takes_the_yes_and_is_asked_about_the_charges_since():
    owner, partner, card, bill, theirs = one_answers_before_the_other_confirms()
    answer(owner, bill, "biweekly")
    chosen_on = stored(bill)[1]
    arrive(owner, card, days(chosen_on, 8, 7)[1:], each=True)
    assert f"{ASKS} week?" in page(owner)
    answer(owner, bill, "biweekly")
    shown = confirm_late(partner, theirs)
    assert stored(theirs)[:2] == ("biweekly", chosen_on)
    assert f"{ASKS} week?" in shown
    assert ASKS not in page(owner)


def test_after_a_cadence_set_by_hand_and_a_later_keep_the_copy_takes_it_and_is_asked_about_the_charges_since():
    owner, partner, card = joint_card()
    dates = months(date(2025, 1, 5), 14)
    charge(owner, card, dates[:6])
    (bill,) = confirm_all(owner)
    refresh_recurring_series(partner)
    theirs = RecurringSeries.objects.get(person=partner)
    answer(owner, bill, "biweekly")
    arrive(owner, card, dates[6:], each=True)
    assert f"{ASKS} month?" in page(owner)
    answer(owner, bill, "biweekly")
    shown = confirm_late(partner, theirs)
    assert stored(theirs)[:2] == ("biweekly", dates[5])
    assert f"{ASKS} month?" in shown
    assert ASKS not in page(owner)


def test_a_keep_goes_with_its_own_bill_through_a_merge_but_not_to_another_member():
    owner, partner, card, bill, theirs = one_answers_before_the_other_confirms()
    answer(owner, bill, "monthly")
    kept = stored(bill)[:2]
    charge(owner, card, months(date(2025, 1, 20), 8), description="Synthetic Pool")
    refresh_recurring_series(owner)
    pool = RecurringSeries.objects.get(person=owner, display_name="Synthetic Pool")
    merge_recurring_series(owner, bill.pk, pool.pk)
    refresh_recurring_series(owner)
    assert stored(pool)[:2] == kept
    shown = confirm_late(partner, theirs)
    assert stored(theirs)[:2] == ("monthly", None)
    assert f"{ASKS} two weeks?" in shown


@pytest.mark.parametrize("answered", [True, False], ids=["after a keep", "without an answer"])
def test_a_kept_cadence_stays_when_the_bill_is_merged_into_a_suggestion_at_another_one(answered):
    """The member said monthly for these very charges, so the merge does not switch the bill."""
    person, _account, bill, last = asked(change="monthly to weekly")
    if answered:
        answer(person, bill, "monthly")
    new = RecurringSeries.objects.get(person=person, status=RecurringSeries.Status.SUGGESTED)
    assert new.cadence == "weekly"
    merge_recurring_series(person, bill.pk, new.pk)
    refresh_recurring_series(person)
    assert stored(new)[:2] == (("monthly", last) if answered else ("weekly", None))
    if answered:
        assert ASKS not in page(person)


# However a bill loses a charge -----------------------------------------------


def two_members_bill(change="monthly to biweekly", *, lent=(0,), each=True):
    """Both members' bill, unanswered. The charges at `lent` are on an account that only the partner lends."""
    old, new, _was, _now = CHANGES[change]
    owner, partner, card = joint_card()
    account = make_account(
        partner, name="Synthetic Lent", scope=Account.Scope.HOUSEHOLD, household=card.household,
        share_mode=Account.ShareMode.LENT,
    )
    dates = [*old, *new]
    lent = [index % len(dates) for index in lent]
    rows = []
    for index, on in enumerate(dates):
        if index == len(old):
            bills = [confirm_all(person)[0] for person in (owner, partner)]
        rows += charge(partner, account if index in lent else card, [on])
        if index >= len(old) and (each or index == len(dates) - 1):
            refresh_recurring_series(owner)
            refresh_recurring_series(partner)
    return (owner, partner), bills, rows, [rows[index] for index in lent]


def keep_cancelled(person, bill, lost):
    """The member had cancelled before the lost charges came, says so, and resumes the bill later."""
    day = min(row.transaction_date for row in lost) - timedelta(days=1)
    at = timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 12))
    RecurringSeries.objects.filter(pk=bill.pk).update(cancelled_at=at)
    keep_cancelled_recurring_series(person, bill.pk)
    undo_cancel_recurring_series(person, bill.pk)


# How the owner's bill loses the charges on the partner's account.
LOSSES = {
    "removed": lambda owner, partner, bill, lost: [remove_recurring_member(owner, bill.pk, row.pk) for row in lost],
    "untracked transfer": lambda owner, partner, bill, lost: [mark_untracked_transfer(partner, row.pk) for row in lost],
    "import undone": lambda owner, partner, bill, lost: [
        undo_import_batch(partner, row.account_id, row.import_batch_id) for row in lost
    ],
    "account made private": lambda owner, partner, bill, lost: unshare_account(partner, lost[0].account_id),
    "account archived": lambda owner, partner, bill, lost: archive_account(partner, lost[0].account_id),
    "account deleted": lambda owner, partner, bill, lost: delete_account(partner, lost[0].account_id),
    "partner leaves": lambda owner, partner, bill, lost: leave_household(partner),
    "kept cancelled": lambda owner, partner, bill, lost: keep_cancelled(owner, bill, lost),
}
every_loss = pytest.mark.parametrize("loss", LOSSES)


@in_both_orders
@every_loss
def test_no_way_to_lose_a_charge_changes_the_cadence_or_answers_the_question(loss, each):
    """A joint bill that lost a charge took the cadence of the others unless Remove took it out (#1070)."""
    cancelled = loss == "kept cancelled"  # That takes the latest charges, the others lose the oldest one.
    (owner, partner), bills, rows, lost = two_members_bill(lent=(-1 if cancelled else 0,), each=each)
    if cancelled:
        remove_recurring_member(owner, bills[0].pk, rows[0].pk)
    assert (total(owner), ASKS in page(owner)) == ("120.00", True)
    LOSSES[loss](owner, partner, bills[0], lost)
    refresh_recurring_series(owner)
    assert stored(bills[0])[:2] == ("monthly", None)
    assert (total(owner), ASKS in page(owner)) == ("120.00", True)


# "kept cancelled" takes the latest charges, which leaves no gap.
@pytest.mark.parametrize("loss", [loss for loss in LOSSES if loss != "kept cancelled"])
def test_a_chosen_cadence_stays_and_the_page_says_when_a_loss_leaves_charges_that_do_not_fit(loss):
    """The partner's account had the third and second of the last four charges, so the last step is six weeks."""
    (owner, partner), bills, _rows, lost = two_members_bill(lent=(-3, -2))
    answer(owner, bills[0], "biweekly")
    assert "data-cadence-note" not in page(owner)
    LOSSES[loss](owner, partner, bills[0], lost)
    refresh_recurring_series(owner)
    assert stored(bills[0])[0] == "biweekly"
    assert "The latest charges don’t come every two weeks." in page(owner)


def test_only_a_suggestion_takes_its_cadence_from_the_charges_it_keeps():
    person, account = member()
    charge(person, account, days(date(2026, 1, 5), 6, 14))
    refresh_recurring_series(person)
    series = RecurringSeries.objects.get(person=person)
    for status, cadence in (("suggested", "biweekly"), ("confirmed", "monthly")):
        RecurringSeries.objects.filter(pk=series.pk).update(status=status, cadence="monthly")
        series.refresh_from_db()
        assert settle_series(series, anew=True).cadence == cadence


# A no holds ------------------------------------------------------------------


@in_both_orders
@pytest.mark.parametrize("by", [0, 1], ids=["the bill's own", "the other member's copy"])
@pytest.mark.parametrize("out", [(0,), (2,), (-5,), (-1,), (-2, -1), (-1, -2, -4)], ids=str)
@pytest.mark.parametrize("change", ["monthly to biweekly", "weekly to biweekly", "monthly to quarterly"])
def test_a_no_holds_whichever_charges_leave_the_bill(change, out, by, each):
    """Out of the question, or an older one that was no part of it: what is left is no new question (#1070)."""
    people, bills, rows, _lost = two_members_bill(change, each=each)
    person, bill, was = people[by], bills[by], CHANGES[change][2]
    answer(person, bill, was)
    for index in out:
        if bill.members.filter(transaction=rows[index]).exists():
            remove_recurring_member(person, bill.pk, rows[index].pk)
        else:  # It never joined, so it leaves the question in another way.
            mark_untracked_transfer(person, rows[index].pk)
        assert ASKS not in page(person)
        refresh_recurring_series(person)
        shown = page(person)
        assert ASKS not in shown and "data-cadence-note" not in shown
    assert stored(bill)[0] == was


@every_loss
def test_a_no_holds_however_the_charge_is_lost(loss):
    # A no leaves the latest charges beside the bill, so the member can remove only an older one.
    (owner, partner), bills, _rows, lost = two_members_bill(lent=(0 if loss == "removed" else -1,))
    answer(owner, bills[0], "monthly")
    LOSSES[loss](owner, partner, bills[0], lost)
    refresh_recurring_series(owner)
    shown = page(owner)
    assert ASKS not in shown and "data-cadence-note" not in shown
    assert stored(bills[0])[0] == "monthly"


@pytest.mark.parametrize("start", ["Keep", "made by hand"])
def test_charges_lost_in_another_way_than_remove_bring_the_question_too(start):
    """Only quarterly charges are left, for which nobody has answered (#1100)."""
    person, account = member()
    rows = charge(person, account, months(date(2025, 1, 5), 12))
    if start == "Keep":
        refresh_recurring_series(person)
        bill = confirm_recurring_series(person, RecurringSeries.objects.get(person=person).pk)
        set_recurring_cadence(person, bill.pk, "monthly")
    else:
        bill = create_manual_series(person, "My gym", "monthly", [row.pk for row in rows])
    for row in rows:
        if row.transaction_date.month % 3 != 1:
            mark_untracked_transfer(person, row.pk)
    refresh_recurring_series(person)
    assert "Count every three months</button>" in page(person)
    answer(person, bill, "monthly")
    mark_untracked_transfer(person, rows[0].pk)
    refresh_recurring_series(person)
    assert ASKS not in page(person)


def test_a_second_no_does_not_bring_the_first_question_back():
    person, account, bill, last = asked()
    answer(person, bill, "monthly")
    later = charge(person, account, days(last, 9, 7)[1:])
    refresh_recurring_series(person)
    assert f"{ASKS} week?" in page(person)
    answer(person, bill, "monthly")
    for row in later:
        mark_untracked_transfer(person, row.pk)
    refresh_recurring_series(person)
    assert ASKS not in page(person)


@pytest.mark.parametrize("older", [1, 4])
def test_a_no_is_asked_again_only_for_enough_charges_it_was_not_about(older):
    """A charge off the rhythm ended the question; without it the same rhythm goes further back."""
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 6))
    run = days(date(2025, 6, 19), older + 8, 14)
    off = run[older] - timedelta(days=6)
    charge(person, account, sorted([*run, off]))
    refresh_recurring_series(person)
    offer = shown_offer(person)
    assert offer.startswith("biweekly|") and offer.split("|")[2] == "8"
    answer(person, bill, "monthly")
    mark_untracked_transfer(person, Transaction.objects.get(transaction_date=off).pk)
    refresh_recurring_series(person)
    assert (ASKS in page(person)) is (older == 4)


def kept_through_a_spell(person, account):
    """A monthly bill that the member kept monthly through eight charges every two weeks, up to September 2024."""
    bill = confirmed(person, account, months(date(2024, 1, 5), 6))
    arrive(person, account, days(date(2024, 6, 5), 8, 14)[1:], each=True)
    answer(person, bill, "monthly")
    return bill


def leave_only(person, bill, dates):
    for row in list(bill.members.select_related("transaction")):
        if row.transaction.transaction_date not in dates:
            remove_recurring_member(person, bill.pk, row.transaction_id)


def is_said(person):
    shown = page(person)
    return "data-cadence-note" in shown or ASKS in shown


@pytest.mark.parametrize("old", [0, 1, 2], ids=["none of the old charges", "one old charge", "two old charges"])
def test_an_old_no_does_not_silence_later_charges_that_do_not_fit(old):
    """The bill came every month again for fifteen months, and then only quarterly charges are left (#1070, #1100)."""
    person, account = member()
    bill = kept_through_a_spell(person, account)
    assert not is_said(person)
    arrive(person, account, months(date(2024, 10, 5), 15), each=True)
    for series in active(person):
        if series.pk != bill.pk and series.members.count() == 15:
            merge_recurring_series(person, series.pk, bill.pk)
    held = sorted(bill.members.values_list("transaction__transaction_date", flat=True))
    before = [on for on in held if on < date(2024, 10, 1)]
    assert before and held[-15:] == months(date(2024, 10, 5), 15)
    assert not is_said(person)  # Every month again.

    leave_only(person, bill, [*before[:old], *months(date(2025, 3, 5), 4, 3)])

    assert is_said(person)


def test_after_a_no_a_later_gap_is_said():
    """The no was about charges that came too soon, not about one that comes months late."""
    person, account = member()
    bill = kept_through_a_spell(person, account)
    late = charge(person, account, [date(2025, 2, 20)])
    refresh_recurring_series(person)
    if not bill.members.filter(transaction=late[0]).exists():
        add_recurring_members(person, bill.pk, [late[0].pk])
    assert is_said(person)


@pytest.mark.parametrize("by", [-2, 2])
def test_a_no_stays_quiet_when_every_date_moves_by_two_days(by):
    person, account, bill, _last = asked()
    answer(person, bill, "monthly")
    for row in Transaction.objects.filter(account=account):
        Transaction.objects.filter(pk=row.pk).update(transaction_date=row.transaction_date + timedelta(days=by))
    refresh_recurring_series(person)
    assert not is_said(person)


def test_a_no_goes_with_the_charges_into_a_confirmed_bill():
    person, account, bill, _last = asked()
    charge(person, account, months(date(2025, 1, 7), 8), description="Synthetic Pool")
    refresh_recurring_series(person)
    pool = RecurringSeries.objects.get(display_name="Synthetic Pool")
    confirm_recurring_series(person, pool.pk)
    answer(person, bill, "monthly")
    merge_recurring_series(person, bill.pk, pool.pk)
    refresh_recurring_series(person)
    shown = page(person)
    assert ASKS not in shown and "data-cadence-note" not in shown
    assert stored(pool)[0] == "monthly"


def test_a_no_holds_when_a_sync_moves_the_charges_by_a_day():
    old, new, _was, _now = CHANGES["monthly to biweekly"]
    rows = [Row(on, PRICE, GYM, "", "") for on in [*old, *new]]
    home = Home(rows[: len(old)])
    ledger.import_rows(home.people[0], home.card, APPLE_CARD, rows)
    home.refresh()
    bill = home.bill(0, GYM)
    answer(home.people[0], bill, "monthly")
    synced = [row for row in rows if row.day >= date(2026, 1, 1)]
    moved = [Row(row.day - timedelta(days=1), PRICE, GYM, "", "") for row in synced]
    ledger.sync(home.people[0], home.connection, [(f"s{index}", row) for index, row in enumerate(moved)])
    remove_recurring_member(home.people[0], bill.pk, bill.members.order_by("transaction__transaction_date").first().transaction_id)
    shown = page(home.people[0])
    assert ASKS not in shown and "data-cadence-note" not in shown


def test_a_copy_confirmed_after_a_choice_is_asked_when_the_charges_changed_before():
    """The owner chose "every month" for monthly charges; the partner confirms once only quarterly ones are left."""
    owner, partner, card = joint_card()
    rows = charge(owner, card, months(date(2025, 1, 5), 12))
    (bill,) = confirm_all(owner)
    refresh_recurring_series(partner)
    for cadence in ("biweekly", "monthly"):
        answer(owner, bill, cadence)
    for row in rows:
        if row.transaction_date.month % 3 != 1:
            mark_untracked_transfer(owner, row.pk)
    refresh_recurring_series(partner)
    theirs = RecurringSeries.objects.get(person=partner)
    confirm_recurring_series(partner, theirs.pk)
    assert stored(theirs)[0] == "monthly"
    assert "Count every three months</button>" in page(partner)


def test_after_a_yes_a_later_charge_that_does_not_fit_gets_the_line():
    person, account, bill, last = asked()
    answer(person, bill, "biweekly")
    assert "data-cadence-note" not in page(person)
    late = charge(person, account, [last + timedelta(days=21)])
    refresh_recurring_series(person)
    if not bill.members.filter(transaction=late[0]).exists():
        add_recurring_members(person, bill.pk, [late[0].pk])
    assert "The latest charges don’t come every two weeks." in page(person)


def test_a_cadence_set_for_a_bill_whose_charges_all_just_left_is_no_server_error():
    """The page was open while every charge became an untracked transfer, and no refresh has run since."""
    person, account = member()
    bill = confirmed(person, account, months(date(2025, 1, 5), 6))
    for row in Transaction.objects.filter(account=account):
        mark_untracked_transfer(person, row.pk)
    bill.refresh_from_db()
    assert bill.is_active
    assert set_recurring_cadence(person, bill.pk, "quarterly").is_active is False
    refresh_recurring_series(person)
    assert signed_in(person).get(reverse("recurring-review")).status_code == 200


# Who gets the charges at the other cadence without a yes ----------------------


def outcome(person, bill, today):
    """What the page and the plan show, for the comparison of the two refresh orders."""
    bill.refresh_from_db()
    rows = sorted((row.status, row.cadence, tuple(held_dates(row))) for row in active(person))
    planned = [(row.cadence, row.start, row.amount_minor) for row in visible_projection_inputs(person, today=today)]
    return rows, next_expected_date(bill), total(person), planned


def held_dates(series):
    return sorted(series.members.values_list("transaction__transaction_date", flat=True))


ENDINGS = {
    **{name: change[:3] for name, change in CHANGES.items()},
    "four monthly to weekly": (months(date(2026, 1, 5), 4), days(date(2026, 4, 5), 11, 7)[1:], "monthly"),
    "yearly to weekly": (months(date(2022, 1, 5), 4, 12), days(date(2025, 1, 5), 11, 7)[1:], "annual"),
    "quarterly to biweekly": (months(date(2024, 1, 5), 6, 3), days(date(2025, 4, 5), 11, 14)[1:], "quarterly"),
    # So few that they could also come twice a month, so the page does not ask yet.
    "quarterly to a few biweekly": (months(date(2024, 1, 14), 3, 3), days(date(2024, 7, 14), 4, 14)[1:], "quarterly"),
}


@pytest.mark.parametrize("chosen", ["weekly", "biweekly", "monthly", "quarterly", "annual"])
@pytest.mark.parametrize("change", ENDINGS)
def test_a_kept_bill_is_the_same_in_both_refresh_orders(change, chosen):
    """Also one whose cadence is set by hand, to that of the latest charges or to any other (#1070)."""
    old, new, _was = ENDINGS[change]
    results = []
    for each in (True, False):
        person, account = member(f"each{each}")
        bill = confirmed(person, account, old)
        arrive(person, account, new, each=each)
        answer(person, bill, chosen)
        refresh_recurring_series(person)
        results.append(outcome(person, bill, new[-1]))
    assert results[0] == results[1]


@in_both_orders
def test_after_a_no_the_bill_keeps_its_charges_and_the_others_are_a_suggestion_beside_it(each):
    old, new, _was = ENDINGS["four monthly to weekly"]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new, each=each)
    answer(person, bill, "monthly")
    refresh_recurring_series(person)
    (kept, beside) = active(person)
    assert (kept.pk, kept.status, held_dates(kept)) == (bill.pk, "confirmed", old)
    assert (beside.status, beside.cadence, held_dates(beside)) == ("suggested", "weekly", new)
    shown = page(person)
    assert f'id="series-{beside.pk}"' in shown and ASKS not in shown


@in_both_orders
def test_a_no_leaves_the_bill_the_charges_on_its_own_dates(each):
    """A second bill every two weeks began a week after the first; both together look like one every week."""
    person, account = member()
    bill = confirmed(person, account, days(date(2026, 1, 5), 4, 14))
    arrive(person, account, days(date(2026, 2, 16), 11, 7)[1:], each=each)
    answer(person, bill, "biweekly")
    refresh_recurring_series(person)
    assert [held_dates(row) for row in active(person)] == [
        days(date(2026, 1, 5), 9, 14), days(date(2026, 2, 23), 5, 14),
    ]
    arrive(person, account, days(date(2026, 4, 27), 7, 7)[1:], each=each)
    assert [held_dates(row) for row in active(person)] == [
        days(date(2026, 1, 5), 12, 14), days(date(2026, 2, 23), 8, 14),
    ]


def put_in(person, bill, on):
    """The member adds the charge on this date to the bill by hand, out of whatever holds it."""
    row = Transaction.objects.get(account__owner=person, transaction_date=on)
    for series in active(person):
        if series.members.filter(transaction=row).exists():
            remove_recurring_member(person, series.pk, row.pk)
    add_recurring_members(person, bill.pk, [row.pk])


@in_both_orders
def test_a_no_takes_no_charge_out_that_the_member_put_in(each):
    old, new, _was = ENDINGS["four monthly to weekly"]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new, each=each)
    put_in(person, bill, new[4])
    answer(person, bill, "monthly")
    refresh_recurring_series(person)
    assert new[4] in held_dates(bill)


def test_a_yes_after_a_no_takes_every_charge_at_the_new_cadence():
    """The page asks again once enough later charges came, and names all of them."""
    person, account, bill, last = asked()
    answer(person, bill, "monthly")
    arrive(person, account, days(last, 8, 14)[1:], each=True)
    assert "The last 18 charges came every two weeks." in page(person)
    answer(person, bill, "biweekly")
    assert [row.members.count() for row in active(person)] == [3 + 10 + 7]


@in_both_orders
@pytest.mark.parametrize("was, spell, back", [
    (months(date(2025, 1, 5), 6), days(date(2025, 6, 5), 7, 7)[1:], months(date(2025, 8, 5), 5)),
    (days(date(2025, 1, 6), 8, 14), months(date(2025, 4, 14), 6)[1:], days(date(2025, 9, 28), 8, 14)),
], ids=["monthly", "biweekly"])
def test_a_kept_bill_gets_its_charges_again_when_they_come_as_before(was, spell, back, each):
    """So it stays in the forecast; the charges at the other cadence stay beside it."""
    person, account = member()
    bill = confirmed(person, account, was)
    arrive(person, account, spell, each=each)
    answer(person, bill, bill.cadence)
    arrive(person, account, back, each=each)
    assert [on for on in held_dates(bill) if on not in spell] == [*was, *back]
    assert [item.source for item in visible_projection_inputs(person, today=back[-1])] == ["series"]


@in_both_orders
def test_a_bill_kept_before_the_page_asks_loses_none_of_its_charges_later(each):
    old = months(date(2025, 1, 5), 4, 3)
    person, account = member()
    bill = confirmed(person, account, old)
    new = days(old[-1], 7, 14)[1:]
    arrive(person, account, new[:2], each=each)
    answer(person, bill, "quarterly")
    arrive(person, account, new[2:], each=each)
    assert set(old) <= set(held_dates(bill))


@in_both_orders
@pytest.mark.parametrize("count", [2, 3, 6])
def test_a_kept_monthly_bill_keeps_its_dates_when_a_second_one_comes_in_the_middle_of_the_month(count, each):
    old = months(date(2025, 1, 1), 4)
    person, account = member()
    bill = confirmed(person, account, old)
    own, other = months(date(2025, 5, 1), count), months(date(2025, 4, 15), count)
    arrive(person, account, sorted([*own, *other]), each=each)
    held = set(held_dates(bill))
    answer(person, bill, "monthly")
    refresh_recurring_series(person)
    assert held & {*old, *own} <= set(held_dates(bill))


def places(person, bill, dates):
    """Where the member's charge on each date is: "bill", "beside" (in a suggestion) or "none"; a charge in two places fails."""
    found = {}
    for row in active(person):
        for on in held_dates(row):
            assert on not in found, f"{on} is in two series"
            found[on] = "bill" if row.pk == bill.pk else "beside"
    return [found.get(on, "none") for on in dates]


KEPT_BESIDE = {
    "monthly to weekly": (months(date(2010, 1, 14), 7), days(date(2010, 7, 14), 12, 7)[1:]),
    "monthly to biweekly": (months(date(2010, 1, 14), 7), days(date(2010, 7, 14), 12, 14)[1:]),
}


@in_both_orders
@pytest.mark.parametrize("before", [5, 6, 8])
@pytest.mark.parametrize("change", ["monthly to weekly", "monthly to biweekly"])
def test_what_a_no_puts_beside_the_bill_stays_there_through_later_refreshes(change, before, each):
    """Also a charge that comes near the bill's own date by chance, and when the others go on after the answer."""
    old, new = KEPT_BESIDE[change]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new[:before], each=each)
    answer(person, bill, "monthly")
    for _ in range(3):
        assert places(person, bill, old + new[:before]) == ["bill"] * len(old) + ["beside"] * before
        refresh_recurring_series(person)
    arrive(person, account, new[before:], each=each)
    refresh_recurring_series(person)
    assert places(person, bill, old + new) == ["bill"] * len(old) + ["beside"] * len(new)


@in_both_orders
def test_after_a_no_the_bills_own_later_charges_are_its_own_while_the_others_go_on(each):
    old, new = KEPT_BESIDE["monthly to weekly"]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new[:5], each=each)
    answer(person, bill, "monthly")
    own = [date(2010, 9, 11), date(2010, 10, 14), date(2010, 11, 13), date(2010, 12, 11)]  # None within three days before a weekly one.
    weekly = days(new[4], 18, 7)[1:]
    arrive(person, account, sorted([*own, *weekly]), each=each)
    refresh_recurring_series(person)
    assert places(person, bill, [*new[:5], *weekly]) == ["beside"] * 22
    assert places(person, bill, own) == ["bill"] * 4


@in_both_orders
def test_a_later_charge_that_fits_the_bill_and_the_others_goes_beside_and_the_next_one_to_the_bill(each):
    """The 14th is the bill's day and also within a day of a weekly charge: each of the two gets one."""
    old, new = KEPT_BESIDE["monthly to weekly"]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new[:5], each=each)
    answer(person, bill, "monthly")
    weekly = days(new[4], 6, 7)[1:]  # Until 2010-09-22, with one on 2010-09-15.
    arrive(person, account, sorted([date(2010, 9, 14), *weekly]), each=each)
    refresh_recurring_series(person)
    assert places(person, bill, [date(2010, 9, 14), date(2010, 9, 15)]) == ["beside", "bill"]
    assert places(person, bill, [on for on in weekly if on != date(2010, 9, 15)]) == ["beside"] * 4


SAID = {**{name: change[:3] for name, change in CHANGES.items()}, "four monthly to weekly": ENDINGS["four monthly to weekly"]}


@in_both_orders
@pytest.mark.parametrize("change", SAID)
def test_the_question_says_what_a_no_does_only_where_every_later_charge_goes_beside_the_bill(change, each):
    """Not where charges on the bill's own dates stay: every week takes in every two weeks, every month every three."""
    old, new, was = SAID[change]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new, each=each)
    shown = page(person)
    assert ASKS in shown
    said = KEEP_SAYS in shown
    assert said == (change not in ("biweekly to weekly", "quarterly to monthly"))
    answer(person, bill, was)
    for _ in range(3):
        refresh_recurring_series(person)
        assert (places(person, bill, new) == ["beside"] * len(new)) == said


@in_both_orders
def test_the_question_does_not_say_so_when_the_member_added_one_of_the_later_charges(each):
    old, new, was = SAID["four monthly to weekly"]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new, each=each)
    assert KEEP_SAYS in page(person)
    put_in(person, bill, new[4])
    shown = page(person)
    assert ASKS in shown
    assert KEEP_SAYS not in shown
    answer(person, bill, was)
    refresh_recurring_series(person)
    assert places(person, bill, new) == ["bill" if on == new[4] else "beside" for on in new]


@in_both_orders
def test_after_a_no_the_bills_own_charges_come_again_after_several_periods_while_the_others_go_on(each):
    """From the first one on, however many are missing, as it comes on the bill's date and not on one of the others'."""
    old = months(date(2010, 1, 14), 4)
    new = days(old[-1], 12, 14)[1:]  # Until 2010-09-15.
    own = [date(2010, 7, 14), date(2010, 8, 14), date(2010, 9, 11)]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new[:5], each=each)
    answer(person, bill, "monthly")
    arrive(person, account, sorted([*own[:1], *(on for on in new[5:] if on < own[1])]), each=each)
    assert places(person, bill, own[:1]) == ["bill"]
    arrive(person, account, sorted([*own[1:], *(on for on in new[5:] if on > own[1])]), each=each)
    refresh_recurring_series(person)
    assert places(person, bill, own) == ["bill"] * 3
    assert places(person, bill, new) == ["beside"] * 11


@in_both_orders
def test_a_charge_that_a_no_put_beside_the_bill_stays_in_the_suggestion_when_the_later_ones_chain_without_it(each):
    old = days(date(2010, 1, 14), 4, 14)
    new = days(old[-1], 10, 7)[1:]
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, new[:3], each=each)
    answer(person, bill, "biweekly")
    refresh_recurring_series(person)
    assert places(person, bill, new[:3]) == ["beside", "bill", "beside"]
    own = days(new[1] + timedelta(days=1), 4, 14)[1:]
    arrive(person, account, sorted([*own, *new[3:]]), each=each)
    refresh_recurring_series(person)
    assert places(person, bill, new[:1]) == ["beside"]
