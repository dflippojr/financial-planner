from urllib.parse import urlencode

from django.http import Http404, StreamingHttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .audit_services import record_download
from .forms import YearEndFilterForm
from .post_only import post_only
from .reauth import requires_recent_auth
from .security_services import EVENT_TYPES, record_security_event
from .year_end import (
    CSV_SECTIONS,
    csv_filename,
    iter_csv_bytes,
    last_full_year,
    parse_report_year,
    year_end_report,
)


def _filter_state(request, today):
    default_year = last_full_year(today)
    form = YearEndFilterForm(request.GET or None)
    if not form.is_bound:
        form = YearEndFilterForm(initial={"year": default_year, "scope": ""})
        return form, default_year, ""
    if form.is_valid():
        year = form.cleaned_data["year"] or default_year
        scope = form.cleaned_data.get("scope") or ""
        return form, year, scope
    return form, None, None


@require_GET
@never_cache
def year_end(request):
    today = timezone.localdate()
    form, year, scope = _filter_state(request, today)
    report = None
    if year is not None:
        report = year_end_report(
            request.user,
            year=year,
            scope=scope,
            today=today,
        )
    return render(
        request,
        "finance/year_end.html",
        {
            "filter_form": form,
            "report": report,
            "csv_sections": CSV_SECTIONS,
            "csv_year": year,
            "csv_scope": scope,
        },
    )


def _report_query(year, scope):
    query = {"year": str(year)}
    if scope:
        query["scope"] = scope
    return query


def _csv_year_and_scope(request, today):
    year = parse_report_year(request.POST.get("year"), today=today)
    scope = request.POST.get("scope") or ""
    if scope not in ("", "private", "household"):
        scope = ""
    return year, scope


def _year_end_report_url(request):
    year, scope = _csv_year_and_scope(request, timezone.localdate())
    return f"{reverse('year-end')}?{urlencode(_report_query(year, scope))}"


@post_only("year-end")
@never_cache
@requires_recent_auth("year-end-csv", form_url=_year_end_report_url)
def year_end_csv(request, section):
    """Download one year-end CSV from the report's Export menu.

    Like the other exports it is a form POST that needs a fresh confirmation;
    without one the member confirms and returns to the same report to
    download again. Opening the address returns to the report.
    """
    if section not in CSV_SECTIONS:
        raise Http404("Unknown year-end CSV section.")
    today = timezone.localdate()
    year, scope = _csv_year_and_scope(request, today)
    report = year_end_report(request.user, year=year, scope=scope, today=today)
    record_download(request.user, export_kind="year_end_csv", section=section)
    record_security_event(request.user, EVENT_TYPES.MEMBER_DATA_EXPORT, request=request)
    response = StreamingHttpResponse(
        iter_csv_bytes(report, section),
        content_type="text/csv; charset=utf-8",
    )
    response["Content-Disposition"] = f'attachment; filename="{csv_filename(year, section)}"'
    return response
