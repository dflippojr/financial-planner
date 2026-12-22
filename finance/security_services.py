from datetime import datetime, timedelta
import ipaddress

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, logout
from django.contrib.sessions.models import Session
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from .audit_services import append_event
from .auth_services import normalize_username
from .models import AuditEvent, MemberSecurityEvent, MemberSession, Person

AUTH_AT_SESSION_KEY = "auth_at"


SECURITY_EVENT_RETENTION_DAYS = 90
USER_AGENT_MAX_LENGTH = 200
SESSION_ACTIVITY_MIN_INTERVAL = timedelta(minutes=1)

EVENT_TYPES = MemberSecurityEvent.EventType


def stamp_session_auth_at(session, when=None):
    when = when or timezone.now()
    session[AUTH_AT_SESSION_KEY] = when.isoformat()


def session_auth_at(session):
    raw = session.get(AUTH_AT_SESSION_KEY) if session is not None else None
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.utc)
    return parsed


def enforce_session_validity(request):
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    person = _person_from(user)
    if person is None or person.sessions_valid_after is None:
        return False
    stamped = session_auth_at(getattr(request, "session", None))
    if stamped is None or stamped < person.sessions_valid_after:
        logout(request)
        return True
    return False


def _is_trusted_proxy(remote_addr):
    try:
        address = ipaddress.ip_address(remote_addr)
    except ValueError:
        return False
    return any(address in network for network in getattr(settings, "TRUSTED_PROXY_IPS", ()))


def _forwarded_address(value):
    try:
        return str(ipaddress.ip_address(value.strip()))[:45]
    except ValueError:
        return None


def client_ip(request):
    # Anything that can reach the app port can send CF-Connecting-IP and
    # X-Forwarded-For, so both count only on a connection from an address in
    # TRUSTED_PROXY_IPS (Tailscale Serve, the cloudflared connector). From
    # there, CF-Connecting-IP names the visitor Cloudflare saw; without it,
    # the right-most X-Forwarded-For hop is the one that proxy appended. The
    # first header present decides, and a malformed value (an empty one too)
    # falls back to the connecting address rather than to the other header.
    if request is None:
        return ""
    remote_addr = request.META.get("REMOTE_ADDR") or ""
    if _is_trusted_proxy(remote_addr):
        if "HTTP_CF_CONNECTING_IP" in request.META:
            return _forwarded_address(request.META["HTTP_CF_CONNECTING_IP"] or "") or remote_addr[:45]
        parts = [part.strip() for part in (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",") if part.strip()]
        if parts:
            return _forwarded_address(parts[-1]) or remote_addr[:45]
    return remote_addr[:45]


def client_user_agent(request):
    if request is None:
        return ""
    return (request.META.get("HTTP_USER_AGENT") or "")[:USER_AGENT_MAX_LENGTH]


def _person_from(member):
    if member is None:
        return None
    if isinstance(member, Person):
        person = member
    else:
        try:
            person = member.person
        except (AttributeError, Person.DoesNotExist):
            return None
    if person is None or person.pk is None:
        return None
    return person


def record_security_event(member, event_type, *, request=None, ip_address="", user_agent=""):
    person = _person_from(member)
    if person is None:
        return None
    return MemberSecurityEvent.objects.create(
        member=person,
        event_type=event_type,
        ip_address=ip_address or client_ip(request),
        user_agent=user_agent or client_user_agent(request),
    )


def record_sign_in_failure_for_username(username, request):
    normalized = normalize_username(username or "")
    if not normalized:
        return None
    user = get_user_model().objects.filter(username=normalized).select_related("person").first()
    person = _person_from(user)
    if person is None:
        return None
    return record_security_event(person, EVENT_TYPES.SIGN_IN_FAILURE, request=request)


def events_for(principal):
    return MemberSecurityEvent.objects.visible_to(principal).order_by("-occurred_at", "-pk")


def active_sessions_for(principal, *, now=None):
    now = now or timezone.now()
    live_keys = Session.objects.filter(expire_date__gte=now).values("session_key")
    return (
        MemberSession.objects.visible_to(principal)
        .filter(session_key__in=live_keys)
        .order_by("-last_activity_at", "-pk")
    )


