import logging
from collections import namedtuple
from decimal import Decimal
from functools import partial

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from finance.imported_values import imported_values
from finance.models import Account, AccountLink, ImportBatch, Transaction
from finance.post_only import post_only
from finance.replaced_file_rows import WayBack, losses_of_undoing

from .forms import (
    OfxImportForm,
    AppleCardImportForm,
    CapitalOneImportForm,
    CsvMappingForm,
    CsvUploadForm,
    HuntingtonImportForm,
    SavedMappingImportForm,
)
from .parser import CsvInputError, preview_csv, read_csv
from .ofx import looks_like_ofx, read_ofx
from .profiles import (
    OFX,
    OFX_MAPPING,
    require_ofx_headers,
    APPLE_CARD,
    APPLE_CARD_HEADER_ERROR,
    APPLE_CARD_HEADERS,
    APPLE_CARD_MAPPING,
    CAPITAL_ONE,
    CAPITAL_ONE_HEADER_ERROR,
    CAPITAL_ONE_HEADERS,
    CAPITAL_ONE_MAPPING,
    GENERIC,
    HUNTINGTON,
    HUNTINGTON_HEADER_ERROR,
    HUNTINGTON_HEADERS,
    HUNTINGTON_MAPPING,
    require_headers,
)
from .saved_mappings import (
    HEADERS_DO_NOT_MATCH,
    active_saved_mappings,
    headers_match,
    mapping_from_saved,
    mapping_version,
    parse_saved_profile,
    save_csv_mapping,
    saved_profile_key,
)
from .services import (
    MAPPING_CHANGED,
    ImportStillFinishing,
    complete_import_follow_ups,
    classify_overlap,
    commit_csv_import,
    undo_import_batch,
)
from .staging import StageUnavailable, create_stage, delete_stage, find_live_stage, load_stage, set_stage_profile, stage_profile


logger = logging.getLogger(__name__)

HUB_TEMPLATE = "finance/csv_import/hub.html"
PREVIEW_TEMPLATE = "finance/csv_import/preview.html"
RESULT_SESSION_KEY = "csv_import_result"
RECENT_BATCH_LIMIT = 25

FixedProfile = namedtuple("FixedProfile", ("require_headers", "mapping", "source", "form_class"))

FIXED_PROFILES = {
    OFX: FixedProfile(require_ofx_headers, OFX_MAPPING, ImportBatch.Source.OFX, OfxImportForm),
    HUNTINGTON: FixedProfile(partial(require_headers, expected=HUNTINGTON_HEADERS, error=HUNTINGTON_HEADER_ERROR), HUNTINGTON_MAPPING, ImportBatch.Source.HUNTINGTON, HuntingtonImportForm),
    CAPITAL_ONE: FixedProfile(partial(require_headers, expected=CAPITAL_ONE_HEADERS, error=CAPITAL_ONE_HEADER_ERROR), CAPITAL_ONE_MAPPING, ImportBatch.Source.CAPITAL_ONE, CapitalOneImportForm),
    APPLE_CARD: FixedProfile(partial(require_headers, expected=APPLE_CARD_HEADERS, error=APPLE_CARD_HEADER_ERROR), APPLE_CARD_MAPPING, ImportBatch.Source.APPLE_CARD, AppleCardImportForm),
}


def _read_document(content, profile):
    if profile == OFX:
        return read_ofx(content)
    if looks_like_ofx(content):
        raise CsvInputError("Choose the OFX / QFX profile for this statement file.")
    return read_csv(content)


def _upload_form(request, account, data=None, files=None):
    mappings = list(active_saved_mappings(request.user))
    default = GENERIC
    default_id = account.default_saved_csv_mapping_id
    if default_id and any(item.pk == default_id for item in mappings):
        default = saved_profile_key(next(item for item in mappings if item.pk == default_id))
    kwargs = {"saved_mappings": mappings, "default_profile": default}
    if data is not None:
        return CsvUploadForm(data, files, **kwargs)
    return CsvUploadForm(**kwargs)


def _visible_account(request, account_id):
    return get_object_or_404(
        Account.objects.visible_to(request.user).filter(
            status=Account.Status.ACTIVE,
            archived_at__isnull=True,
        ),
        pk=account_id,
    )


