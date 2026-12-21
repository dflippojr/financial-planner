"""A change to how a member signs in ends their other sessions.

Synthetic members and addresses only (documentation ranges from RFC 5737).
"""

import pytest
from allauth.socialaccount.models import SocialAccount
from django.test import Client
from django.urls import reverse

from finance.models import MemberSecurityEvent, Passkey
from finance.passkey_services import delete_passkey
from finance.security_services import EVENT_TYPES, revoke_other_sessions_for, revoke_session_for
from tests.helpers import stamp_recent_auth
from tests.test_auth_flows import PASSWORD, make_member
from tests.test_google_auth import _google_settings
from tests.test_passkeys import PASSKEY_SETTINGS, _register_passkey

HERE_ADDRESS = "192.0.2.10"
HERE_DEVICE = "Synthetic Browser/1.0 (here)"
THERE_ADDRESS = "198.51.100.20"
OTHERS_SIGNED_OUT = "Your other sessions were signed out."


def _two_sessions(user):
    here = Client(REMOTE_ADDR=HERE_ADDRESS, HTTP_USER_AGENT=HERE_DEVICE)
    there = Client(REMOTE_ADDR=THERE_ADDRESS, HTTP_USER_AGENT="Synthetic Browser/1.0 (there)")
    assert here.post(reverse("login"), {"username": user.username, "password": PASSWORD}).status_code == 302
    assert there.post(reverse("login"), {"username": user.username, "password": PASSWORD}).status_code == 302
    assert there.get(reverse("home")).status_code == 200
    stamp_recent_auth(here)
    return here, there


def _assert_signed_out(client):
    blocked = client.get(reverse("home"))
    assert blocked.status_code == 302
    assert blocked.url.startswith(reverse("login"))


def _assert_still_signed_in(client):
    assert client.get(reverse("home")).status_code == 200


def _settings_html(client):
    page = client.get(reverse("account-settings"))
    assert page.status_code == 200
    return page.content.decode()


@pytest.mark.django_db
def test_disconnecting_google_signs_out_other_sessions():
    user, _person, _household = make_member()
    SocialAccount.objects.create(user=user, provider="google", uid="synthetic-google-sub", extra_data={})
    here, there = _two_sessions(user)

    response = here.post(reverse("account-settings"), {"action": "disconnect-google"})

    assert response.status_code == 200
    assert not SocialAccount.objects.filter(user=user).exists()
    _assert_signed_out(there)
    _assert_still_signed_in(here)
    assert OTHERS_SIGNED_OUT in response.content.decode()


@pytest.mark.django_db
def test_a_refused_google_disconnect_leaves_other_sessions_alone():
    user, _person, _household = make_member()
    here, there = _two_sessions(user)

    response = here.post(reverse("account-settings"), {"action": "disconnect-google"})

    assert b"Keep at least one sign-in method" in response.content
    assert OTHERS_SIGNED_OUT not in response.content.decode()
    _assert_still_signed_in(there)
    _assert_still_signed_in(here)


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_turning_on_the_passkey_requirement_signs_out_other_sessions():
    user, person, _household = make_member()
    here, there = _two_sessions(user)
    _register_passkey(here)

    response = here.post(reverse("passkey-require"), {"require_passkey": "on"})

    assert response.status_code == 302
    person.refresh_from_db()
    assert person.require_passkey_after_password is True
    _assert_signed_out(there)
    _assert_still_signed_in(here)
    assert OTHERS_SIGNED_OUT in _settings_html(here)


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_turning_off_or_repeating_the_passkey_requirement_leaves_other_sessions_alone():
    user, person, _household = make_member()
    here = Client()
    here.force_login(user)
    stamp_recent_auth(here)
    _register_passkey(here)
    here.post(reverse("passkey-require"), {"require_passkey": "on"})
    here.get(reverse("account-settings"))
    there = Client()
    there.force_login(user)

    repeated = here.post(reverse("passkey-require"), {"require_passkey": "on"})
    assert repeated.status_code == 302
    _assert_still_signed_in(there)
    turned_off = here.post(reverse("passkey-require"), {})
    assert turned_off.status_code == 302
    person.refresh_from_db()
    assert person.require_passkey_after_password is False
    _assert_still_signed_in(there)
    assert OTHERS_SIGNED_OUT not in _settings_html(here)


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_removing_a_passkey_signs_out_other_sessions():
    user, _person, _household = make_member()
    here, there = _two_sessions(user)
    _register_passkey(here)
    passkey_id = Passkey.objects.get().pk

    response = here.post(reverse("passkey-delete", args=(passkey_id,)))

    assert response.status_code == 302
    assert not Passkey.objects.filter(pk=passkey_id).exists()
    _assert_signed_out(there)
    _assert_still_signed_in(here)
    assert OTHERS_SIGNED_OUT in _settings_html(here)


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_removing_someone_elses_passkey_leaves_sessions_alone():
    owner, _owner_person, _h = make_member("owner")
    outsider, _outsider_person, _o = make_member("outsider")
    owner_client = Client()
    owner_client.force_login(owner)
    stamp_recent_auth(owner_client)
    _register_passkey(owner_client)
    passkey_id = Passkey.objects.get().pk
    here, there = _two_sessions(outsider)

    response = here.post(reverse("passkey-delete", args=(passkey_id,)))

    assert response.status_code == 404
    assert Passkey.objects.filter(pk=passkey_id).exists()
    _assert_still_signed_in(there)
    _assert_still_signed_in(owner_client)


