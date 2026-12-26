"""A member's decision about a transfer pair stands, whatever the app does with its rows (#1067).

The rule is in docs/requirements.md, "Which transfer pair holds a row".
tests/test_transfer_decision_sequences.py goes through every sequence of steps;
these are the cases a person would tell. All rows are synthetic.
"""

import json
from datetime import UTC, date, datetime

import pytest
from django.test import Client
from django.urls import reverse

from finance import ai_tools
from finance.chat.cleanup_cards import transfer_suggestions
from finance.export import collect_export_tables
from finance.models import Account, AuditEvent, Transaction, TransactionCorrectionHistory, TransferPair
from finance.transfer_pairing import (
    confirm_transfer_pair,
    refresh_transfer_pairs,
    restore_transfer_pair,
    set_transfer_window_days,
    undo_transfer_pair,
)
from tests.test_categorization import make_account, make_transaction
from tests.test_transfer_pair_guesses import (
    RentWorld,
    _assert_settled,
    _between,
    _fix,
    _legs,
    _marked,
    _row,
    _shared_rent,
    _shown,
    _typo,
)
from tests.test_transfer_pair_returns import AUTO, CONFIRMED, SUGGESTED, UNDONE, World

pytestmark = pytest.mark.django_db


def _click(world, action, pair, person=None):
    client = Client()
    client.force_login((person or world.owner).user)
    response = client.post(reverse("transfer-review"), {"action": action, "pair_id": pair.pk})
    assert response.status_code == 302


# An Undo is about its own pair ------------------------------------------------


def test_a_confirmed_pair_returns_as_confirmed_after_the_wrong_guess_was_undone():
    world = RentWorld()
    before = _shown(world.owner)
    _typo(world, world.out)
    assert world.guess.status == AUTO
    _click(world, "undo", world.guess)

    _fix(world, world.out)

    assert world.pair.status == CONFIRMED and world.guess.status == UNDONE
    assert _shown(world.owner) == before
    _assert_settled(world)


def test_a_confirmed_pair_beside_an_undone_guess_survives_a_typo():
    world = RentWorld()
    _typo(world, world.out)
    undo_transfer_pair(world.owner, world.guess.pk)
    Transaction.objects.filter(pk=world.out.pk).update(amount_minor=-50000)
    TransferPair.objects.filter(pk=world.pair.pk).update(status=SUGGESTED, reasons=[])
    confirm_transfer_pair(world.owner, world.pair.pk)
    before = _shown(world.owner)
    _assert_settled(world)

    _typo(world, world.out)
    _fix(world, world.out)

    assert world.pair.status == CONFIRMED
    assert _shown(world.owner) == before
    _assert_settled(world)


def test_another_members_undo_of_a_pair_the_owner_cannot_see_leaves_the_owners_pair_confirmed():
    world = World(wording=False)
    TransferPair.objects.all().delete()
    joint = make_account(world.owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD,
                         household=world.household, share_mode=Account.ShareMode.CO_OWNED)
    Transaction.objects.filter(pk=world.into.pk).update(account=joint)
    refresh_transfer_pairs(world.owner)
    confirm_transfer_pair(world.owner, world.pair.pk)
    private = make_transaction(world.member, make_account(world.member, name="Synthetic Private"),
                               transaction_date=date(2026, 1, 3), amount_minor=-50000,
                               description="Synthetic online transfer")
    _typo(world, world.out)
    refresh_transfer_pairs(world.member)
    hidden = _between(private, world.into)
    assert hidden.status == AUTO
    _click(world, "undo", hidden, world.member)

    _fix(world, world.out)

    assert world.pair.status == CONFIRMED
    _assert_settled(world)


# The latest decision holds the row --------------------------------------------


def _two_confirmed():
    """The transfer was confirmed first; the rent cheque's pair on the same credit was confirmed last."""
    world = RentWorld()
    # Without wording the second pair is only suggested, and the member confirms it.
    Transaction.objects.filter(pk=world.into.pk).update(description="SYN MOVE IN")
    Transaction.objects.filter(pk=world.out.pk).update(description="SYN MOVE OUT")
    _typo(world, world.out)
    assert world.guess.status == SUGGESTED
    confirm_transfer_pair(world.owner, world.guess.pk)
    _fix(world, world.out)
    assert world.guess.status == CONFIRMED and world.pair.status == UNDONE
    return world


def test_the_pair_confirmed_last_returns_after_its_own_typo():
    world = _two_confirmed()
    before = _shown(world.owner)

    _typo(world, world.rent)
    assert world.pair.status == CONFIRMED  # nothing newer wants the row now
    _assert_settled(world)
    _fix(world, world.rent)

    assert world.guess.status == CONFIRMED and world.pair.status == UNDONE
    assert _shown(world.owner) == before
    _assert_settled(world)


