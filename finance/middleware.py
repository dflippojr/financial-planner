import io

from django.conf import settings
from django.contrib.auth.middleware import AuthenticationMiddleware, LoginRequiredMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.handlers.wsgi import WSGIRequest
from django.db import close_old_connections
from django.http import HttpResponse

from . import security_services


def _static_prefix():
    prefix = settings.STATIC_URL or "/static/"
    if not prefix.startswith("/"):
        prefix = f"/{prefix}"
    if not prefix.endswith("/"):
        prefix = f"{prefix}/"
    return prefix


class LoginRequiredExceptStaticMiddleware(LoginRequiredMiddleware):
    """Default-deny auth, with WhiteNoise's /static/ prefix left public."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.path.startswith(_static_prefix()):
            return None
        return super().process_view(request, view_func, view_args, view_kwargs)


class _UnreadBody(io.IOBase):
    """Stands for a body that nobody may read."""

    def read(self, *_size):
        raise OSError("This body is too large to read before it is known who sends it.")

    readline = read


class SignedOutBodyLimitMiddleware:
    """Read a large body only for a member who is signed in.

    It is the first middleware, so it closes the body before anything can read it, and
    opens it once the member and the page are known, before the CSRF check. Whatever
    answers without getting that far, such as the page for an error or an unknown
    address, finds an empty form.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.login_required = LoginRequiredExceptStaticMiddleware(get_response)

    def __call__(self, request):
        # The server accepts only digits here. Django reads no body without this header.
        if int(request.META.get("CONTENT_LENGTH") or 0) > settings.SIGNED_OUT_MAX_BODY_BYTES:
            request.closed_body, request._stream = request._stream, _UnreadBody()
            # Django's own way to keep a form from being read once more.
            request._mark_post_parse_error()
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not hasattr(request, "closed_body"):
            return None
        if request.user.is_authenticated:
            request._stream = request.closed_body
            del request.closed_body, request._post, request._files
            return None
        # A page for members sends the visitor to sign in, as it does with a small form.
        return self.login_required.process_view(request, view_func, view_args, view_kwargs) or HttpResponse(
            "This is too large to send without signing in.", status=413, content_type="text/plain")


def may_upload(environ):
    """Whether a member sends this request, by its header; the server asks before it waits for a large body."""
    close_old_connections()
    try:
        request = WSGIRequest(environ)
        for middleware in (SessionMiddleware, AuthenticationMiddleware):
            middleware(lambda _request: HttpResponse()).process_request(request)
        security_services.enforce_session_validity(request)
        return request.user.is_authenticated
    finally:
        close_old_connections()


class MemberSessionActivityMiddleware:
    """Keep the member session index current without scanning django_session."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from .security_services import enforce_session_validity, touch_member_session

        enforce_session_validity(request)
        response = self.get_response(request)
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            touch_member_session(request)
        return response


class SecurityPolicyHeadersMiddleware:
    """Add the configured CSP and Permissions-Policy unless a view set its own."""

    HEADERS = (
        ("Content-Security-Policy", "CONTENT_SECURITY_POLICY"),
        ("Permissions-Policy", "PERMISSIONS_POLICY"),
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        for header, setting in self.HEADERS:
            value = getattr(settings, setting, "")
            if value and header not in response:
                response[header] = value
        return response
