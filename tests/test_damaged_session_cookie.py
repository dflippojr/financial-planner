"""A session cookie the app can't have given out counts as signed out on every page."""
from importlib import import_module

import pytest
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore as DjangoSessionStore
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from tests.test_auth_flows import PASSWORD, make_member

DAMAGED = {
    "NUL byte": '"\\000' + "a" * 31 + '"',
    "line break": '"\\012' + "a" * 31 + '"',
    "not ASCII": '"' + "\\351" * 32 + '"',
    "upper case": "A" * 32,
    "too short": "a" * 31,
    "too long": "a" * 33,
    "very long": "a" * 4000,
}


def _store(key=None):
    return import_module(settings.SESSION_ENGINE).SessionStore(key)


@pytest.mark.django_db
@pytest.mark.parametrize("cookie", DAMAGED.values(), ids=DAMAGED.keys())
def test_a_damaged_session_cookie_counts_as_signed_out(cookie):
    make_member()
    client = Client(headers={"cookie": f"{settings.SESSION_COOKIE_NAME}={cookie}"})

    with CaptureQueriesContext(connection) as queries:
        home = client.get(reverse("home"))
        others = [client.get(path).status_code for path in (reverse("login"), "/health/", "/static/missing.css")]

    assert (home.status_code, home["Location"].split("?")[0]) == (302, reverse("login"))
    assert others == [200, 200, 404]
    # The key is refused before the database sees it.
    assert [query["sql"] for query in queries if "django_session" in query["sql"]] == []


@pytest.mark.django_db
def test_a_member_with_a_damaged_cookie_can_sign_in():
    user, _person, _household = make_member()
    client = Client()
    damaged = {"cookie": f"{settings.SESSION_COOKIE_NAME}={DAMAGED['NUL byte']}"}

    response = client.post(reverse("login"), {"username": user.username, "password": PASSWORD}, headers=damaged)

    assert response.status_code == 302
    assert client.session["_auth_user_id"] == str(user.pk)


@pytest.mark.django_db
def test_sessions_stored_before_the_check_stay_signed_in():
    # Same table, same key form and same signature as Django's own store.
    before = DjangoSessionStore()
    before["kept"] = "yes"
    before.create()

    assert _store(before.session_key)["kept"] == "yes"