def _importable_accounts(principal):
    cutover = AccountLink.objects.filter(account_id=OuterRef("pk")).values("cutover_date")[:1]
    return (
        Account.objects.visible_to(principal)
        .filter(status=Account.Status.ACTIVE, archived_at__isnull=True)
        .exclude(account_type__in=Account.NON_CASH_FLOW_TYPES)
        .annotate(simplefin_cutover=Subquery(cutover))
        .order_by("name", "pk")
    )


def _recent_import_batches(principal):
    return (
        ImportBatch.objects.visible_to(principal)
        .filter(status=ImportBatch.Status.ACTIVE)
        .exclude(source=ImportBatch.Source.MANUAL)
        .select_related("account")
        .order_by("-imported_at", "-pk")[:RECENT_BATCH_LIMIT]
    )


def _render_hub(request, *, upload_form=None, selected_account_id=""):
    accounts = list(_importable_accounts(request.user))
    return render(
        request,
        HUB_TEMPLATE,
        {
            "accounts": accounts,
            "upload_form": upload_form or CsvUploadForm(),
            "recent_batches": _with_undo_warnings(list(_recent_import_batches(request.user))),
            "selected_account_id": str(selected_account_id or ""),
            "has_linked_accounts": any(account.simplefin_cutover for account in accounts),
        },
    )


def _mapping_context(context, token, document, profile):
    context["import_profile"] = profile
    context["headers"] = document.headers
    context["mapping_form"] = CsvMappingForm(
        headers=document.headers,
        initial={"token": token, "amount_mode": "signed"},
    )
    return context


def _usable_saved_mapping(user, profile):
    saved_id = parse_saved_profile(profile)
    if saved_id is None:
        return None
    return active_saved_mappings(user).filter(pk=saved_id).first()


def _reset_stage_to_generic(request, token, account, document, context, *, header_mismatch=False):
    set_stage_profile(request, token, account.pk, GENERIC)
    if header_mismatch:
        context["header_mismatch_message"] = HEADERS_DO_NOT_MATCH
    _mapping_context(context, token, document, GENERIC)
    return GENERIC, None


def _resolve_saved_stage(request, token, account, document, profile, context):
    saved_id = parse_saved_profile(profile)
    if saved_id is None:
        return profile, None
    saved = _usable_saved_mapping(request.user, profile)
    if saved is not None and headers_match(saved, document.headers):
        return profile, saved
    return _reset_stage_to_generic(
        request,
        token,
        account,
        document,
        context,
        header_mismatch=saved is not None,
    )


def _restore_live_stage(request, account, context):
    token = find_live_stage(request, account.pk)
    if not token:
        return
    try:
        profile = stage_profile(request, token, account.pk)
        document = _read_document(load_stage(request, token, account.pk), profile)
    except (CsvInputError, StageUnavailable):
        return
    profile = stage_profile(request, token, account.pk)
    profile, saved = _resolve_saved_stage(request, token, account, document, profile, context)
    if saved is not None:
        _saved_mapping_preview(
            context,
            document,
            account,
            {"token": token},
            saved,
        )
        return
    if profile in FIXED_PROFILES:
        try:
            _fixed_profile_preview(
                context,
                document,
                account,
                {"token": token, "source": FIXED_PROFILES[profile].source},
                profile,
            )
        except CsvInputError:
            return
        return
    _mapping_context(context, token, document, profile)


def _import_batches(request, account):
    return (
        ImportBatch.objects.visible_to(request.user)
        .filter(account=account, status=ImportBatch.Status.ACTIVE)
        .exclude(source=ImportBatch.Source.MANUAL)
        .order_by("-imported_at", "-pk")
    )


def _render_preview(request, account, context):
    context.setdefault("upload_form", _upload_form(request, account))
    context["account"] = account
    context["import_batches"] = list(_import_batches(request, account))
    context["undoable_imports"] = _with_undo_warnings(context["import_batches"])
    if request.method == "GET":
        result = request.session.pop(RESULT_SESSION_KEY, None)
        if result and result.get("account_id") == account.pk:
            context["import_result"] = result
            context["add_by_hand"] = _rows_to_add(account, result.get("by_hand", ()))
            context["today"] = timezone.localdate()
    return render(request, PREVIEW_TEMPLATE, context)


def _prefill_date_range(post_data, preview):
    dates = [row.transaction_date for row in preview.rows if row.is_valid]
    if not dates:
        return post_data
    data = post_data.copy()
    if not data.get("date_range_start"):
        data["date_range_start"] = min(dates).isoformat()
    if not data.get("date_range_end"):
        data["date_range_end"] = max(dates).isoformat()
    return data


