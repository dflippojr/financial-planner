"""What a member's answer about a bill's cadence decided holds until the next answer (#1070).

`cadence_declined` stores the dates of the charges that the answer put beside the bill. These tests are
about what the member does afterwards, what the stored dates tell, and charges that come late.
tests/properties/test_cadence_answer.py draws such stories at random. All charges are synthetic.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command

from finance import recurring_services
from finance.csv_import.services import undo_import_batch
from finance.export import collect_export_tables
from finance.lifecycle_services import (
    LENT_DELETE,
    archive_account,
    delete_account,
    delete_member_data,
    leave_household,
    unshare_account,
)
from finance.models import Account, RecurringSeries, RecurringSeriesMember, Transaction
from finance.recurring_cadence import cadence_offers, set_recurring_cadence
from finance.recurring_services import (
    add_recurring_members,
    confirm_recurring_series,
    create_manual_series,
    declined,
    dismiss_recurring_series,
    merge_recurring_series,
    refresh_recurring_series,
    remove_recurring_member,
)
from finance.transaction_services import correct_transaction
from tests.properties.test_cadence_answer import check_story
from tests.test_recurring import make_account, make_household, make_person
from tests.test_recurring_cadence_offer import (
    CHANGES,
    active,
    arrive,
    charge,
    confirmed,
    days,
    held_dates,
    in_both_orders,
    member,
    months,
    places,
)

pytestmark = pytest.mark.django_db

OLD = months(date(2026, 1, 5), 4)
NEW = days(OLD[-1], 15, 7)[1:]  # From 2026-04-12 on.
ASKED = NEW[:8]  # Until 2026-05-31.


def keep(person, bill, cadence=None):
    """Press the button that keeps the cadence, or set another one by hand."""
    bill.refresh_from_db()
    offer = cadence_offers(person, [bill]).get(bill.pk)
    set_recurring_cadence(person, bill.pk, cadence or bill.cadence, offered=offer.key if offer else "")
    bill.refresh_from_db()


def kept(old=OLD, new=ASKED, *, each=True, people=None):
    """A bill whose charges changed their cadence, and that its member kept."""
    person, account = people or member()
    bill = confirmed(person, account, old)
    arrive(person, account, new, each=each)
    keep(person, bill)
    return person, account, bill


def suggestion(person):
    (row,) = [row for row in active(person) if row.status != RecurringSeries.Status.CONFIRMED]
    return row


def beside(bill, cadence):
    bill.refresh_from_db()
    return [date.fromisoformat(on) for on in bill.cadence_declined[cadence]["beside"]]


def row_on(person, on):
    return Transaction.objects.get(account__owner=person, transaction_date=on, status=Transaction.Status.ACTIVE)


def undo(person, on):
    row = row_on(person, on)
    undo_import_batch(person, row.account_id, row.import_batch_id)


# Stories in which the search of the property test once found faults, in both refresh orders.
FOUND = [
    (("biweekly", "monthly"), date(2010, 2, 12), 3, 8, (("change a day", 1),), "both go on", 3),
    (("monthly", "weekly"), date(2010, 1, 5), 4, 8, (("import all again", 0),), "the old one comes back", 3),
    (("weekly", "monthly"), date(2010, 1, 1), 3, 5, (("import all again", 0),), "the others go on", 1),
    (("weekly", "biweekly"), date(2010, 1, 1), 3, 6, (("change a day", 0),), "the others go on", 1),
    (("monthly", "weekly"), date(2010, 1, 1), 3, 5, (("import all again", 0), ("add by hand", 0)), "the others go on", 1),
    (("biweekly", "weekly"), date(2010, 1, 1), 3, 5, (("import all again", 0), ("import again", 1)), "the others go on", 1),
    (("biweekly", "weekly"), date(2010, 1, 1), 3, 5, (("import all again", 0), ("add by hand", 0)), "the others go on", 1),
    (("biweekly", "monthly"), date(2010, 1, 17), 3, 5, (("change a day", 0), ("a late import", 0), ("a late import", 0)), "the others go on", 1),
    (("weekly", "biweekly"), date(2010, 1, 1), 3, 6, (("a late import", 0), ("a late import", 0), ("change a day", 0)), "the others go on", 1),
    (("weekly", "monthly"), date(2010, 2, 19), 3, 5, (("confirm", 1),), "the others go on", 1),
    (("biweekly", "monthly"), date(2010, 2, 2), 3, 5, (("change a day", 0), ("a late import", 0), ("a late import", 0)), "the others go on", 1),
]


@pytest.mark.parametrize("story", FOUND, ids=lambda story: " to ".join(story[0]) + ", " + ", ".join(act for act, _pick in story[4]))
def test_a_keep_holds_in_the_stories_that_once_broke_it(story):
    check_story(story)


# What the member does with the suggestion ------------------------------------


@in_both_orders
@pytest.mark.parametrize("change", [name for name, change in CHANGES.items() if change[2:] not in (("biweekly", "weekly"), ("quarterly", "monthly"))])
def test_after_a_keep_and_a_dismissal_no_later_charge_at_the_refused_cadence_goes_into_the_bill(change, each):
    old, new, _was, _now = CHANGES[change]
    person, account, bill = kept(old, new[:5], each=each)
    dismiss_recurring_series(person, suggestion(person).pk)
    refresh_recurring_series(person)
    arrive(person, account, new[5:], each=each)
    assert places(person, bill, old) == ["bill"] * len(old)
    assert "bill" not in places(person, bill, new)


def test_after_a_dismissal_the_suggestion_comes_back_with_the_next_charge_as_any_dismissed_one_does():
    person, account, bill = kept()
    dismiss_recurring_series(person, suggestion(person).pk)
    refresh_recurring_series(person)
    assert active(person) == [bill]
    arrive(person, account, NEW[8:9], each=True)
    assert held_dates(suggestion(person)) == NEW[:9]


@in_both_orders
@pytest.mark.parametrize("change", ["monthly to weekly", "monthly to biweekly", "weekly to biweekly", "monthly to quarterly"])
def test_after_a_keep_a_confirmed_suggestion_keeps_all_its_charges_and_gets_the_later_ones(change, each):
    old, new, _was, _now = CHANGES[change]
    person, account, bill = kept(old, new[:-1], each=each)
    second = confirm_recurring_series(person, suggestion(person).pk)
    refresh_recurring_series(person)
    assert (held_dates(bill), held_dates(second)) == (old, new[:-1])
    arrive(person, account, new[-1:], each=each)
    assert (held_dates(bill), held_dates(second)) == (old, new)


@pytest.mark.parametrize("way", ["removed", "undone", "corrected"])
def test_the_refused_charges_stay_beside_the_bill_when_the_last_of_them_goes(way):
    """Those left could be twice a month, but the member was asked about all of them."""
    old, new = months(date(2010, 12, 16), 3), days(date(2011, 2, 16), 6, 14)[1:]
    person, account, bill = kept(old, new)
    if way == "removed":
        remove_recurring_member(person, suggestion(person).pk, row_on(person, new[-1]).pk)
    elif way == "undone":
        undo(person, new[-1])
    else:
        Transaction.objects.filter(pk=row_on(person, new[-1]).pk).update(amount_minor=-20_000)
    refresh_recurring_series(person)
    assert places(person, bill, old + new[:-1]) == ["bill"] * 3 + ["beside"] * 4
    if way == "undone":
        charge(person, account, new[-1:])
        refresh_recurring_series(person)
        assert places(person, bill, new) == ["beside"] * 5


def test_one_refused_charge_added_to_the_bill_moves_none_of_its_own_out():
    """The bill's charges are not added by hand any more here, as every import came again."""
    old, new = days(date(2010, 1, 1), 3, 14), days(date(2010, 1, 29), 6, 7)[1:]
    person, account, bill = kept(old, new)
    for on in old + new:
        undo(person, on)
        charge(person, account, [on])
    refresh_recurring_series(person)
    assert places(person, bill, new) == ["beside", "bill", "beside", "bill", "beside"]
    remove_recurring_member(person, suggestion(person).pk, row_on(person, new[0]).pk)
    add_recurring_members(person, bill.pk, [row_on(person, new[0]).pk])
    refresh_recurring_series(person)
    assert places(person, bill, old + new[:2] + new[3:4]) == ["bill"] * 6
    assert "bill" not in places(person, bill, [new[2], new[4]])


