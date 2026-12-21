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

from finance.auth_services import (
    create_recovery_codes,
    purge_expired_login_throttles,
    reauth_throttle_key,
    throttle_key,
)
from finance.models import Account, AuditEvent, LoginThrottle, MemberSecurityEvent, Passkey, RecoveryCode
from finance.reauth import RECENT_AUTH_SESSION_KEY
from finance.year_end import CSV_SECTIONS
from tests.helpers import stamp_recent_auth
from tests.test_account_views import make_account, make_household, make_person
from tests.test_auth_flows import NEW_PASSWORD, PASSWORD, make_member
from tests.test_client_throttle import THROTTLE_SETTINGS, _client_at, _fail_from_rotating_clients
from tests.test_google_auth import GOOGLE_SUB, _finish_google, _google_settings, _id_token
from tests.test_passkeys import PASSKEY_SETTINGS, _json, _register_passkey, _require_passkey_after_password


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
    assert not LoginThrottle.objects.exists()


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


# --- how the confirmation was earned -------------------------------------------


def _member_with_one_passkey(required):
    user, person, _household = make_member()
    if required:
        device = _require_passkey_after_password(user)
    else:
        setup = Client()
        setup.force_login(user)
        stamp_recent_auth(setup)
        device = _register_passkey(setup)
        setup.post(reverse("logout"))
    return user, person, device


def _signed_in_without_a_confirmation(user):
    client = Client()
    client.force_login(user)
    assert RECENT_AUTH_SESSION_KEY not in client.session
    return client


def _sign_in_with_password(user, device, password=PASSWORD):
    client = Client()
    signed = client.post(reverse("login"), {"username": user.username, "password": password})
    assert signed.status_code == 302
    assert signed.url != reverse("passkey-sign-in")
    return client


def _sign_in_with_password_and_passkey(user, device):
    client = Client()
    assert client.post(reverse("login"), {"username": user.username, "password": PASSWORD}).url == reverse(
        "passkey-sign-in"
    )
    options = _json(client, reverse("passkey-sign-in-options"))
    credential = device.get(options.json()["options"])
    assert _json(client, reverse("passkey-sign-in-assert"), {"credential": credential}).json()["ok"] is True
    return client


def _sign_in_with_password_and_recovery_code(user, device, password=PASSWORD):
    code = create_recovery_codes(user, count=1)[0]
    client = Client()
    assert client.post(reverse("login"), {"username": user.username, "password": password}).url == reverse(
        "passkey-sign-in"
    )
    assert client.post(reverse("passkey-sign-in"), {"recovery_code": code}).status_code == 302
    return client


def _recover_with_a_code(user):
    code = create_recovery_codes(user, count=1)[0]
    Client().post(
        reverse("recover"),
        {"username": user.username, "recovery_code": code, "password1": NEW_PASSWORD, "password2": NEW_PASSWORD},
    )
    user.refresh_from_db()
    assert user.check_password(NEW_PASSWORD)


def _recover_then_sign_in_with_a_recovery_code(user, device):
    _recover_with_a_code(user)
    return _sign_in_with_password_and_recovery_code(user, device, password=NEW_PASSWORD)


def _recover_then_sign_in_with_password(user, device):
    _recover_with_a_code(user)
    return _sign_in_with_password(user, device, password=NEW_PASSWORD)


def _confirm_with_password_in_session(user, device):
    client = _signed_in_without_a_confirmation(user)
    assert _confirm_with_password(client, reverse("account-settings")).status_code == 302
    return client


def _confirm_with_password_then_turn_on_the_requirement(user, device):
    client = _confirm_with_password_in_session(user, device)
    client.post(reverse("passkey-require"), {"require_passkey": "on"})
    user.person.refresh_from_db()
    assert user.person.require_passkey_after_password
    return client


def _confirm_with_passkey_in_session(user, device):
    client = _signed_in_without_a_confirmation(user)
    assert _confirm_with_passkey(client, device).json()["ok"] is True
    return client


def _link_google(user):
    SocialAccount.objects.create(user=user, provider="google", uid=GOOGLE_SUB, extra_data={"sub": GOOGLE_SUB})