def test_restore_is_a_decision_like_confirm():
    world = _two_confirmed()
    undo_transfer_pair(world.owner, world.guess.pk)
    refresh_transfer_pairs(world.owner)
    assert world.pair.status == CONFIRMED
    undo_transfer_pair(world.owner, world.pair.pk)
    restore_transfer_pair(world.owner, world.guess.pk)
    _typo(world, world.rent)
    restore_transfer_pair(world.owner, world.pair.pk)  # now the first pair is the latest decision

    _fix(world, world.rent)
    assert _marked() == {_legs(world.out, world.into)}
    _assert_settled(world)
    _typo(world, world.out)
    assert _marked() == {_legs(world.rent, world.into)}
    _fix(world, world.out)
    assert _marked() == {_legs(world.out, world.into)}
    _assert_settled(world)


def _rows_in_a_chain():
    """Equal amounts whose rows fit in the pairs a-x, a-b, b-y, y-z and z-w. Both members see a and b, the owner
    alone sees x, and the member alone y, z and w. Returns also how to correct or mistype a row, and how to confirm
    a pair while all other rows are mistyped."""
    world = World(wording=False)
    TransferPair.objects.all().delete()
    Transaction.objects.filter(pk__in=(world.out.pk, world.into.pk)).delete()
    joint = make_account(world.owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD,
                         household=world.household, share_mode=Account.ShareMode.CO_OWNED)
    second = make_account(world.owner, name="Synthetic Second Joint", scope=Account.Scope.HOUSEHOLD,
                          household=world.household, share_mode=Account.ShareMode.CO_OWNED)
    on = {"transaction_date": date(2026, 1, 5), "description": "SYN MOVE"}
    a = make_transaction(world.owner, joint, amount_minor=-50000, **on)
    b = make_transaction(world.owner, second, amount_minor=50000, **on)
    x = make_transaction(world.owner, world.savings, amount_minor=50000, **on)
    y, z, w = (
        make_transaction(world.member, make_account(world.member, name=f"Synthetic Private {name}"),
                         amount_minor=amount, **on)
        for name, amount in (("y", -50000), ("z", 70005), ("w", -70006))
    )
    rows = {"a": a, "b": b, "x": x, "y": y, "z": z, "w": w}

    def set_amount(name, right):
        row = rows[name]
        wrong = {"a": -70001, "b": 70002, "x": 70003, "y": -70004, "z": 70005, "w": -70006}
        amount = (50000 if wrong[name] > 0 else -50000) if right else wrong[name]
        Transaction.objects.filter(pk=row.pk).update(amount_minor=amount)
        for person in (world.owner, world.member):
            refresh_transfer_pairs(person)

    def confirm(one, other, person):
        for name in rows:
            if name not in (one, other):
                set_amount(name, right=False)
        set_amount(one, right=True)
        set_amount(other, right=True)
        refresh_transfer_pairs(person)
        pair = _between(rows[one], rows[other])
        if pair.status == SUGGESTED:
            confirm_transfer_pair(person, pair.pk)
        assert pair.status in (SUGGESTED, CONFIRMED)

    return world, rows, set_amount, confirm


def test_of_three_confirmed_pairs_a_freed_row_goes_to_the_latest_one():
    world, rows, set_amount, confirm = _rows_in_a_chain()
    confirm("a", "x", world.owner)
    confirm("a", "b", world.owner)
    confirm("b", "y", world.member)
    for name in "abxy":
        set_amount(name, right=True)
    outer = {_legs(rows["a"], rows["x"]), _legs(rows["b"], rows["y"])}
    assert _marked() == outer

    set_amount("y", right=False)
    assert _marked() == {_legs(rows["a"], rows["b"])}  # decided after a-x, which had come back
    _assert_settled(world)

    set_amount("y", right=True)
    assert _marked() == outer
    _assert_settled(world)


# A pair the app marked comes back too --------------------------------------------


@pytest.mark.parametrize("older_pair_confirmed", [True, False])
def test_a_typo_in_the_cheque_keeps_the_other_transfer(older_pair_confirmed):
    """The older confirmed pair takes a row of a pair the app marked, only for as long as the cheque is mistyped."""
    world = World(wording=False)  # out -500.00 on 1 January, into +500.00 on the 4th
    cheque = _row(world, "Third", date(2026, 1, 6), -50000, "SYN RENT CHEQUE")
    if older_pair_confirmed:
        _click(world, "confirm", world.pair)
    _typo(world, world.out)
    refresh_transfer_pairs(world.owner)
    _click(world, "confirm", _between(world.into, cheque))  # the later decision holds `into`
    _typo(world, world.into, times=7)
    _fix(world, world.out)
    arrived = _row(world, "Fourth", date(2025, 12, 30), 50000, "Synthetic online transfer",
                   account_type=Account.Type.SAVINGS)
    refresh_transfer_pairs(world.owner, transaction_ids=[arrived.pk])  # marks out + arrived
    _fix(world, world.into, times=7)
    before = _marked(), world.totals()
    assert len(before[0]) == 2 and before[1] == (0, 0)

    _typo(world, cheque)
    if older_pair_confirmed:
        assert _marked() == {_legs(world.out, world.into)}
        _assert_settled(world)
    _fix(world, cheque)

    assert (_marked(), world.totals()) == before
    _assert_settled(world)