@in_both_orders
def test_the_first_charge_of_the_change_does_not_hide_the_bills_own_cadence(each):
    """With two of the weekly ones, the first monthly one makes a chain every two weeks with a gap."""
    old, new = days(date(2010, 2, 19), 3, 7), months(date(2010, 4, 1), 5)
    person, _account, bill = kept(old, new, each=each)
    assert places(person, bill, old + new) == ["bill"] * 3 + ["beside"] * 5


# One refused charge goes, and the bill's own charges stay ---------------------

WEEKLY, MONTHLY = days(date(2026, 1, 5), 4, 7), months(date(2026, 2, 26), 5)
AGAIN = days(date(2026, 6, 29), 4, 7)  # The bill's own next ones, the first three days after the last refused one.


def correct(person, row, *, on=None, amount="-120.00"):
    """Correct a charge as its page does, so that the ledger has the history of it."""
    correct_transaction(
        person, row, {"transaction_date": on or row.transaction_date, "description": row.description, "amount": Decimal(amount)}
    )


def take_out(person, on, way):
    """The refused charge on `on`, the one stored first, goes: `way` says how."""
    row = Transaction.objects.filter(account__owner=person, transaction_date=on, status=Transaction.Status.ACTIVE).earliest("pk")
    if way == "removed":
        remove_recurring_member(person, suggestion(person).pk, row.pk)
    elif way == "undone":
        undo_import_batch(person, row.account_id, row.import_batch_id)
    elif way == "moved":
        correct(person, row, on=on + timedelta(days=1))
    elif way == "renamed":
        Transaction.objects.filter(pk=row.pk).update(description="Another Shop")
    else:
        correct(person, row, amount="-360.00")


