
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from . import account_sort
from .access import request_person
from .account_views import _active_visible_account
from .access import service_or_404
from .calculated_balances import (
    CalculationError,
    calculate,
    calculated_count,
    delete_calculated_balances,
    is_calculable,
    save_calculated_balances,
)
from .cash_flow import default_date_range, format_minor
from .forms import AccountSortForm, DebtTermsForm, ManualBalanceForm, NetWorthFilterForm, PairLoanForm
from .fund_services import account_fund_summary
from .lifecycle_services import debt_page_values, update_debt_terms
from .models import Account, BalanceSnapshot
from .net_worth import net_worth_chart_data, net_worth_preset_links, net_worth_report, signed_balance_minor
from .performance import account_performance
from .loan_asset_pairing import PairingError, set_loan_secured_asset
from .opened_pages import new_page, save_or_ask
from .post_only import post_only
from .snapshot_services import (
    SnapshotError,
    balance_page_values,
    delete_manual_snapshot,
    record_manual_snapshot,
    update_manual_snapshot,
)


def _service_or_form_error(form, action):
    try:
        return action()
    except SnapshotError as exc:
        form.add_error(None, str(exc))
        return None
    except PermissionDenied as exc:
        raise Http404 from exc


@require_GET
@never_cache
def net_worth(request):
    today = timezone.localdate()
    default_from, default_to = default_date_range(today)
    form = NetWorthFilterForm(request.GET or None)
    if not form.is_bound:
        form = NetWorthFilterForm(initial={"date_from": default_from, "date_to": default_to})
        date_from, date_to, scope = default_from, default_to, ""
    elif form.is_valid():
        date_from = form.cleaned_data["date_from"] or default_from
        date_to = form.cleaned_data["date_to"] or default_to
        scope = form.cleaned_data["scope"]
    else:
        date_from = date_to = scope = None
    report = None
    performance_rows = []
    sort = account_sort.saved_order(request_person(request, missing_ok=True), account_sort.NET_WORTH)
    if date_from is not None:
        report = net_worth_report(
            request.user,
            date_from=date_from,
            date_to=date_to,
            scope=scope,
            today=today,
        )
        performance_rows = [
            account_performance(account, today)
            for account in report.accounts
            if account.account_type == Account.Type.INVESTMENT
        ]
    return render(
        request,
        "finance/net_worth.html",
        {
            "filter_form": form,
            "report": report,
            "chart_data": net_worth_chart_data(report) if report is not None else None,
            "presets": net_worth_preset_links(today, scope=scope or "") if date_from is not None else (),
            "performance_rows": performance_rows,
            "range_from": date_from,
            "range_to": date_to,
            "panel_accounts": _panel_accounts(report, sort),
            "sort_form": AccountSortForm(initial={"page": account_sort.NET_WORTH, "sort": sort}),
        },
    )


def _panel_accounts(report, sort):
    """The By account rows for the latest month in the member's order; the report itself stays as built."""
    if report is None or not report.periods:
        return []
    return account_sort.sort_rows(
        report.periods[-1].accounts,
        sort,
        name=lambda row: row.account_name,
        balance=lambda row: row.assets_minor - row.liabilities_minor,
    )


def _manual_form(account, data=None, snapshot=None):
    initial = balance_page_values(snapshot) if snapshot is not None else None
    return ManualBalanceForm(data, account=account, initial=initial)


def _debt_page(account):
    """The debt payoff details of a liability as they are opened now; None for another account."""
    if account.account_type not in Account.LIABILITY_TYPES:
        return None
    values = debt_page_values(account)
    return new_page("debt details", values, DebtTermsForm(account=account, initial=values))


