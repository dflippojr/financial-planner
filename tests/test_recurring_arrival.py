"""The bills of one merchant do not depend on how its charges arrive (#1104). Random layouts of synthetic data."""

import random
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from finance.models import RecurringSeries
from finance.recurring_services import cancel_recurring_series, confirm_recurring_series, refresh_recurring_series
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD
from tests.recurring_chains import chains_taken_side_by_side
from tests.test_recurring_two_prices import Card, at, charge, dollars_of

pytestmark = pytest.mark.django_db

LAYOUTS = 60
# Layouts that still end differently: two bills change price or end within a month of each other, the first one cancelled.
# test_two_bills_that_change_together states what happens in layout 49.
DIFFERENT = {11, 49}


def layout(seed):
    """(the charges of each bill, how many months are known at first, the month in which the first bill is cancelled)."""
    draw = random.Random(seed)
    known, new = draw.randint(4, 6), draw.randint(2, 4)
    bills = []
    for price in draw.sample([40, 60, 90, 150, 210], draw.choice([1, 2, 2, 3])):
        end, later_price = known + new, price
        change = draw.choice(["none", "none", "ends", "ends", "price"])
        if change == "ends":
            end = known + draw.choice([0, 0, 1])
        elif change == "price":
            later_price = price * 3 // 2
        turn = known + draw.choice([0, 1])
        bills.append([(month, price if month < turn else later_price) for month in range(draw.choice([0, 0, 1]), end)])
    return bills, known, draw.choice([None, None, known - 1, known, known + 1])


def bills_after(seed, *, together):
    """[(status, cancelled, prices)] of the member's bills once every charge has arrived, in one import or in one a month."""
    bills, known, cancelled_in = layout(seed)
    charges = sorted(set().union(*bills))
    first, later = [item for item in charges if item[0] < known], [item for item in charges if item[0] >= known]
    member = ledger.make_member("together" if together else "apart")
    card = ledger.make_account(member, "credit_card")
    ledger.import_rows(member, card, APPLE_CARD, [charge(*item) for item in first])
    refresh_recurring_series(member)
    for series in RecurringSeries.objects.filter(person=member):
        confirm_recurring_series(member, series.pk)
    if cancelled_in is not None:
        series = RecurringSeries.objects.get(person=member, typical_amount_minor=-100 * bills[0][0][1])
        with patch("django.utils.timezone.now", return_value=datetime(2025, cancelled_in + 1, 20, tzinfo=UTC)):
            cancel_recurring_series(member, series.pk)

    months = sorted({month for month, _dollars in later})
    for batch in [months] if together else [[month] for month in months]:
        ledger.import_rows(member, card, APPLE_CARD, [charge(*item) for item in later if item[0] in batch])
        refresh_recurring_series(member)
    return sorted(
        (series.status, series.cancelled_at is not None, dollars_of(series))
        for series in RecurringSeries.objects.filter(person=member, is_active=True)
    )


@pytest.mark.parametrize("seed", range(LAYOUTS))
def test_one_import_ends_like_one_import_a_month(seed):
    with chains_taken_side_by_side() as wrong:
        at_once, one_by_one = (bills_after(seed, together=together) for together in (True, False))

    assert wrong == []
    assert (at_once == one_by_one) == (seed not in DIFFERENT)


@pytest.mark.parametrize("together", [True, False], ids=["at once", "one by one"])
def test_two_bills_that_change_together(together):
    """Layout 49: 90.00 never changes, 150.00 ends after month 4, and 40.00 rises to 60.00 then and is cancelled in month 5.

    Month by month every bill is right, and 60.00 is a new entry. One import mixes 90.00 with both, as before #1104.
    """
    cancelled = ("confirmed", True, [40] * 3)
    if together:
        mixed = [("confirmed", False, [90] * 5 + [60] * 2), ("confirmed", False, [150] * 4 + [90] * 2)]
        assert bills_after(49, together=True) == [*mixed, cancelled]
    else:
        right = [("confirmed", False, [90] * 7), ("confirmed", False, [150] * 4)]
        assert bills_after(49, together=False) == [*right, cancelled, ("possible", False, [60] * 2)]


@pytest.mark.parametrize("together", [True, False], ids=["at once", "one by one"])
@pytest.mark.parametrize(
    ("cancelled", "other", "day", "back_at_once"),
    [(40, 90, 5, False), (60, 40, 5, True), (40, 90, 4, True), (60, 40, 6, False)],
    ids=["cheaper", "dearer", "cheaper, due a day earlier", "dearer, due a day later"],
)
def test_the_price_of_a_cancelled_bill_returns_while_the_other_stops(cancelled, other, day, back_at_once, together):
    """The other known difference: the first charge from after the cancel, alone, can only be the cancelled bill's.

    In one import nobody can tell whether the other bill changed its price. The due days and the prices decide, as on main.
    """
    pool = [(month, cancelled, day) for month in range(6)]
    card = Card(gym=at(other, *range(4)), pool=pool[:4])
    card.cancel("pool", 3)

    for batch in [pool[4:]] if together else [pool[4:5], pool[5:]]:
        card.add(*batch)

    if together and not back_at_once:
        assert (card.bills(), card.resumed()) == ({"gym": [other] * 4 + [cancelled] * 2, "pool": [cancelled] * 4}, [])
    else:
        assert (card.bills(), card.resumed()) == ({"gym": [other] * 4, "pool": [cancelled] * 6}, ["pool"])
