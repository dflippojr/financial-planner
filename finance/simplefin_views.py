import json
from datetime import date, datetime

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import request_person as _person, visible_rows
from .households import current_household
from .forms import SimpleFinSetupForm
from .models import Account, AccountLink, SimpleFinConnection
from .post_only import post_only
from .reauth import requires_recent_auth
from .security_services import EVENT_TYPES, record_security_event
from .simplefin_budget import (
    DAILY_REQUEST_CAP,
    SCHEDULED_RESERVE,
    SimpleFinBudgetExceeded,
    interactive_requests_left,
    requests_used,
)
from .simplefin_earlier_ids import EarlierIdOverlaps, unread_days
from .simplefin_errors import SimpleFinAlreadyClaimed, SimpleFinError, SimpleFinRateLimited
from .simplefin_flow import BRIDGE_URL, FlowError, cancel_flow, check_flow, start_flow
from .simplefin_file_days import file_owned_days
from .simplefin_health import bank_rows, last_synced_days, stored_read
from .simplefin_schedule import next_scheduled_sync
from .simplefin_services import (
    claim_connection,
    disconnect_connection,
    load_remote_accounts,
    save_account_links,
    stored_listing,
    sync_connection,
)

# The Fix and Add pop-ups must stay reachable from this page so it can see
# them close and close them itself. Django's default, same-origin, would put a
# cross-origin pop-up in another browsing context group, where it reads as
# closed at once and window.close() does nothing.
OPENER_POLICY = "same-origin-allow-popups"


def _linkable_accounts(person):
    return list(
        Account.objects.visible_to(person)
        .filter(status=Account.Status.ACTIVE, archived_at__isnull=True, account_type__in=Account.SIMPLEFIN_TYPES)
        .order_by("name", "pk")
    )


def _posted_indexes(request):
    indexes = []
    for key in request.POST:
        if key.startswith("sf_id_") and key[len("sf_id_"):].isdigit():
            indexes.append(int(key[len("sf_id_"):]))
    return sorted(indexes)


def _choices_from_post(request, remotes):
    # Match each posted row to a remote account by its id, never by position:
    # SimpleFIN may list accounts in a different order on the next fetch.
    remotes_by_id = {remote["id"]: remote for remote in remotes}
    choices = []
    for index in _posted_indexes(request):
        remote = remotes_by_id.get(request.POST.get(f"sf_id_{index}", ""))
        if remote is None:
            continue
        action = request.POST.get(f"action_{index}", "ignore")
        cutover_raw = request.POST.get(f"cutover_{index}", "")
        cutover = date.fromisoformat(cutover_raw) if cutover_raw else None
        account_id = request.POST.get(f"account_id_{index}", "")
        choices.append(
            {
                "simplefin_account_id": remote["id"],
                "action": action,
                "account_id": int(account_id) if account_id.isdigit() else None,
                "cutover_date": cutover,
                "name": (request.POST.get(f"name_{index}", "") or remote["name"]).strip(),
                "account_type": request.POST.get(f"account_type_{index}", Account.Type.CHECKING),
                "sharing": request.POST.get(f"sharing_{index}", Account.Scope.PRIVATE),
            }
        )
    return choices


def _stored_messages(connection):
    read = stored_read(connection)
    found = read.get("messages")
    return [message for message in found if isinstance(message, str)] if isinstance(found, list) else []


def _remote_accounts(connection):
    """The account list from the newest stored read; read once if none is stored yet.

    The page otherwise makes no SimpleFIN request: every request draws on the
    connection's small daily budget.
    """
    if connection is None:
        return [], [], ""
    remotes = stored_listing(connection)
    if remotes is not None:
        return remotes, _stored_messages(connection), ""
    try:
        remotes, provider_messages = load_remote_accounts(connection)
        connection.refresh_from_db()
        return remotes, provider_messages, ""
    except SimpleFinError as exc:
        return [], [], str(exc)


def _handle_claim(request, connection, form):
    if connection is not None:
        messages.error(request, "Disconnect the existing SimpleFIN connection before adding another.")
        return redirect("simplefin-connections")
    if not form.is_valid():
        return None
    try:
        claim_connection(request.user, form.cleaned_data["token"])
    except SimpleFinAlreadyClaimed as exc:
        # Usually a double-clicked Connect: the other request claimed the token.
        if SimpleFinConnection.objects.filter(owner=_person(request)).exists():
            messages.success(request, "SimpleFIN is connected. Link the accounts below.")
        else:
            messages.info(request, str(exc))
        return redirect("simplefin-connections")
    except SimpleFinError as exc:
        form.add_error("token", str(exc))
        return None
    except PermissionDenied as exc:
        raise Http404 from exc
    record_security_event(request.user, EVENT_TYPES.SIMPLEFIN_CONNECTION_CHANGED, request=request)
    messages.success(request, "SimpleFIN is connected. Link the accounts below.")
    return redirect("simplefin-connections")


