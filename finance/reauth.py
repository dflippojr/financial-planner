from functools import wraps
from urllib.parse import urlencode

from django.conf import settings
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from .models import Passkey


RECENT_AUTH_SESSION_KEY = "recent_auth_at"
RECENT_AUTH_METHOD_SESSION_KEY = "recent_auth_method"

# How a confirmation was earned, stored next to its time.
CONFIRMED_BY_PASSWORD = "password"  # noqa: S105 - names a confirmation method, not a secret
CONFIRMED_BY_PASSKEY = "passkey"
CONFIRMED_BY_GOOGLE = "google"
CONFIRMED_BY_RECOVERY_CODE = "recovery-code"
CONFIRMED_BY_BREAK_GLASS = "break-glass"
CONFIRMED_BY_SETUP = "setup"

# The ways that count while a member requires a passkey after their password.
# Break-glass is the host operator's path back in for a member who lost their
# only passkey and has no Google.
CONFIRMATIONS_FOR_PASSKEY_MEMBERS = frozenset(
    {CONFIRMED_BY_PASSKEY, CONFIRMED_BY_GOOGLE, CONFIRMED_BY_BREAK_GLASS}
)

ACTION_LABELS = {
    "alert-email-address": "Change the alert notification address",
    "alert-ntfy-topic": "Change the ntfy notification topic",
    "invite": "Invite a household member",
    "leave-household": "Leave the household",
    "connect-google": "Connect Google",
    "disconnect-google": "Disconnect Google",
    "add-password": "Add a password",
    "remove-password": "Remove password",
    "share-account": "Share an account",
    "unshare-account": "Make an account private",
    "change-share-mode": "Change co-owned or lent",
    "delete-account": "Delete an account",
    "archive-account": "Archive an account",
    "export-data": "Download the data export",
    "year-end-csv": "Download a year-end CSV",
    "delete-my-data": "Delete my data",
    "connect-simplefin": "Connect SimpleFIN",
    "disconnect-simplefin": "Disconnect SimpleFIN",
    "connect-ai": "Connect an AI backend",
    "disconnect-ai": "Disconnect the AI backend",
    "connect-ai-key": "Connect your own AI API key",
    "disconnect-ai-key": "Disconnect your AI API key",
    "ai-key-defaults": "Change your AI API key settings",
    "link-ai-plan": "Link your Claude or Codex plan",
    "unlink-ai-plan": "Unlink your Claude or Codex plan",
    "ai-offer-plan": "Offer plan linking to the household",
    "ai-defaults": "Change AI backend defaults",
    "ai-offer-local": "Offer the household local model",
    "ai-offer-local-chat": "Offer local-model chat to the household",
    "ai-shared-local": "Use the household local model",
    "revoke-session": "Sign out a session",
    "revoke-other-sessions": "Sign out other sessions",
    "add-passkey": "Add a passkey",
    "remove-passkey": "Remove a passkey",
    "require-passkey": "Change passkey requirement",
}

ACCOUNT_SETTINGS_ACTIONS = {
    "connect-google": "connect-google",
    "disconnect-google": "disconnect-google",
    "add-password": "add-password",
    "remove-password": "remove-password",
}


def action_label(slug):
    return ACTION_LABELS.get(slug, "this action")


def stamp_recent_auth(request, method):
    request.session[RECENT_AUTH_SESSION_KEY] = timezone.now().timestamp()
    request.session[RECENT_AUTH_METHOD_SESSION_KEY] = method


def recent_auth_is_fresh(request):
    """Whether the session holds a confirmation that still counts.

    It counts for ten minutes. While the member requires a passkey after
    their password, only a passkey, Google or break-glass confirmation
    counts; that is checked now, not when it was earned, so turning the
    requirement on also stops an earlier password confirmation counting.
    """
    raw = request.session.get(RECENT_AUTH_SESSION_KEY)
    try:
        stamped_at = float(raw)
    except (TypeError, ValueError):
        return False
    age = timezone.now().timestamp() - stamped_at
    if not 0 <= age <= settings.REAUTH_WINDOW_SECONDS:
        return False
    if request.session.get(RECENT_AUTH_METHOD_SESSION_KEY) in CONFIRMATIONS_FOR_PASSKEY_MEMBERS:
        return True
    return not member_requires_passkey(request.user)


def member_requires_passkey(user):
    """Whether the member has turned on a passkey after password and still has a passkey."""
    person = getattr(user, "person", None)
    if person is None or not person.require_passkey_after_password:
        return False
    return Passkey.objects.filter(member=person).exists()


def safe_next_url(request, target, default=None):
    if default is None:
        default = reverse("home")
    candidate = target or ""
    if not url_has_allowed_host_and_scheme(candidate, allowed_hosts={request.get_host()}):
        return default
    return candidate


def reauth_redirect(request, action, form_url):
    next_url = safe_next_url(request, form_url, default=reverse("home"))
    query = urlencode({"next": next_url, "action": action})
    return redirect(f"{reverse('reauth')}?{query}")


def requires_recent_auth(
    action, *, form_url_name=None, form_url=None, action_from_post=None, post_field="action"
):
    """Refuse a stale POST and send the member to /reauth/ instead.

    GET requests pass through. The member returns to the form page and
    submits again; the original POST is never replayed. form_url, when
    given, builds that page's address from the request, for a form whose
    page needs its own query.
    """

    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if request.method != "POST":
                return view_func(request, *args, **kwargs)
            resolved_action = action
            if action_from_post is not None:
                posted = request.POST.get(post_field)
                if posted not in action_from_post:
                    return view_func(request, *args, **kwargs)
                resolved_action = action_from_post[posted]
            if recent_auth_is_fresh(request):
                return view_func(request, *args, **kwargs)
            if form_url is not None:
                back = form_url(request)
            elif form_url_name:
                back = reverse(form_url_name)
            else:
                back = request.path
            return reauth_redirect(request, resolved_action, back)

        return wrapped

    return decorator
