import itertools
import re
from datetime import date, datetime, UTC

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from finance.account_views import _visible_accounts
from finance.lifecycle_services import archive_account
from finance.models import Account, Household, ImportBatch, Membership, Person, Transaction
from tests.helpers import stamp_recent_auth


PASSWORD = "Synthetic-passphrase-42!"
_row_numbers = itertools.count(1)


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_household(*people, name="Synthetic Household"):
    household = Household.objects.create(name=name)
    for person in people:
        Membership.objects.create(person=person, household=household)
    return household


def make_account(owner, *, name="Synthetic Checking", account_type=Account.Type.CHECKING, scope=Account.Scope.PRIVATE, household=None, share_mode=None):
    if share_mode is None:
        share_mode = Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else ""
    return Account.objects.create(
        name=name,
        account_type=account_type,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=share_mode,
    )


def make_batch(account, imported_day, *, source=ImportBatch.Source.HUNTINGTON, status=ImportBatch.Status.ACTIVE):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=account.owner,
        source=source,
        source_file_sha256="d" * 64,
        date_range_start=date(2026, 1, 1),
        date_range_end=date(2026, 1, 31),
        status=status,
        archived_at=timezone.now() if status == ImportBatch.Status.ARCHIVED else None,
    )
    # imported_at is set on creation, so an exact time needs an update.
    imported_at = datetime(2026, 1, imported_day, 12, tzinfo=UTC)
    ImportBatch.objects.filter(pk=batch.pk).update(imported_at=imported_at)
    return batch, imported_at


def make_transactions(batch, count, *, status=Transaction.Status.ACTIVE):
    for _ in range(count):
        number = next(_row_numbers)
        Transaction.objects.create(
            account=batch.account,
            import_batch=batch,
            transaction_date=date(2026, 1, 15),
            amount_minor=-100,
            description="Synthetic purchase",
            source_row_number=number,
            fingerprint=f"{number:064x}",
            original_fields={},
            status=status,
            archived_at=timezone.now() if status == Transaction.Status.ARCHIVED else None,
        )


def signed_in(person):
    client = Client()
    client.force_login(person.user)
    return client


def recent(person):
    return stamp_recent_auth(signed_in(person))


def missing_id(account):
    return account.pk + 999


def assert_same_404(response, missing_response):
    assert response.status_code == missing_response.status_code == 404
    assert response.content == missing_response.content


@pytest.mark.django_db
def test_anonymous_accounts_page_redirects():
    response = Client().get(reverse("account-list"))
    assert response.status_code == 302
    assert response.url.startswith(reverse("login"))


@pytest.mark.django_db
def test_empty_accounts_page_prompts_to_add_first_account():
    owner = make_person("owner")
    make_household(owner)
    client = signed_in(owner)
    response = client.get(reverse("account-list"))
    content = response.content.decode()

    assert response.status_code == 200
    assert "Add your first account to import transactions" in content
    assert "Co-owned (household)" in content
    assert "Lent (household)" in content
    assert "Currency" not in content
    accounts_item = next(item for item in response.context["nav_items"] if item["label"] == "Accounts")
    import_item = next(item for item in response.context["nav_items"] if item["label"] == "Import")
    assert accounts_item["url"] == reverse("account-list")
    assert import_item["url"] == reverse("csv-import")
    assert import_item["url"] != accounts_item["url"]
    assert accounts_item["active"]
    assert not import_item["active"]


@pytest.mark.django_db
def test_account_row_shows_import_and_a_menu_with_the_other_actions():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner, name="Synthetic Checking")
    page = signed_in(owner).get(reverse("account-list")).content.decode()
    import_href = reverse("csv-import-preview", args=(account.pk,))
    menu = page[page.index('aria-label="More actions for Synthetic Checking"'):page.index('id="archive-')]

    assert f'class="btn btn-sm btn-outline whitespace-nowrap" href="{import_href}"' in page
    assert page.index(import_href) < page.index("More actions for Synthetic Checking")
    for action in (
        reverse("account-balances", args=(account.pk,)),
        reverse("account-rename", args=(account.pk,)),
        reverse("account-share", args=(account.pk,)),
        'data-open-dialog="archive-',
        f'class="row-menu-danger" href="{reverse("account-delete", args=(account.pk,))}"',
    ):
        assert action in menu
    assert menu.index("Record balance") < menu.index("Rename") < menu.index("Sharing") < menu.index("Archive") < menu.index("Delete account")


