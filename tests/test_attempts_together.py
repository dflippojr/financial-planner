"""Attempts that arrive together are counted like attempts that arrive one after another.

The attempts run on threads of their own against PostgreSQL, and each check
takes a while, so that they overlap.
"""
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.test import override_settings
from django.urls import reverse

from finance import auth_views, passkey_views
from finance.models import LoginThrottle, MemberSecurityEvent, RecoveryCode
from finance.reauth import RECENT_AUTH_SESSION_KEY
from tests.test_auth_flows import PASSWORD, SYNTHETIC_SETUP_CODE, _setup_form
from tests.test_client_throttle import (
    THROTTLE_SETTINGS,
    _client_at,
    _member_with_recovery_code,
    _passkey_world,
    _post_login,
    _post_reauth,
    _prepare_login,
    _recover,
)
from tests.test_google_auth import _google_settings
from tests.test_passkeys import PASSKEY_SETTINGS, _json

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="needs PostgreSQL locks"),
]

ADDRESS = "100.64.0.11"
TOGETHER = 10
WRONG_LINK = "/break-glass/" + "A" * 43 + "/"
FIVE = override_settings(LOGIN_FAILURE_LIMIT=5, LOGIN_USERNAME_FAILURE_LIMIT=20)


@dataclass(frozen=True)
class Check:
    """A step that compares a secret: the function that compares, and one wrong attempt."""

    module: object
    function: str
    prepare: Callable
    fail: Callable
    ready: Callable = lambda client, world: None
    # A failed confirmation is not listed as a failed sign-in.
    events: bool = True
    # The limits it counts toward: per name and address, and per name.
    limits: int = 2


CHECKS = {
    "sign-in": Check(auth_views, "authenticate", _prepare_login,
                     lambda client, world: _post_login(client, world, "wrong")),
    "confirmation": Check(auth_views, "authenticate", _prepare_login,
                          lambda client, world: _post_reauth(client, world, "wrong"),
                          ready=lambda client, world: client.force_login(world.user), events=False),
    "recovery": Check(auth_views, "recover_account", _member_with_recovery_code,
                      lambda client, world: _recover(client, world, "000000-000000")),
    "recovery code instead of a passkey": Check(
        passkey_views, "complete_login_with_recovery_code", _passkey_world,
        lambda client, world: client.post(reverse("passkey-sign-in"), {"recovery_code": "000000-000000"}),
        ready=_post_login),
    "passkey": Check(passkey_views, "assert_passkey", _passkey_world,
                     lambda client, world: _json(client, reverse("passkey-sign-in-assert"), {"credential": {}}),
                     ready=_post_login),
    "passkey confirmation": Check(
        passkey_views, "assert_passkey", _passkey_world,
        lambda client, world: _json(client, reverse("passkey-reauth-assert"), {"credential": {}}),
        ready=lambda client, world: client.force_login(world.user), events=False),
    "setup code": Check(auth_views, "setup_code_matches", lambda: None,
                        lambda client, world: client.post(reverse("setup"), _setup_form(setup_code="wrong")),
                        events=False),
    "setup code with Google": Check(
        auth_views, "setup_code_matches", lambda: None,
        lambda client, world: client.post(reverse("setup"), {**_setup_form(setup_code="wrong"), "intent": "google"}),
        events=False),
    "one-time link opened": Check(auth_views, "break_glass_token_is_usable", _prepare_login,
                                  lambda client, world: client.get(WRONG_LINK), events=False, limits=1),
    "one-time link used": Check(auth_views, "redeem_break_glass_token", _prepare_login,
                                lambda client, world: client.post(WRONG_LINK), events=False, limits=1),
}


def _slowly(module, function, checked):
    """Patch the comparing function: note each call in `checked` and take a while over it."""
    real = getattr(module, function)

    def slow(*args, **kwargs):
        checked.append(threading.get_ident())
        time.sleep(0.2)
        return real(*args, **kwargs)

    return patch.object(module, function, slow)


