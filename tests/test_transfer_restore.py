"""Undo keeps a transfer pair in place, and an undone pair can be restored (#635)."""

import re
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance.audit_models import AuditEvent
from finance.cash_flow import cash_flow_report, selected_accounts
from finance.ledger_counting import income_and_spending_totals
from finance.models import Account, Transaction, TransactionCorrectionHistory, TransferPair
from finance.transfer_pairing import refresh_transfer_pairs, undo_transfer_pair
from tests.test_categorization import make_account, make_household, make_person, make_transaction

pytestmark = pytest.mark.django_db

FORM = re.compile(r"<form method=\"post\"[^>]*>(.*?)</form>", re.DOTALL)
PAIR_ID = re.compile(r'name="pair_id" value="(\d+)"')
ACTION = re.compile(r'name="action" value="([a-z]+)"')
EXCLUDED_START = 'id="transfer-excluded"'
UNDONE_START = 'id="transfer-recently-undone"'


def _restore(principal, pair_id):
    # Imported late so the red run on main fails per test, not at collection.
    from finance.transfer_pairing import restore_transfer_pair

    return restore_transfer_pair(principal, pair_id)


def _client(person):
    client = Client()
    client.force_login(person.user)
    return client


def _world(pair_count=3, day_step=3):
    """A household checking account and card with `pair_count` auto-marked card payments, `day_step` days apart."""
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    checking = make_account(owner, name="Synthetic Joint Checking", scope=Account.Scope.HOUSEHOLD, household=household)
    card = make_account(
        owner, name="Synthetic Joint Card", account_type=Account.Type.CREDIT_CARD,
        scope=Account.Scope.HOUSEHOLD, household=household,
    )
    private = make_account(owner, name="Synthetic Owner Savings", account_type=Account.Type.SAVINGS)
    for index in range(pair_count):
        amount = 10_000 + 100 * index
        day = date(2026, 3, 1) + timedelta(days=day_step * index)
        make_transaction(owner, checking, amount_minor=-amount, transaction_date=day, description=f"SYN CARD PAYMENT {index}")
        make_transaction(owner, card, amount_minor=amount, transaction_date=day, description=f"SYN PAYMENT THANK YOU {index}")
    # Ordinary activity, so totals have something besides the pairs.
    make_transaction(owner, checking, amount_minor=250_000, transaction_date=date(2026, 3, 1), description="SYN PAYROLL")
    make_transaction(owner, card, amount_minor=-4_321, transaction_date=date(2026, 3, 2), description="SYN GROCER")
    refresh_transfer_pairs(owner)
    pairs = list(TransferPair.objects.order_by("pk"))
    assert len(pairs) == pair_count
    assert all(pair.status == TransferPair.Status.AUTO_MARKED for pair in pairs)
    return owner, member, household, checking, card, private, pairs


def _spread_timestamps(pairs):
    """Distinct created_at, newest pk newest, and updated_at in the opposite order.

    Under the old `-updated_at` key the list would be reversed, so a test that
    passes cannot be relying on updated_at.
    """
    base = timezone.now() - timedelta(days=1)
    for index, pair in enumerate(pairs):
        TransferPair.objects.filter(pk=pair.pk).update(
            created_at=base + timedelta(minutes=index),
            updated_at=base + timedelta(hours=1, minutes=-index),
        )


def _forms(html):
    """Every pair form on the page, top to bottom, as (pair id, action)."""
    found = []
    for body in FORM.findall(html):
        pair_id, action = PAIR_ID.search(body), ACTION.search(body)
        if pair_id and action:
            found.append((int(pair_id.group(1)), action.group(1)))
    return found


def _excluded_section(html):
    start = html.index(EXCLUDED_START)
    end = html.find(UNDONE_START, start)
    return html[start:] if end == -1 else html[start:end]


def _statuses():
    return dict(TransferPair.objects.values_list("pk", "status"))


