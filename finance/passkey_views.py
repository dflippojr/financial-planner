import json

from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from .access import request_person as _person
from .auth_services import (
    InvalidOneTimeCode,
    clear_login_failures,
    complete_member_session,
    login_is_blocked,
    one_attempt_at_a_time,
    reauth_throttle_key,
    record_login_failure,
    throttle_key,
)
from .forms import RecoveryCodeOnlyForm
from .passkey_services import (
    PasskeyError,
    assert_passkey,
    authentication_options_json,
    clear_pending_passkey_login,
    complete_login_with_recovery_code,
    delete_passkey,
    passkeys_for,
    pending_passkey_next,
    pending_passkey_user,
    register_passkey,
    registration_options_json,
    set_require_passkey_after_password,
)
from .post_only import post_only
from .reauth import (
    CONFIRMED_BY_PASSKEY,
    CONFIRMED_BY_RECOVERY_CODE,
    recent_auth_is_fresh,
    requires_recent_auth,
    safe_next_url,
    stamp_recent_auth,
)
from .google_auth import password_sign_in_enabled
from .security_services import (
    client_ip,
    record_sign_in_failure_for_username,
    sign_out_other_sessions_after_sign_in_change,
)

PASSKEY_FAILED = "Sign-in failed. Check your credentials and try again later."
REAUTH_FAILED = "Confirmation failed. Try again later."


def _require_password_sign_in():
    # The passkey step only ever follows a password, so production mode (#792)
    # has no such step, even for a pending login stored before it was turned on.
    if not password_sign_in_enabled():
        raise Http404()