@pytest.mark.django_db
@_google_settings()
@pytest.mark.parametrize("action", ["add-password", "remove-password"])
def test_password_change_or_removal_leaves_only_the_current_session_listed(action):
    user, person, _household = make_member()
    SocialAccount.objects.create(user=user, provider="google", uid="synthetic-google-sub", extra_data={})
    here, there = _two_sessions(user)
    payload = {"action": action}
    if action == "add-password":
        payload.update(password1="synthetic-new-passphrase-1", password2="synthetic-new-passphrase-1")

    response = here.post(reverse("account-settings"), payload)

    assert response.status_code == 200
    user.refresh_from_db()
    assert user.has_usable_password() is (action == "add-password")
    assert not user.check_password(PASSWORD)
    _assert_signed_out(there)
    _assert_still_signed_in(here)
    page = here.get(reverse("account-settings"))
    rows = page.context["member_sessions"]
    assert [row["is_current"] for row in rows] == [True]
    assert person.member_sessions.count() == 1
    assert OTHERS_SIGNED_OUT in response.content.decode()


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_passkey_removed_event_records_the_request_address_and_device():
    user, person, _household = make_member()
    here = Client(REMOTE_ADDR=HERE_ADDRESS, HTTP_USER_AGENT=HERE_DEVICE)
    here.force_login(user)
    stamp_recent_auth(here)
    _register_passkey(here)

    here.post(reverse("passkey-delete", args=(Passkey.objects.get().pk,)))

    event = MemberSecurityEvent.objects.visible_to(person).get(event_type=EVENT_TYPES.PASSKEY_REMOVED)
    assert (event.ip_address, event.user_agent) == (HERE_ADDRESS, HERE_DEVICE)


@pytest.mark.django_db
def test_signing_out_one_other_session_records_the_request_address_and_device():
    user, person, _household = make_member()
    here, there = _two_sessions(user)
    there_row = person.member_sessions.get(session_key=there.session.session_key)

    here.post(reverse("revoke-session", args=(there_row.pk,)))

    _assert_signed_out(there)
    event = MemberSecurityEvent.objects.visible_to(person).filter(event_type=EVENT_TYPES.SIGN_OUT).get()
    assert (event.ip_address, event.user_agent) == (HERE_ADDRESS, HERE_DEVICE)


@pytest.mark.django_db
def test_signing_out_everywhere_else_records_the_request_address_and_device():
    user, person, _household = make_member()
    here, there = _two_sessions(user)

    here.post(reverse("revoke-other-sessions"))

    _assert_signed_out(there)
    event = MemberSecurityEvent.objects.visible_to(person).filter(event_type=EVENT_TYPES.SIGN_OUT).get()
    assert (event.ip_address, event.user_agent) == (HERE_ADDRESS, HERE_DEVICE)


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_events_raised_without_a_request_keep_an_empty_address_and_device():
    user, person, _household = make_member()
    client, there = _two_sessions(user)
    _register_passkey(client)
    there_row = person.member_sessions.get(session_key=there.session.session_key)
    third = Client()
    third.post(reverse("login"), {"username": user.username, "password": PASSWORD})

    delete_passkey(person, Passkey.objects.get().pk)
    revoke_session_for(person, there_row.pk)
    revoke_other_sessions_for(person, client.session.session_key)

    events = MemberSecurityEvent.objects.visible_to(person).filter(
        event_type__in=(EVENT_TYPES.PASSKEY_REMOVED, EVENT_TYPES.SIGN_OUT)
    )
    assert sorted(events.values_list("event_type", flat=True)) == sorted(
        [EVENT_TYPES.PASSKEY_REMOVED, EVENT_TYPES.SIGN_OUT, EVENT_TYPES.SIGN_OUT]
    )
    assert set(events.values_list("ip_address", "user_agent")) == {("", "")}