def test_excluded_list_orders_by_creation_not_by_last_update():
    owner, *_rest, pairs = _world()
    _spread_timestamps(pairs)
    response = _client(owner).get(reverse("transfer-review"))
    rows = [pair_id for pair_id, _action in _forms(_excluded_section(response.content.decode()))]
    assert rows == [pair.pk for pair in reversed(pairs)]


def test_undo_keeps_every_row_in_place_and_offers_restore_where_undo_was():
    owner, *_rest, pairs = _world()
    _spread_timestamps(pairs)
    client = _client(owner)
    before = _forms(_excluded_section(client.get(reverse("transfer-review")).content.decode()))
    assert [action for _pk, action in before] == ["undo", "undo", "undo"]
    first = before[0][0]

    response = client.post(reverse("transfer-review"), {"action": "undo", "pair_id": first}, follow=True)

    assert response.status_code == 200
    after = _forms(_excluded_section(response.content.decode()))
    assert [pk for pk, _action in after] == [pk for pk, _action in before]
    assert after[0] == (first, "restore")
    assert after[1:] == before[1:]
    statuses = _statuses()
    assert statuses[first] == TransferPair.Status.UNDONE
    assert all(statuses[pk] == TransferPair.Status.AUTO_MARKED for pk, _action in before[1:])


def test_ten_fast_clicks_on_one_spot_change_at_most_one_pair():
    owner, *_rest, pairs = _world(pair_count=5)
    _spread_timestamps(pairs)
    client = _client(owner)
    start = _statuses()
    url = reverse("transfer-review")
    page = client.get(url)
    # The cursor rests on the first Undo button on the page.
    spot = next(i for i, (_pk, action) in enumerate(_forms(page.content.decode())) if action == "undo")
    for _click in range(10):
        pair_id, action = _forms(page.content.decode())[spot]
        page = client.post(url, {"action": action, "pair_id": pair_id}, follow=True)
        assert page.status_code == 200
        url = page.redirect_chain[-1][0]

    changed = {pk for pk, status in _statuses().items() if status != start[pk]}
    assert len(changed) <= 1
    for pk in changed:
        assert _statuses()[pk] in (TransferPair.Status.UNDONE, TransferPair.Status.CONFIRMED)


def test_undo_records_who_undid_the_pair_and_when():
    owner, *_rest, pairs = _world(pair_count=1)
    before = timezone.now()
    undo_transfer_pair(owner, pairs[0].pk)
    pair = TransferPair.objects.get(pk=pairs[0].pk)
    assert pair.status == TransferPair.Status.UNDONE
    assert pair.undone_by == owner
    assert pair.undone_at is not None and pair.undone_at >= before


def _totals_by_scope(people):
    """Cash flow, income and spending for every scope each person can choose."""
    found = {}
    for person in people:
        for scope in ("", Account.Scope.HOUSEHOLD, Account.Scope.PRIVATE):
            accounts = selected_accounts(person, scope=scope, cash_flow_only=True)
            report = cash_flow_report(person, date_from=date(2026, 3, 1), date_to=date(2026, 3, 31), scope=scope)
            found[(person.pk, scope)] = (
                income_and_spending_totals(person, accounts=accounts),
                [(period.income_minor, period.spending_minor, period.net_minor) for period in report.periods],
            )
    return found