every_way = pytest.mark.parametrize("way", ["removed", "corrected", "undone"])


@in_both_orders
@pytest.mark.parametrize("way", ["removed", "corrected", "undone", "renamed", "moved"])
def test_the_bills_own_charges_stay_when_a_refused_one_near_them_goes(way, each):
    person, account, bill = kept(WEEKLY, MONTHLY, each=each)
    arrive(person, account, AGAIN, each=each)
    take_out(person, MONTHLY[-1], way)
    refresh_recurring_series(person)
    assert places(person, bill, WEEKLY + AGAIN) == ["bill"] * 8
    arrive(person, account, months(MONTHLY[-1], 4)[1:], each=each)  # The others go on.
    refresh_recurring_series(person)
    assert places(person, bill, WEEKLY + AGAIN) == ["bill"] * 8
    assert places(person, bill, MONTHLY[:-1]) == ["beside"] * 4


@pytest.mark.parametrize("way", ["removed", "corrected", "undone", "renamed", "moved"])
@pytest.mark.parametrize("on", [date(2026, 5, 25), date(2026, 5, 26)], ids=["the day before", "the same day"])
def test_a_late_charge_of_the_bills_own_stays_when_a_refused_one_near_it_goes(way, on):
    person, account, bill = kept(WEEKLY, MONTHLY)
    (own,) = charge(person, account, [on])
    refresh_recurring_series(person)
    assert bill.members.filter(transaction=own).exists()
    take_out(person, date(2026, 5, 26), way)
    refresh_recurring_series(person)
    assert bill.members.filter(transaction=own).exists()


@in_both_orders
def test_a_corrected_day_of_a_refused_charge_takes_no_charge_out_of_the_bill(each):
    """The bill's charge on 2 May would come next after the corrected day, but not after the refused one's own day."""
    weekly = [date(2026, 4, 8) + timedelta(weeks=index) for index in range(5)]
    person, account, bill = kept(months(date(2026, 2, 2), 3), weekly, each=each)
    arrive(person, account, [date(2026, 5, 2)], each=each)
    assert places(person, bill, [date(2026, 5, 2)]) == ["bill"]
    Transaction.objects.filter(transaction_date=date(2026, 4, 29)).update(transaction_date=date(2026, 4, 28))
    refresh_recurring_series(person)
    assert places(person, bill, [date(2026, 5, 2)]) == ["bill"]