def _confirm_with_google(user, device):
    _link_google(user)
    client = _signed_in_without_a_confirmation(user)
    accepted = _finish_google(
        client,
        client.post(reverse("reauth-google"), {"next": reverse("account-settings")}),
        id_token=_id_token(auth_time=int(time.time())),
    )
    assert accepted.status_code == 302
    return client


def _sign_in_with_google(user, device):
    _link_google(user)
    client = Client()
    assert _finish_google(client, client.post(reverse("google-sign-in"))).status_code == 302
    return client


def _sign_in_with_break_glass(user, device):
    from tests.test_break_glass import _issue

    path, _token = _issue(user.username)
    client = Client()
    assert client.post(path).status_code == 302
    return client


def _session_stamped_without_a_method(user, device):
    client = _signed_in_without_a_confirmation(user)
    stamp_recent_auth(client)
    return client


# (how the session was confirmed, requirement on when the member set up,
#  requirement on at the action, the last passkey may be removed)
CONFIRMATION_GRID = [
    ("password-sign-in", _sign_in_with_password, False, False, True),
    ("password-and-passkey-step", _sign_in_with_password_and_passkey, True, True, True),
    ("password-and-recovery-code", _sign_in_with_password_and_recovery_code, True, True, False),
    ("recover-then-password-sign-in", _recover_then_sign_in_with_password, False, False, True),
    ("recover-then-recovery-code", _recover_then_sign_in_with_a_recovery_code, True, True, False),
    ("password-confirmation", _confirm_with_password_in_session, False, False, True),
    ("password-confirmation-then-requirement-on", _confirm_with_password_then_turn_on_the_requirement, False, True, False),
    ("passkey-confirmation-required", _confirm_with_passkey_in_session, True, True, True),
    ("passkey-confirmation-not-required", _confirm_with_passkey_in_session, False, False, True),
    ("google-confirmation-required", _confirm_with_google, True, True, True),
    ("google-confirmation-not-required", _confirm_with_google, False, False, True),
    ("google-sign-in-required", _sign_in_with_google, True, True, True),
    ("google-sign-in-not-required", _sign_in_with_google, False, False, True),
    ("break-glass-required", _sign_in_with_break_glass, True, True, True),
    ("break-glass-not-required", _sign_in_with_break_glass, False, False, True),
    ("unrecorded-method-required", _session_stamped_without_a_method, True, True, False),
    ("unrecorded-method-not-required", _session_stamped_without_a_method, False, False, True),
]


@PASSKEY_SETTINGS
@pytest.mark.django_db
@_google_settings()
@pytest.mark.parametrize(
    "confirm, required_at_setup, required, allowed",
    [row[1:] for row in CONFIRMATION_GRID],
    ids=[row[0] for row in CONFIRMATION_GRID],
)
def test_removing_the_last_passkey_counts_only_a_passkey_or_google_while_the_requirement_is_on(
    confirm, required_at_setup, required, allowed
):
    user, person, device = _member_with_one_passkey(required_at_setup)
    client = confirm(user, device)
    passkey = Passkey.objects.get(member=person)
    person.refresh_from_db()
    assert person.require_passkey_after_password is required

    response = client.post(reverse("passkey-delete", args=(passkey.pk,)))

    person.refresh_from_db()
    if allowed:
        assert response.url == reverse("account-settings")
        assert not Passkey.objects.filter(pk=passkey.pk).exists()
        assert person.require_passkey_after_password is False
    else:
        assert urlparse(response.url).path == reverse("reauth")
        assert _query(response)["action"] == ["remove-passkey"]
        assert Passkey.objects.filter(pk=passkey.pk).exists()
        assert person.require_passkey_after_password is True


def _turn_the_requirement_off(client, person):
    return client.post(reverse("passkey-require"), {})


def _add_a_passkey(client, person):
    return _json(client, reverse("passkey-register-options"))


def _set_a_password(client, person):
    return client.post(
        reverse("account-settings"),
        {"action": "add-password", "password1": NEW_PASSWORD, "password2": NEW_PASSWORD},
    )


def _link_google_from_settings(client, person):
    return client.post(reverse("account-settings"), {"action": "connect-google"})