@require_http_methods(["GET", "POST"])
@never_cache
def account_balances(request, account_id):
    account = _active_visible_account(request.user, account_id)
    form = _manual_form(account, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        saved = _service_or_form_error(
            form,
            lambda: record_manual_snapshot(
                request.user,
                account.pk,
                snapshot_date=form.cleaned_data["snapshot_date"],
                amount_minor=form.amount_minor(),
                note=form.cleaned_data["note"],
                net_contribution_minor=form.net_contribution_minor(),
            ),
        )
        if saved is not None:
            messages.success(
                request,
                "Recorded estimate." if account.is_physical_asset() else "Recorded balance.",
            )
            return redirect("account-balances", account.pk)
    return _render_balances(request, account, form, _debt_page(account))


def _render_balances(request, account, form, debt_page):
    snapshots = list(account.balance_snapshots.order_by("-snapshot_date", "-source", "-pk"))
    for snapshot in snapshots:
        snapshot.amount_display = format_minor(
            signed_balance_minor(account.account_type, snapshot.source, snapshot.amount_minor), snapshot.currency
        )
        if snapshot.net_contribution_minor is not None:
            snapshot.net_contribution_display = format_minor(snapshot.net_contribution_minor)
    performance = None
    if account.account_type == Account.Type.INVESTMENT:
        performance = account_performance(account, timezone.localdate())
    pair_form = None
    if account.account_type == Account.Type.LOAN:
        pair_form = PairLoanForm(loan=account, principal=request.user)
    return render(
        request,
        "finance/account_balances.html",
        {
            "account": account,
            "form": form,
            "snapshots": snapshots,
            "performance": performance,
            "pair_form": pair_form,
            "debt_page": debt_page,
            "fund_position": account_fund_summary(request.user, account, today=timezone.localdate()),
            "can_calculate": is_calculable(account),
            "calculated_count": sum(1 for snapshot in snapshots if snapshot.source == BalanceSnapshot.Source.CALCULATED),
        },
    )


@require_http_methods(["GET", "POST"])
@never_cache
def account_balances_calculate(request, account_id):
    """Preview past month-end balances calculated from transactions (GET), then save them (POST).

    The POST recalculates on the server; the browser never sends amounts.
    """
    account = _active_visible_account(request.user, account_id)
    if not is_calculable(account):
        raise Http404
    if request.method == "POST":
        try:
            result = save_calculated_balances(request.user, account.pk)
        except CalculationError as exc:
            messages.error(request, str(exc))
            return redirect("account-balances-calculate", account.pk)
        except PermissionDenied as exc:
            raise Http404 from exc
        messages.success(request, f"Saved {result.saved} calculated balance{'' if result.saved == 1 else 's'}.")
        return redirect("account-balances", account.pk)
    calculation = error = None
    rows = []
    try:
        calculation = calculate(account)
    except CalculationError as exc:
        error = str(exc)
    if calculation is not None:
        rows = [
            {
                "month_end": row.month_end,
                "balance_display": format_minor(row.balance_minor, account.currency),
                "incomplete": row.incomplete,
            }
            for row in reversed(calculation.rows)
        ]
    return render(
        request,
        "finance/account_balances_calculate.html",
        {
            "account": account,
            "calculation": calculation,
            "rows": rows,
            "error": error,
            "existing_count": calculated_count(account),
        },
    )


@post_only("account-balances", "account_id")
@never_cache
def account_calculated_delete(request, account_id):
    account = _active_visible_account(request.user, account_id)
    deleted = service_or_404(lambda: delete_calculated_balances(request.user, account.pk))
    messages.success(request, f"Deleted {deleted} calculated balance{'' if deleted == 1 else 's'}.")
    return redirect("account-balances", account.pk)


def _visible_manual_snapshot(user, account_id, snapshot_id):
    account = _active_visible_account(user, account_id)
    snapshot = get_object_or_404(
        BalanceSnapshot.objects.visible_to(user).filter(
            pk=snapshot_id,
            account=account,
            source=BalanceSnapshot.Source.MANUAL,
        )
    )
    return account, snapshot


@require_http_methods(["GET", "POST"])
@never_cache
def account_snapshot_edit(request, account_id, snapshot_id):
    account, snapshot = _visible_manual_snapshot(request.user, account_id, snapshot_id)
    values = balance_page_values(snapshot)
    if request.method == "POST":
        saved, page = save_or_ask(
            "recorded balance", values, request.POST,
            build=lambda data: _manual_form(account, data, snapshot),
            save=lambda form, page: _service_or_form_error(
                form,
                lambda: update_manual_snapshot(
                    request.user,
                    account.pk,
                    snapshot.pk,
                    snapshot_date=form.cleaned_data["snapshot_date"],
                    amount_minor=form.amount_minor(),
                    note=form.cleaned_data["note"],
                    net_contribution_minor=form.net_contribution_minor(),
                    page=page,
                ),
            ) is not None,
        )
        if saved:
            messages.success(
                request,
                "Updated estimate." if account.is_physical_asset() else "Updated balance.",
            )
            return redirect("account-balances", account.pk)
    else:
        page = new_page("recorded balance", values, _manual_form(account, snapshot=snapshot))
    return render(
        request,
        "finance/account_snapshot_edit.html",
        {"account": account, "snapshot": snapshot, "form": page.form, "page": page},
    )


@post_only("account-balances", "account_id")
@never_cache
def account_snapshot_delete(request, account_id, snapshot_id):
    account, _snapshot = _visible_manual_snapshot(request.user, account_id, snapshot_id)
    service_or_404(lambda: delete_manual_snapshot(request.user, account_id, snapshot_id))
    messages.success(request, "Deleted estimate." if account.is_physical_asset() else "Deleted balance.")
    return redirect("account-balances", account_id)


@post_only("account-balances", "account_id")
@never_cache
def account_pair_loan(request, account_id):
    account = _active_visible_account(request.user, account_id)
    form = PairLoanForm(request.POST, loan=account, principal=request.user)
    if form.is_valid():
        asset = form.cleaned_data["secured_asset"]
        try:
            set_loan_secured_asset(request.user, account.pk, asset.pk if asset is not None else None)
            messages.success(request, "Updated loan pairing.")
        except PairingError as exc:
            messages.error(request, str(exc))
        except PermissionDenied as exc:
            raise Http404 from exc
    return redirect("account-balances", account.pk)


@post_only("account-balances", "account_id")
@never_cache
def account_debt_terms(request, account_id):
    account = _active_visible_account(request.user, account_id)
    if account.account_type not in Account.LIABILITY_TYPES:
        raise Http404

    def save(form, page):
        try:
            update_debt_terms(
                request.user,
                account.pk,
                apr_percent=form.cleaned_data["apr_percent"],
                minimum_payment_minor=form.minimum_payment_minor(),
                payment_day=form.cleaned_data.get("payment_day"),
                page=page,
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return False
        except PermissionDenied as exc:
            raise Http404 from exc
        return True

    saved, page = save_or_ask(
        "debt details", debt_page_values(account), request.POST, save=save,
        build=lambda data: DebtTermsForm(data, account=account),
    )
    if not saved:
        return _render_balances(request, account, _manual_form(account), page)
    messages.success(request, "Updated debt details.")
    return redirect("account-balances", account.pk)