@pytest.mark.django_db
def test_archive_dialog_says_past_totals_change_and_archiving_cannot_be_undone():
    owner = make_person("owner")
    account = make_account(owner, name="Synthetic Checking")
    page = signed_in(owner).get(reverse("account-list")).content.decode()
    start = page.index(f'<dialog id="archive-{account.pk}"')
    dialog = " ".join(page[start:page.index("</dialog>", start)].split())

    # Archiving takes the rows out of past months and nothing restores them (#961).
    assert "Transactions are kept" not in dialog
    assert "stop counting in income and spending totals for every month, past months included" in dialog
    assert "Net worth still counts the account for periods that ended before today" in dialog
    assert "Archiving cannot be undone in the app" in dialog


@pytest.mark.django_db
def test_accounts_are_grouped_by_type_and_the_add_form_follows_the_list():
    owner = make_person("owner")
    make_account(owner, name="Synthetic Card", account_type=Account.Type.CREDIT_CARD)
    make_account(owner, name="Synthetic Checking")
    response = signed_in(owner).get(reverse("account-list"))
    page = response.content.decode()

    assert [group["label"] for group in response.context["account_groups"]] == ["Checking", "Credit card"]
    assert page.index("Synthetic Checking") < page.index("Synthetic Card") < page.index('id="add-account"')
    assert '<a class="btn btn-primary max-md:min-h-11" href="#id_name">' in page
    assert 'id="id_name"' in page[page.index('id="add-account"'):]
    assert page.index('id="add-account"') < page.index(reverse("simplefin-connections"))


@pytest.mark.django_db
def test_add_private_account_redirects_to_import():
    owner = make_person("owner")
    make_household(owner)
    client = signed_in(owner)

    response = client.post(
        reverse("account-list"),
        {"name": "Synthetic Private", "account_type": Account.Type.CHECKING, "sharing": Account.Scope.PRIVATE},
    )
    account = Account.objects.get(name="Synthetic Private")

    assert response.status_code == 302
    assert response.url == reverse("csv-import-preview", args=(account.pk,))
    assert account.owner_id == owner.pk
    assert account.scope == Account.Scope.PRIVATE
    assert account.household_id is None
    assert account.currency == "USD"


@pytest.mark.django_db
def test_add_household_account_redirects_to_import():
    owner = make_person("owner")
    household = make_household(owner)
    client = signed_in(owner)

    response = client.post(
        reverse("account-list"),
        {"name": "Synthetic Shared", "account_type": Account.Type.SAVINGS, "sharing": Account.ShareMode.CO_OWNED},
    )
    account = Account.objects.get(name="Synthetic Shared")

    assert response.status_code == 302
    assert response.url == reverse("csv-import-preview", args=(account.pk,))
    assert account.scope == Account.Scope.HOUSEHOLD
    assert account.share_mode == Account.ShareMode.CO_OWNED
    assert account.household_id == household.pk
    assert account.account_type == Account.Type.SAVINGS


@pytest.mark.django_db
def test_member_without_household_cannot_create_shared_account():
    owner = make_person("solo")
    client = signed_in(owner)
    page = client.get(reverse("account-list"))
    response = client.post(
        reverse("account-list"),
        {"name": "Forged Shared", "account_type": Account.Type.CHECKING, "sharing": Account.Scope.HOUSEHOLD},
    )

    assert "Shared with household" not in page.content.decode()
    assert response.status_code == 200
    assert not Account.objects.filter(name="Forged Shared").exists()


@pytest.mark.django_db
def test_accounts_page_lists_visible_accounts_only():
    owner = make_person("owner")
    member = make_person("member")
    outsider = make_person("outsider")
    household = make_household(owner, member)
    make_household(outsider, name="Other Household")
    private = make_account(owner, name="Owner Private")
    make_account(owner, name="Household Card", account_type=Account.Type.CREDIT_CARD, scope=Account.Scope.HOUSEHOLD, household=household)
    make_account(member, name="Member Private")
    secret = make_account(outsider, name="SECRET OTHER LEDGER")
    batch = ImportBatch.objects.create(
        account=private,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="c" * 64,
        date_range_start=date(2026, 1, 1),
        date_range_end=date(2026, 1, 31),
    )
    Transaction.objects.create(
        account=private,
        import_batch=batch,
        transaction_date=date(2026, 1, 2),
        amount_minor=-500,
        currency="USD",
        description="Synthetic grocery",
        source_row_number=1,
        fingerprint="d" * 64,
        original_fields={"payee": "Store"},
    )

    owner_page = signed_in(owner).get(reverse("account-list")).content.decode()
    member_page = signed_in(member).get(reverse("account-list")).content.decode()
    outsider_page = signed_in(outsider).get(reverse("account-list")).content.decode()

    assert "Owner Private" in owner_page
    assert "Household Card" in owner_page
    assert "Member Private" not in owner_page
    assert "SECRET OTHER LEDGER" not in owner_page
    assert reverse("csv-import-preview", args=(private.pk,)) in owner_page
    assert timezone.localdate().isoformat() in owner_page
    assert "Share with household" in owner_page
    assert "Make private" in owner_page
    assert "Household Card" in member_page
    assert "Owner Private" not in member_page
    assert "Member Private" in member_page
    assert "SECRET OTHER LEDGER" not in member_page
    assert "SECRET OTHER LEDGER" in outsider_page
    assert "Household Card" not in outsider_page
    assert secret.name not in member_page


