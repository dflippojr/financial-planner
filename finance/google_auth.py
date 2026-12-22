import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction

from allauth.socialaccount.models import SocialAccount

from .audit_services import append_event
from .auth_services import throttle_key
from .lifecycle_services import lock_actor_household
from .models import AuditEvent, Person
from .security_services import EVENT_TYPES, record_security_event


GOOGLE_THROTTLE_USERNAME = "\0google"
GOOGLE_PENDING_SESSION_KEY = "google_pending"
GOOGLE_FLOW_BIND_KEY = "google_pending_bind"
GOOGLE_FLOW_NONCE_STATE_KEY = "google_flow_nonce"
GOOGLE_FAILED = "Google sign-in failed. Try again later, or use a password if you have one."
GOOGLE_ONLY_FAILED = "Google sign-in failed. Try again later."
GOOGLE_ONLY_NOTICE = "Password sign-in is turned off. Use Google."


class GoogleOnboardingConflict(Exception):
    """Google identity is already linked, or linking raced another completion."""


def google_signin_enabled():
    return bool(
        (getattr(settings, "GOOGLE_CLIENT_ID", "") or "").strip()
        and (getattr(settings, "GOOGLE_CLIENT_SECRET", "") or "").strip()
    )


def google_only_sign_in():
    """Production mode (#792): Google is the only way in and no password is accepted."""
    return bool(getattr(settings, "GOOGLE_ONLY_SIGN_IN", False))


def password_sign_in_enabled():
    return not google_only_sign_in()


def has_usable_password_sign_in(user):
    """Whether the member's password can sign them in: never in production mode."""
    return password_sign_in_enabled() and user.has_usable_password()


def google_failed_message():
    return GOOGLE_FAILED if password_sign_in_enabled() else GOOGLE_ONLY_FAILED


def google_throttle_key(remote_address):
    return throttle_key(GOOGLE_THROTTLE_USERNAME, remote_address, per_username=False)


def google_email_is_verified(extra_data):
    extra_data = extra_data or {}
    verified = extra_data.get("email_verified")
    if verified is True or verified == "true":
        return True
    verified_email = extra_data.get("verified_email")
    return verified_email is True or verified_email == "true"


def has_google_account(user):
    if user is None or not getattr(user, "pk", None):
        return False
    return SocialAccount.objects.filter(user=user, provider="google").exists()


def has_usable_google_sign_in(user):
    return google_signin_enabled() and has_google_account(user)


def complete_google_onboarding(uid, create_member, link_account):
    try:
        with transaction.atomic():
            existing = (
                SocialAccount.objects.select_for_update()
                .filter(provider="google", uid=str(uid))
                .first()
            )
            if existing is not None:
                raise GoogleOnboardingConflict
            user, recovery_codes = create_member()
            link_account(user)
            return user, recovery_codes
    except IntegrityError as exc:
        raise GoogleOnboardingConflict from exc


def google_uid(extra_data):
    extra_data = extra_data or {}
    return extra_data.get("sub") or extra_data.get("id")


def google_reauth_identity_matches(user, extra_data):
    uid = str(google_uid(extra_data) or "")
    if not uid or user is None or not getattr(user, "is_authenticated", False):
        return False
    return SocialAccount.objects.filter(user=user, provider="google", uid=uid).exists()


def google_reauth_is_recent(extra_data):
    """Whether a Google confirmation round trip is fresh enough.

    Google sends auth_time only to published, verified apps, so a household
    app in testing mode normally gets just iat: proof of a fresh round trip
    through the account chooser, not of a fresh password entry (an owner
    decision recorded in docs/requirements.md). When auth_time is present,
    it is the stricter check and is used instead.
    """
    extra_data = extra_data or {}
    claim = "auth_time" if extra_data.get("auth_time") is not None else "iat"
    try:
        moment = int(extra_data.get(claim))
    except (TypeError, ValueError):
        return False
    from django.utils import timezone

    age = timezone.now().timestamp() - moment
    return 0 <= age <= settings.GOOGLE_REAUTH_MAX_AGE_SECONDS


