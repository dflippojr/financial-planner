"""Confirmation and sign-in rules.

- A member who requires a passkey after their password confirms a sensitive
  action with a passkey or Google, not with the password alone.
- Archiving an account and downloading a year-end CSV ask for the same fresh
  confirmation as the other account actions and exports.
- The confirmation step and account recovery have attempt limits of their own,
  so failed password sign-ins do not hold them up.
"""

import time
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from allauth.socialaccount.models import SocialAccount
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from finance.auth_services import create_recovery_codes, purge_expired_login_throttles
from finance.models import Account, AuditEvent, LoginThrottle, MemberSecurityEvent, Passkey, RecoveryCode
from finance.reauth import RECENT_AUTH_SESSION_KEY
from finance.year_end import CSV_SECTIONS
from tests.helpers import stamp_recent_auth
from tests.test_account_views import make_account, make_household, make_person
from tests.test_auth_flows import NEW_PASSWORD, PASSWORD, make_member
from tests.test_client_throttle import THROTTLE_SETTINGS, _client_at, _fail_from_rotating_clients
from tests.test_google_auth import GOOGLE_SUB, _finish_google, _google_settings, _id_token
from tests.test_passkeys import PASSKEY_SETTINGS, _json, _require_passkey_after_password


def _query(response):
    return parse_qs(urlparse(response["Location"]).query)


def _confirm_with_password(client, next_url=None):
    return client.post(reverse("reauth"), {"password": PASSWORD, "next": next_url or reverse("invite")})


def _confirm_with_passkey(client, device):
    options = _json(client, reverse("passkey-reauth-options"))
    assert options.status_code == 200, options.content
    credential = device.get(options.json()["options"])
    return _json(client, reverse("passkey-reauth-assert"), {"credential": credential, "next": reverse("invite")})


def _passkey_member():
    user, person, _household = make_member()
    device = _require_passkey_after_password(user)
    person.refresh_from_db()
    assert person.require_passkey_after_password
    client = Client()
    client.force_login(user)
    return user, person, device, client


# --- a member who requires a passkey -------------------------------------------


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_password_alone_does_not_confirm_a_member_who_requires_a_passkey():
    _user, _person, _device, client = _passkey_member()

    page = client.get(reverse("reauth"), {"next": reverse("invite"), "action": "invite"})
    refused = _confirm_with_password(client)

    assert b'name="password"' not in page.content
    assert b"Confirmation failed" in refused.content
    assert RECENT_AUTH_SESSION_KEY not in client.session


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_a_passkey_confirms_a_member_who_requires_a_passkey():
    _user, _person, device, client = _passkey_member()

    result = _confirm_with_passkey(client, device)

    assert result.json() == {"ok": True, "redirect": reverse("invite")}
    assert RECENT_AUTH_SESSION_KEY in client.session


