"""The app's own guess gives way when the pair it replaced comes back (#1067).

While an amount is mistyped or the match window is narrow, a freed row may match
another equal amount, and the app marks that pair by itself. Once the first pair
fits again it takes its rows back. A pair a member confirmed never gives way.
All rows are synthetic.
"""

import json
from datetime import date

import pytest

from finance import ai_tools
from finance.cash_flow import cash_flow_report
from finance.export import collect_export_tables
from finance.ledger_counting import income_and_spending_totals
from finance.models import (
    Account,
    Category,
    RefundLink,
    RefundLinkDrop,
    Transaction,
    TransactionCorrectionHistory,
    TransferPair,
)
from finance.refund_links import link_refund
from finance.splits import split_transaction, unsplit_transaction
from finance.transfer_pairing import (
    UNPAIRED_REASONS,
    confirm_transfer_pair,
    dismiss_transfer_pair,
    refresh_transfer_pairs,
    set_transfer_window_days,
)
from tests.test_categorization import make_account, make_transaction
from tests.test_transfer_pair_returns import AUTO, CONFIRMED, DISMISSED, SUGGESTED, UNDONE, World

pytestmark = pytest.mark.django_db

MONTHS = (date(2026, 1, 1), date(2026, 1, 31)), (date(2026, 2, 1), date(2026, 2, 28))
TODAY = date(2026, 3, 15)


def _row(world, name, day, amount_minor, description, **account):
    """A row in an account of its own, so it can pair with any other."""
    return make_transaction(
        world.owner, make_account(world.owner, name=f"Synthetic {name}", **account), transaction_date=day,
        amount_minor=amount_minor, description=description,
    )


def _between(one, other):
    return TransferPair.objects.get(leg_a=min(one, other, key=lambda row: row.pk),
                                    leg_b=max(one, other, key=lambda row: row.pk))


def _typo(world, row, *, times=10):
    row.refresh_from_db()
    world.edit(row, amount=f"{row.amount_minor * times / 100:.2f}")


def _fix(world, row, *, times=10):
    row.refresh_from_db()
    world.edit(row, amount=f"{row.amount_minor / times / 100:.2f}")


def _marked():
    return {frozenset(legs) for legs in TransferPair.objects.filter(status__in=(AUTO, CONFIRMED))
            .values_list("leg_a_id", "leg_b_id")}


def _legs(*rows):
    return frozenset(row.pk for row in rows)


def _stored():
    return (list(TransferPair.objects.order_by("pk").values_list("pk", "status", "confidence", "reasons")),
            TransactionCorrectionHistory.objects.count())


def _assert_settled(world):
    """Refreshing again changes nothing, so no two pairs take turns; and no row is left out twice."""
    before = _stored()
    refresh_transfer_pairs(world.owner)
    refresh_transfer_pairs(world.member)
    refresh_transfer_pairs(world.owner)
    assert _stored() == before
    legs = [pk for pair in _marked() for pk in pair]
    assert len(legs) == len(set(legs))


def _shown(person):
    """(income, spending) per month as the ledger, the Cash flow page, the chat tool and the export show it."""
    exported = {row["id"] for row in collect_export_tables(person)["transactions"]
                if not row["excluded_from_income_and_spending"]}
    shown = []
    for start, end in MONTHS:
        totals = income_and_spending_totals(person, date_from=start, date_to=end)
        report = cash_flow_report(person, date_from=start, date_to=end, today=TODAY)
        chat = json.loads(ai_tools.cash_flow_totals(
            person, {"date_from": start.isoformat(), "date_to": end.isoformat()}
        ).text)
        amounts = Transaction.objects.filter(
            pk__in=exported, transaction_date__range=(start, end)
        ).values_list("amount_minor", flat=True)
        shown.append({
            "ledger": (totals.income_minor, totals.spending_minor),
            "page": (report.summary.income_minor, report.summary.spending_minor),
            "chat": (chat["income_minor"], chat["spending_minor"]),
            "export": (sum(a for a in amounts if a > 0), -sum(a for a in amounts if a < 0)),
        })
    return shown