@pytest.mark.django_db
def test_owner_and_household_member_can_rename_shared_account():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    account = make_account(owner, name="Old Name", scope=Account.Scope.HOUSEHOLD, household=household)

    owner_response = signed_in(owner).post(reverse("account-rename", args=(account.pk,)), {"name": "Owner Rename"})
    account.refresh_from_db()
    member_response = signed_in(member).post(reverse("account-rename", args=(account.pk,)), {"name": "Member Rename"})
    account.refresh_from_db()

    assert owner_response.status_code == member_response.status_code == 302
    assert account.name == "Member Rename"


@pytest.mark.django_db
def test_rename_rejects_empty_and_too_long_names():
    owner = make_person("owner")
    account = make_account(owner, name="Keep Name")
    client = signed_in(owner)
    empty = client.post(reverse("account-rename", args=(account.pk,)), {"name": "   "})
    too_long = client.post(reverse("account-rename", args=(account.pk,)), {"name": "x" * 151})
    account.refresh_from_db()

    assert empty.status_code == too_long.status_code == 302
    assert account.name == "Keep Name"


ACTION_URLS = {
    "rename": "account-rename",
    "share": "account-share",
    "share-mode": "account-share-mode",
    "unshare": "account-unshare",
    "archive": "account-archive",
    "delete": "account-delete",
}
DENIED_CASES = [
    pytest.param(action, actor, target, id=f"{actor}-{action}-{target}")
    for action in ACTION_URLS
    for actor, target in (("member", "private"), ("outsider", "private"), ("outsider", "shared"))
] + [
    pytest.param("unshare", "borrower", "lent", id="lent-borrower-unshare"),
    pytest.param("archive", "borrower", "lent", id="lent-borrower-archive"),
    pytest.param("share-mode", "borrower", "lent", id="lent-borrower-share-mode"),
    pytest.param("unshare", "former", "shared", id="former-member-unshare"),
    pytest.param("share", "member", "shared", id="co-member-share"),
    pytest.param("delete", "member", "shared", id="co-member-delete"),
]


@pytest.mark.parametrize(("action", "actor_key", "target_key"), DENIED_CASES)
@pytest.mark.django_db
def test_unauthorized_account_actions_return_identical_404(action, actor_key, target_key):
    owner = make_person("owner")
    member = make_person("member")
    former = make_person("former")
    outsider = make_person("outsider")
    household = make_household(owner, member, former)
    Membership.objects.filter(person=former).update(ended_at=timezone.now())
    private = make_account(owner, name="Owner Private")
    shared = make_account(owner, name="Shared", scope=Account.Scope.HOUSEHOLD, household=household)
    lent = make_account(
        owner,
        name="Lent",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.LENT,
    )
    actor = {"member": member, "borrower": member, "former": former, "outsider": outsider}[actor_key]
    target = {"private": private, "shared": shared, "lent": lent}[target_key]
    payload = {
        "rename": {"name": "Hacked"},
        "delete": {"confirm_name": target.name},
        "share": {"share_mode": Account.ShareMode.CO_OWNED},
        "share-mode": (
            {"share_mode": Account.ShareMode.CO_OWNED, "confirm_give_up_ownership": "on"}
            if target is lent
            else {"share_mode": Account.ShareMode.LENT}
        ),
    }.get(action, {})
    caller = recent if action in {"share", "share-mode", "unshare", "archive", "delete"} else signed_in
    url_name = ACTION_URLS[action]

    denied = caller(actor).post(reverse(url_name, args=(target.pk,)), payload)
    missing = caller(owner).post(reverse(url_name, args=(missing_id(target),)), payload)

    assert_same_404(denied, missing)
    for account, name, scope, mode in (
        (private, "Owner Private", Account.Scope.PRIVATE, ""),
        (shared, "Shared", Account.Scope.HOUSEHOLD, Account.ShareMode.CO_OWNED),
        (lent, "Lent", Account.Scope.HOUSEHOLD, Account.ShareMode.LENT),
    ):
        account.refresh_from_db()
        assert (account.name, account.scope, account.share_mode, account.status) == (
            name,
            scope,
            mode,
            Account.Status.ACTIVE,
        )