def test_restore_from_the_page_confirms_the_pair_and_brings_totals_back():
    owner, member, household, checking, card, _private, pairs = _world()
    groceries = household.categories.get(name="Groceries")
    totals_before = _totals_by_scope((owner, member))
    target = pairs[1]
    client = _client(owner)
    client.post(reverse("transfer-review"), {"action": "undo", "pair_id": target.pk})
    assert _totals_by_scope((owner, member)) != totals_before
    # Categories change while undone; restore snapshots the current ones, as confirm does.
    Transaction.objects.filter(pk=target.leg_a_id).update(category=groceries)
    history_before = TransactionCorrectionHistory.objects.count()

    response = client.post(reverse("transfer-review"), {"action": "restore", "pair_id": target.pk})

    assert response.status_code == 302
    pair = TransferPair.objects.get(pk=target.pk)
    assert pair.status == TransferPair.Status.CONFIRMED
    assert pair.undone_at is None and pair.undone_by is None
    assert pair.leg_a_category_id_at_mark == groceries.pk
    assert pair.leg_b_category_id_at_mark is None
    assert _totals_by_scope((owner, member)) == totals_before
    event = AuditEvent.objects.filter(action=AuditEvent.Action.RECORD_ENABLED).latest("pk")
    assert event.target_type == AuditEvent.TargetType.TRANSACTION
    assert {event.target_id, event.metadata["transaction_id"]} == {target.leg_a_id, target.leg_b_id}
    exclusions = TransactionCorrectionHistory.objects.filter(
        field_name=TransactionCorrectionHistory.Field.EXCLUSION
    ).order_by("-pk")[:2]
    assert TransactionCorrectionHistory.objects.count() > history_before
    assert {row.transaction_id for row in exclusions} == {target.leg_a_id, target.leg_b_id}
    assert {(row.previous_description, row.new_description) for row in exclusions} == {
        ("included", "excluded:card payment")
    }


def test_a_pair_restored_then_undone_again_can_be_restored_again():
    owner, *_rest, pairs = _world(pair_count=1)
    pair_id = pairs[0].pk
    for _round in range(2):
        undo_transfer_pair(owner, pair_id)
        _restore(owner, pair_id)
    assert TransferPair.objects.get(pk=pair_id).status == TransferPair.Status.CONFIRMED


def test_restore_refuses_a_pair_that_is_not_undone():
    owner, *_rest, pairs = _world(pair_count=1)
    with pytest.raises(PermissionDenied):
        _restore(owner, pairs[0].pk)
    assert TransferPair.objects.get(pk=pairs[0].pk).status == TransferPair.Status.AUTO_MARKED


def test_restore_refuses_an_invalidated_suggestion_nobody_undid():
    owner, *_rest, pairs = _world(pair_count=1)
    TransferPair.objects.filter(pk=pairs[0].pk).update(status=TransferPair.Status.UNDONE)
    with pytest.raises(PermissionDenied):
        _restore(owner, pairs[0].pk)
    response = _client(owner).post(reverse("transfer-review"), {"action": "restore", "pair_id": pairs[0].pk})
    assert response.status_code == 404
    assert TransferPair.objects.get(pk=pairs[0].pk).status == TransferPair.Status.UNDONE


def _private_leg_pair():
    owner, member, household, checking, _card, private, _pairs = _world(pair_count=0)
    make_transaction(owner, private, amount_minor=-7_700, transaction_date=date(2026, 4, 1), description="SYN TRANSFER TO JOINT")
    make_transaction(owner, checking, amount_minor=7_700, transaction_date=date(2026, 4, 1), description="SYN TRANSFER FROM SAVINGS")
    refresh_transfer_pairs(owner)
    pair = TransferPair.objects.get()
    undo_transfer_pair(owner, pair.pk)
    return owner, member, pair


def test_restore_refuses_a_member_who_cannot_see_a_leg():
    _owner, member, pair = _private_leg_pair()
    with pytest.raises(PermissionDenied):
        _restore(member, pair.pk)
    response = _client(member).post(reverse("transfer-review"), {"action": "restore", "pair_id": pair.pk})
    assert response.status_code == 404
    assert TransferPair.objects.get(pk=pair.pk).status == TransferPair.Status.UNDONE