class RentWorld(World):
    """The transfer leaves on 30 January and arrives on 1 February; a rent cheque of the same amount follows."""

    def __init__(self, **rent_account):
        super().__init__()
        TransferPair.objects.all().delete()
        TransactionCorrectionHistory.objects.all().delete()
        Transaction.objects.filter(pk=self.out.pk).update(transaction_date=date(2026, 1, 30))
        Transaction.objects.filter(pk=self.into.pk).update(transaction_date=date(2026, 2, 1))
        self.rent = _row(self, "Third", date(2026, 2, 3), -50000, "SYN RENT CHEQUE", **rent_account)
        refresh_transfer_pairs(self.owner)
        assert self.pair.status == SUGGESTED
        confirm_transfer_pair(self.owner, self.pair.pk)

    @property
    def guess(self):
        return _between(self.into, self.rent)


# What the independent check found --------------------------------------------


def test_the_rent_cheque_counts_again_after_the_typo_is_corrected():
    world = RentWorld()
    before = _shown(world.owner)
    assert [set(month.values()) for month in before] == [{(0, 0)}, {(0, 50000)}]

    _typo(world, world.out)
    assert (world.pair.status, world.guess.status) == (UNDONE, AUTO)
    assert _shown(world.owner) != before
    _fix(world, world.out)

    assert (world.pair.status, world.guess.status) == (CONFIRMED, UNDONE)
    assert _shown(world.owner) == before
    _assert_settled(world)
    assert _shown(world.owner) == before


def test_the_same_rows_are_paired_again_though_an_equal_credit_arrived():
    world = World()
    Transaction.objects.filter(pk=world.out.pk).update(transaction_date=date(2026, 1, 30))
    Transaction.objects.filter(pk=world.into.pk).update(transaction_date=date(2026, 2, 2))
    pay = _row(world, "Third", date(2026, 1, 30), 50000, "SYN PAYROLL")
    refresh_transfer_pairs(world.owner, transaction_ids=[pay.pk])
    before = _shown(world.owner)
    assert world.pair.status == AUTO

    set_transfer_window_days(world.owner, 0)
    assert _between(world.out, pay).status == AUTO
    set_transfer_window_days(world.owner, 5)

    assert _marked() == {_legs(world.out, world.into)}
    assert _shown(world.owner) == before
    _assert_settled(world)


def test_the_app_guesses_again_when_the_first_pair_is_un_paired_again():
    world = RentWorld()
    for _round in range(3):
        _typo(world, world.out)
        assert (world.pair.status, world.guess.status) == (UNDONE, AUTO)
        _assert_settled(world)
        _fix(world, world.out)
        assert (world.pair.status, world.guess.status) == (CONFIRMED, UNDONE)
        _assert_settled(world)


# Who came first ---------------------------------------------------------------


@pytest.mark.parametrize("fixed", ["first pair first", "guess first"])
def test_the_first_pair_ends_up_paired_whichever_typo_is_corrected_first(fixed):
    """Both the first pair and the guess were un-paired by a typo; only one of them can hold the shared row."""
    world = RentWorld()
    before = _shown(world.owner)
    _typo(world, world.out)
    _typo(world, world.rent)
    assert _marked() == set()
    for row in (world.out, world.rent) if fixed == "first pair first" else (world.rent, world.out):
        _fix(world, row)
        _assert_settled(world)

    assert _marked() == {_legs(world.out, world.into)}
    assert _shown(world.owner) == before


@pytest.mark.parametrize("fixed", ["first pair first", "guess first"])
def test_an_auto_marked_first_pair_is_not_pushed_out_by_a_later_guess(fixed):
    """As above, with a first pair the app marked: neither has a member's confirmation to tell them apart."""
    world = World()
    second = _row(world, "Third", date(2026, 1, 4), -50000, "Synthetic online transfer to savings")
    refresh_transfer_pairs(world.owner, transaction_ids=[second.pk])
    assert _marked() == {_legs(world.out, world.into)}
    _typo(world, world.out)
    assert _marked() == {_legs(second, world.into)}
    _typo(world, second)
    for row in (world.out, second) if fixed == "first pair first" else (second, world.out):
        _fix(world, row)
        _assert_settled(world)

    assert _marked() == {_legs(world.out, world.into)}


@pytest.mark.parametrize("order", [(0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0)])
def test_a_chain_of_three_ends_at_the_first_pair_in_every_order(order):
    world = World()
    debits = [world.out] + [
        _row(world, name, date(2026, 1, 4), -50000, "Synthetic online transfer to savings")
        for name in ("Third", "Fourth")
    ]
    refresh_transfer_pairs(world.owner)
    for debit in debits:
        _typo(world, debit)
    for index in order:
        _fix(world, debits[index])
        _assert_settled(world)

    assert _marked() == {_legs(world.out, world.into)}