@pytest.mark.django_db
def test_share_unshare_and_archive_use_lifecycle_rules():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    private = make_account(owner, name="To Share")
    already_shared = make_account(owner, name="Already Shared", scope=Account.Scope.HOUSEHOLD, household=household)

    share = recent(owner).post(
        reverse("account-share", args=(private.pk,)),
        {"share_mode": Account.ShareMode.CO_OWNED},
    )
    private.refresh_from_db()
    assert share.status_code == 302
    assert private.scope == Account.Scope.HOUSEHOLD
    assert private.household_id == household.pk
    assert private.share_mode == Account.ShareMode.CO_OWNED

    member_unshare = recent(member).post(reverse("account-unshare", args=(private.pk,)))
    private.refresh_from_db()
    member_share_others = recent(member).post(
        reverse("account-share", args=(already_shared.pk,)),
        {"share_mode": Account.ShareMode.CO_OWNED},
    )
    archive = recent(member).post(reverse("account-archive", args=(already_shared.pk,)))
    already_shared.refresh_from_db()
    missing = recent(owner).post(
        reverse("account-share", args=(missing_id(private),)),
        {"share_mode": Account.ShareMode.CO_OWNED},
    )

    assert member_unshare.status_code == 302
    assert private.scope == Account.Scope.PRIVATE
    assert_same_404(member_share_others, missing)
    assert archive.status_code == 302
    assert already_shared.status == Account.Status.ARCHIVED
    assert already_shared.archived_at is not None


@pytest.mark.django_db
def test_accounts_query_does_not_join_batches_with_transactions():
    """Joined, the database works through batches times transactions rows per account (#957)."""
    owner = make_person("owner")
    with CaptureQueriesContext(connection) as queries:
        list(_visible_accounts(owner.user))

    (sql,) = [query["sql"] for query in queries]
    joined = set(re.findall(r'JOIN "(\w+)"', sql))
    assert joined.isdisjoint({ImportBatch._meta.db_table, Transaction._meta.db_table})


@pytest.mark.django_db
def test_accounts_page_counts_active_transactions_and_the_last_real_import():
    owner = make_person("owner")
    mixed = make_account(owner, name="A mixed")
    manual_only = make_account(owner, name="B manual only")
    archived_only = make_account(owner, name="C archived only")
    make_account(owner, name="D empty")
    first, _ = make_batch(mixed, 3)
    second, last_import = make_batch(mixed, 9, source=ImportBatch.Source.SIMPLEFIN)
    undone, _ = make_batch(mixed, 20, status=ImportBatch.Status.ARCHIVED)
    by_hand, _ = make_batch(mixed, 25, source=ImportBatch.Source.MANUAL)
    make_transactions(first, 2)
    make_transactions(second, 1)
    make_transactions(second, 2, status=Transaction.Status.ARCHIVED)
    make_transactions(undone, 1, status=Transaction.Status.ARCHIVED)
    make_transactions(by_hand, 1)
    make_transactions(make_batch(manual_only, 5, source=ImportBatch.Source.MANUAL)[0], 3)
    make_transactions(
        make_batch(archived_only, 6, status=ImportBatch.Status.ARCHIVED)[0], 2, status=Transaction.Status.ARCHIVED
    )

    rows = [
        (account.name, account.last_import_at, account.transaction_count) for account in _visible_accounts(owner.user)
    ]

    assert rows == [
        ("A mixed", last_import, 4),
        ("B manual only", None, 3),
        ("C archived only", None, 0),
        ("D empty", None, 0),
    ]


@pytest.mark.django_db
def test_archived_accounts_have_no_row_actions_and_reject_posts():
    owner = make_person("owner")
    account = make_account(owner, name="Old Ledger")
    archive_account(owner.user, account.pk)
    client = signed_in(owner)
    page = client.get(reverse("account-list")).content.decode()
    rename = client.post(reverse("account-rename", args=(account.pk,)), {"name": "New"})
    missing = client.post(reverse("account-rename", args=(missing_id(account),)), {"name": "New"})

    assert "Old Ledger" in page
    assert reverse("csv-import-preview", args=(account.pk,)) not in page
    assert reverse("account-delete", args=(account.pk,)) in page
    assert_same_404(rename, missing)
    account.refresh_from_db()
    assert account.name == "Old Ledger"