def test_recently_undone_never_shows_a_pair_with_a_leg_the_viewer_cannot_see():
    owner, member, pair = _private_leg_pair()
    owner_page = _client(owner).get(reverse("transfer-review")).content.decode()
    assert (pair.pk, "restore") in _forms(owner_page[owner_page.index(UNDONE_START):])
    member_client = _client(member)
    # since=0 widens the visit to the whole Recently undone window, which takes in this pair.
    for url in (reverse("transfer-review"), f"{reverse('transfer-review')}?since=0"):
        page = member_client.get(url).content.decode()
        assert pair.pk not in {pk for pk, _action in _forms(page)}
        assert "SYN TRANSFER TO JOINT" not in page


@pytest.mark.parametrize(
    "breaks",
    [
        pytest.param(lambda leg: {"category_source": Transaction.CategorySource.SPLIT}, id="split leg"),
        pytest.param(lambda leg: {"transaction_date": leg.transaction_date + timedelta(days=40)}, id="outside window"),
        pytest.param(lambda leg: {"amount_minor": leg.amount_minor + 1}, id="amounts differ"),
        pytest.param(lambda leg: {"status": Transaction.Status.ARCHIVED, "archived_at": timezone.now()}, id="inactive leg"),
        pytest.param(lambda leg: {"untracked_transfer": True}, id="untracked mark"),
    ],
)
def test_restore_refuses_when_a_leg_no_longer_qualifies(breaks):
    owner, *_rest, pairs = _world(pair_count=1)
    pair = pairs[0]
    undo_transfer_pair(owner, pair.pk)
    leg = Transaction.objects.get(pk=pair.leg_a_id)
    Transaction.objects.filter(pk=leg.pk).update(**breaks(leg))
    with pytest.raises(PermissionDenied):
        _restore(owner, pair.pk)
    assert TransferPair.objects.get(pk=pair.pk).status == TransferPair.Status.UNDONE


@pytest.mark.parametrize("other_status", [TransferPair.Status.AUTO_MARKED, TransferPair.Status.CONFIRMED])
def test_restore_refuses_when_a_leg_now_belongs_to_another_excluding_pair(other_status):
    owner, _member, _household, _checking, card, _private, pairs = _world(pair_count=1)
    pair = pairs[0]
    undo_transfer_pair(owner, pair.pk)
    checking_leg = Transaction.objects.get(pk=pair.leg_a_id)
    partner = make_transaction(
        owner, card, amount_minor=-checking_leg.amount_minor, transaction_date=checking_leg.transaction_date,
        description="SYN SECOND PAYMENT", fingerprint="c" * 64,
    )
    TransferPair.objects.create(
        leg_a=checking_leg, leg_b=partner, status=other_status, kind=TransferPair.Kind.CARD_PAYMENT,
        confidence=TransferPair.Confidence.HIGH, reasons=["synthetic"],
    )
    totals_before = _totals_by_scope((owner,))
    with pytest.raises(PermissionDenied):
        _restore(owner, pair.pk)
    assert TransferPair.objects.get(pk=pair.pk).status == TransferPair.Status.UNDONE
    assert _totals_by_scope((owner,)) == totals_before


def test_restore_retires_a_competing_suggestion_so_no_leg_is_excluded_twice():
    owner, _member, _household, _checking, card, _private, pairs = _world(pair_count=1)
    pair = pairs[0]
    client = _client(owner)
    checking_leg = Transaction.objects.get(pk=pair.leg_a_id)
    client.post(reverse("transfer-review"), {"action": "undo", "pair_id": pair.pk})
    # A second card credit of the same amount arrives while the pair is undone.
    make_transaction(
        owner, card, amount_minor=-checking_leg.amount_minor, transaction_date=checking_leg.transaction_date,
        description="SYN REFUND", fingerprint="d" * 64,
    )
    refresh_transfer_pairs(owner)
    competing = TransferPair.objects.exclude(pk=pair.pk).get()
    assert competing.status == TransferPair.Status.SUGGESTED

    client.post(reverse("transfer-review"), {"action": "restore", "pair_id": pair.pk})

    assert TransferPair.objects.get(pk=pair.pk).status == TransferPair.Status.CONFIRMED
    assert not TransferPair.objects.filter(pk=competing.pk).exists()
    response = client.post(reverse("transfer-review"), {"action": "confirm", "pair_id": competing.pk})
    assert response.status_code == 404
    assert TransferPair.objects.excluding_income_and_spending().filter(  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as in the baseline
        leg_a=checking_leg
    ).count() + TransferPair.objects.excluding_income_and_spending().filter(  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as in the baseline
        leg_b=checking_leg
    ).count() == 1


