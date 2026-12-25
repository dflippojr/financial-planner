"""The daily large-purchase pass works through one household, or one member without one, at a time (#1051).

It locks the accounts it writes about (#1047). Synthetic data only.
"""

import threading
from unittest.mock import patch

import pytest
from django.db import DatabaseError, InterfaceError, OperationalError, connection, connections, transaction

from finance import alert_services
from finance.alert_services import evaluate_recent_large_transactions
from finance.input_limits import MAX_LARGE_ALERTS
from finance.models import Account, Alert, AlertSettings
from finance.pass_isolation import MemberFailures
from tests.lock_races import backend_pid, wait_until_blocked_by
from tests.test_recurring import make_account, make_household, make_person, make_transaction


def _member(username):
    person = make_person(username)
    AlertSettings.objects.create(person=person, large_transaction_minor=50_000)
    return person


def _large(owner, account, count=1):
    for index in range(count):
        make_transaction(owner, account, amount_minor=-90_000 - index, description=f"SYN SOFA {index}")


def _joint(household, owner):
    return make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household,
                        share_mode=Account.ShareMode.CO_OWNED)


def _large_alerts(person):
    return Alert.objects.filter(recipient=person, kind=Alert.Kind.LARGE_TRANSACTION)


def _can_lock_now(account):
    """Whether a write to the account would go through at once."""
    try:
        with transaction.atomic():
            Account.objects.select_for_update(nowait=True).get(pk=account.pk)
    except DatabaseError:
        return False
    return True


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="needs PostgreSQL row locks")
def test_a_locked_account_of_one_household_does_not_delay_another():
    people = {name: _member(name) for name in ("early", "early-alone", "syncing", "late", "late-alone")}
    accounts = {}
    # In this order, so that the pass meets accounts of others before and after the locked one.
    for name, person in people.items():
        household = None if name.endswith("alone") else make_household(person)
        accounts[name] = make_account(person, name="Synthetic Own") if household is None else _joint(household, person)
        _large(person, accounts[name])
    pid, done, errors = [], threading.Event(), []

    def run_pass():
        try:
            pid.append(backend_pid())
            started.set()
            evaluate_recent_large_transactions()
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()
            connections.close_all()

    started = threading.Event()
    worker = threading.Thread(target=run_pass)
    with transaction.atomic():
        # Like a sync of this account.
        Account.objects.select_for_update().get(pk=accounts["syncing"].pk)
        worker.start()
        assert started.wait(10)
        wait_until_blocked_by(pid[0], backend_pid(), done, errors)
        free = {name: _can_lock_now(account) for name, account in accounts.items() if name != "syncing"}
    worker.join(20)

    assert not worker.is_alive() and errors == []
    assert free == {"early": True, "early-alone": True, "late": True, "late-alone": True}
    assert {name: _large_alerts(person).count() for name, person in people.items()} == dict.fromkeys(people, 1)


@pytest.mark.django_db
def test_the_pass_locks_the_accounts_of_one_household_or_private_owner_at_a_time():
    ann, ben, cat, dan = (_member(name) for name in ("ann", "ben", "cat", "dan"))
    first, second = make_household(ann, ben), make_household(cat)
    own = {person: make_account(person, name="Synthetic Own") for person in (dan, cat, ann, ben)}
    joint, other_joint = _joint(first, ann), _joint(second, cat)
    for person, account in own.items():
        _large(person, account)
    _large(ann, joint)
    _large(cat, other_joint)
    locked = []
    real = alert_services.lock_accounts

    def recording(account_ids, **options):
        locked.append(set(account_ids))
        return real(account_ids, **options)

    with patch.object(alert_services, "lock_accounts", recording):
        evaluate_recent_large_transactions()

    expected = [{own[dan].pk}, {own[cat].pk, other_joint.pk}, {own[ann].pk, own[ben].pk, joint.pk}]
    assert sorted(locked, key=min) == sorted(expected, key=min)
    assert {person.user.username: _large_alerts(person).count() for person in own} == {
        "ann": 2, "ben": 2, "cat": 2, "dan": 1,
    }


@pytest.mark.django_db
def test_a_member_gets_one_summary_for_all_of_their_accounts():
    ann, ben, dan = (_member(name) for name in ("ann", "ben", "dan"))
    joint, own = _joint(make_household(ann, ben), ann), make_account(ann, name="Synthetic Own")
    apart = [make_account(dan, name=f"Synthetic Own {index}") for index in range(2)]
    for account in (joint, own):
        _large(ann, account, MAX_LARGE_ALERTS + 1)
    for account in apart:
        _large(dan, account, MAX_LARGE_ALERTS + 1)

    evaluate_recent_large_transactions()
    # The same run again adds nothing.
    evaluate_recent_large_transactions()

    for person in (ann, ben, dan):
        alerts = _large_alerts(person)
        assert alerts.filter(dedupe_key__startswith="large-summary:").count() == 1, person.user.username
        assert alerts.count() == MAX_LARGE_ALERTS + 1


def _failing_for(account, error):
    real = alert_services.lock_accounts

    def lock(account_ids, **options):
        if account.pk in account_ids:
            raise error
        return real(account_ids, **options)

    return patch.object(alert_services, "lock_accounts", lock)


def _three_members_with_a_large_purchase():
    people = [_member(name) for name in ("ann", "ben", "cat")]
    accounts = [_joint(make_household(people[0]), people[0])]
    accounts += [make_account(person, name="Synthetic Own") for person in people[1:]]
    for person, account in zip(people, accounts, strict=True):
        _large(person, account)
    return people, accounts


@pytest.mark.django_db
@pytest.mark.parametrize("failing", [0, 1], ids=["household", "member_alone"])
def test_a_failing_household_does_not_stop_the_later_ones(failing, caplog):
    people, accounts = _three_members_with_a_large_purchase()

    with _failing_for(accounts[failing], OperationalError("SYN SOFA 900.00")), pytest.raises(MemberFailures):
        evaluate_recent_large_transactions()

    assert [_large_alerts(person).count() for person in people] == [int(index != failing) for index in range(3)]
    # The failure is logged by its type only.
    assert "OperationalError" in caplog.text
    assert "SOFA" not in caplog.text and "900" not in caplog.text
    # The next pass makes up for it.
    evaluate_recent_large_transactions()
    assert [_large_alerts(person).count() for person in people] == [1, 1, 1]


@pytest.mark.django_db
def test_a_lost_database_connection_stops_the_pass_at_once():
    people, accounts = _three_members_with_a_large_purchase()

    with _failing_for(accounts[0], InterfaceError("synthetic")), pytest.raises(InterfaceError):
        evaluate_recent_large_transactions()

    assert not any(_large_alerts(person).exists() for person in people)