@in_both_orders
@pytest.mark.parametrize("other", ["another price", "a refund", "another card", "a second import, undone"])
def test_another_charge_on_its_day_does_not_put_a_refused_one_with_a_corrected_day_into_the_bill(other, each):
    person, account, bill = kept(WEEKLY, MONTHLY, each=each)
    refused = row_on(person, MONTHLY[1])
    if other == "another card":
        account = make_account(person, name="Second Card")
    amount = {"a refund": 12_000, "a second import, undone": -12_000}.get(other, -3_600)
    (beside_it,) = charge(person, account, [MONTHLY[1]], amount_minor=amount)
    if "undone" in other:
        undo_import_batch(person, account.pk, beside_it.import_batch_id)
    refresh_recurring_series(person)
    correct(person, refused, on=MONTHLY[1] - timedelta(days=2))
    refresh_recurring_series(person)
    refresh_recurring_series(person)
    assert not bill.members.filter(transaction=refused).exists()
    assert places(person, bill, WEEKLY) == ["bill"] * 4


@in_both_orders
@pytest.mark.parametrize("way", ["removed", "corrected"])
def test_the_bills_own_charges_that_come_after_a_refused_one_near_them_went_are_the_bills(way, each):
    person, account, bill = kept(WEEKLY, MONTHLY, each=each)
    take_out(person, MONTHLY[-1], way)
    refresh_recurring_series(person)
    arrive(person, account, AGAIN, each=each)
    assert places(person, bill, WEEKLY + AGAIN) == ["bill"] * 8


@every_way
def test_an_undone_or_changed_refused_charge_near_one_of_the_bills_own_does_not_wait_for_a_refresh(way):
    """No refresh between the bill's own charge and the act: the result is the same."""
    person, account, bill = kept(WEEKLY, MONTHLY)
    charge(person, account, AGAIN[:1])
    take_out(person, MONTHLY[-1], way)
    refresh_recurring_series(person)
    assert places(person, bill, AGAIN[:1]) == ["bill"]


def test_a_refused_charge_undone_and_imported_with_another_day_stays_beside_the_bill():
    """As when a file is undone and the bank's sync brings the same purchase with its posted day."""
    person, account, bill = kept(WEEKLY, MONTHLY)
    arrive(person, account, AGAIN, each=True)
    undo(person, MONTHLY[-1])
    refresh_recurring_series(person)
    charge(person, account, [date(2026, 6, 27)])
    refresh_recurring_series(person)
    assert places(person, bill, [date(2026, 6, 27), *AGAIN]) == ["beside"] + ["bill"] * 4


# Charges that come late or again ---------------------------------------------


@in_both_orders
def test_a_charge_of_the_bills_own_that_is_imported_after_the_answer_is_the_bills(each):
    person, account, bill = kept(each=each)
    charge(person, account, [date(2026, 5, 5)])
    refresh_recurring_series(person)
    assert places(person, bill, [date(2026, 5, 5)]) == ["bill"]
    assert places(person, bill, ASKED) == ["beside"] * 8


def test_a_late_charge_counts_as_a_refused_one_only_while_that_one_is_missing():
    person, account, bill = kept()
    undo(person, date(2026, 5, 3))
    charge(person, account, [date(2026, 5, 5)])
    refresh_recurring_series(person)
    assert places(person, bill, [date(2026, 5, 5)]) == ["beside"]
    charge(person, account, [date(2026, 5, 3)])
    refresh_recurring_series(person)
    assert places(person, bill, [date(2026, 5, 3), date(2026, 5, 5)]) == ["beside", "bill"]


@in_both_orders
def test_after_an_undone_import_every_charge_comes_back_to_where_it_was(each):
    person, account, bill = kept(each=each)
    for on in OLD + ASKED:
        undo(person, on)
        if each:
            refresh_recurring_series(person)
    refresh_recurring_series(person)
    assert places(person, bill, OLD + ASKED) == ["none"] * 12
    arrive(person, account, OLD + ASKED, each=each)
    refresh_recurring_series(person)
    assert places(person, bill, OLD + ASKED) == ["bill"] * 4 + ["beside"] * 8


@pytest.mark.parametrize("by", [-1, 1])
def test_a_refused_charge_whose_day_is_corrected_stays_beside_the_bill(by):
    """The first one is also about four weeks after the bill's last charge, one of its own dates."""
    old, new = days(date(2010, 7, 26), 3, 14), months(date(2010, 9, 23), 8)
    person, _account, bill = kept(old, new)
    for on in new[:2]:
        Transaction.objects.filter(pk=row_on(person, on).pk).update(transaction_date=on + timedelta(days=by))
    refresh_recurring_series(person)
    assert places(person, bill, [on + timedelta(days=by) for on in new[:2]] + new[2:]) == ["beside"] * 8


