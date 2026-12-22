"""Google connect and passkey-requirement changes are in the member's own event list.

Synthetic members, devices and addresses only (documentation ranges from RFC 5737).
"""

import pytest
from allauth.socialaccount.models import SocialAccount
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse

from finance.models import AuditEvent, MemberSecurityEvent, Passkey
from finance.reauth import RECENT_AUTH_SESSION_KEY
from tests.helpers import stamp_recent_auth
from tests.test_auth_flows import make_member
from tests.test_google_auth import GOOGLE_SUB, _finish_google, _google_settings
from tests.test_passkeys import PASSKEY_SETTINGS, _register_passkey

ADDRESS = "192.0.2.10"
DEVICE = "Synthetic Browser/1.0 (here)"
CONNECTED = "Google account connected"
TURNED_ON = "Passkey after password turned on"
TURNED_OFF = "Passkey after password turned off"
LABELS = {CONNECTED, TURNED_ON, TURNED_OFF}
NEW_TYPES = ("google_connected", "passkey_requirement_on", "passkey_requirement_off")


def _client(user):
    client = Client(REMOTE_ADDR=ADDRESS, HTTP_USER_AGENT=DEVICE)
    client.force_login(user)
    return stamp_recent_auth(client)


def _listed(client):
    """The page's rows for the changes under test, oldest first: (label, address, device)."""
    page = client.get(reverse("account-settings"))
    assert page.status_code == 200
    rows = [
        (event.get_event_type_display(), event.ip_address, event.user_agent)
        for event in reversed(page.context["security_events"])
        if event.get_event_type_display() in LABELS
    ]
    html = page.content.decode()
    assert {label for label in LABELS if f"<td>{label}</td>" in html} == {row[0] for row in rows}
    return rows


def _expire_confirmation(client):
    session = client.session
    session.pop(RECENT_AUTH_SESSION_KEY)
    session.save()


def _require(client, *, on):
    response = client.post(reverse("passkey-require"), {"require_passkey": "on"} if on else {})
    assert response.status_code == 302
    return response


def _audit_count(action):
    return AuditEvent.objects.filter(action=action).count()


@pytest.mark.django_db
@_google_settings()
def test_connecting_google_is_listed_with_the_request_address_and_device():
    user, _person, _household = make_member()
    client = _client(user)

    _finish_google(client, client.post(reverse("account-settings"), {"action": "connect-google"}))

    assert SocialAccount.objects.filter(user=user, uid=GOOGLE_SUB).exists()
    assert _listed(client) == [(CONNECTED, ADDRESS, DEVICE)]
    assert _audit_count(AuditEvent.Action.GOOGLE_CONNECTED) == 1

    outsider, _outsider_person, _h = make_member("outsider")
    assert _listed(_client(outsider)) == []


@pytest.mark.django_db
@_google_settings()
def test_a_google_connect_whose_confirmation_went_stale_is_not_listed():
    user, _person, _household = make_member()
    client = _client(user)
    start = client.post(reverse("account-settings"), {"action": "connect-google"})
    _expire_confirmation(client)

    refused = _finish_google(client, start)

    assert refused.url.startswith(reverse("reauth"))
    assert not SocialAccount.objects.filter(user=user).exists()
    assert _listed(client) == []


@pytest.mark.django_db
@_google_settings()
def test_connecting_a_google_account_that_belongs_to_someone_else_is_not_listed():
    owner, _owner_person, _h = make_member("owner")
    SocialAccount.objects.create(user=owner, provider="google", uid=GOOGLE_SUB, extra_data={"sub": GOOGLE_SUB})
    user, _person, _household = make_member("outsider")
    client = _client(user)

    _finish_google(client, client.post(reverse("account-settings"), {"action": "connect-google"}))

    assert not SocialAccount.objects.filter(user=user).exists()
    assert _listed(client) == []
    assert _listed(_client(owner)) == []


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_turning_the_passkey_requirement_on_and_off_is_listed_once_each():
    user, _person, _household = make_member()
    client = _client(user)
    _register_passkey(client)

    _require(client, on=True)
    assert _listed(client) == [(TURNED_ON, ADDRESS, DEVICE)]

    # With the requirement on, changing it needs a passkey confirmation.
    stamp_recent_auth(client, method="passkey")
    _require(client, on=True)
    assert _listed(client) == [(TURNED_ON, ADDRESS, DEVICE)]

    _require(client, on=False)
    _require(client, on=False)
    assert _listed(client) == [(TURNED_ON, ADDRESS, DEVICE), (TURNED_OFF, ADDRESS, DEVICE)]
    assert _audit_count(AuditEvent.Action.PASSKEY_REQUIREMENT_CHANGED) == 2


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_removing_the_last_passkey_lists_the_requirement_turning_off():
    user, person, _household = make_member()
    client = _client(user)
    _register_passkey(client, "First synthetic key")
    _register_passkey(client, "Second synthetic key")
    _require(client, on=True)
    stamp_recent_auth(client, method="passkey")
    first, last = Passkey.objects.order_by("pk").values_list("pk", flat=True)

    client.post(reverse("passkey-delete", args=(first,)))
    assert _listed(client) == [(TURNED_ON, ADDRESS, DEVICE)]

    client.post(reverse("passkey-delete", args=(last,)))
    person.refresh_from_db()
    assert person.require_passkey_after_password is False
    assert _listed(client) == [(TURNED_ON, ADDRESS, DEVICE), (TURNED_OFF, ADDRESS, DEVICE)]


@PASSKEY_SETTINGS
@pytest.mark.django_db
def test_turning_the_requirement_on_without_a_passkey_is_not_listed():
    user, person, _household = make_member()
    client = _client(user)

    _require(client, on=True)

    person.refresh_from_db()
    assert person.require_passkey_after_password is False
    assert _listed(client) == []


@PASSKEY_SETTINGS
@pytest.mark.django_db
@pytest.mark.parametrize("on", [True, False])
def test_a_requirement_change_without_a_fresh_confirmation_is_not_listed(on):
    user, person, _household = make_member()
    client = _client(user)
    _register_passkey(client)
    if not on:
        _require(client, on=True)
    before = _listed(client)
    _expire_confirmation(client)

    refused = _require(client, on=on)

    assert refused.url.startswith(reverse("reauth"))
    person.refresh_from_db()
    assert person.require_passkey_after_password is (not on)
    assert _listed(client) == before


@pytest.mark.django_db(transaction=True)
def test_rolling_back_the_event_types_migration_deletes_only_the_new_types():
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        _user, person, _household = make_member()
        kept = MemberSecurityEvent.objects.create(member=person, event_type="passkey_added")
        for event_type in NEW_TYPES:
            MemberSecurityEvent.objects.create(member=person, event_type=event_type)

        before = [("finance", "0099_transaction_provisional")]
        executor.migrate(before)

        events = executor.loader.project_state(before).apps.get_model("finance", "MemberSecurityEvent").objects
        assert list(events.values_list("pk", "event_type")) == [(kept.pk, "passkey_added")]
    finally:
        MigrationExecutor(connection).migrate(latest)