UNCOVERED_DAY_LIMIT = 10


def _listed_days(all_days):
    days = [day.isoformat() for day in all_days]
    more = len(days) - UNCOVERED_DAY_LIMIT
    named = days[:UNCOVERED_DAY_LIMIT]
    if more > 0:
        return f"{', '.join(named)} and {more} more day{'s' if more != 1 else ''}"
    if len(named) > 1:
        return f"{', '.join(named[:-1])} and {named[-1]}"
    return named[0]


def _them(count):
    return "it" if count == 1 else "them"


def _by_hand(rows, listing):
    """What to do about rows that only adding by hand brings back. Add transaction takes no 0.00, and none is needed."""
    warning = "Do not import that file again, because it can count other rows twice."
    left = rows.row_count - rows.zero_count
    listed = listing.format(_them(left))
    if not rows.zero_count:
        return f"{warning} Add {_them(left)} by hand instead; {listed}."
    one = rows.zero_count == 1
    if left:
        those = f"{rows.zero_count} of those rows {'was' if one else 'were'}"
    else:
        those = "That row was" if one else "Those rows were"
    no_entry = "it changes no total and needs no entry" if one else "they change no total and need no entry"
    text = f"{warning} {those} imported as 0.00, so {no_entry}."
    if left:
        others = "row" if left == 1 else f"{left} rows"
        text += f" Add the other {others} by hand instead; {listed}."
    return text


def _way_back(way, rows, *, listing):
    """How `rows`, which count nowhere, come back; `listing` says where the ones to add by hand are."""
    them = _them(rows.row_count)
    if way is WayBack.SYNC:
        return (f"The next SimpleFIN sync brings {them} back. To unlink the account or disconnect before that, "
                "import that file again first, while the account is still linked.")
    if way is WayBack.SYNC_ONLY:
        return (f"The next SimpleFIN sync brings {them} back. "
                "Wait for it before you unlink the account or disconnect.")
    if way is WayBack.IMPORT_WHILE_LINKED:
        return f"Import that file again to restore {them}, before you unlink the account or disconnect."
    if way is WayBack.BY_HAND:
        return _by_hand(rows, listing)
    return f"Import that file again to restore {them}."


def _named_rows(rows):
    batch = rows.batch
    return (
        f"{rows.row_count} row{'' if rows.row_count == 1 else 's'} dated {_listed_days(rows.days)} from the "
        f"{batch.get_source_display()} import for {batch.date_range_start.isoformat()} to "
        f"{batch.date_range_end.isoformat()}"
    )


LISTED_AFTER_UNDO = "the page after the undo lists {}"
LISTED_BELOW = "this page lists {} below"


def _undo_warning(rows):
    back = _way_back(rows.way, rows, listing=LISTED_AFTER_UNDO)
    return (f"Undoing this import stops {_named_rows(rows)} from counting, "
            f"because it replaced {_them(rows.row_count)}. {back}")


def _replaced_warning(rows):
    back = _way_back(rows.way, rows, listing=LISTED_BELOW)
    return (f"{_named_rows(rows)} no longer count{'s' if rows.row_count == 1 else ''}: "
            f"the undone import had replaced {_them(rows.row_count)}. {back}")


NO_DESCRIPTION = "(no description)"


def _rows_to_add(account, by_hand):
    """What to type for each row to add by hand: [{count, choices: [(day, description, amount, "in" or "out")]}].

    The session holds only row ids. The day and amount are the ones the source gave, before any correction,
    except for a row of 0.00 a member corrected: only its corrected amount can be entered.
    SimpleFIN may send a description of spaces only, which Add transaction does not take.
    """
    ids = [pk for _count, row_ids in by_hand for pk in row_ids]
    if not ids:
        return []
    imported = imported_values(ids)
    rows = {}
    for pk, day, amount, description in Transaction.objects.filter(account=account, pk__in=ids).values_list(
        "pk", "transaction_date", "amount_minor", "description"
    ):
        amount = imported.amount(pk, amount) or amount
        words = description if description.strip() else NO_DESCRIPTION
        rows[pk] = (imported.day(pk, day), words, f"{Decimal(abs(amount)) / 100:.2f}", "in" if amount > 0 else "out")
    entries = [
        {"count": count, "choices": sorted(rows[pk] for pk in row_ids if pk in rows)} for count, row_ids in by_hand
    ]
    return sorted((entry for entry in entries if entry["choices"]), key=lambda entry: entry["choices"])