@pytest.mark.django_db
def test_get_mutations_are_rejected():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    client = signed_in(owner)

    # A GET changes nothing and only returns to the accounts page (#705).
    for name in ("account-rename", "account-share", "account-share-mode", "account-unshare", "account-archive"):
        response = client.get(reverse(name, args=(account.pk,)), {"name": "SYN renamed"})
        assert response.status_code == 302 and response["Location"] == reverse("account-list"), name
    account.refresh_from_db()
    assert account.status == Account.Status.ACTIVE
    assert account.name != "SYN renamed"
    assert account.scope == Account.Scope.PRIVATE


@pytest.mark.django_db
def test_import_nav_points_to_import_page_when_an_account_exists():
    owner = make_person("owner")
    make_account(owner)
    home = signed_in(owner).get(reverse("home"))
    import_item = next(item for item in home.context["nav_items"] if item["label"] == "Import")
    assert import_item["url"] == reverse("csv-import")
    assert import_item["url"] != reverse("account-list")
    assert reverse("home") != import_item["url"]


@pytest.mark.django_db
def test_rename_is_refused_when_the_account_is_unshared_mid_request(monkeypatch):
    import finance.lifecycle_services as lifecycle

    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    account = make_account(owner, name="Synthetic Shared", scope=Account.Scope.HOUSEHOLD, household=household)
    real_lock = lifecycle.lock_actor_household

    def unshare_first(person):
        # The owner makes the account private after the member's lookup and
        # before the member's rename takes its locks.
        Account.objects.filter(pk=account.pk).update(scope=Account.Scope.PRIVATE, household=None, share_mode="")
        return real_lock(person)

    monkeypatch.setattr(lifecycle, "lock_actor_household", unshare_first)
    client = signed_in(member)

    response = client.post(reverse("account-rename", args=(account.pk,)), {"name": "Synthetic Renamed"})

    account.refresh_from_db()
    assert response.status_code == 404
    assert account.name == "Synthetic Shared"


@pytest.mark.django_db
def test_lent_share_controls_and_mode_switch_on_accounts_page():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    private = make_account(owner, name="To Lent")
    lent = make_account(
        owner,
        name="Already Lent",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.LENT,
    )

    share = recent(owner).post(
        reverse("account-share", args=(private.pk,)),
        {"share_mode": Account.ShareMode.LENT},
    )
    private.refresh_from_db()
    owner_page = signed_in(owner).get(reverse("account-list")).content.decode()
    member_page = signed_in(member).get(reverse("account-list")).content.decode()

    assert share.status_code == 302
    assert private.share_mode == Account.ShareMode.LENT
    assert "Lent" in owner_page
    assert "Make co-owned" in owner_page
    assert reverse("account-unshare", args=(lent.pk,)) in owner_page
    assert reverse("account-archive", args=(lent.pk,)) in owner_page
    assert reverse("account-unshare", args=(lent.pk,)) not in member_page
    assert reverse("account-archive", args=(lent.pk,)) not in member_page
    assert "Make co-owned" not in member_page
    assert "Make lent" not in member_page

    missing = recent(owner).post(reverse("account-unshare", args=(missing_id(lent),)))

    unconfirmed = recent(owner).post(
        reverse("account-share-mode", args=(lent.pk,)),
        {"share_mode": Account.ShareMode.CO_OWNED},
    )
    lent.refresh_from_db()
    assert_same_404(unconfirmed, missing)
    assert lent.share_mode == Account.ShareMode.LENT

    confirmed = recent(owner).post(
        reverse("account-share-mode", args=(lent.pk,)),
        {"share_mode": Account.ShareMode.CO_OWNED, "confirm_give_up_ownership": "on"},
    )
    lent.refresh_from_db()
    assert confirmed.status_code == 302
    assert lent.share_mode == Account.ShareMode.CO_OWNED

    to_lent = recent(owner).post(
        reverse("account-share-mode", args=(lent.pk,)),
        {"share_mode": Account.ShareMode.LENT},
    )
    lent.refresh_from_db()
    assert to_lent.status_code == 302
    assert lent.share_mode == Account.ShareMode.LENT