def _together(attempts):
    """Run every attempt at the same moment, each on its own thread and connection."""
    barrier, results, errors = threading.Barrier(len(attempts)), [None] * len(attempts), []

    def run(index, attempt):
        try:
            barrier.wait(timeout=30)
            results[index] = attempt()
        except Exception as exc:
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=item) for item in enumerate(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    assert not any(thread.is_alive() for thread in threads)
    return results


def _rows():
    return sorted(LoginThrottle.objects.values_list("key_digest", "failure_count", "window_started_at", "blocked_until"))


@_google_settings(SETUP_CODE=SYNTHETIC_SETUP_CODE)
@PASSKEY_SETTINGS
@THROTTLE_SETTINGS
@FIVE
@pytest.mark.parametrize("check", CHECKS.values(), ids=CHECKS.keys())
def test_the_limit_holds_for_attempts_that_arrive_together(check):
    world, checked = check.prepare(), []
    clients = [_client_at(ADDRESS) for _ in range(TOGETHER)]
    for client in clients:
        check.ready(client, world)
    attempts = [lambda client=client: check.fail(client, world) for client in clients]

    with _slowly(check.module, check.function, checked):
        _together(attempts)
        blocked = _rows()
        # Attempts during the block are not compared, and neither extend nor reset it.
        _together(attempts)

    assert len(checked) == 5
    assert [count for _digest, count, _start, _until in blocked] == [5] * check.limits
    assert _rows() == blocked
    failures = MemberSecurityEvent.objects.filter(event_type=MemberSecurityEvent.EventType.SIGN_IN_FAILURE)
    assert failures.count() == (5 if check.events else 0)


@THROTTLE_SETTINGS
@override_settings(LOGIN_FAILURE_LIMIT=5, LOGIN_USERNAME_FAILURE_LIMIT=6)
def test_the_limit_per_name_covers_all_addresses():
    world, checked = _prepare_login(), []
    clients = [_client_at(f"100.64.1.{number}") for number in range(1, TOGETHER + 1)]

    with _slowly(auth_views, "authenticate", checked):
        _together([lambda client=client: _post_login(client, world, "wrong") for client in clients])

    assert len(checked) == 6


@THROTTLE_SETTINGS
@FIVE
def test_right_passwords_sent_together_all_sign_in_and_count_as_no_failure():
    world, checked = _prepare_login(), []
    clients = [_client_at(ADDRESS) for _ in range(TOGETHER)]

    with _slowly(auth_views, "authenticate", checked):
        responses = _together([lambda client=client: _post_login(client, world) for client in clients])

    assert [response.status_code for response in responses] == [302] * TOGETHER
    assert all("_auth_user_id" in client.session for client in clients)
    assert _rows() == []


@THROTTLE_SETTINGS
@FIVE
def test_a_right_password_among_four_wrong_ones_signs_in():
    world, checked = _prepare_login(), []
    clients = [_client_at(ADDRESS) for _ in range(5)]
    passwords = ["wrong", "wrong", PASSWORD, "wrong", "wrong"]

    with _slowly(auth_views, "authenticate", checked):
        responses = _together([lambda pair=pair: _post_login(pair[0], world, pair[1])
                               for pair in zip(clients, passwords, strict=True)])

    assert [response.status_code for response in responses] == [200, 200, 302, 200, 200]
    assert len(checked) == 5


@THROTTLE_SETTINGS
@FIVE
def test_right_confirmations_and_one_recovery_code_sent_together_lock_nobody_out():
    world = _member_with_recovery_code()
    members = [_client_at(ADDRESS) for _ in range(TOGETHER)]
    for member in members:
        member.force_login(world.user)

    with _slowly(auth_views, "authenticate", []):
        _together([lambda member=member: _post_reauth(member, world, PASSWORD) for member in members])

    assert all(RECENT_AUTH_SESSION_KEY in member.session for member in members)
    assert _rows() == []

    with _slowly(auth_views, "recover_account", []):
        _together([lambda: _recover(_client_at(ADDRESS), world, world.code)] * 3)

    # The code works once; the repeats of it are failures, too few to block.
    assert RecoveryCode.objects.filter(user=world.user, used_at__isnull=False).count() == 1
    assert not any(until for _digest, _count, _start, until in _rows())