def _with_undo_warnings(batches):
    """[(batch, what undoing it would take out of the totals)] for a list of imports with Undo buttons."""
    losses = losses_of_undoing(batches)
    return [
        (batch, [_undo_warning(rows) for rows in losses[batch.pk].rows] if batch.pk in losses else [])
        for batch in batches
    ]


def _hole_warning(hole):
    """What the undo message says about one batch left covering removed rows (#796)."""
    listed = _listed_days(hole.days)
    one = hole.row_count == 1
    batch = hole.batch
    # Undoing a file import names no way of its own (#796).
    back = _way_back(hole.way or WayBack.IMPORT, hole, listing=LISTED_BELOW)
    return (
        f"{hole.row_count} removed row{'' if one else 's'} dated {listed} {'is' if one else 'are'} still marked "
        f"as covered by the {batch.get_source_display()} import for {batch.date_range_start.isoformat()} to "
        f"{batch.date_range_end.isoformat()}. {back}"
    )


def _store_result(request, account_id, *, new_count=0, duplicate_count=0, invalid_count=0, undone=False,
                  rehomed_count=0, hole_warnings=(), by_hand=(), way_back_once=False):
    request.session[RESULT_SESSION_KEY] = {
        "account_id": account_id,
        "new_count": new_count,
        "duplicate_count": duplicate_count,
        "invalid_count": invalid_count,
        "undone": undone,
        "rehomed_count": rehomed_count,
        "hole_warnings": list(hole_warnings),
        "by_hand": [[rows.count, list(rows.row_ids)] for rows in by_hand],
        "way_back_once": way_back_once,
    }


def _fixed_profile_preview(context, document, account, post_data, profile):
    spec = FIXED_PROFILES[profile]
    spec.require_headers(document.headers)
    preview = classify_overlap(account, preview_csv(document, spec.mapping))
    filled = _prefill_date_range(post_data, preview)
    mapping_form = spec.form_class(filled)
    mapping_form.is_valid()
    context.update(
        {
            "mapping_form": mapping_form,
            "headers": document.headers,
            "import_profile": profile,
            "preview": preview,
            "commit_available": True,
        }
    )
    return preview, mapping_form


def _with_mapping_version(data, saved):
    stamped = data.copy()
    stamped["mapping_version"] = mapping_version(saved)
    return stamped


def _saved_mapping_preview(context, document, account, post_data, saved):
    mapping = mapping_from_saved(saved)
    preview = classify_overlap(account, preview_csv(document, mapping))
    filled = _with_mapping_version(_prefill_date_range(post_data, preview), saved)
    mapping_form = SavedMappingImportForm(filled)
    mapping_form.is_valid()
    context.update(
        {
            "mapping_form": mapping_form,
            "headers": document.headers,
            "import_profile": saved_profile_key(saved),
            "preview": preview,
            "commit_available": True,
            "saved_mapping": saved,
        }
    )
    return preview, mapping_form, mapping


def _require_import_range(mapping_form, *, source_required):
    source = mapping_form.cleaned_data.get("source")
    start = mapping_form.cleaned_data.get("date_range_start")
    end = mapping_form.cleaned_data.get("date_range_end")
    if source_required and not source:
        mapping_form.add_error("source", "Choose the source of this export.")
    if not start:
        mapping_form.add_error("date_range_start", "Choose the start of the import date range.")
    if not end:
        mapping_form.add_error("date_range_end", "Choose the end of the import date range.")
    elif start and end < start:
        mapping_form.add_error("date_range_end", "The date range must end on or after it starts.")
    return source, start, end


def _stage_upload(request, account, context):
    upload_form = _upload_form(request, account, request.POST, request.FILES)
    context["upload_form"] = upload_form
    if not upload_form.is_valid():
        return False
    token = None
    try:
        profile = upload_form.cleaned_data["import_profile"]
        token, content = create_stage(
            request,
            account.pk,
            upload_form.cleaned_data["csv_file"],
            import_profile=profile,
        )
        document = _read_document(content, profile)
        if profile == OFX and all(row.structural_error == "Currency must be USD." for row in document.rows):
            raise CsvInputError("Currency must be USD.")
        profile, saved = _resolve_saved_stage(request, token, account, document, profile, context)
        if saved is not None:
            _saved_mapping_preview(context, document, account, {"token": token}, saved)
        elif profile in FIXED_PROFILES:
            _fixed_profile_preview(
                context,
                document,
                account,
                {"token": token, "source": FIXED_PROFILES[profile].source},
                profile,
            )
        else:
            _mapping_context(context, token, document, profile)
    except CsvInputError as exc:
        if token:
            delete_stage(request, token)
        upload_form.add_error("csv_file", str(exc))
        return False
    return True