def test_recently_undone_lists_member_undos_newest_first_and_only_the_last_30_days():
    owner, *_rest, pairs = _world(pair_count=3)
    for pair in pairs:
        undo_transfer_pair(owner, pair.pk)
    now = timezone.now()
    TransferPair.objects.filter(pk=pairs[0].pk).update(undone_at=now - timedelta(days=31))
    TransferPair.objects.filter(pk=pairs[1].pk).update(undone_at=now - timedelta(days=2))
    TransferPair.objects.filter(pk=pairs[2].pk).update(undone_at=now - timedelta(days=1))
    page = _client(owner).get(reverse("transfer-review")).content.decode()
    listed = _forms(page[page.index(UNDONE_START):])
    assert listed == [(pairs[2].pk, "restore"), (pairs[1].pk, "restore")]


def test_suggestions_order_by_creation_not_by_last_update():
    owner, *_rest, pairs = _world()
    TransferPair.objects.update(status=TransferPair.Status.SUGGESTED)
    _spread_timestamps(pairs)
    response = _client(owner).get(reverse("transfer-review"))
    suggestions = [pk for pk, action in _forms(response.content.decode()) if action == "confirm"]
    assert suggestions == [pair.pk for pair in reversed(pairs)]


def test_a_suggestion_restore_removed_comes_back_when_the_pair_is_undone_again():
    owner, _member, _household, _checking, card, _private, pairs = _world(pair_count=1)
    pair = pairs[0]
    client = _client(owner)
    checking_leg = Transaction.objects.get(pk=pair.leg_a_id)
    client.post(reverse("transfer-review"), {"action": "undo", "pair_id": pair.pk})
    second = make_transaction(
        owner, card, amount_minor=-checking_leg.amount_minor, transaction_date=checking_leg.transaction_date,
        description="SYN REFUND", fingerprint="d" * 64,
    )
    refresh_transfer_pairs(owner)
    client.post(reverse("transfer-review"), {"action": "restore", "pair_id": pair.pk})
    assert not TransferPair.objects.filter(leg_b=second).exists()

    client.post(reverse("transfer-review"), {"action": "undo", "pair_id": pair.pk})

    assert TransferPair.objects.get(leg_a=checking_leg, leg_b=second).status == TransferPair.Status.SUGGESTED


@pytest.mark.parametrize("since", ["abc", "\u00b2", "-1", "1.5", "", "9" * 19])
def test_garbage_in_the_since_parameter_is_ignored(since):
    owner, *_rest, pairs = _world()
    undo_transfer_pair(owner, pairs[0].pk)
    response = _client(owner).get(reverse("transfer-review"), {"since": since})
    assert response.status_code == 200
    excluded = _forms(_excluded_section(response.content.decode()))
    assert [action for _pk, action in excluded] == ["undo", "undo"]


@pytest.mark.parametrize("since", ["0", "9" * 18])
def test_a_since_outside_the_window_is_clamped_not_an_error(since):
    owner, *_rest, pairs = _world()
    undo_transfer_pair(owner, pairs[0].pk)
    TransferPair.objects.filter(pk=pairs[0].pk).update(undone_at=timezone.now() - timedelta(seconds=10))
    TransferPair.objects.filter(pk=pairs[1].pk).update(status=TransferPair.Status.UNDONE)
    response = _client(owner).get(reverse("transfer-review"), {"since": since})
    assert response.status_code == 200
    excluded = _forms(_excluded_section(response.content.decode()))
    # 0 reaches back to the start of the Recently undone window; a far future value means now.
    expected = {(pairs[0].pk, "restore"), (pairs[2].pk, "undo")} if since == "0" else {(pairs[2].pk, "undo")}
    assert set(excluded) == expected