GUARDED_SIGN_IN_ACTIONS = {
    "turn-requirement-off": (_turn_the_requirement_off, "require-passkey"),
    "add-passkey": (_add_a_passkey, None),
    "set-password": (_set_a_password, "add-password"),
    "link-google": (_link_google_from_settings, "connect-google"),
}


@PASSKEY_SETTINGS
@pytest.mark.django_db
@_google_settings()
@pytest.mark.parametrize(
    "confirm",
    [_sign_in_with_password_and_recovery_code, _confirm_with_password_then_turn_on_the_requirement],
    ids=["password-and-recovery-code", "password-confirmation-then-requirement-on"],
)
@pytest.mark.parametrize("action", list(GUARDED_SIGN_IN_ACTIONS))
def test_sign_in_changes_ask_a_passkey_member_for_a_passkey_or_google(confirm, action):
    required_at_setup = confirm is _sign_in_with_password_and_recovery_code
    user, person, device = _member_with_one_passkey(required_at_setup)
    client = confirm(user, device)
    password_before = user.password
    perform, reauth_action = GUARDED_SIGN_IN_ACTIONS[action]

    response = perform(client, person)

    person.refresh_from_db()
    user.refresh_from_db()
    if reauth_action is None:
        assert response.status_code == 403
    else:
        assert urlparse(response.url).path == reverse("reauth")
        assert _query(response)["action"] == [reauth_action]
    assert person.require_passkey_after_password is True
    assert Passkey.objects.filter(member=person).count() == 1
    assert user.password == password_before
    assert not SocialAccount.objects.filter(user=user).exists()

    assert _confirm_with_passkey(client, device).json()["ok"] is True
    if action == "turn-requirement-off":
        assert _turn_the_requirement_off(client, person).url == reverse("account-settings")
        person.refresh_from_db()
        assert person.require_passkey_after_password is False
    elif action == "add-passkey":
        assert _add_a_passkey(client, person).status_code == 200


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

    refused = client.post(reverse("year-end-csv", args=[section]), query)

    assert refused.status_code == 302
    assert urlparse(refused.url).path == reverse("reauth")
    assert _query(refused) == {
        "next": [f"{reverse('year-end')}?{urlencode(query)}"],
        "action": ["year-end-csv"],
    }
    assert not AuditEvent.objects.filter(action=AuditEvent.Action.DOWNLOAD_PREPARED).exists()
    assert not MemberSecurityEvent.objects.filter(event_type=MemberSecurityEvent.EventType.MEMBER_DATA_EXPORT).exists()
    page = client.get(refused.url)
    assert b"Download a year-end CSV" in page.content


@pytest.mark.django_db
@pytest.mark.parametrize("section", list(CSV_SECTIONS))
def test_year_end_csv_after_a_fresh_confirmation_downloads_and_records_one_security_event(section):
    owner, client = _year_end_member()
    stamp_recent_auth(client)
    before = timezone.now()

    download = client.post(reverse("year-end-csv", args=[section]), {"year": "2025"})

    assert download.status_code == 200
    assert download["Content-Type"].startswith("text/csv")
    b"".join(download.streaming_content)
    event = MemberSecurityEvent.objects.get(event_type=MemberSecurityEvent.EventType.MEMBER_DATA_EXPORT)
    assert event.member == owner
    assert event.event_type == MemberSecurityEvent.EventType.MEMBER_DATA_EXPORT
    assert event.occurred_at >= before
    assert event.ip_address == "192.0.2.10"
    assert event.user_agent == "Synthetic Browser/1.0"


def _no_download_recorded():
    return (
        not AuditEvent.objects.filter(action=AuditEvent.Action.DOWNLOAD_PREPARED).exists()
        and not MemberSecurityEvent.objects.filter(
            event_type=MemberSecurityEvent.EventType.MEMBER_DATA_EXPORT
        ).exists()
    )


@pytest.mark.django_db
@pytest.mark.parametrize("section", list(CSV_SECTIONS))
def test_opening_a_year_end_csv_address_returns_to_the_report_without_a_download(section):
    _owner, client = _year_end_member()
    stamp_recent_auth(client)

    opened = client.get(reverse("year-end-csv", args=[section]), {"year": "2025"})

    assert opened.status_code == 302
    assert urlparse(opened.url).path == reverse("year-end")
    assert not opened.get("Content-Disposition")
    assert _no_download_recorded()