def _bare_world():
    world = World(wording=False)
    TransferPair.objects.all().delete()
    Transaction.objects.all().delete()
    return world


def _arrives(world, name, amount_minor, *, wording=False):
    row = _row(world, name, date(2026, 1, 5), amount_minor, "Synthetic online transfer" if wording else "SYN MOVE")
    refresh_transfer_pairs(world.owner, transaction_ids=[row.pk])
    return row


def test_a_pair_pushed_out_by_an_older_one_of_the_app_comes_back():
    """a-b is confirmed. The app marks a-d while b is mistyped, and d-e while a is."""
    world = _bare_world()
    a, b = _arrives(world, "a", -50000), _arrives(world, "b", 50000)
    confirm_transfer_pair(world.owner, _between(a, b).pk)
    _typo(world, b)
    d = _arrives(world, "d", 50000, wording=True)
    _typo(world, a, times=7)
    e = _arrives(world, "e", -50000)
    _fix(world, b)
    _fix(world, a, times=7)
    before = _marked(), world.totals()
    assert before == ({_legs(a, b), _legs(d, e)}, (0, 0))

    _typo(world, b)
    assert _marked() == {_legs(a, d)}  # marked before d-e
    _assert_settled(world)
    _fix(world, b)

    assert (_marked(), world.totals()) == before
    _assert_settled(world)


def test_an_old_suggestion_the_app_marks_late_does_not_go_before_a_pair_marked_earlier():
    world = _bare_world()
    d, a, f = _arrives(world, "d", 50000), _arrives(world, "a", -50000), _arrives(world, "f", -50000, wording=True)
    old = _between(a, d)
    Transaction.objects.filter(pk=a.pk).update(description="Synthetic online transfer")
    assert old.status == SUGGESTED
    _typo(world, a)
    assert _marked() == {_legs(d, f)}
    _fix(world, a)
    before = _marked(), world.totals()

    _typo(world, f)
    assert _marked() == {_legs(a, d)} and _between(a, d).created_at > _between(d, f).created_at
    _fix(world, f)

    assert (_marked(), world.totals()) == before == ({_legs(d, f)}, (0, 50000))
    _assert_settled(world)


# The Transfers page (#635) ------------------------------------------------------


def test_an_undo_on_the_transfers_page_brings_no_other_pair_back_under_the_cursor():
    world = _two_confirmed()
    other = _row(world, "Fourth", date(2026, 2, 10), -900, "SYN SMALL OUT"), _row(
        world, "Fifth", date(2026, 2, 10), 900, "SYN SMALL IN")
    refresh_transfer_pairs(world.owner)
    confirm_transfer_pair(world.owner, _between(*other).pk)
    page = reverse("transfer-review")
    client = Client()
    client.force_login(world.owner.user)

    def excluded(html):
        return [pair.pk for pair in html.context["exclusions"]]

    before = excluded(client.get(page))
    assert world.pair.pk not in before
    shown = client.post(page, {"action": "undo", "pair_id": world.guess.pk}, follow=True)
    assert excluded(shown) == before
    # Any later click of the same visit, also on a pair nearby, leaves the rows where they are.
    here = shown.redirect_chain[-1][0]
    for action, pair in (("restore", world.guess), ("undo", world.guess), ("undo", _between(*other))):
        shown = client.post(here, {"action": action, "pair_id": pair.pk}, follow=True)
        assert excluded(shown) == before
        assert world.pair.status == UNDONE

    refresh_transfer_pairs(world.owner)  # as the next edit, import or sync does

    assert world.pair.status == CONFIRMED and world.guess.status == UNDONE
    _assert_settled(world)


# Rows the member cannot see -----------------------------------------------------