def test_ten_fast_clicks_stay_on_one_pair_when_undo_brings_a_competing_suggestion():
    """Undo frees a leg another credit also matches; the new suggestion must not shift the spot (#820 review)."""
    owner, _member, _household, _checking, card, _private, pairs = _world(pair_count=3)
    _spread_timestamps(pairs)
    newest = pairs[-1]
    checking_leg = Transaction.objects.get(pk=newest.leg_a_id)
    make_transaction(
        owner, card, amount_minor=-checking_leg.amount_minor, transaction_date=checking_leg.transaction_date,
        description="SYN SECOND CREDIT", fingerprint="e" * 64,
    )
    refresh_transfer_pairs(owner)
    assert not TransferPair.objects.filter(status=TransferPair.Status.SUGGESTED).exists()
    client = _client(owner)
    start = _statuses()
    url = reverse("transfer-review")
    page = client.get(url)
    spot = next(i for i, (_pk, action) in enumerate(_forms(page.content.decode())) if action == "undo")
    assert _forms(page.content.decode())[spot][0] == newest.pk
    for _click in range(10):
        pair_id, action = _forms(page.content.decode())[spot]
        assert pair_id == newest.pk
        page = client.post(url, {"action": action, "pair_id": pair_id}, follow=True)
        assert page.status_code == 200
        url = page.redirect_chain[-1][0]

    changed = {pk for pk in start if TransferPair.objects.filter(pk=pk).exclude(status=start[pk]).exists()}
    assert changed <= {newest.pk}
    assert not TransferPair.objects.filter(
        status__in=(TransferPair.Status.CONFIRMED, TransferPair.Status.AUTO_MARKED)
    ).exclude(pk__in=start).exists()


@pytest.mark.parametrize("action", ["confirm", "dismiss"])
def test_an_action_on_a_suggestion_restore_deleted_meanwhile_is_refused_not_a_500(action):
    """A Confirm or Dismiss that read the suggestion before Restore deleted it (#820 review)."""
    from unittest.mock import patch

    from finance import transfer_pairing

    owner, *_rest, pairs = _world(pair_count=1)
    pair = pairs[0]
    TransferPair.objects.filter(pk=pair.pk).update(status=TransferPair.Status.SUGGESTED)
    name = "lock_accounts_and_transactions" if action == "confirm" else "lock_actor_household"
    original = getattr(transfer_pairing, name)

    def delete_then_lock(*args, **kwargs):
        TransferPair.objects.filter(pk=pair.pk).delete()
        return original(*args, **kwargs)

    with patch.object(transfer_pairing, name, side_effect=delete_then_lock):
        response = _client(owner).post(reverse("transfer-review"), {"action": action, "pair_id": pair.pk})
    assert response.status_code == 404


@pytest.mark.parametrize("action", ["undo", "restore", "confirm"])
def test_the_audit_event_follows_leg_scopes_read_under_the_lock(action):
    """A leg's account made private while the action waited must not land on the shared leg's event (#820 review)."""
    from unittest.mock import patch

    from finance import transfer_pairing

    owner, _member, _household, checking, card, _private, pairs = _world(pair_count=1)
    pair = pairs[0]
    assert Transaction.objects.get(pk=pair.leg_a_id).account_id == checking.pk
    if action == "restore":
        undo_transfer_pair(owner, pair.pk)
    elif action == "confirm":
        TransferPair.objects.filter(pk=pair.pk).update(status=TransferPair.Status.SUGGESTED)
    original = transfer_pairing.lock_accounts_and_transactions

    def unshare_card_then_lock(*args, **kwargs):
        Account.objects.filter(pk=card.pk).update(scope=Account.Scope.PRIVATE, household=None, share_mode="")
        return original(*args, **kwargs)

    service = {"undo": undo_transfer_pair, "restore": _restore,
               "confirm": transfer_pairing.confirm_transfer_pair}[action]
    before = set(AuditEvent.objects.values_list("pk", flat=True))
    with patch.object(transfer_pairing, "lock_accounts_and_transactions", side_effect=unshare_card_then_lock):
        service(owner, pair.pk)
    event = AuditEvent.objects.exclude(pk__in=before).get(target_type=AuditEvent.TargetType.TRANSACTION)
    # The member sees the checking leg but no longer the card leg, so the event
    # belongs on the card's now-private account, never on the shared one.
    assert event.account_id == card.pk
    assert event.household_id is None