@pytest.mark.parametrize("fixed", [(0, 1), (1, 0)])
def test_a_guess_between_the_rows_of_two_first_pairs_gives_way_to_both(fixed):
    world = World()
    debit = _row(world, "Third", date(2026, 1, 2), -50000, "Synthetic online transfer to savings")
    credit = _row(world, "Fourth", date(2026, 1, 3), 50000, "Synthetic online transfer from checking")
    TransferPair.objects.all().delete()
    # Every match would be ambiguous, so the member settled which rows belong together.
    firsts = [_legs(world.out, world.into), _legs(debit, credit)]
    for one, other in ((world.out, world.into), (debit, credit)):
        pair = TransferPair.objects.create(
            leg_a=min(one, other, key=lambda row: row.pk), leg_b=max(one, other, key=lambda row: row.pk),
            status=SUGGESTED, kind="transfer", confidence="low", reasons=["synthetic"],
        )
        confirm_transfer_pair(world.owner, pair.pk)
    before = _shown(world.owner)
    typos = (world.out, 10), (credit, 100)
    for row, times in typos:
        _typo(world, row, times=times)
    assert _marked() == {_legs(debit, world.into)}

    _fix(world, typos[fixed[0]][0], times=typos[fixed[0]][1])
    assert _marked() == {firsts[fixed[0]]}
    _assert_settled(world)
    _fix(world, typos[fixed[1]][0], times=typos[fixed[1]][1])

    assert _marked() == set(firsts)
    assert _shown(world.owner) == before
    _assert_settled(world)


# A member's confirmation ------------------------------------------------------


def _auto_first_and_confirmed_second():
    """The app marked out and into; while out was mistyped, a member confirmed into with another debit."""
    world = World()
    Transaction.objects.filter(pk=world.into.pk).update(description="SYN MOVE IN")
    _typo(world, world.out)
    second = _row(world, "Third", date(2026, 1, 4), -50000, "SYN MOVE")
    refresh_transfer_pairs(world.owner, transaction_ids=[second.pk])
    confirm_transfer_pair(world.owner, _between(second, world.into).pk)
    return world, second


def test_a_confirmed_pair_never_gives_way():
    world, second = _auto_first_and_confirmed_second()
    _fix(world, world.out)
    assert _marked() == {_legs(second, world.into)}
    assert world.pair.status == UNDONE
    _assert_settled(world)

    # The first pair returns while the confirmed one does not fit, and then gives way to it.
    _typo(world, second)
    assert _marked() == {_legs(world.out, world.into)}
    _assert_settled(world)
    _fix(world, second)
    assert _marked() == {_legs(second, world.into)}
    assert _between(second, world.into).status == CONFIRMED
    _assert_settled(world)


def test_of_two_confirmed_pairs_the_one_that_held_the_row_last_returns():
    world, second = _auto_first_and_confirmed_second()
    TransferPair.objects.filter(pk=world.pair.pk).update(
        reasons=[UNPAIRED_REASONS[CONFIRMED] if "un-paired" in reason else reason for reason in world.pair.reasons]
    )
    _fix(world, world.out)
    assert _marked() == {_legs(second, world.into)}
    joint = make_account(world.owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD,
                         household=world.household, share_mode=Account.ShareMode.CO_OWNED)
    Transaction.objects.filter(pk=world.into.pk).update(account=joint)
    # The member sees no pair on the shared row, so they can split it; that un-pairs it for the owner.
    dining, shopping = (Category.objects.get(household=world.household, name=name) for name in ("Dining", "Shopping"))
    split_transaction(world.member, world.into.pk, [
        {"amount_minor": 20000, "category_id": dining.pk}, {"amount_minor": 30000, "category_id": shopping.pk},
    ])
    assert _marked() == set()

    unsplit_transaction(world.member, world.into.pk, dining.pk)

    assert _marked() == {_legs(second, world.into)}
    _assert_settled(world)


def test_a_match_a_member_dismissed_stays_dismissed_while_the_first_pair_comes_and_goes():
    world = World()
    Transaction.objects.filter(pk=world.into.pk).update(description="SYN MOVE IN")
    _typo(world, world.out)
    second = _row(world, "Third", date(2026, 1, 4), -50000, "SYN MOVE")
    refresh_transfer_pairs(world.owner, transaction_ids=[second.pk])
    dismiss_transfer_pair(world.owner, _between(second, world.into).pk)
    for _round in range(2):
        _fix(world, world.out)
        assert _marked() == {_legs(world.out, world.into)}
        _typo(world, world.out)
        assert _marked() == set()
        assert _between(second, world.into).status == DISMISSED
        _assert_settled(world)