def _can_start_after(overlaps):
    return all(overlap.day_after is not None for overlap in overlaps)


def _save_links(request, connection, choices):
    """Save the posted links; raise EarlierIdOverlaps when the member has not yet answered for an overlap (#837)."""
    answer = request.POST.get("overlap")
    try:
        save_account_links(request.user, connection.pk, choices, ask_overlaps=answer != "again")
    except EarlierIdOverlaps as found:
        if answer != "after" or not _can_start_after(found.overlaps.values()):
            raise
        for choice in choices:
            overlap = found.overlaps.get(choice["simplefin_account_id"])
            if overlap is not None:
                choice["cutover_date"] = overlap.day_after
        save_account_links(request.user, connection.pk, choices, ask_overlaps=True)


def _start_days(connection):
    """{SimpleFIN account id: (account id, its name, first day SimpleFIN supplies)} of the transactions-mode links."""
    links = AccountLink.objects.filter(connection=connection, mode=AccountLink.Mode.TRANSACTIONS)
    return {
        remote_id: start for remote_id, *start in links.order_by("account__name", "pk").values_list(
            "simplefin_account_id", "account_id", "account__name", "cutover_date"
        )
    }


def _say_start_days(request, before, after):
    """Name the first day of each new or moved link: a blank date can start it on a day with no rows yet (#837)."""
    said = [
        f"{name}: transactions dated {day.isoformat()} or later come from this SimpleFIN link, which reads no earlier days."
        for remote_id, (account_id, name, day) in after.items()
        if before.get(remote_id) != [account_id, name, day]
    ]
    if said:
        messages.info(request, " ".join(said))


def _say_unread_days(request, before, after, blank):
    """For each account newly linked with a blank date, say which days may lack a purchase and how to bring it in (#1118).

    Reading the last synced day again instead could count a purchase twice:
    a row the bank describes differently under its new id matches nothing.
    """
    for remote_id, (account_id, name, start) in after.items():
        if remote_id not in blank or before.get(remote_id, [None])[0] == account_id:
            continue
        days = unread_days(account_id, remote_id, start)
        if days is None:
            continue
        first, last = (day.isoformat() for day in days)
        when, which = (f"on {first}", "that day") if first == last else (f"from {first} to {last}", "those days")
        messages.warning(
            request,
            f"{name}: a purchase that posted {when} after the last sync of the earlier link can be missing. To bring it "
            f"in, import the bank's file for {which}: what SimpleFIN or a file already supplied is left out as a duplicate, "
            "but a purchase you added by hand in other words is not.",
        )


def _sync_saved_links(request, connection):
    """Sync the links just saved. None when the sync failed, so the page shows why."""
    try:
        sync_connection(request.user, connection.pk)
    except SimpleFinBudgetExceeded:
        messages.success(request, "Account links saved. They sync on the next scheduled run.")
    except SimpleFinRateLimited:
        # Saving links never bypasses the manual sync limit.
        messages.success(request, "Account links saved. They sync on the next scheduled run, or with Sync now once the 15-minute wait is over.")
    except SimpleFinError as exc:
        messages.error(request, str(exc))
        return None
    except PermissionDenied as exc:
        raise Http404 from exc
    else:
        messages.success(request, "Account links saved and synced.")
    return redirect("simplefin-connections")


def _handle_link(request, connection, remotes, load_error):
    if not remotes:
        messages.error(request, load_error or "SimpleFIN accounts could not be listed.")
        return redirect("simplefin-connections")
    before = _start_days(connection)
    try:
        choices = _choices_from_post(request, remotes)
        blank = {choice["simplefin_account_id"] for choice in choices if choice["cutover_date"] is None}
        _save_links(request, connection, choices)
    except SimpleFinError as exc:
        messages.error(request, str(exc))
        return None
    except PermissionDenied as exc:
        raise Http404 from exc
    except ValueError:
        messages.error(request, "Check the cut-over dates and try again.")
        return None
    response = _sync_saved_links(request, connection)
    # Read after the sync: a capped first sync moves the start (#640).
    after = _start_days(connection)
    _say_start_days(request, before, after)
    _say_unread_days(request, before, after, blank)
    return response


def _overlap_question(request, found):
    """The overlaps to show, and the posted form to send again with the member's answer."""
    fields = [
        (name, value) for name, value in request.POST.items() if name not in {"csrfmiddlewaretoken", "overlap"}
    ]
    overlaps = list(found.overlaps.values())
    return {"overlaps": overlaps, "overlap_fields": fields, "can_start_after": _can_start_after(overlaps)}


