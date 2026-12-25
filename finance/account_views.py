from urllib.parse import urlencode

from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Max, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import account_sort
from .access import request_person as _person
from .access import service_or_404
from .cash_flow import format_minor
from .households import current_household
from .forms import (
    AccountDeleteForm,
    AccountRenameForm,
    AccountSortForm,
    AddAccountForm,
    ChangeShareModeForm,
    NetWorthFilterForm,
    ShareAccountForm,
)
from .lifecycle_services import (
    archive_account,
    change_account_share_mode,
    create_account,
    delete_account,
    lock_actor_household,
    rename_account,
    share_account,
    unshare_account,
)
from .post_only import post_only
from .reauth import requires_recent_auth
from .models import Account, BalanceSnapshot, ImportBatch, Person, Transaction
from .balance_history import source_rank_expression
from .net_worth import signed_balance_minor
from .staleness import anchor_annotations, is_stale


def _active_visible_account(user, account_id):
    return get_object_or_404(
        Account.objects.visible_to(user).filter(status=Account.Status.ACTIVE, archived_at__isnull=True),
        pk=account_id,
    )


def _visible_accounts(user):
    latest = BalanceSnapshot.objects.filter(account_id=OuterRef("pk")).order_by(
        "-snapshot_date",
        source_rank_expression().desc(),
        "-pk",
    )
    # Each value has its own subquery. Joined to the account, batches and transactions
    # would multiply, and every daily sync adds a batch (#957).
    last_import = (
        ImportBatch.objects.filter(account_id=OuterRef("pk"), status=ImportBatch.Status.ACTIVE)
        .exclude(source=ImportBatch.Source.MANUAL)
        .order_by()
        .values("account_id")
        .annotate(latest=Max("imported_at"))
        .values("latest")
    )
    active_transactions = (
        Transaction.objects.filter(account_id=OuterRef("pk"), status=Transaction.Status.ACTIVE)
        .order_by()
        .values("account_id")
        .annotate(total=Count("pk"))
        .values("total")
    )
    return (
        Account.objects.visible_to(user)
        .annotate(
            last_import_at=Subquery(last_import),
            transaction_count=Coalesce(Subquery(active_transactions), 0),
            last_snapshot_date=Subquery(latest.values("snapshot_date")[:1]),
            last_snapshot_amount=Subquery(latest.values("amount_minor")[:1]),
            last_snapshot_source=Subquery(latest.values("source")[:1]),
            # A calculated latest balance follows its anchor (#860); same query.
            **anchor_annotations(),
        )
        .order_by("name", "pk")
    )


@require_http_methods(["GET", "POST"])
@never_cache
def account_list(request):
    person = _person(request)
    household = current_household(person)
    form = AddAccountForm(request.POST or None, has_household=household is not None)
    if request.method == "POST" and form.is_valid():
        account = _create_account(person, form)
        if account.accepts_csv_import():
            return redirect("csv-import-preview", account.pk)
        return redirect("account-balances", account.pk)
    accounts = list(_visible_accounts(request.user))
    today = timezone.localdate()
    for account in accounts:
        account.balance_is_stale = False
        if account.last_snapshot_date is None:
            account.last_snapshot_signed_minor = None
            account.last_snapshot_display = ""
        else:
            # Every row with a stale latest balance is flagged, archived ones included (#860).
            account.balance_is_stale = is_stale(
                account.last_snapshot_source,
                account.last_snapshot_date,
                today,
                anchor_source=account.anchor_source,
                anchor_date=account.anchor_date,
            )
            account.last_snapshot_signed_minor = signed_balance_minor(
                account.account_type, account.last_snapshot_source, account.last_snapshot_amount
            )
            account.last_snapshot_display = format_minor(account.last_snapshot_signed_minor)
    sort = account_sort.saved_order(person, account_sort.ACCOUNTS)
    return render(
        request,
        "finance/accounts.html",
        {
            "accounts": accounts,
            "account_groups": _group_by_type(accounts, sort),
            "sort_form": AccountSortForm(initial={"page": account_sort.ACCOUNTS, "sort": sort}),
            "add_form": form,
            "has_household": household is not None,
            "has_active_accounts": any(
                account.status == Account.Status.ACTIVE and account.archived_at is None for account in accounts
            ),
            "viewer_id": person.pk,
        },
    )


def _group_by_type(accounts, sort=""):
    """Group the visible accounts by type, in the order the types are declared, sorting inside each group."""
    groups = []
    for account_type, label in Account.Type.choices:
        members = [account for account in accounts if account.account_type == account_type]
        if members:
            members = account_sort.sort_rows(
                members,
                sort,
                name=lambda account: account.name,
                balance=lambda account: account.last_snapshot_signed_minor,
            )
            groups.append({"label": label, "accounts": members})
    return groups