def _json_body(request):
    try:
        payload = json.loads(request.body.decode() or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _json_error(message, *, status=400, extra=None):
    payload = {"ok": False, "error": message}
    if extra:
        payload.update(extra)
    return JsonResponse(payload, status=status)


@post_only("account-settings")
@never_cache
def passkey_register_options(request):
    if not recent_auth_is_fresh(request):
        return _json_error("Re-authentication required.", status=403, extra={"reauth": True})
    return JsonResponse({"ok": True, "options": json.loads(registration_options_json(request, _person(request, related=True)))})


@post_only("account-settings")
@never_cache
def passkey_register(request):
    if not recent_auth_is_fresh(request):
        return _json_error("Re-authentication required.", status=403, extra={"reauth": True})
    payload = _json_body(request)
    if payload is None or "credential" not in payload:
        return _json_error("Passkey registration failed.")
    try:
        passkey = register_passkey(
            request,
            _person(request, related=True),
            payload["credential"],
            name=payload.get("name", ""),
        )
    except PasskeyError as exc:
        return _json_error(str(exc))
    return JsonResponse({"ok": True, "id": passkey.pk, "name": passkey.name})


@post_only("account-settings")
@never_cache
@requires_recent_auth("remove-passkey", form_url_name="account-settings")
def passkey_delete(request, passkey_id):
    with transaction.atomic():
        if delete_passkey(request.user, passkey_id, request=request) is None:
            raise Http404
        sign_out_other_sessions_after_sign_in_change(request)
    return redirect("account-settings")


@post_only("account-settings")
@never_cache
@requires_recent_auth("require-passkey", form_url_name="account-settings")
def passkey_require(request):
    person = _person(request, related=True)
    was_required = bool(person and person.require_passkey_after_password)
    with transaction.atomic():
        try:
            set_require_passkey_after_password(
                person, request.POST.get("require_passkey") == "on", request=request
            )
        except PasskeyError:
            pass
        if person is not None and person.require_passkey_after_password and not was_required:
            sign_out_other_sessions_after_sign_in_change(request)
    return redirect("account-settings")


def _recovery_code_accepted(request, user, code, key):
    with one_attempt_at_a_time(key) as allowed:
        if not allowed:
            return False
        try:
            complete_login_with_recovery_code(user, code, request=request)
        except InvalidOneTimeCode:
            record_login_failure(key)
            record_sign_in_failure_for_username(user.username, request)
            return False
        return True


def _passkey_refusal(request, person, payload, key, message, *, username=None):
    """Check the passkey answer in `payload`: None when it is right, else the error to send.

    With a username, a wrong answer is also listed among that member's failed sign-ins.
    """
    with one_attempt_at_a_time(key) as allowed:
        if not allowed:
            return _json_error(message, status=429)
        try:
            if payload is None or "credential" not in payload:
                raise PasskeyError("No passkey answer was sent.")
            assert_passkey(request, person, payload["credential"])
        except PasskeyError:
            record_login_failure(key)
            if username is not None:
                record_sign_in_failure_for_username(username, request)
            return _json_error(message)
        return None


@login_not_required
@never_cache
@require_http_methods(["GET", "POST"])
def passkey_sign_in(request):
    _require_password_sign_in()
    user = pending_passkey_user(request)
    if user is None or not hasattr(user, "person"):
        return redirect("login")
    form = RecoveryCodeOnlyForm(request.POST or None)
    error = None
    if request.method == "POST":
        key = throttle_key(user.username, client_ip(request))
        if form.is_valid() and _recovery_code_accepted(request, user, form.cleaned_data["recovery_code"], key):
            clear_login_failures(key)
            next_url = pending_passkey_next(request)
            clear_pending_passkey_login(request)
            # Signed in, but this does not count as a passkey or Google
            # confirmation for a member who requires a passkey.
            complete_member_session(request, user, method=CONFIRMED_BY_RECOVERY_CODE)
            return redirect(safe_next_url(request, next_url))
        error = PASSKEY_FAILED
    return render(
        request,
        "finance/passkey_sign_in.html",
        {
            "form": form,
            "error": error,
            "auth_card_layout": True,
        },
    )


@login_not_required
@require_POST
@never_cache
def passkey_sign_in_options(request):
    _require_password_sign_in()
    user = pending_passkey_user(request)
    if user is None or not hasattr(user, "person"):
        return _json_error(PASSKEY_FAILED, status=403)
    key = throttle_key(user.username, client_ip(request))
    if login_is_blocked(key):
        return _json_error(PASSKEY_FAILED, status=429)
    return JsonResponse({"ok": True, "options": json.loads(authentication_options_json(request, user.person))})


@login_not_required
@require_POST
@never_cache
def passkey_sign_in_assert(request):
    _require_password_sign_in()
    user = pending_passkey_user(request)
    if user is None or not hasattr(user, "person"):
        return _json_error(PASSKEY_FAILED, status=403)
    key = throttle_key(user.username, client_ip(request))
    refusal = _passkey_refusal(request, user.person, _json_body(request), key, PASSKEY_FAILED, username=user.username)
    if refusal is not None:
        return refusal
    clear_login_failures(key)
    next_url = pending_passkey_next(request)
    clear_pending_passkey_login(request)
    complete_member_session(request, user, method=CONFIRMED_BY_PASSKEY)
    return JsonResponse({"ok": True, "redirect": safe_next_url(request, next_url)})


@post_only("home")
@never_cache
def passkey_reauth_options(request):
    person = _person(request, related=True)
    if not passkeys_for(person).exists():
        raise Http404()
    key = reauth_throttle_key(request.user.username, client_ip(request))
    if login_is_blocked(key):
        return _json_error(REAUTH_FAILED, status=429)
    return JsonResponse({"ok": True, "options": json.loads(authentication_options_json(request, person))})


@post_only("home")
@never_cache
def passkey_reauth_assert(request):
    person = _person(request, related=True)
    if not passkeys_for(person).exists():
        raise Http404()
    key = reauth_throttle_key(request.user.username, client_ip(request))
    payload = _json_body(request)
    refusal = _passkey_refusal(request, person, payload, key, REAUTH_FAILED)
    if refusal is not None:
        return refusal
    clear_login_failures(key)
    stamp_recent_auth(request, CONFIRMED_BY_PASSKEY)
    next_url = safe_next_url(request, (payload or {}).get("next") or request.GET.get("next", ""))
    return JsonResponse({"ok": True, "redirect": next_url})