@in_both_orders
def test_a_refused_charge_with_a_corrected_day_does_not_join_the_bills_own_later_charges(each):
    """With these it comes three in a row at the bill's cadence."""
    old, new = days(date(2010, 8, 22), 3, 14), months(date(2010, 10, 19), 8)
    person, account, bill = kept(old, new, each=each)
    moved = new[-1] - timedelta(days=1)
    Transaction.objects.filter(pk=row_on(person, new[-1]).pk).update(transaction_date=moved)
    refresh_recurring_series(person)
    arrive(person, account, days(moved, 5, 14)[1:], each=each)
    refresh_recurring_series(person)
    assert places(person, bill, new[:-1] + [moved]) == ["beside"] * 8


# Two charges on one day ------------------------------------------------------


def on_day(person, bill, on):
    """How many charges on this day the bill holds, and how many another active series."""
    rows = RecurringSeriesMember.objects.filter(series__in=active(person), transaction__transaction_date=on)
    return rows.filter(series=bill).count(), rows.exclude(series=bill).count()


def test_of_a_refused_charge_and_the_bills_own_on_one_day_the_one_stored_first_is_the_refused_one():
    """They are alike, so it makes no difference which one it is, only that the bill gets one."""
    old, new = months(date(2010, 1, 14), 4), days(date(2010, 4, 14), 9, 7)[1:]
    person, account, bill = kept(old, new)
    first = row_on(person, date(2010, 5, 12))  # Two days before the bill's date.
    charge(person, account, [date(2010, 5, 12)])
    refresh_recurring_series(person)
    assert on_day(person, bill, date(2010, 5, 12)) == (1, 1)
    assert not bill.members.filter(transaction=first).exists()


@in_both_orders
def test_where_the_bill_and_the_others_both_go_on_and_meet_on_one_day_each_gets_one_charge(each):
    old, new = days(date(2010, 1, 1), 3, 7), days(date(2010, 1, 15), 7, 14)[1:]  # Until 2010-04-09.
    person, account, bill = kept(old, new, each=each)
    confirm_recurring_series(person, suggestion(person).pk)
    arrive(person, account, sorted([*days(new[-1], 6, 7)[1:], *days(new[-1], 3, 14)[1:]]), each=each)
    refresh_recurring_series(person)
    assert [on_day(person, bill, on) for on in (date(2010, 4, 23), date(2010, 5, 7))] == [(1, 1), (1, 1)]


@in_both_orders
def test_two_equal_charges_on_one_day_do_not_hide_the_change_and_both_go_beside_the_bill(each):
    old, new = days(date(2012, 3, 1), 3, 14), months(date(2012, 4, 29), 5)
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, sorted([*new, new[1]]), each=each)
    keep(person, bill)
    for _ in range(2):
        assert (held_dates(bill), held_dates(suggestion(person))) == (old, sorted([*new, new[1]]))
        refresh_recurring_series(person)
    assert beside(bill, "monthly") == sorted([*new, new[1]])


# Whose charges the stored dates tell about -----------------------------------


def couple():
    one, other = make_person("one"), make_person("other")
    home = make_household(one, other)
    joint = make_account(one, scope=Account.Scope.HOUSEHOLD, household=home)
    return one, other, home, joint


def exported(person, bill):
    (row,) = [row for row in collect_export_tables(person)["recurring_series"] if row["id"] == bill.pk]
    return str([row["cadence_declined"], row["cadence_answered_on"], row["cadence_misfit_from"], row["cadence_chosen_on"]])


@in_both_orders
def test_a_private_card_gives_the_same_bill_in_both_refresh_orders_and_the_other_member_none_of_its_dates(each):
    one, other, _home, joint = couple()
    card = make_account(one, name="Private Card")
    old, new = days(date(2012, 2, 29), 3, 7), days(date(2012, 3, 14), 7, 14)[1:]
    charge(one, joint, old)
    bills = {}
    for person in (one, other):
        refresh_recurring_series(person)
        bills[person] = confirm_recurring_series(person, RecurringSeries.objects.get(person=person).pk)
    private = [new[1], new[3]]
    for on in new:
        charge(one, card if on in private else joint, [on])
        if each:
            refresh_recurring_series(one)
            refresh_recurring_series(other)
    for person in (one, other):
        refresh_recurring_series(person)
    keep(one, bills[one])
    keep(other, bills[other], "monthly")
    refresh_recurring_series(one)
    assert places(one, bills[one], old + new) == ["bill"] * 3 + ["beside"] * 6
    assert beside(bills[one], "biweekly") == new
    assert not [on for on in private if on.isoformat() in exported(other, bills[other]) or repr(on) in exported(other, bills[other])]