# The page each sort form returns to, and the query keys it may carry back.
_SORT_RETURN = {
    account_sort.NET_WORTH: ("net-worth", ("date_from", "date_to", "scope"), "#net-worth-accounts"),
    account_sort.ACCOUNTS: ("account-list", (), ""),
}


@post_only("account-list")
@never_cache
def account_sort_save(request):
    """Save how the signed-in member sorts one page's account list, then reload that page (#655)."""
    person = _person(request)
    form = AccountSortForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("Choose a listed sort order.")
    page = form.cleaned_data["page"]
    account_sort.save_order(person, page, form.cleaned_data["sort"])
    url_name, query_keys, fragment = _SORT_RETURN[page]
    return redirect(reverse(url_name) + _return_query(request.POST, query_keys) + fragment)


def _return_query(data, keys):
    """The page's own filters from the posted form, kept only when they validate."""
    given = {key: data[key] for key in keys if data.get(key)}
    if not given or not NetWorthFilterForm(given).is_valid():
        return ""
    return "?" + urlencode(given)


def _create_account(person, form):
    name = form.cleaned_data["name"]
    account_type = form.cleaned_data["account_type"]
    sharing = form.cleaned_data["sharing"]
    with transaction.atomic():
        membership, _memberships = lock_actor_household(person)
        if sharing in Account.ShareMode.values:
            if membership is None:
                raise Http404
            return create_account(person, name=name, account_type=account_type,
                                  household=membership.household, share_mode=sharing)
        return create_account(person, name=name, account_type=account_type)


@post_only("account-list")
@never_cache
def account_rename(request, account_id):
    _active_visible_account(request.user, account_id)
    form = AccountRenameForm(request.POST)
    if form.is_valid():
        # The service rechecks visibility under the household and account
        # locks, so an account unshared mid-request cannot be renamed.
        service_or_404(lambda: rename_account(request.user, account_id, form.cleaned_data["name"]))
    return redirect("account-list")


@post_only("account-list")
@never_cache
@requires_recent_auth("share-account", form_url_name="account-list")
def account_share(request, account_id):
    _active_visible_account(request.user, account_id)
    form = ShareAccountForm(request.POST)
    if not form.is_valid():
        return redirect("account-list")
    share_mode = form.cleaned_data["share_mode"]
    service_or_404(lambda: share_account(request.user, account_id, share_mode))
    return redirect("account-list")


@post_only("account-list")
@never_cache
@requires_recent_auth("change-share-mode", form_url_name="account-list")
def account_change_share_mode(request, account_id):
    _active_visible_account(request.user, account_id)
    form = ChangeShareModeForm(request.POST)
    if not form.is_valid():
        return redirect("account-list")
    share_mode = form.cleaned_data["share_mode"]
    confirm = form.cleaned_data["confirm_give_up_ownership"]
    service_or_404(
        lambda: change_account_share_mode(
            request.user,
            account_id,
            share_mode,
            confirm_give_up_ownership=confirm,
        )
    )
    return redirect("account-list")


@post_only("account-list")
@never_cache
@requires_recent_auth("unshare-account", form_url_name="account-list")
def account_unshare(request, account_id):
    _active_visible_account(request.user, account_id)
    service_or_404(lambda: unshare_account(request.user, account_id))
    return redirect("account-list")


@post_only("account-list")
@never_cache
@requires_recent_auth("archive-account", form_url_name="account-list")
def account_archive(request, account_id):
    _active_visible_account(request.user, account_id)
    service_or_404(lambda: archive_account(request.user, account_id))
    return redirect("account-list")


def _owned_visible_account(user, account_id):
    person = get_object_or_404(Person, user=user)
    return get_object_or_404(Account.objects.visible_to(user).filter(owner=person), pk=account_id)


def _account_delete_counts(account):
    return {
        "transaction_count": Transaction.objects.filter(account=account).count(),
        "import_count": ImportBatch.objects.filter(account=account).count(),
    }


def _render_account_delete(request, account, form):
    return render(
        request,
        "finance/account_delete.html",
        {"account": account, "form": form, **_account_delete_counts(account)},
    )


@require_http_methods(["GET", "POST"])
@never_cache
@requires_recent_auth("delete-account")
def account_delete(request, account_id):
    account = _owned_visible_account(request.user, account_id)
    form = AccountDeleteForm(request.POST or None, account_name=account.name)
    if request.method == "POST" and form.is_valid():
        account_name = service_or_404(lambda: delete_account(request.user, account.pk))
        messages.success(request, f"Deleted {account_name}.")
        return redirect("account-list")
    return _render_account_delete(request, account, form)