def _handle_upload(request, account, context):
    _stage_upload(request, account, context)
    return _render_preview(request, account, context)


def _prepare_staged_preview(request, account, document, profile, context):
    token = request.POST.get("token", "")
    if profile in FIXED_PROFILES:
        spec = FIXED_PROFILES[profile]
        mapping_form = spec.form_class(request.POST)
        context.update(
            {"mapping_form": mapping_form, "headers": document.headers, "import_profile": profile}
        )
        if not mapping_form.is_valid():
            return None
        try:
            preview, mapping_form = _fixed_profile_preview(context, document, account, request.POST, profile)
        except CsvInputError:
            raise Http404 from None
        return preview, mapping_form, spec.mapping, False, None
    profile, saved = _resolve_saved_stage(request, token, account, document, profile, context)
    if saved is not None:
        # The re-rendered form carries the version this request parses with;
        # the commit compares the submitted one against it.
        mapping_form = SavedMappingImportForm(_with_mapping_version(request.POST, saved))
        context.update(
            {
                "mapping_form": mapping_form,
                "headers": document.headers,
                "import_profile": profile,
                "saved_mapping": saved,
            }
        )
        if not mapping_form.is_valid():
            return None
        mapping = mapping_from_saved(saved)
        preview = classify_overlap(account, preview_csv(document, mapping))
        return preview, mapping_form, mapping, True, saved
    mapping_form = CsvMappingForm(request.POST, headers=document.headers)
    context.update({"mapping_form": mapping_form, "headers": document.headers, "import_profile": profile})
    if not mapping_form.is_valid():
        return None
    mapping = mapping_form.mapping()
    preview = classify_overlap(account, preview_csv(document, mapping))
    return preview, mapping_form, mapping, True, None


def _render_generic_preview(request, account, context, document, preview):
    filled = _prefill_date_range(request.POST, preview)
    mapping_form = CsvMappingForm(filled, headers=document.headers)
    mapping_form.is_valid()
    context["mapping_form"] = mapping_form
    context["preview"] = preview
    context["commit_available"] = True
    return _render_preview(request, account, context)


def _commit_staged_import(
    request,
    account,
    context,
    *,
    token,
    content,
    document,
    mapping,
    mapping_form,
    preview,
    source_required,
    saved_csv_mapping=None,
):
    source, start, end = _require_import_range(mapping_form, source_required=source_required)
    if mapping_form.errors:
        context["preview"] = preview
        context["commit_available"] = True
        return _render_preview(request, account, context)
    try:
        result = commit_csv_import(
            request.user,
            account.pk,
            content=content,
            document=document,
            mapping=mapping,
            source=source,
            date_range_start=start,
            date_range_end=end,
            saved_csv_mapping=saved_csv_mapping,
        )
    except PermissionDenied as exc:
        raise Http404 from exc
    except ValidationError as exc:
        mapping_form.add_error(None, exc.messages[0] if exc.messages else "The import could not be saved.")
        context["preview"] = preview
        context["commit_available"] = True
        return _render_preview(request, account, context)

    # Also finishes this account's earlier batches whose follow-up failed, even
    # when this file stored no new rows (#954).
    complete_import_follow_ups(request.user, result.batch, logger=logger)

    delete_stage(request, token)
    _store_result(
        request,
        account.pk,
        new_count=result.new_count,
        duplicate_count=result.duplicate_count,
        invalid_count=result.invalid_count,
    )
    return redirect("csv-import-preview", account_id=account.pk)


def _save_mapping_from_preview(request, account, context, document, mapping_form, mapping, preview):
    if not isinstance(mapping_form, CsvMappingForm):
        return _render_preview(request, account, context)
    try:
        save_csv_mapping(
            request.user,
            name=mapping_form.cleaned_data.get("save_mapping_as", ""),
            headers=document.headers,
            mapping=mapping,
            account=account,
            set_as_account_default=mapping_form.cleaned_data.get("set_as_account_default", False),
        )
    except ValidationError as exc:
        mapping_form.add_error("save_mapping_as", exc.messages[0] if exc.messages else "The mapping could not be saved.")
        context["preview"] = preview
        context["commit_available"] = True
        return _render_preview(request, account, context)
    context["mapping_saved"] = True
    context["preview"] = preview
    context["commit_available"] = True
    return _render_preview(request, account, context)