@pytest.mark.parametrize("way", ["made private", "archived", "deleted", "its owner leaves", "its owner is evicted", "its owner's data deleted"])
def test_the_dates_of_an_account_that_leaves_a_members_sight_leave_their_answer(way):
    one, other, home, joint = couple()
    theirs = make_account(other, name="Shared Card", scope=Account.Scope.HOUSEHOLD, household=home, share_mode=Account.ShareMode.LENT)
    person, _account, bill = kept(new=[], people=(one, joint))
    for index, on in enumerate(ASKED):
        charge(other if index % 2 else one, theirs if index % 2 else joint, [on])
    refresh_recurring_series(person)
    keep(person, bill)
    assert beside(bill, "weekly") == ASKED
    leave_sight = {
        "made private": lambda: unshare_account(other, theirs.pk),
        "archived": lambda: archive_account(other, theirs.pk),
        "deleted": lambda: delete_account(other, theirs.pk),
        "its owner leaves": lambda: leave_household(other),
        "its owner is evicted": lambda: call_command("evict_household_member", username=other.user.username),
        "its owner's data deleted": lambda: delete_member_data(other, {theirs.pk: LENT_DELETE}),
    }
    leave_sight[way]()
    assert beside(bill, "weekly") == ASKED[0::2]
    assert not [on for on in ASKED[1::2] if on.isoformat() in exported(person, bill) or repr(on) in exported(person, bill)]
    # The newest charge that this member still sees, not the other one's of May 31.
    assert bill.cadence_answered_on == ASKED[-2]
    refresh_recurring_series(person)
    assert places(person, bill, OLD) == ["bill"] * 4
    assert not bill.members.filter(transaction__transaction_date__in=ASKED).exists()


@pytest.mark.parametrize("way", ["leaves", "archives the account", "deletes the account"])
def test_no_date_of_a_charge_that_is_out_of_sight_stays_in_the_members_own_answer(way):
    one, other, _home, joint = couple()
    if way == "leaves":
        person, _account, bill = kept(people=(other, joint))
        leave_household(other)
    else:
        person, _account, bill = kept(people=(one, joint))
        (archive_account if way == "archives the account" else delete_account)(one, joint.pk)
    left = RecurringSeries.objects.filter(pk=bill.pk).first()
    assert left is None or not [on for on in OLD + ASKED if on.isoformat() in str(left.cadence_declined)]


def test_the_dates_of_an_undone_import_stay_so_that_the_same_charges_are_known_again():
    one, other, _home, joint = couple()
    person, _account, bill = kept(people=(other, joint))
    for on in ASKED:
        row = Transaction.objects.get(account=joint, transaction_date=on, status=Transaction.Status.ACTIVE)
        undo_import_batch(one, joint.pk, row.import_batch_id)
    refresh_recurring_series(person)
    assert beside(bill, "weekly") == ASKED


def test_a_copy_confirmed_later_takes_no_date_of_a_charge_that_its_owner_does_not_see():
    one, other, _home, joint = couple()
    card = make_account(one, name="Private Card")
    bill = confirmed(one, joint, OLD)
    for index, on in enumerate(ASKED):
        charge(one, card if index % 2 else joint, [on])
    # With a charge of the private card in it, this bill is about that card too.
    (own,) = charge(one, card, [date(2026, 3, 20)])
    add_recurring_members(one, bill.pk, [own.pk])
    refresh_recurring_series(one)
    keep(one, bill, "quarterly")
    assert set(ASKED[1::2]) <= set(beside(bill, "weekly"))
    # Without it, the bill is the household's, and the other member's copy takes its cadence.
    remove_recurring_member(one, bill.pk, own.pk)
    refresh_recurring_series(other)
    (row,) = [row for row in active(other) if OLD[0] in held_dates(row)]
    copy = confirm_recurring_series(other, row.pk)
    assert copy.cadence == "quarterly"
    shown = exported(other, copy)
    assert "weekly" in shown
    assert not [on for on in ASKED[1::2] if on.isoformat() in shown or repr(on) in shown]