@pytest.mark.django_db
def test_a_year_end_csv_form_without_its_csrf_token_downloads_nothing():
    owner, _client = _year_end_member()
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner.user)
    stamp_recent_auth(client)

    refused = client.post(reverse("year-end-csv", args=["spending"]), {"year": "2025"})

    assert refused.status_code == 403
    assert _no_download_recorded()


@pytest.mark.django_db
def test_the_year_end_export_menu_downloads_through_forms_with_a_csrf_token():
    owner, _client = _year_end_member()
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner.user)
    stamp_recent_auth(client)

    page = client.get(reverse("year-end"), {"year": "2025", "scope": "private"}).content.decode()

    for section in CSV_SECTIONS:
        action = reverse("year-end-csv", args=[section])
        assert f'action="{action}"' in page
        assert f'href="{action}' not in page
    assert 'name="csrfmiddlewaretoken"' in page
    token = client.cookies["csrftoken"].value
    download = client.post(
        reverse("year-end-csv", args=["spending"]),
        {"csrfmiddlewaretoken": token, "year": "2025", "scope": "private"},
    )
    assert download.status_code == 200
    assert download["Content-Disposition"] == 'attachment; filename="year-end-2025-spending.csv"'
    b"".join(download.streaming_content)
    assert MemberSecurityEvent.objects.filter(
        event_type=MemberSecurityEvent.EventType.MEMBER_DATA_EXPORT
    ).count() == 1


@PASSKEY_SETTINGS
@pytest.mark.django_db
@pytest.mark.parametrize("confirm_with", ["password", "passkey"])
def test_confirming_with_a_year_end_csv_as_next_ends_on_the_report(confirm_with):
    owner, client = _year_end_member()
    owner.user.set_password(PASSWORD)
    owner.user.save()
    client.force_login(owner.user)
    csv_url = reverse("year-end-csv", args=["spending"]) + "?year=2025"
    if confirm_with == "passkey":
        device = _require_passkey_after_password(owner.user)
        # Turning the requirement on signed out the member's other sessions.
        client.force_login(owner.user)
        options = _json(client, reverse("passkey-reauth-options"))
        credential = device.get(options.json()["options"])
        landing = _json(
            client, reverse("passkey-reauth-assert"), {"credential": credential, "next": csv_url}
        ).json()["redirect"]
    else:
        landing = client.post(reverse("reauth"), {"password": PASSWORD, "next": csv_url, "action": "invite"}).url

    ended = client.get(landing, follow=True)

    assert not ended.get("Content-Disposition")
    assert _no_download_recorded()
    assert ended.status_code == 200
    assert ended.redirect_chain[-1][0].startswith(reverse("year-end"))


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


@PASSKEY_SETTINGS
@pytest.mark.django_db
@THROTTLE_SETTINGS
@override_settings(REAUTH_FAILURE_LIMIT=2)
def test_failed_passkey_confirmations_are_throttled_on_the_confirmation_counter():
    user, _person, device, _client = _passkey_member()
    member = _client_at("100.64.5.1")
    member.force_login(user)
    options = _json(member, reverse("passkey-reauth-options"))
    assert options.status_code == 200
    credential = device.get(options.json()["options"])
    for _attempt in range(2):
        assert _json(member, reverse("passkey-reauth-assert"), {"next": reverse("invite")}).status_code == 400

    blocked_options = _json(member, reverse("passkey-reauth-options"))
    blocked_assert = _json(
        member, reverse("passkey-reauth-assert"), {"credential": credential, "next": reverse("invite")}
    )

    assert blocked_options.status_code == 429
    assert blocked_assert.status_code == 429
    assert RECENT_AUTH_SESSION_KEY not in member.session
    assert LoginThrottle.objects.filter(
        key_digest=reauth_throttle_key(user.username, "100.64.5.1").pair_digest
    ).exists()
    assert not LoginThrottle.objects.filter(
        key_digest=throttle_key(user.username, "100.64.5.1").pair_digest
    ).exists()