@PASSKEY_SETTINGS
@pytest.mark.django_db
@_google_settings()
def test_google_confirms_a_member_who_requires_a_passkey():
    user, _person, _device, client = _passkey_member()
    SocialAccount.objects.create(user=user, provider="google", uid=GOOGLE_SUB, extra_data={"sub": GOOGLE_SUB})

    accepted = _finish_google(
        client,
        client.post(reverse("reauth-google"), {"next": reverse("invite")}),
        id_token=_id_token(auth_time=int(time.time())),
    )

    assert accepted.status_code == 302
    assert accepted.url == reverse("invite")
    assert RECENT_AUTH_SESSION_KEY in client.session


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_password_still_confirms_a_member_with_a_passkey_but_no_requirement():
    user, _person, _household = make_member()
    client = Client()
    client.force_login(user)
    stamp_recent_auth(client)
    from tests.test_passkeys import _register_passkey

    _register_passkey(client)
    session = client.session
    del session[RECENT_AUTH_SESSION_KEY]
    session.save()

    page = client.get(reverse("reauth"), {"next": reverse("invite"), "action": "invite"})
    confirmed = _confirm_with_password(client)

    assert b'name="password"' in page.content
    assert confirmed.status_code == 302
    assert confirmed.url == reverse("invite")
    assert RECENT_AUTH_SESSION_KEY in client.session


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_the_last_passkey_stays_until_a_passkey_confirms_its_removal():
    _user, person, device, client = _passkey_member()
    passkey = Passkey.objects.get(member=person)
    delete_url = reverse("passkey-delete", args=(passkey.pk,))

    _confirm_with_password(client, reverse("account-settings"))
    refused = client.post(delete_url)

    assert refused.status_code == 302
    assert urlparse(refused.url).path == reverse("reauth")
    assert Passkey.objects.filter(pk=passkey.pk).exists()
    person.refresh_from_db()
    assert person.require_passkey_after_password

    assert _confirm_with_passkey(client, device).json()["ok"] is True
    removed = client.post(delete_url)

    assert removed.status_code == 302
    assert removed.url == reverse("account-settings")
    assert not Passkey.objects.filter(pk=passkey.pk).exists()
    person.refresh_from_db()
    assert person.require_passkey_after_password is False


@PASSKEY_SETTINGS
@pytest.mark.django_db
@pytest.mark.parametrize("requires_passkey", [True, False], ids=["passkey-required", "no-requirement"])
def test_production_mode_still_never_confirms_with_a_password(requires_passkey):
    if requires_passkey:
        _user, _person, _device, client = _passkey_member()
    else:
        user, _person, _household = make_member()
        client = Client()
        client.force_login(user)

    with _google_settings(GOOGLE_ONLY_SIGN_IN=True):
        refused = _confirm_with_password(client)

    assert refused.status_code == 403
    assert b"Confirmation failed" in refused.content
    assert RECENT_AUTH_SESSION_KEY not in client.session
    assert not LoginThrottle.objects.exists()


# --- archive -------------------------------------------------------------------


def _archive_world(case):
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    if case == "owner-private":
        return owner, make_account(owner, name="Owner Private")
    shared = make_account(owner, name="Co-owned", scope=Account.Scope.HOUSEHOLD, household=household)
    return (owner if case == "owner-co-owned" else member), shared


ARCHIVE_CASES = ["owner-private", "owner-co-owned", "co-owner"]


@pytest.mark.django_db
@pytest.mark.parametrize("case", ARCHIVE_CASES)
def test_archive_without_a_fresh_confirmation_goes_to_reauth_and_archives_nothing(case):
    actor, account = _archive_world(case)
    client = Client()
    client.force_login(actor.user)

    refused = client.post(reverse("account-archive", args=(account.pk,)))

    assert refused.status_code == 302
    assert urlparse(refused.url).path == reverse("reauth")
    assert _query(refused) == {"next": [reverse("account-list")], "action": ["archive-account"]}
    account.refresh_from_db()
    assert account.archived_at is None
    page = client.get(refused.url)
    assert b"Archive an account" in page.content


@pytest.mark.django_db
@pytest.mark.parametrize("case", ARCHIVE_CASES)
def test_archive_after_a_fresh_confirmation_archives_as_before(case):
    actor, account = _archive_world(case)
    client = Client()
    client.force_login(actor.user)
    stamp_recent_auth(client)

    archived = client.post(reverse("account-archive", args=(account.pk,)))

    assert archived.status_code == 302
    assert archived.url == reverse("account-list")
    account.refresh_from_db()
    assert account.archived_at is not None


# --- year-end CSV --------------------------------------------------------------


def _year_end_member():
    owner = make_person("owner")
    make_household(owner)
    make_account(owner)
    client = Client(HTTP_USER_AGENT="Synthetic Browser/1.0", REMOTE_ADDR="192.0.2.10")
    client.force_login(owner.user)
    return owner, client