# A new answer ----------------------------------------------------------------


def test_each_answer_leaves_only_the_dates_of_charges_that_are_beside_the_bill_then():
    person, account, bill = kept()
    assert beside(bill, "weekly") == ASKED
    for _ in range(3):  # The same answer again adds nothing.
        keep(person, bill)
        assert beside(bill, "weekly") == ASKED
    arrive(person, account, NEW[8:], each=True)
    keep(person, bill)
    assert beside(bill, "weekly") == NEW
    # A yes takes them in, so nothing of them is refused any more.
    keep(person, bill, "weekly")
    assert places(person, bill, OLD + NEW) == ["bill"] * 18
    assert bill.cadence_declined == {}
    # They are the member's by now, and another cadence by hand takes none of them out.
    keep(person, bill, "quarterly")
    keep(person, bill, "monthly")
    keep(person, bill)
    refresh_recurring_series(person)
    assert places(person, bill, OLD + NEW) == ["bill"] * 18
    assert [said["beside"] for said in bill.cadence_declined.values() if said["beside"]] == []


def test_a_charge_that_the_member_adds_is_not_refused_any_more_and_the_others_are():
    person, account, bill = kept()
    remove_recurring_member(person, suggestion(person).pk, row_on(person, ASKED[2]).pk)
    add_recurring_members(person, bill.pk, [row_on(person, ASKED[2]).pk])
    arrive(person, account, NEW[8:], each=True)
    assert [on for on, place in zip(NEW, places(person, bill, NEW), strict=True) if place == "bill"] == [ASKED[2]]
    keep(person, bill)
    assert beside(bill, "weekly") == [on for on in NEW if on != ASKED[2]]


def test_another_bill_merged_into_a_kept_one_leaves_the_refused_charges_beside_it():
    person, account, bill = kept()
    charge(person, account, months(date(2026, 1, 20), 4), description="Synthetic Pool")
    refresh_recurring_series(person)
    pool = confirm_recurring_series(person, RecurringSeries.objects.get(person=person, merchant_key__contains="pool").pk)
    merge_recurring_series(person, pool.pk, bill.pk)
    assert beside(bill, "weekly") == ASKED
    refresh_recurring_series(person)
    arrive(person, account, NEW[8:], each=True)
    assert places(person, bill, OLD + NEW) == ["bill"] * 4 + ["beside"] * 14


def test_a_kept_bill_merged_into_another_confirmed_one_takes_its_refused_dates_along():
    person, account, bill = kept()
    charge(person, account, months(date(2026, 1, 20), 4), description="Synthetic Pool")
    refresh_recurring_series(person)
    pool = confirm_recurring_series(person, RecurringSeries.objects.get(person=person, merchant_key__contains="pool").pk)
    merge_recurring_series(person, bill.pk, pool.pk)
    assert beside(pool, "weekly") == ASKED
    refresh_recurring_series(person)
    assert places(person, pool, OLD + ASKED) == ["bill"] * 4 + ["beside"] * 8


@pytest.mark.parametrize("into", ["the bill", "the suggestion"])
def test_a_suggestion_merged_with_its_bill_is_not_refused_any_more(into):
    person, _account, bill = kept()
    pair = (suggestion(person).pk, bill.pk)
    merged = merge_recurring_series(person, *(pair if into == "the bill" else reversed(pair)))
    for _ in range(2):
        refresh_recurring_series(person)
        assert places(person, merged, OLD + ASKED) == ["bill"] * 12
    keep(person, merged)
    assert [said["beside"] for said in merged.cadence_declined.values() if said["beside"]] == []


# A cadence set by hand that the bill never came at -----------------------------


@in_both_orders
@pytest.mark.parametrize("old,run", [
    (months(date(2010, 1, 14), 4, 3), days(date(2010, 10, 14), 9, 7)[1:]),
    (months(date(2010, 1, 14), 4, 12), months(date(2013, 1, 14), 9, 3)[1:]),
], ids=["quarterly to weekly, then the old one comes back", "annual to quarterly, and the others go on"])
def test_a_cadence_that_the_bill_never_came_at_takes_no_later_charge_that_meets_its_dates_by_chance(old, run, each):
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, run, each=each)
    keep(person, bill, "biweekly")
    came = months(run[-1], 7, 3)[1:]
    arrive(person, account, came, each=each)
    assert not {*came} & {*held_dates(bill)}
    assert any({*came} <= {*held_dates(row)} for row in active(person) if row.pk != bill.pk)