def touch_member_session(request, *, force=False):
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    person = _person_from(user)
    if person is None:
        return None
    session_key = request.session.session_key
    if not session_key:
        request.session.save()
        session_key = request.session.session_key
    if not session_key:
        return None
    ip_address = client_ip(request)
    user_agent = client_user_agent(request)
    now = timezone.now()
    row, created = MemberSession.objects.get_or_create(
        session_key=session_key,
        defaults={
            "member": person,
            "ip_address": ip_address,
            "user_agent": user_agent,
            "created_at": now,
            "last_activity_at": now,
        },
    )
    if row.member_id != person.pk:
        return row
    if created:
        return row
    stale = force or (now - row.last_activity_at) >= SESSION_ACTIVITY_MIN_INTERVAL
    changed = row.ip_address != ip_address or row.user_agent != user_agent
    if not stale and not changed:
        return row
    row.ip_address = ip_address
    row.user_agent = user_agent
    row.last_activity_at = now
    row.save(update_fields=("ip_address", "user_agent", "last_activity_at"))
    return row


def drop_session_index(session_key):
    if not session_key:
        return 0
    deleted, _detail = MemberSession.objects.filter(session_key=session_key).delete()
    return deleted


def retouch_after_session_cycle(request, previous_key):
    if previous_key and previous_key != request.session.session_key:
        drop_session_index(previous_key)
    return touch_member_session(request, force=True)


def _delete_django_sessions(session_keys):
    keys = [key for key in session_keys if key]
    if not keys:
        return
    Session.objects.filter(session_key__in=keys).delete()
    MemberSession.objects.filter(session_key__in=keys).delete()


def revoke_indexed_sessions_for_user(user):
    try:
        person = user.person
    except (AttributeError, Person.DoesNotExist):
        return
    if person is None or person.pk is None:
        return
    keys = list(MemberSession.objects.filter(member_id=person.pk).values_list("session_key", flat=True))
    _delete_django_sessions(keys)


@transaction.atomic
def revoke_session_for(principal, session_id, *, current_session_key=None, request=None):
    row = MemberSession.objects.visible_to(principal).filter(pk=session_id).first()
    if row is None:
        raise Http404()
    was_current = bool(current_session_key) and row.session_key == current_session_key
    _delete_django_sessions([row.session_key])
    person = _person_from(principal)
    append_event(action=AuditEvent.Action.SESSION_REVOKED, actor=person, target_id=row.pk)
    if not was_current:
        record_security_event(principal, EVENT_TYPES.SIGN_OUT, request=request)
    return was_current


@transaction.atomic
def revoke_other_sessions_for(principal, current_session_key, *, session=None, request=None):
    person = _person_from(principal)
    now = timezone.now()
    if person is not None:
        person.sessions_valid_after = now
        person.save(update_fields=("sessions_valid_after", "updated_at"))
    if session is not None:
        stamp_session_auth_at(session, now)
    rows = list(MemberSession.objects.visible_to(principal).exclude(session_key=current_session_key or ""))
    _delete_django_sessions([row.session_key for row in rows])
    user = getattr(person, "user", None) if person is not None else None
    if user is None:
        user = getattr(principal, "user", None)
    from .passkey_services import clear_pending_passkey_logins_for_user

    clear_pending_passkey_logins_for_user(user)
    if person is not None:
        append_event(action=AuditEvent.Action.OTHER_SESSIONS_REVOKED, actor=person, target_id=person.pk,
                     changed_fields=("session",))
    if rows:
        record_security_event(principal, EVENT_TYPES.SIGN_OUT, request=request)
    return len(rows)


OTHER_SESSIONS_SIGNED_OUT = "Your other sessions were signed out."


def sign_out_other_sessions_after_sign_in_change(request):
    """End the member's other sessions after they change how they sign in.

    The current session stays signed in. Call it after any session key cycle,
    so the key kept is the one the browser now holds, and inside the same
    transaction as the change, so the two succeed or fail together. The page
    says other sessions were signed out only when there were any.
    """
    count = revoke_other_sessions_for(
        request.user, request.session.session_key, session=request.session, request=request
    )
    if count:
        messages.success(request, OTHER_SESSIONS_SIGNED_OUT)
    return count


def purge_old_security_events(*, now=None):
    now = now or timezone.now()
    cutoff = now - timedelta(days=SECURITY_EVENT_RETENTION_DAYS)
    deleted, _detail = MemberSecurityEvent.objects.filter(occurred_at__lt=cutoff).delete()
    return deleted


def purge_expired_sessions(*, now=None):
    now = now or timezone.now()
    deleted, _detail = Session.objects.filter(expire_date__lt=now).delete()
    return deleted


def purge_stale_member_sessions(*, now=None):
    now = now or timezone.now()
    live_keys = Session.objects.filter(expire_date__gte=now).values("session_key")
    deleted, _detail = MemberSession.objects.exclude(session_key__in=live_keys).delete()
    return deleted