def test_every_pair_undone_in_one_visit_stays_in_place_past_fifty():
    """No cap: the 51st Undo of a visit must not push the first undone row off the page (#820 review r2).

    All in one month, so all 51 share the one month Excluded shows at a time (#917).
    """
    owner, *_rest, pairs = _world(pair_count=51, day_step=0)
    _spread_timestamps(pairs)
    client = _client(owner)
    url = reverse("transfer-review")
    page = client.get(url)
    before = [pk for pk, _action in _forms(_excluded_section(page.content.decode()))]
    assert len(before) == 51
    for pair_id in before:
        page = client.post(url, {"action": "undo", "pair_id": pair_id}, follow=True)
        assert page.status_code == 200
        url = page.redirect_chain[-1][0]

    after = _forms(_excluded_section(page.content.decode()))
    assert after == [(pk, "restore") for pk in before]


def test_a_pair_another_household_undoes_during_the_visit_never_shows():
    """Under the visit marker the Excluded list still shows only pairs the viewer can see (#635 decision)."""
    owner, member, *_rest, pairs = _world(pair_count=2)
    client = _client(member)
    url = reverse("transfer-review")
    page = client.post(url, {"action": "undo", "pair_id": pairs[0].pk}, follow=True)
    visit = page.redirect_chain[-1][0]
    assert "since=" in visit

    stranger = make_person("stranger")
    theirs = make_household(stranger, name="Synthetic Other Household")
    checking = make_account(stranger, name="Synthetic Other Checking", scope=Account.Scope.HOUSEHOLD, household=theirs)
    card = make_account(
        stranger, name="Synthetic Other Card", account_type=Account.Type.CREDIT_CARD,
        scope=Account.Scope.HOUSEHOLD, household=theirs,
    )
    make_transaction(stranger, checking, amount_minor=-31_400, transaction_date=date(2026, 3, 1), description="SYN OTHER CARD PAYMENT")
    make_transaction(stranger, card, amount_minor=31_400, transaction_date=date(2026, 3, 1), description="SYN OTHER THANK YOU")
    refresh_transfer_pairs(stranger)
    other = TransferPair.objects.get(leg_a__account__household=theirs)
    undo_transfer_pair(stranger, other.pk)

    # The stranger, on the same visit marker, does see their own undone pair in place.
    stranger_page = _client(stranger).get(visit).content.decode()
    assert (other.pk, "restore") in _forms(_excluded_section(stranger_page))
    member_page = client.get(visit).content.decode()
    assert other.pk not in {pk for pk, _action in _forms(member_page)}
    assert "SYN OTHER" not in member_page
    assert (pairs[0].pk, "restore") in _forms(_excluded_section(member_page))


def _click_spot_twice(client, pair_id):
    """Undo `pair_id` from a fresh visit, then click the same spot again; the pair ids at that spot."""
    url = reverse("transfer-review")
    page = client.get(url)
    forms = _above_recently_undone(page.content.decode())
    spot = next(i for i, (pk, _action) in enumerate(forms) if pk == pair_id)
    seen = []
    for _click in range(2):
        clicked, action = _forms(page.content.decode())[spot]
        seen.append(clicked)
        page = client.post(url, {"action": action, "pair_id": clicked}, follow=True)
        if page.status_code == 404 and action == "restore":
            # A refused Restore (AC4) leaves the page as it was.
            page = client.get(url)
        assert page.status_code == 200
        url = page.redirect_chain[-1][0] if getattr(page, "redirect_chain", None) else url
    return forms, _above_recently_undone(page.content.decode()), seen