def _orphaned_links(person, connection, remotes, load_error):
    """Saved links whose account the latest successful read no longer reports.

    Empty when the read failed: an outage must never make a link look orphaned.
    A linked account the member can no longer see keeps its name and dates hidden.
    """
    if connection is None or load_error:
        return []
    reported = {remote["id"] for remote in remotes}
    links = list(
        AccountLink.objects.filter(connection=connection)
        .exclude(simplefin_account_id__in=reported)
        .order_by("account__name", "pk")
        .values("simplefin_account_id", "account_id", "account__name", "cutover_date", "mode")
    )
    visible = set(visible_rows(Account, person).values_list("pk", flat=True))
    last_synced = last_synced_days({link["account_id"] for link in links} & visible)
    rows = []
    for link in links:
        shown = link["account_id"] in visible
        rows.append({
            "simplefin_account_id": link["simplefin_account_id"],
            "visible": shown,
            "account_name": link["account__name"] if shown else "",
            "last_synced": last_synced.get(link["account_id"]) if shown else None,
            "cutover": link["cutover_date"] if shown else None,
            "owned": _owned_days(link["account_id"], link["cutover_date"], link["mode"]) if shown else None,
        })
    return rows


def _handle_orphans(request, connection, orphans, load_error):
    """Keep or unlink the posted orphaned links. Unlink is the Ignore path: only the link is deleted."""
    if load_error:
        messages.error(request, "SimpleFIN accounts could not be listed, so no link was changed.")
        return redirect("simplefin-connections")
    orphan_ids = {row["simplefin_account_id"] for row in orphans}
    unlink = []
    for key in request.POST:
        suffix = key.removeprefix("orphan_id_")
        if suffix == key or not suffix.isdigit():
            continue
        simplefin_account_id = request.POST.get(key, "")
        # Only links the latest read no longer reports; a reported link is changed in the table above.
        if simplefin_account_id in orphan_ids and request.POST.get(f"orphan_action_{suffix}") == "unlink":
            unlink.append({"simplefin_account_id": simplefin_account_id, "action": "ignore"})
    if not unlink:
        messages.info(request, "No link was changed.")
        return redirect("simplefin-connections")
    try:
        save_account_links(request.user, connection.pk, unlink)
    except PermissionDenied as exc:
        raise Http404 from exc
    if len(unlink) == 1:
        messages.success(request, "Unlinked 1 account. Its transactions were kept.")
    else:
        messages.success(request, f"Unlinked {len(unlink)} accounts. Their transactions were kept.")
    return redirect("simplefin-connections")


def _owned_days(account_id, cutover, mode):
    """The days file imports own after a transactions-mode link's cut-over (#743), or None."""
    if mode != AccountLink.Mode.TRANSACTIONS:
        return None
    owned = file_owned_days(account_id, cutover)
    return owned if owned.through is not None else None


def _cutover_for(remote, link_map):
    link = link_map.get(remote["id"])
    if link is not None:
        return link, link.cutover_date.isoformat()
    # Leave it blank for unlinked rows: the server defaults to the day after the
    # *selected* account's latest transaction, which a prefill cannot know.
    return None, ""


def _schedule_state(connection):
    if connection is None:
        return None, False
    try:
        next_sync = next_scheduled_sync(settings.SIMPLEFIN_SYNC_CRON)
    except ValueError:
        next_sync = None
    can_sync_now = connection.last_sync_at is None or (
        (timezone.now() - connection.last_sync_at).total_seconds()
        >= settings.SIMPLEFIN_SYNC_MIN_INTERVAL_SECONDS
    )
    return next_sync, can_sync_now and interactive_requests_left(connection) > 0