def username_is_taken(username):
    return get_user_model().objects.filter(username=username).exists()


def _pending_map(session_value):
    if not isinstance(session_value, dict):
        return {}
    if session_value.get("intent") in ("join", "setup", "login"):
        return {}
    return dict(session_value)


def store_google_pending(request, payload):
    nonce = secrets.token_urlsafe(16)
    pending = _pending_map(request.session.get(GOOGLE_PENDING_SESSION_KEY))
    pending[nonce] = payload
    request.session[GOOGLE_PENDING_SESSION_KEY] = pending
    request.session[GOOGLE_FLOW_BIND_KEY] = nonce
    return nonce


def peek_google_pending(request, nonce):
    if not nonce:
        return None
    payload = _pending_map(request.session.get(GOOGLE_PENDING_SESSION_KEY)).get(nonce)
    if not isinstance(payload, dict):
        return None
    return payload


def consume_google_pending(request, sociallogin):
    return consume_google_pending_for_state(request, sociallogin.state)


def consume_google_pending_for_state(request, state):
    nonce = (state or {}).get(GOOGLE_FLOW_NONCE_STATE_KEY)
    payload = peek_google_pending(request, nonce)
    if not nonce:
        return None
    pending = _pending_map(request.session.get(GOOGLE_PENDING_SESSION_KEY))
    pending.pop(nonce, None)
    request.session[GOOGLE_PENDING_SESSION_KEY] = pending
    return payload


def bind_google_flow_nonce(request, state):
    nonce = request.session.pop(GOOGLE_FLOW_BIND_KEY, None)
    if not nonce:
        return None
    state[GOOGLE_FLOW_NONCE_STATE_KEY] = nonce
    return nonce


def lock_member_for_sign_in_change(user):
    locked = get_user_model().objects.select_for_update().get(pk=user.pk)
    person = Person.objects.filter(user_id=locked.pk).first()
    if person is not None:
        lock_actor_household(person)
    return locked


def _audit_sign_in_change(user, action):
    person = Person.objects.filter(user_id=user.pk).first()
    if person is not None:
        append_event(action=action, actor=person, target_id=person.pk)


@transaction.atomic
def record_google_connection(user, request):
    """Audit a Google connect and list it in the member's own security events."""
    _audit_sign_in_change(user, AuditEvent.Action.GOOGLE_CONNECTED)
    record_security_event(user, EVENT_TYPES.GOOGLE_CONNECTED, request=request)


@transaction.atomic
def disconnect_google_account(user):
    locked = lock_member_for_sign_in_change(user)
    if not has_google_account(locked):
        return False
    if has_usable_google_sign_in(locked) and not has_usable_password_sign_in(locked):
        return False
    SocialAccount.objects.filter(user=locked, provider="google").delete()
    _audit_sign_in_change(locked, AuditEvent.Action.GOOGLE_DISCONNECTED)
    return True


def unlink_google_for_break_glass(locked_user):
    """Operator path (#792): remove the Google link even when it is the last sign-in method.

    Called with the member already locked, by `manage.py break_glass_sign_in
    --unlink-google`, whose one-time link is the way back in.
    """
    if not has_google_account(locked_user):
        return False
    SocialAccount.objects.filter(user=locked_user, provider="google").delete()
    _audit_sign_in_change(locked_user, AuditEvent.Action.GOOGLE_DISCONNECTED)
    return True


@transaction.atomic
def remove_member_password(user):
    locked = lock_member_for_sign_in_change(user)
    if not has_usable_google_sign_in(locked) or not locked.has_usable_password():
        return False
    locked.set_unusable_password()
    locked.save(update_fields=("password",))
    _audit_sign_in_change(locked, AuditEvent.Action.PASSWORD_REMOVED)
    return True