def test_a_first_pair_that_may_only_be_suggested_takes_no_row_from_a_marked_pair():
    world = World()
    _typo(world, world.out)
    second = _row(world, "Third", date(2026, 1, 4), -50000, "Synthetic online transfer to savings")
    refresh_transfer_pairs(world.owner, transaction_ids=[second.pk])
    Transaction.objects.filter(pk=world.into.pk).update(description="SYN MOVE IN")

    world.edit(world.out, amount="-500.00", description="SYN MOVE OUT")

    assert _marked() == {_legs(second, world.into)}
    assert world.pair.status == UNDONE
    _assert_settled(world)


# The guess's other row ----------------------------------------------------------


def _shared_rent():
    member_joint = {"scope": Account.Scope.HOUSEHOLD, "share_mode": Account.ShareMode.CO_OWNED}
    world = RentWorld.__new__(RentWorld)
    World.__init__(world)
    TransferPair.objects.all().delete()
    TransactionCorrectionHistory.objects.all().delete()
    joint = make_account(world.owner, name="Synthetic Joint", household=world.household, **member_joint)
    world.rent = make_transaction(
        world.owner, joint, transaction_date=date(2026, 1, 5), amount_minor=-50000, description="SYN RENT CHEQUE",
    )
    refresh_transfer_pairs(world.owner)
    assert world.pair.status == SUGGESTED
    confirm_transfer_pair(world.owner, world.pair.pk)
    return world, joint


def test_a_refund_link_the_guess_dropped_for_a_member_is_back():
    world, joint = _shared_rent()
    refund = make_transaction(world.member, joint, transaction_date=date(2026, 1, 6), amount_minor=1500)
    link_refund(world.member, refund.pk, world.rent.pk)
    before = _shown(world.owner), _shown(world.member)

    _typo(world, world.out)
    assert world.guess.status == AUTO
    assert list(RefundLinkDrop.objects.values_list("person_id", flat=True)) == [world.owner.pk]
    _fix(world, world.out)

    assert not RefundLinkDrop.objects.exists()
    assert RefundLink.objects.get().refund_id == refund.pk
    assert (_shown(world.owner), _shown(world.member)) == before
    _assert_settled(world)


@pytest.mark.parametrize("downgraded", [False, True], ids=["marked", "marked, then a suggestion"])
def test_a_member_who_sees_one_row_of_the_guess_learns_nothing(downgraded):
    """The history of a guess stays hidden from who cannot see its other row, also after it gave way."""
    world, _joint = _shared_rent()

    def seen():
        history = TransactionCorrectionHistory.objects.visible_to(world.member)
        exported = json.dumps(collect_export_tables(world.member), default=str)
        return list(history.values_list("transaction_id", "field_name", "new_description")), exported

    before = seen()
    _typo(world, world.out)
    assert world.guess.status == AUTO
    if downgraded:
        world.edit(world.into, description="SYN IN")
        assert world.guess.status == SUGGESTED
    _fix(world, world.out)

    assert _marked() == {_legs(world.out, world.into)}
    assert seen() == before


def test_a_guess_on_another_members_pair_gives_way_too():
    """The owner's window change un-pairs the member's private row, and the owner's own row takes its place."""
    world = World()
    TransferPair.objects.all().delete()
    joint = make_account(world.owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD,
                         household=world.household, share_mode=Account.ShareMode.CO_OWNED)
    shared = make_transaction(world.owner, joint, transaction_date=date(2026, 1, 10), amount_minor=-70000,
                              description="Synthetic online transfer to savings")
    private = make_transaction(world.member, make_account(world.member, name="Synthetic Private"),
                               transaction_date=date(2026, 1, 12), amount_minor=70000, description="SYN IN")
    refresh_transfer_pairs(world.member)
    own = make_transaction(world.owner, world.savings, transaction_date=date(2026, 1, 10), amount_minor=70000,
                           description="SYN BONUS")
    refresh_transfer_pairs(world.owner)
    before = _shown(world.owner), _shown(world.member)
    assert _legs(shared, private) in _marked()

    set_transfer_window_days(world.owner, 0)
    assert _legs(shared, own) in _marked()
    set_transfer_window_days(world.owner, 5)

    assert _legs(shared, private) in _marked() and _legs(shared, own) not in _marked()
    assert (_shown(world.owner), _shown(world.member)) == before
    _assert_settled(world)