@in_both_orders
def test_a_cadence_set_by_hand_that_the_charges_then_come_at_is_the_bills_also_after_a_gap(each):
    old = months(date(2010, 1, 14), 4, 3)
    person, account = member()
    bill = confirmed(person, account, old)
    arrive(person, account, days(old[-1], 9, 7)[1:], each=each)
    keep(person, bill, "biweekly")
    came = days(date(2011, 3, 3), 4, 14)
    after_a_gap = came[-1] + timedelta(days=5 * 14)
    arrive(person, account, [*came, after_a_gap], each=each)
    assert {*came, after_a_gap} <= {*held_dates(bill)}


# What nobody answered, and how long it takes ----------------------------------


def test_a_bill_made_by_hand_that_nobody_answered_for_is_left_to_detection():
    person, account = member()
    rows = charge(person, account, days(date(2026, 1, 5), 6, 7))
    bill = create_manual_series(person, "Synthetic Own", "monthly", [row.pk for row in rows])
    assert bill.cadence_declined["weekly"]["beside"] == []
    results = []
    for stored in (bill.cadence_declined, None):
        RecurringSeries.objects.filter(pk=bill.pk).update(cadence_declined=stored)
        arrive(person, account, days(date(2026, 2, 16) + timedelta(days=21 * len(results)), 3, 7), each=True)
        results.append(sorted((row.status, row.cadence, row.members.count() - 3 * len(results)) for row in active(person)))
    assert results[0] == results[1]


def test_the_time_of_a_refresh_grows_with_the_later_charges_and_not_with_their_square(monkeypatch):
    """Counts the dates that are measured for them, not seconds."""
    measured = []
    whole = recurring_services._own_after_an_answer
    slops, fixed = recurring_services.step_slops, recurring_services._on_fixed_dates

    def counting(function):
        def run(dates, cadence):
            measured[-1] += len(dates)
            return function(dates, cadence)
        return run

    def deciding(*arguments):
        measured.append(0)
        with monkeypatch.context() as patch:
            patch.setattr(recurring_services, "step_slops", counting(slops))
            patch.setattr(recurring_services, "_on_fixed_dates", counting(fixed))
            return whole(*arguments)

    monkeypatch.setattr(recurring_services, "_own_after_an_answer", deciding)
    old = days(date(2015, 1, 5), 6, 7)
    person, account, _bill = kept(old, days(old[-1], 9, 14)[1:])
    later = days(date(2015, 6, 8), 400, 7)
    arrive(person, account, later[:100], each=False)
    few = measured[-1]
    arrive(person, account, later[100:], each=False)
    assert few < measured[-1] < 5 * few


# What the app does not write -------------------------------------------------


@pytest.mark.parametrize("stored", [
    ["weekly"], "weekly", {"weekly": "2026-04-12"}, {"weekly": {"since": "2026-04-12"}}, {"weekly": None}, {"daily": declined()},
    {"weekly": declined() | {"beside": ["soon"]}}, {"weekly": declined() | {"beside": [7]}}, {"weekly": declined() | {"since": 7}},
], ids=str)
def test_a_stored_answer_of_another_shape_counts_as_none(stored):
    person, account, bill = kept()
    RecurringSeries.objects.filter(pk=bill.pk).update(cadence_declined=stored)
    arrive(person, account, NEW[8:9], each=True)
    bill.refresh_from_db()
    cadence_offers(person, [bill])
    recurring_services.forget_unseen_dates([person])
    keep(person, bill)
    refresh_recurring_series(person)
    assert places(person, bill, OLD) == ["bill"] * 4


def test_a_stored_date_at_the_end_of_the_calendar_does_not_stop_a_refresh():
    person, _account, bill = kept()
    last = declined(ASKED[0], [*ASKED, date(9999, 12, 31)])
    RecurringSeries.objects.filter(pk=bill.pk).update(cadence_declined={"weekly": last})
    refresh_recurring_series(person)
    assert places(person, bill, OLD) == ["bill"] * 4