@require_http_methods(["GET", "POST"])
@never_cache
@requires_recent_auth(
    "connect-simplefin",
    form_url_name="simplefin-connections",
    action_from_post={"claim": "connect-simplefin"},
    post_field="intent",
)
def connections(request):
    person = _person(request)
    connection = SimpleFinConnection.objects.filter(owner=person).first()
    form = SimpleFinSetupForm(request.POST if request.POST.get("intent") == "claim" else None)
    remotes, provider_messages, load_error = _remote_accounts(connection)
    if request.method == "POST" and request.POST.get("intent") == "claim":
        response = _handle_claim(request, connection, form)
        if response is not None:
            return response
    question = {}
    if request.method == "POST" and request.POST.get("intent") == "link" and connection is not None:
        try:
            response = _handle_link(request, connection, remotes, load_error)
        except EarlierIdOverlaps as found:
            response, question = None, _overlap_question(request, found)
        if response is not None:
            return response
    orphans = _orphaned_links(person, connection, remotes, load_error)
    if request.method == "POST" and request.POST.get("intent") == "orphans" and connection is not None:
        return _handle_orphans(request, connection, orphans, load_error)
    link_map = {
        link.simplefin_account_id: link
        for link in AccountLink.objects.select_related("account").filter(connection=connection)
    } if connection is not None else {}
    accounts = _linkable_accounts(person)
    listed_ids = {account.pk for account in accounts}
    rows = []
    for remote in remotes:
        link, cutover = _cutover_for(remote, link_map)
        # A link to an archived or hidden account cannot be shown in the
        # account list; keep it unchanged unless the member picks another action.
        unlisted = link is not None and link.account_id not in listed_ids
        # An unlisted account may be one the member can no longer see: name none of its days.
        owned = _owned_days(link.account.pk, link.cutover_date, link.mode) if link and not unlisted else None
        rows.append({**remote, "link": link, "link_unlisted": unlisted, "default_cutover": cutover, "owned": owned})
    next_sync, can_sync_now = _schedule_state(connection)
    response = render(
        request,
        "finance/connections.html",
        {
            "form": form,
            "connection": connection,
            "rows": rows,
            "orphans": orphans,
            "accounts": accounts,
            "has_household": current_household(person) is not None,
            "provider_messages": provider_messages,
            "load_error": load_error,
            "next_sync": next_sync,
            "can_sync_now": can_sync_now,
            "account_types": [
                (value, label) for value, label in Account.Type.choices if value in Account.SIMPLEFIN_TYPES
            ],
            **_health_context(connection),
            **question,
        },
    )
    response["Cross-Origin-Opener-Policy"] = OPENER_POLICY
    return response


def _health_context(connection):
    if connection is None:
        return {}
    read = stored_read(connection)
    return {
        "banks": bank_rows(connection),
        "read_at": _parse_time(read.get("at")),
        "requests_used": requests_used(connection),
        "request_cap": DAILY_REQUEST_CAP,
        "scheduled_reserve": SCHEDULED_RESERVE,
        "budget_left": interactive_requests_left(connection),
        "bridge_url": BRIDGE_URL,
    }


def _parse_time(value):
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _owned_connection(request):
    connection = SimpleFinConnection.objects.filter(owner=_person(request)).first()
    if connection is None:
        raise Http404
    return connection


def _json_body(request):
    try:
        body = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def _flow_response(request, result):
    """JSON for the page; a final outcome is also kept as a message for the reload that follows."""
    message = result.get("message")
    if message and result.get("state") in {"success", "exhausted", "budget", "cancelled"}:
        level = messages.success if result["state"] in {"success", "cancelled"} else messages.info
        level(request, message)
    return JsonResponse(result)


@post_only("simplefin-connections")
@never_cache
def connections_flow_start(request):
    connection = _owned_connection(request)
    body = _json_body(request)
    try:
        result = start_flow(connection, str(body.get("kind") or ""), str(body.get("conn_id") or ""))
    except FlowError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    return JsonResponse(result)


@post_only("simplefin-connections")
@never_cache
def connections_flow_check(request):
    connection = _owned_connection(request)
    try:
        return _flow_response(request, check_flow(request.user, connection, str(_json_body(request).get("flow_id") or "")))
    except PermissionDenied as exc:
        raise Http404 from exc


@post_only("simplefin-connections")
@never_cache
def connections_flow_cancel(request):
    connection = _owned_connection(request)
    try:
        return _flow_response(request, cancel_flow(request.user, connection, str(_json_body(request).get("flow_id") or "")))
    except PermissionDenied as exc:
        raise Http404 from exc


@post_only("simplefin-connections")
@never_cache
def connections_sync(request):
    person = _person(request)
    connection = SimpleFinConnection.objects.filter(owner=person).first()
    if connection is None:
        raise Http404
    try:
        result = sync_connection(request.user, connection.pk)
        messages.success(request, result["result"])
    except SimpleFinError as exc:
        messages.error(request, str(exc))
    except PermissionDenied as exc:
        raise Http404 from exc
    return redirect("simplefin-connections")


@post_only("simplefin-connections")
@never_cache
@requires_recent_auth("disconnect-simplefin", form_url_name="simplefin-connections")
def connections_disconnect(request):
    person = _person(request)
    connection = SimpleFinConnection.objects.filter(owner=person).first()
    if connection is None:
        raise Http404
    try:
        disconnect_connection(request.user, connection.pk)
    except PermissionDenied as exc:
        raise Http404 from exc
    record_security_event(request.user, EVENT_TYPES.SIMPLEFIN_CONNECTION_CHANGED, request=request)
    messages.success(request, "SimpleFIN disconnected. Imported transactions and balances were kept.")
    return redirect("simplefin-connections")