def _above_recently_undone(html):
    return _forms(html[: html.index(UNDONE_START)])


def test_undo_never_auto_marks_a_new_pair_on_a_freed_leg():
    """Review r3 (E): a new pair on a freed leg would be a new Excluded row above the clicked one (#635 owner decision)."""
    owner, _member, household, checking, card, _private, pairs = _world(pair_count=2)
    _spread_timestamps(pairs)
    debit = make_transaction(owner, checking, amount_minor=-55_500, transaction_date=date(2026, 5, 1), description="SYN CARD PAYMENT LATE")
    make_transaction(owner, card, amount_minor=55_500, transaction_date=date(2026, 5, 5), description="SYN PAYMENT THANK YOU LATE")
    refresh_transfer_pairs(owner)
    old = TransferPair.objects.get(leg_a=debit)
    TransferPair.objects.filter(pk=old.pk).update(status=TransferPair.Status.CONFIRMED)
    # The match window narrows to two days; the confirmed pair, four days apart, still holds.
    type(household).objects.filter(pk=household.pk).update(transfer_match_window_days=2)
    make_transaction(
        owner, card, amount_minor=55_500, transaction_date=date(2026, 5, 1), description="SYN PAYMENT THANK YOU SAME DAY",
        fingerprint="f" * 64,
    )
    refresh_transfer_pairs(owner)
    assert TransferPair.objects.get(pk=old.pk).status == TransferPair.Status.CONFIRMED
    marked_before = set(TransferPair.objects.filter(status__in=(TransferPair.Status.AUTO_MARKED, TransferPair.Status.CONFIRMED)).values_list("pk", flat=True))

    before, after, seen = _click_spot_twice(_client(owner), old.pk)

    assert seen == [old.pk, old.pk]
    assert [pk for pk, _action in after] == [pk for pk, _action in before]
    # Restore refuses: four days apart no longer fits the two-day window.
    assert TransferPair.objects.get(pk=old.pk).status == TransferPair.Status.UNDONE
    marked_before.discard(old.pk)
    assert set(TransferPair.objects.filter(status__in=(TransferPair.Status.AUTO_MARKED, TransferPair.Status.CONFIRMED)).values_list("pk", flat=True)) == marked_before
    # The new match is offered as a suggestion instead, for the member to confirm.
    assert TransferPair.objects.filter(leg_a=debit, status=TransferPair.Status.SUGGESTED).exists()


def test_a_pair_undone_earlier_in_the_same_second_before_a_revisit_stays_out():
    """Review r3 (F): the visit marker keeps microseconds, so an undo just before the visit is not pulled in (#635 owner decision)."""
    owner, *_rest, pairs = _world(pair_count=3)
    _spread_timestamps(pairs)
    earlier, clicked = pairs[2], pairs[0]
    undo_transfer_pair(owner, earlier.pk)
    moment = (timezone.now() - timedelta(seconds=10)).replace(microsecond=200_000)
    TransferPair.objects.filter(pk=earlier.pk).update(undone_at=moment)
    client = _client(owner)
    url = reverse("transfer-review")
    revisit = _forms(_excluded_section(client.get(url).content.decode()))
    assert earlier.pk not in {pk for pk, _action in revisit}

    with patch("django.utils.timezone.now", return_value=moment + timedelta(milliseconds=600)):
        page = client.post(url, {"action": "undo", "pair_id": clicked.pk}, follow=True)

    after = _forms(_excluded_section(page.content.decode()))
    assert [pk for pk, _action in after] == [pk for pk, _action in revisit]
    assert (clicked.pk, "restore") in after