@pytest.mark.django_db
@pytest.mark.parametrize("section", list(CSV_SECTIONS))
def test_year_end_csv_without_a_fresh_confirmation_goes_to_reauth(section):
    _owner, client = _year_end_member()
    query = {"year": "2025", "scope": "private"}

    refused = client.get(reverse("year-end-csv", args=[section]), query)

    assert refused.status_code == 302
    assert urlparse(refused.url).path == reverse("reauth")
    assert _query(refused) == {
        "next": [f"{reverse('year-end')}?{urlencode(query)}"],
        "action": ["year-end-csv"],
    }
    assert not AuditEvent.objects.filter(action=AuditEvent.Action.DOWNLOAD_PREPARED).exists()
    assert not MemberSecurityEvent.objects.exists()
    page = client.get(refused.url)
    assert b"Download a year-end CSV" in page.content


@pytest.mark.django_db
@pytest.mark.parametrize("section", list(CSV_SECTIONS))
def test_year_end_csv_after_a_fresh_confirmation_downloads_and_records_one_security_event(section):
    owner, client = _year_end_member()
    stamp_recent_auth(client)
    before = timezone.now()

    download = client.get(reverse("year-end-csv", args=[section]), {"year": "2025"})

    assert download.status_code == 200
    assert download["Content-Type"].startswith("text/csv")
    b"".join(download.streaming_content)
    event = MemberSecurityEvent.objects.get()
    assert event.member == owner
    assert event.event_type == MemberSecurityEvent.EventType.MEMBER_DATA_EXPORT
    assert event.occurred_at >= before
    assert event.ip_address == "192.0.2.10"
    assert event.user_agent == "Synthetic Browser/1.0"


# --- separate limits for confirmation and recovery ----------------------------


@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(LOGIN_USERNAME_FAILURE_LIMIT=3)
def test_failed_sign_ins_block_sign_in_but_not_a_correct_confirmation():
    user, _person, _household = make_member()
    _fail_from_rotating_clients(user.username, 3)
    blocked_sign_in = _client_at("100.64.2.1").post(reverse("login"), {"username": user.username, "password": PASSWORD})
    member = _client_at("100.64.2.2")
    member.force_login(user)

    confirmed = _confirm_with_password(member)

    assert b"Sign-in failed" in blocked_sign_in.content
    assert confirmed.status_code == 302
    assert RECENT_AUTH_SESSION_KEY in member.session


@PASSKEY_SETTINGS
@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(LOGIN_USERNAME_FAILURE_LIMIT=3)
def test_failed_sign_ins_do_not_block_a_passkey_confirmation():
    user, _person, device, _client = _passkey_member()
    _fail_from_rotating_clients(user.username, 3)
    member = _client_at("100.64.2.2")
    member.force_login(user)

    assert _confirm_with_passkey(member, device).json()["ok"] is True
    assert RECENT_AUTH_SESSION_KEY in member.session


@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(LOGIN_USERNAME_FAILURE_LIMIT=3)
def test_failed_sign_ins_do_not_block_a_correct_recovery_code():
    user, _person, _household = make_member()
    code = create_recovery_codes(user, count=1)[0]
    _fail_from_rotating_clients(user.username, 3)

    _client_at("100.64.2.1").post(
        reverse("recover"),
        {"username": user.username, "recovery_code": code, "password1": NEW_PASSWORD, "password2": NEW_PASSWORD},
    )

    user.refresh_from_db()
    assert user.check_password(NEW_PASSWORD)
    assert RecoveryCode.objects.get(user=user).used_at is not None


def _fail_confirmation_from_rotating_clients(user, count):
    for index in range(count):
        client = _client_at(f"100.64.3.{index + 1}")
        client.force_login(user)
        client.post(reverse("reauth"), {"password": "wrong-password", "next": reverse("invite")})