@never_cache
@require_http_methods(["GET", "POST"])
def csv_import_page(request):
    if request.method == "GET":
        return _render_hub(request)
    try:
        account_id = int(request.POST.get("account_id") or 0)
    except (TypeError, ValueError):
        raise Http404 from None
    account = _visible_account(request, account_id)
    if not account.accepts_csv_import():
        messages.info(request, "This account has no transactions. Record a valuation or balance instead.")
        return redirect("account-balances", account.pk)
    context = {}
    if _stage_upload(request, account, context):
        return redirect("csv-import-preview", account_id=account.pk)
    return _render_hub(
        request,
        upload_form=context.get("upload_form"),
        selected_account_id=account.pk,
    )


@never_cache
@require_http_methods(["GET", "POST"])
def csv_preview(request, account_id):
    account = _visible_account(request, account_id)
    if not account.accepts_csv_import():
        messages.info(request, "This account has no transactions. Record a valuation or balance instead.")
        return redirect("account-balances", account.pk)
    context = {}
    if request.method == "GET":
        _restore_live_stage(request, account, context)
        return _render_preview(request, account, context)

    action = request.POST.get("action", "upload")
    if action == "cancel":
        delete_stage(request, request.POST.get("token", ""))
        return redirect("home")
    if action == "upload":
        return _handle_upload(request, account, context)

    token = request.POST.get("token", "")
    try:
        content = load_stage(request, token, account.pk)
        profile = stage_profile(request, token, account.pk)
        document = _read_document(content, profile)
    except (CsvInputError, StageUnavailable):
        # Missing, expired, cross-user, and cross-account stages are deliberately
        # indistinguishable and never expose metadata about the staged upload.
        raise Http404 from None

    prepared = _prepare_staged_preview(request, account, document, profile, context)
    if prepared is None:
        return _render_preview(request, account, context)
    preview, mapping_form, mapping, source_required, saved_mapping = prepared
    profile = stage_profile(request, token, account.pk)

    if action == "save_mapping":
        return _save_mapping_from_preview(
            request, account, context, document, mapping_form, mapping, preview
        )
    if action == "preview":
        if profile not in FIXED_PROFILES and parse_saved_profile(profile) is None:
            return _render_generic_preview(request, account, context, document, preview)
        context["preview"] = preview
        context["commit_available"] = True
        return _render_preview(request, account, context)
    if action != "commit":
        return _render_preview(request, account, context)
    if saved_mapping is not None and request.POST.get("mapping_version") != mapping_version(saved_mapping):
        # Another member edited the mapping after this preview was shown. Show
        # the preview it parses to now instead of importing unseen rows.
        mapping_form.add_error(None, MAPPING_CHANGED)
        context["preview"] = preview
        context["commit_available"] = True
        return _render_preview(request, account, context)
    return _commit_staged_import(
        request,
        account,
        context,
        token=token,
        content=content,
        document=document,
        mapping=mapping,
        mapping_form=mapping_form,
        preview=preview,
        source_required=source_required,
        saved_csv_mapping=saved_mapping,
    )


@never_cache
@post_only("csv-import-preview", "account_id")
def csv_undo_import(request, account_id, batch_id):
    account = _visible_account(request, account_id)
    try:
        result = undo_import_batch(request.user, account.pk, batch_id)
    except PermissionDenied as exc:
        raise Http404 from exc
    except ImportStillFinishing as exc:
        messages.error(request, exc.messages[0])
        return redirect("csv-import-preview", account_id=account.pk)
    _store_result(request, account.pk, undone=True, rehomed_count=result.rehomed_count,
                  hole_warnings=[_replaced_warning(rows) for rows in result.replaced]
                  + [_hole_warning(hole) for hole in result.holes], by_hand=result.by_hand,
                  # The list of rows to add by hand says so itself, and undoing a file says nothing new.
                  way_back_once=any(rows.way not in (None, WayBack.BY_HAND) for rows in (*result.replaced, *result.holes)))
    return redirect("csv-import-preview", account_id=account.pk)
