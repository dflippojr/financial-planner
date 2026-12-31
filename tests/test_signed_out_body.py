"""What somebody who is not signed in may send in one request."""
import io
import json

import pytest
from django.conf import settings
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.core.handlers.wsgi import WSGIHandler
from django.http import Http404
from django.test import Client, RequestFactory
from django.urls import reverse

from tests.test_auth_flows import make_member

pytestmark = pytest.mark.django_db
FORM = "application/x-www-form-urlencoded"


def _body(size):
    return b"username=" + b"x" * (size - len(b"username="))


def test_a_signed_out_visitor_may_send_a_form_up_to_the_limit():
    make_member()

    allowed = Client().post(reverse("login"), _body(settings.SIGNED_OUT_MAX_BODY_BYTES), content_type=FORM)
    refused = Client().post(reverse("login"), _body(settings.SIGNED_OUT_MAX_BODY_BYTES + 1), content_type=FORM)

    assert allowed.status_code == 200
    assert refused.status_code == 413


def test_the_limit_is_much_lower_than_that_of_a_member():
    assert settings.SIGNED_OUT_MAX_BODY_BYTES * 100 < settings.DATA_UPLOAD_MAX_MEMORY_SIZE


@pytest.mark.parametrize("name", ["login", "join", "passkey-sign-in", "passkey-sign-in-options",
                                  "passkey-sign-in-assert", "recover", "google-sign-in"])
def test_every_public_page_refuses_a_larger_body(name):
    make_member()

    response = Client().post(reverse(name), _body(settings.SIGNED_OUT_MAX_BODY_BYTES + 1), content_type=FORM)

    assert response.status_code == 413


def test_a_one_time_link_is_not_repeated_in_the_refusal():
    link = reverse("break-glass", args=["A" * 43])

    response = Client().post(link, _body(settings.SIGNED_OUT_MAX_BODY_BYTES + 1), content_type=FORM)

    assert response.status_code == 413
    assert "A" * 43 not in response.content.decode() + str(response.headers)


def test_a_member_whose_session_has_ended_is_sent_to_sign_in_as_before():
    page = reverse("account-list")
    small = Client().post(page, b"name=x", content_type=FORM)
    large = Client().post(page, _body(settings.SIGNED_OUT_MAX_BODY_BYTES + 1), content_type=FORM)

    assert large.status_code == small.status_code == 302
    assert large["Location"] == small["Location"]


def test_a_passkey_answer_of_an_unusual_size_reaches_its_page():
    # Ten times what a security key sends. 403: nobody has begun to sign in here.
    answer = json.dumps({"response": "x" * 12_000})

    response = Client().post(reverse("passkey-sign-in-assert"), answer, content_type="application/json")

    assert response.status_code == 403


class _Body(io.BytesIO):
    """A body that notes whether anybody asked for it."""

    asked_for = False

    def read(self, *size):
        self.asked_for = True
        return super().read(*size)

    readline = read


def _status_and_asked_for(path, size, **headers):
    """Send a form with a CSRF token through the whole app, as the server does."""
    body, statuses = _Body(_body(size)), []
    environ = RequestFactory().post(path, b"", content_type=FORM, headers={
        "Cookie": "csrftoken=" + "s" * 32, "X-CSRFToken": "s" * 32}, **headers).environ
    environ |= {"CONTENT_TYPE": FORM, "CONTENT_LENGTH": str(size), "wsgi.input": body}
    response = WSGIHandler()(environ, lambda status, _headers: statuses.append(int(status[:3])))
    response.close()
    return statuses[0], body.asked_for


@pytest.mark.parametrize("size", [100_000, 20 * 1024 * 1024], ids=["large", "larger than a member may send"])
@pytest.mark.parametrize("error, status", [
    (None, 302), (SuspiciousOperation("Synthetic"), 400), (PermissionDenied(), 403), (Http404(), 404),
    (RuntimeError("Synthetic"), 500),
], ids=["no error", "400", "403", "404", "500"])
def test_no_error_page_reads_a_large_body(monkeypatch, error, status, size):
    def fail(_request):
        if error:
            raise error

    # It runs before the page is known.
    monkeypatch.setattr("finance.security_services.enforce_session_validity", fail)

    assert _status_and_asked_for(reverse("account-list"), size) == (status, False)


@pytest.mark.parametrize("path, headers, status", [
    ("/no-such-page/", {}, 404), ("/sign-in", {}, 301), ("/sign-in/", {"HTTP_HOST": "elsewhere.invalid"}, 400),
], ids=["unknown path", "missing slash", "wrong host"])
def test_a_request_that_leads_nowhere_leaves_a_large_body_unread(path, headers, status):
    assert _status_and_asked_for(path, 100_000, **headers) == (status, False)


# The app closes a connection that is inside a transaction when a request begins. So there is
# none around this test, as there is none on the server.
@pytest.mark.django_db(transaction=True)
def test_a_small_body_is_read():
    make_member()

    assert _status_and_asked_for(reverse("login"), 1000) == (200, True)


@pytest.mark.parametrize("read", [lambda request: request.body, lambda request: request.read(),
                                  lambda request: request.readline()], ids=["body", "read", "readline"])
def test_an_unread_body_can_not_be_read_by_mistake(read):
    from finance.middleware import SignedOutBodyLimitMiddleware

    request = RequestFactory().post("/", _body(100_000), content_type=FORM)
    SignedOutBodyLimitMiddleware(lambda _request: None)(request)

    assert request.POST == {}
    assert request.FILES == {}
    with pytest.raises(OSError):
        read(request)


def test_the_server_collects_every_body_that_a_signed_out_visitor_may_send():
    from financial_planner.request_worker import SMALL_BODY_BYTES

    assert SMALL_BODY_BYTES >= settings.SIGNED_OUT_MAX_BODY_BYTES


# may_upload closes such a connection as well.
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ended, answer", [(False, True), (True, False)], ids=["signed in", "session ended"])
def test_the_server_learns_by_the_header_whether_a_member_sends_the_body(ended, answer):
    from django.utils import timezone

    from financial_planner.wsgi import application

    user, person, _household = make_member()
    client = Client()
    client.force_login(user)
    if ended:
        person.sessions_valid_after = timezone.now()
        person.save()
    body = _Body(_body(100_000))
    environ = RequestFactory().post("/accounts/", b"", content_type=FORM).environ
    environ |= {"CONTENT_LENGTH": "100000", "wsgi.input": body}
    assert application.may_upload(dict(environ)) is False

    environ["HTTP_COOKIE"] = f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}"
    assert application.may_upload(environ) is answer
    assert not body.asked_for