def _fail_recovery_from_rotating_clients(user, count):
    for index in range(count):
        _client_at(f"100.64.4.{index + 1}").post(
            reverse("recover"),
            {
                "username": user.username,
                "recovery_code": "000000-000000",
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
            },
        )


@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(REAUTH_USERNAME_FAILURE_LIMIT=3)
def test_failed_confirmations_are_throttled_on_their_own_counter():
    user, _person, _household = make_member()
    _fail_confirmation_from_rotating_clients(user, 3)
    member = _client_at("100.64.3.50")
    member.force_login(user)

    refused = _confirm_with_password(member)
    signed_in = _client_at("100.64.3.51").post(reverse("login"), {"username": user.username, "password": PASSWORD})

    assert b"Confirmation failed. Try again later." in refused.content
    assert RECENT_AUTH_SESSION_KEY not in member.session
    assert signed_in.status_code == 302


@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(REAUTH_FAILURE_LIMIT=2, LOGIN_FAILURE_LIMIT=5)
def test_failed_confirmations_from_one_client_use_their_own_configurable_pair_limit():
    user, _person, _household = make_member()
    member = _client_at("100.64.3.60")
    member.force_login(user)
    for _attempt in range(2):
        member.post(reverse("reauth"), {"password": "wrong-password", "next": reverse("invite")})

    refused = _confirm_with_password(member)

    assert b"Confirmation failed. Try again later." in refused.content
    assert RECENT_AUTH_SESSION_KEY not in member.session


@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(RECOVERY_USERNAME_FAILURE_LIMIT=3)
def test_failed_recovery_codes_are_throttled_on_their_own_counter():
    user, _person, _household = make_member()
    code = create_recovery_codes(user, count=1)[0]
    _fail_recovery_from_rotating_clients(user, 3)

    refused = _client_at("100.64.4.50").post(
        reverse("recover"),
        {"username": user.username, "recovery_code": code, "password1": NEW_PASSWORD, "password2": NEW_PASSWORD},
    )
    signed_in = _client_at("100.64.4.51").post(reverse("login"), {"username": user.username, "password": PASSWORD})

    assert b"Recovery failed. Check the supplied details." in refused.content
    user.refresh_from_db()
    assert user.check_password(PASSWORD)
    assert RecoveryCode.objects.get(user=user).used_at is None
    assert signed_in.status_code == 302


@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(RECOVERY_USERNAME_FAILURE_LIMIT=3)
def test_a_recovery_block_answers_like_a_wrong_code_for_an_unknown_name():
    user, _person, _household = make_member()
    _fail_recovery_from_rotating_clients(user, 3)
    payload = {"recovery_code": "000000-000000", "password1": NEW_PASSWORD, "password2": NEW_PASSWORD}

    blocked = _client_at("100.64.4.70").post(reverse("recover"), {**payload, "username": user.username})
    unknown = _client_at("100.64.4.71").post(reverse("recover"), {**payload, "username": "nobody-synthetic"})

    assert blocked.status_code == unknown.status_code == 200
    assert b"Recovery failed. Check the supplied details." in blocked.content
    assert b"Recovery failed. Check the supplied details." in unknown.content


@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(
    REAUTH_FAILURE_WINDOW_SECONDS=3600,
    REAUTH_USERNAME_FAILURE_WINDOW_SECONDS=3600,
    RECOVERY_FAILURE_WINDOW_SECONDS=3600,
    RECOVERY_USERNAME_FAILURE_WINDOW_SECONDS=3600,
)
def test_the_daily_purge_keeps_confirmation_and_recovery_counts_inside_their_longer_window():
    user, _person, _household = make_member()
    _fail_confirmation_from_rotating_clients(user, 1)
    _fail_recovery_from_rotating_clients(user, 1)
    assert LoginThrottle.objects.count() == 4
    LoginThrottle.objects.update(window_started_at=timezone.now() - timedelta(seconds=1000))

    purge_expired_login_throttles()

    assert LoginThrottle.objects.count() == 4