@pytest.mark.parametrize("first", ["owner", "member"])
def test_a_full_refresh_gives_the_same_pairs_whoever_starts_it(first):
    """What the owner's rows are paired with depends on a pair two steps away, on rows the owner cannot see."""
    world, rows, _set_amount, confirm = _rows_in_a_chain()
    confirm("a", "b", world.owner)
    confirm("b", "y", world.member)
    confirm("y", "z", world.member)
    confirm("z", "w", world.member)
    # All rows are right again, and nothing has refreshed since.
    Transaction.objects.filter(pk__in=[rows[name].pk for name in "ay"]).update(amount_minor=-50000)
    Transaction.objects.filter(pk=rows["b"].pk).update(amount_minor=50000)
    # The last decision holds z, so y-z waits, b-y holds b, and a-b waits.
    expected = {_legs(rows["b"], rows["y"]), _legs(rows["z"], rows["w"])}

    order = (world.owner, world.member) if first == "owner" else (world.member, world.owner)
    for person in order:
        refresh_transfer_pairs(person)
        assert _marked() == expected
    set_transfer_window_days(order[0], 0)
    assert _marked() == expected
    _assert_settled(world)


def test_a_member_who_sees_only_the_shared_row_learns_nothing_new_when_the_latest_pair_takes_it():
    world, _joint = _shared_rent()
    seen = TransactionCorrectionHistory.objects.visible_to(world.member)
    before = list(seen.values_list("transaction_id", "field_name"))
    _typo(world, world.out)
    _click(world, "undo", world.guess)
    _fix(world, world.out)
    assert world.pair.status == CONFIRMED
    assert list(seen.values_list("transaction_id", "field_name")) == before


# The stored time of a decision --------------------------------------------------


def _forget_times():
    """As for pairs confirmed before migration 0109."""
    TransferPair.objects.update(decided_at=None)


def test_a_pair_without_a_time_takes_its_rows_back_from_a_guess():
    world = RentWorld()
    _forget_times()
    _typo(world, world.out)
    assert world.guess.status == AUTO
    _fix(world, world.out)
    assert _marked() == {_legs(world.out, world.into)}
    assert world.pair.decided_at is None  # returning is no decision
    _assert_settled(world)


def test_between_pairs_without_a_time_the_one_that_holds_the_row_keeps_it():
    world = _two_confirmed()
    _forget_times()
    _typo(world, world.rent)
    assert world.pair.status == CONFIRMED
    _fix(world, world.rent)
    assert world.pair.status == CONFIRMED and world.guess.status == UNDONE
    _assert_settled(world)


@pytest.mark.parametrize("timed", ["pair", "guess"])
def test_a_pair_with_a_time_goes_before_one_without(timed):
    world = _two_confirmed()
    TransferPair.objects.exclude(pk=getattr(world, timed).pk).update(decided_at=None)
    for row in (world.rent, world.out, world.into):
        _typo(world, row)
        _fix(world, row)
        assert getattr(world, timed).status == CONFIRMED
        _assert_settled(world)


def test_of_two_decisions_at_the_same_moment_the_later_pair_always_has_the_row():
    world = _two_confirmed()
    TransferPair.objects.update(decided_at=world.pair.decided_at)
    last = max(world.pair, world.guess, key=lambda pair: pair.pk)
    for row in (world.rent, world.out, world.into, world.rent):
        _typo(world, row)
        _fix(world, row)
        last.refresh_from_db()
        assert last.status == CONFIRMED
        _assert_settled(world)


def test_only_confirm_and_restore_set_the_time():
    world = World()
    assert world.pair.status == AUTO and world.pair.decided_at is None
    _typo(world, world.out)
    _fix(world, world.out)
    undo_transfer_pair(world.owner, world.pair.pk)
    assert world.pair.decided_at is None
    restore_transfer_pair(world.owner, world.pair.pk)
    restored = world.pair.decided_at
    assert restored is not None
    _typo(world, world.out)
    _fix(world, world.out)
    assert world.pair.status == CONFIRMED and world.pair.decided_at == restored


def test_the_time_of_a_decision_shows_nowhere():
    """It would tell a member of a decision about a pair whose other row they cannot see."""
    world, _joint = _shared_rent()
    moment = datetime(2031, 7, 19, 3, 14, 15, 926535, tzinfo=UTC)
    TransferPair.objects.update(decided_at=moment)
    _typo(world, world.out)
    _fix(world, world.out)
    assert world.pair.decided_at == moment
    for person in (world.owner, world.member):
        client = Client()
        client.force_login(person.user)
        shown = [json.dumps(collect_export_tables(person), default=str)]
        shown += [client.get(url).content.decode() for url in (
            reverse("transfer-review"), reverse("transaction-list"), reverse("transaction-edit", args=(world.into.pk,)),
        ) if person == world.owner or url != reverse("transaction-edit", args=(world.into.pk,))]
        shown += [repr(list(TransactionCorrectionHistory.objects.visible_to(person).values())),
                  repr(list(AuditEvent.objects.values()))]
        shown += [transfer_suggestions(person, {}).text, ai_tools.list_transactions(person, {}).text]
        for text in shown:
            assert "decided_at" not in text and "2031" not in text and "926535" not in text
