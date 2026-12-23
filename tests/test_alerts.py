from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance.alert_services import (
    alerts_for,
    evaluate_active_budget_alerts,
    evaluate_budget_alert,
    purge_old_read_alerts,
    raise_alert,
    raise_large_transaction_alerts,
    raise_sync_alert,
    unread_alert_count,
)
from finance.forms import AlertSettingsForm
from finance.budget_services import save_budget, progress_snapshot
from finance.category_services import assign_category
from finance.transfer_pairing import refresh_transfer_pairs
from finance.lifecycle_services import delete_account, leave_household
from finance.models import (
    Account,
    Alert,
    AlertSettings,
    Budget,
    Household,
    ImportBatch,
    Membership,
    Person,
    SimpleFinConnection,
    Transaction,
    TransferPair,
)
from finance.simplefin_errors import SimpleFinError
from finance.simplefin_services import sync_connection
from tests.test_simplefin import connect_owner


PASSWORD = "Synthetic-passphrase-42!"


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_household(*people, name="Synthetic Household"):
    from finance.category_services import ensure_household_categories

    household = Household.objects.create(name=name)
    for person in people:
        Membership.objects.create(person=person, household=household)
    ensure_household_categories(household)
    return household


def make_account(
    owner,
    *,
    name="Synthetic Checking",
    account_type=Account.Type.CHECKING,
    scope=Account.Scope.PRIVATE,
    household=None,
):
    return Account.objects.create(
        name=name,
        account_type=account_type,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else "",
    )


def make_transaction(owner, account, *, transaction_date=date(2026, 10, 1), amount_minor=-50_000, description="Synthetic row"):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="b" * 64,
        date_range_start=date(transaction_date.year, transaction_date.month, 1),
        date_range_end=date(transaction_date.year, transaction_date.month, 28),
    )
    digest = f"{account.pk}-{amount_minor}-{transaction_date}-{description}".encode().hex().ljust(64, "a")[:64]
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        description=description,
        kind=Transaction.Kind.CASH_FLOW,
        source_row_number=2,
        fingerprint=digest,
        original_fields={"Synthetic Amount": str(amount_minor)},
    )


def add_budget(owner, *, category=None, amount_minor=10_000, month=date(2026, 10, 1), scope=Budget.Scope.PRIVATE, household=None):
    return save_budget(
        owner.user,
        {
            "scope": scope,
            "category": category,
            "amount_minor": amount_minor,
            "effective_month": month,
            "rollover_enabled": False,
        },
    )


def signed_in(person):
    client = Client()
    client.force_login(person.user)
    return client


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("correction,thresholds", [
    ("amount-90", (90,)),
    ("amount-100", (90, 100)),
    ("date", (90, 100)),
])
def test_correction_route_raises_budget_alerts_after_commit(correction, thresholds):
    owner = make_person("owner")
    member = make_person("member")
    make_household(owner, member)
    today = timezone.localdate()
    month = today.replace(day=1)
    txn = make_transaction(
        owner, make_account(owner),
        transaction_date=month - timedelta(days=1) if correction == "date" else today,
        amount_minor=-11_000 if correction == "date" else -5000,
    )
    budget = add_budget(owner, month=month)
    assert not Alert.objects.exists()
    client = signed_in(owner)

    response = client.post(reverse("transaction-edit", args=[txn.pk]), {
        "transaction_date": today.isoformat(),
        "description": txn.description,
        "amount": "-90.00" if correction == "amount-90" else "-110.00",
    })

    assert response.status_code == 302
    txn.refresh_from_db()
    assert txn.transaction_date == today
    assert txn.amount_minor == (-9000 if correction == "amount-90" else -11_000)
    expected = {f"budget:{budget.pk}:{month:%Y-%m}:{threshold}" for threshold in thresholds}
    assert set(alerts_for(owner).values_list("dedupe_key", flat=True)) == expected
    assert not alerts_for(member).exists()

    # A later correction crosses the same threshold(s) in the same period.
    response = client.post(reverse("transaction-edit", args=[txn.pk]), {
        "transaction_date": today.isoformat(),
        "description": txn.description,
        "amount": "-95.00" if correction == "amount-90" else "-120.00",
    })
    assert response.status_code == 302
    assert set(alerts_for(owner).values_list("dedupe_key", flat=True)) == expected
    assert alerts_for(owner).count() == len(expected)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("edit", ["invalid", "split", "description", "unchanged"])
def test_correction_route_does_not_recheck_budgets_without_amount_or_date_change(edit, monkeypatch):
    import finance.alert_services as alert_services

    owner = make_person("owner")
    household = make_household(owner)
    today = timezone.localdate()
    txn = make_transaction(owner, make_account(owner), transaction_date=today, amount_minor=-11_000)
    if edit == "split":
        from finance.splits import split_transaction

        split_transaction(owner, txn.pk, [
            {"amount_minor": -5000, "category_id": household.categories.get(name="Dining").pk},
            {"amount_minor": -6000, "category_id": household.categories.get(name="Groceries").pk},
        ])
    add_budget(owner, month=today.replace(day=1))
    calls = []
    evaluate = alert_services.after_category_change

    def recheck(*args):
        calls.append(True)
        return evaluate(*args)

    monkeypatch.setattr(alert_services, "after_category_change", recheck)
    response = signed_in(owner).post(reverse("transaction-edit", args=[txn.pk]), {
        "transaction_date": today.isoformat(),
        "description": "Synthetic changed description" if edit == "description" else txn.description,
        "amount": {"invalid": "invalid", "split": "-120.00"}.get(edit, "-110.00"),
    })

    assert response.status_code == (200 if edit in ("invalid", "split") else 302)
    if edit in ("invalid", "split"):
        assert response.context["form"].errors
    txn.refresh_from_db()
    assert txn.amount_minor == -11_000
    assert calls == []
    assert not Alert.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("enabled", [True, False])
def test_correction_route_preserves_household_budget_recipients_and_preferences(enabled):
    owner = make_person("owner")
    member = make_person("member")
    outsider = make_person("outsider")
    household = make_household(owner, member)
    AlertSettings.objects.create(person=owner, budget_enabled=enabled)
    AlertSettings.objects.create(person=member, budget_enabled=enabled)
    today = timezone.localdate()
    shared = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household)
    txn = make_transaction(owner, shared, transaction_date=today, amount_minor=-5000)
    budget = add_budget(owner, month=today.replace(day=1), scope=Budget.Scope.HOUSEHOLD, household=household)

    response = signed_in(member).post(reverse("transaction-edit", args=[txn.pk]), {
        "transaction_date": today.isoformat(), "description": txn.description, "amount": "-110.00",
    })

    assert response.status_code == 302
    assert set(Alert.objects.values_list("recipient_id", "dedupe_key")) == (
        {(person.pk, f"budget:{budget.pk}:{today:%Y-%m}:{threshold}")
         for person in (owner, member) for threshold in (90, 100)} if enabled else set()
    )
    assert not alerts_for(outsider).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("existing_pair", [True, False])
def test_correction_route_rechecks_budget_after_transfer_exclusions_are_refreshed(existing_pair):
    owner = make_person("owner")
    make_household(owner)
    today = timezone.localdate()
    checking = make_account(owner)
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    outgoing = make_transaction(
        owner, checking, transaction_date=today, amount_minor=-5000, description="Transfer to Savings",
    )
    make_transaction(
        owner, savings, transaction_date=today, amount_minor=5000 if existing_pair else 11_000,
        description="Transfer from Checking",
    )
    refresh_transfer_pairs(owner)
    assert TransferPair.objects.filter(status=TransferPair.Status.AUTO_MARKED).exists() == existing_pair
    budget = add_budget(owner, month=today.replace(day=1))

    response = signed_in(owner).post(reverse("transaction-edit", args=[outgoing.pk]), {
        "transaction_date": today.isoformat(), "description": outgoing.description, "amount": "-110.00",
    })

    assert response.status_code == 302
    assert TransferPair.objects.filter(status=TransferPair.Status.AUTO_MARKED).exists() == (not existing_pair)
    assert set(alerts_for(owner).values_list("dedupe_key", flat=True)) == (
        {f"budget:{budget.pk}:{today:%Y-%m}:{threshold}" for threshold in (90, 100)} if existing_pair else set()
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("rollback", [False, True])
def test_correction_route_defers_budget_recheck_until_commit_outside_locks(rollback, monkeypatch):
    from django.db import connection
    import finance.alert_services as alert_services

    owner = make_person("owner")
    make_household(owner)
    today = timezone.localdate()
    txn = make_transaction(owner, make_account(owner), transaction_date=today, amount_minor=-5000)
    add_budget(owner, month=today.replace(day=1))
    calls = []
    evaluate = alert_services.after_category_change

    def recheck(*args):
        assert not connection.in_atomic_block
        calls.append(True)
        return evaluate(*args)

    monkeypatch.setattr(alert_services, "after_category_change", recheck)
    client = signed_in(owner)
    with transaction.atomic():
        response = client.post(reverse("transaction-edit", args=[txn.pk]), {
            "transaction_date": today.isoformat(), "description": txn.description, "amount": "-90.00",
        })
        assert response.status_code == 302
        assert calls == []
        assert not Alert.objects.exists()
        if rollback:
            transaction.set_rollback(True)

    assert calls == ([] if rollback else [True])
    assert Alert.objects.count() == (0 if rollback else 1)
    txn.refresh_from_db()
    assert txn.amount_minor == (-5000 if rollback else -9000)


@pytest.mark.django_db
def test_raise_alert_dedupes_and_skips_disabled_kind():
    owner = make_person("owner")
    make_household(owner)
    first = raise_alert(
        [owner],
        Alert.Kind.SYNC,
        "A SimpleFIN sync failed",
        reverse("simplefin-connections"),
        "sync:1:2026-10-03",
    )
    second = raise_alert(
        [owner],
        Alert.Kind.SYNC,
        "A SimpleFIN sync failed",
        reverse("simplefin-connections"),
        "sync:1:2026-10-03",
    )
    assert len(first) == 1
    assert second == []
    assert Alert.objects.filter(recipient=owner).count() == 1

    prefs = AlertSettings.objects.get(person=owner)
    prefs.sync_enabled = False
    prefs.save()
    third = raise_alert(
        [owner],
        Alert.Kind.SYNC,
        "A SimpleFIN sync failed",
        reverse("simplefin-connections"),
        "sync:2:2026-10-03",
    )
    assert third == []


@pytest.mark.django_db
def test_raise_alert_rejects_external_link():
    owner = make_person("owner")
    with pytest.raises(ValidationError):
        raise_alert([owner], Alert.Kind.SYNC, "Nope", "https://example.test/x", "sync:x")


@pytest.mark.django_db
def test_private_budget_alert_goes_only_to_owner():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    txn = make_transaction(owner, checking, amount_minor=-9000)
    assign_category(owner, txn.pk, groceries.pk)
    budget = add_budget(owner, category=groceries, amount_minor=10_000)
    evaluate_budget_alert(budget, today=date(2026, 10, 15))

    assert Alert.objects.filter(recipient=owner, kind=Alert.Kind.BUDGET).count() == 1
    assert not Alert.objects.filter(recipient=member).exists()
    key = Alert.objects.get(recipient=owner).dedupe_key
    assert key == f"budget:{budget.pk}:2026-10:90"


@pytest.mark.django_db
def test_household_budget_alert_goes_to_current_members():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    shared = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household, name="Shared")
    groceries = household.categories.get(name="Groceries")
    txn = make_transaction(owner, shared, amount_minor=-10_000)
    assign_category(owner, txn.pk, groceries.pk)
    budget = add_budget(
        owner,
        category=groceries,
        amount_minor=10_000,
        scope=Budget.Scope.HOUSEHOLD,
        household=household,
    )
    evaluate_budget_alert(budget, today=date(2026, 10, 15))

    keys = set(Alert.objects.filter(kind=Alert.Kind.BUDGET).values_list("recipient_id", "dedupe_key"))
    assert (owner.pk, f"budget:{budget.pk}:2026-10:90") in keys
    assert (member.pk, f"budget:{budget.pk}:2026-10:90") in keys
    assert (owner.pk, f"budget:{budget.pk}:2026-10:100") in keys
    assert (member.pk, f"budget:{budget.pk}:2026-10:100") in keys


@pytest.mark.django_db
def test_household_budget_alert_counts_a_cross_scope_household_leg_for_every_member():
    # #297: household scope judges a pair by its household legs, so the card
    # owner sees the same household spending as the roommate.
    card_owner = make_person("cardowner")
    roommate = make_person("roommate")
    household = make_household(card_owner, roommate)
    checking = make_account(
        card_owner,
        name="Joint Checking",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
    )
    private_card = make_account(
        card_owner,
        name="Private Card",
        account_type=Account.Type.CREDIT_CARD,
    )
    make_transaction(
        card_owner,
        checking,
        amount_minor=-9000,
        description="Synthetic card payment out",
    )
    make_transaction(
        card_owner,
        private_card,
        amount_minor=9000,
        description="Synthetic card payment in",
    )
    refresh_transfer_pairs(card_owner)
    pair = TransferPair.objects.get()
    assert pair.status in (TransferPair.Status.AUTO_MARKED, TransferPair.Status.CONFIRMED)
    budget = add_budget(
        card_owner,
        category=None,
        amount_minor=10_000,
        scope=Budget.Scope.HOUSEHOLD,
        household=household,
    )
    month = date(2026, 10, 1)
    owner_card = progress_snapshot(budget, month, card_owner)
    roommate_card = progress_snapshot(budget, month, roommate)
    assert owner_card.spent_minor == roommate_card.spent_minor == 9000
    evaluate_budget_alert(budget, today=date(2026, 10, 15))

    recipients = set(Alert.objects.filter(kind=Alert.Kind.BUDGET).values_list("recipient_id", flat=True))
    assert recipients == {card_owner.pk, roommate.pk}
    assert Alert.objects.get(recipient=roommate).dedupe_key == f"budget:{budget.pk}:2026-10:90"
    Alert.objects.all().delete()
    evaluate_active_budget_alerts(today=date(2026, 10, 15))
    assert set(Alert.objects.values_list("recipient_id", flat=True)) == {card_owner.pk, roommate.pk}


@pytest.mark.django_db
def test_former_member_does_not_see_household_alerts():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    shared = make_account(owner, scope=Account.Scope.HOUSEHOLD, household=household, name="Shared")
    txn = make_transaction(owner, shared, amount_minor=-80_000)
    AlertSettings.objects.create(person=owner, large_transaction_minor=50_000)
    AlertSettings.objects.create(person=member, large_transaction_minor=50_000)
    raise_large_transaction_alerts([txn])
    assert alerts_for(member).count() == 1

    leave_household(member)
    assert alerts_for(member).count() == 0
    assert alerts_for(owner).count() == 1


@pytest.mark.django_db
def test_large_transaction_threshold_and_kind_switch():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    small = make_transaction(owner, checking, amount_minor=-4000, description="small")
    large = make_transaction(owner, checking, amount_minor=-9000, description="large")
    AlertSettings.objects.create(person=owner, large_transaction_minor=5000)
    raise_large_transaction_alerts([small, large])
    assert Alert.objects.filter(recipient=owner, kind=Alert.Kind.LARGE_TRANSACTION).count() == 1
    assert Alert.objects.get().dedupe_key == f"large:{large.pk}"

    prefs = AlertSettings.objects.get(person=owner)
    prefs.large_transaction_enabled = False
    prefs.save()
    bigger = make_transaction(owner, checking, amount_minor=-12_000, description="bigger")
    raise_large_transaction_alerts([bigger])
    assert Alert.objects.filter(kind=Alert.Kind.LARGE_TRANSACTION).count() == 1


@pytest.mark.django_db
def test_private_large_transaction_does_not_alert_housemate():
    owner = make_person("owner")
    member = make_person("member")
    make_household(owner, member)
    checking = make_account(owner)
    txn = make_transaction(owner, checking, amount_minor=-80_000)
    AlertSettings.objects.create(person=owner, large_transaction_minor=1000)
    AlertSettings.objects.create(person=member, large_transaction_minor=1000)
    raise_large_transaction_alerts([txn])
    assert Alert.objects.filter(recipient=owner).count() == 1
    assert not Alert.objects.filter(recipient=member).exists()


@pytest.mark.django_db
def test_sync_failure_alerts_connection_owner(monkeypatch):
    owner = make_person("owner")
    member = make_person("member")
    make_household(owner, member)
    connection = connect_owner(owner, monkeypatch)

    def unreachable(*args, **kwargs):
        raise SimpleFinError("SimpleFIN could not be reached.")

    monkeypatch.setattr("finance.simplefin_services.fetch_accounts", unreachable)
    with pytest.raises(SimpleFinError):
        sync_connection(owner, connection.pk, ignore_rate_limit=True)
    assert Alert.objects.filter(recipient=owner, kind=Alert.Kind.SYNC).count() == 1
    assert not Alert.objects.filter(recipient=member).exists()
    title = Alert.objects.get().title
    assert "failed" in title.lower()


@pytest.mark.django_db
def test_disabled_connection_uses_relink_title():
    owner = make_person("owner")
    make_household(owner)
    connection = SimpleFinConnection.objects.create(
        owner=owner,
        encrypted_access_url=b"synthetic",
        disabled=True,
        last_sync_result="SimpleFIN access was denied.",
    )
    raise_sync_alert(connection)
    assert "re-linking" in Alert.objects.get().title


@pytest.mark.django_db
def test_alerts_page_and_nav_unread():
    owner = make_person("owner")
    make_household(owner)
    raise_alert([owner], Alert.Kind.SYNC, "A SimpleFIN sync failed", reverse("simplefin-connections"), "sync:nav:1")
    client = signed_in(owner)
    home = client.get(reverse("home"))
    alerts_item = next(item for item in home.context["nav_items"] if item["label"] == "Alerts")
    assert alerts_item["unread"] == 1
    page = client.get(reverse("alert-list"))
    assert page.status_code == 200
    assert b"A SimpleFIN sync failed" in page.content
    alert = Alert.objects.get()
    marked = client.post(reverse("alert-mark-read", args=[alert.pk]))
    assert marked.status_code == 302
    assert unread_alert_count(owner) == 0


@pytest.mark.django_db
def test_mark_all_read_from_page():
    owner = make_person("owner")
    make_household(owner)
    raise_alert([owner], Alert.Kind.SYNC, "A SimpleFIN sync failed", reverse("simplefin-connections"), "sync:all:1")
    raise_alert([owner], Alert.Kind.SYNC, "A SimpleFIN sync failed", reverse("simplefin-connections"), "sync:all:2")
    client = signed_in(owner)
    response = client.post(reverse("alert-mark-all-read"))
    assert response.status_code == 302
    assert unread_alert_count(owner) == 0


@pytest.mark.django_db
def test_alert_settings_form_saves_threshold():
    owner = make_person("owner")
    make_household(owner)
    client = signed_in(owner)
    page = client.get(reverse("settings-alerts"))
    assert page.status_code == 200
    assert b'aria-current="page"' in page.content
    response = client.post(
        reverse("settings-alerts"),
        {
            "sync_enabled": "on",
            "budget_enabled": "on",
            "large_transaction_enabled": "on",
            "large_transaction_amount": "25.00",
        },
    )
    assert response.status_code == 302
    prefs = AlertSettings.objects.get(person=owner)
    assert prefs.large_transaction_minor == 2500
    assert prefs.sync_enabled is True
    assert prefs.recurring_price_enabled is False
    assert prefs.monthly_review_enabled is False


@pytest.mark.django_db
def test_alert_settings_recurring_percent_round_trips():
    owner = make_person("owner")
    make_household(owner)
    client = signed_in(owner)
    response = client.post(
        reverse("settings-alerts"),
        {"recurring_price_enabled": "on", "recurring_price_percent": "25"},
    )
    assert response.status_code == 302
    assert AlertSettings.objects.get(person=owner).recurring_price_percent == 25
    page = client.get(reverse("settings-alerts"))
    assert page.context["alert_settings_form"]["recurring_price_percent"].value() == 25
    for outside in ("0", "101"):
        rejected = client.post(reverse("settings-alerts"), {"recurring_price_percent": outside})
        assert rejected.status_code == 200
        assert "recurring_price_percent" in rejected.context["alert_settings_form"].errors
        assert AlertSettings.objects.get(person=owner).recurring_price_percent == 25


@pytest.mark.django_db
def test_recurring_percent_database_constraint():
    owner = make_person("owner")
    with pytest.raises(IntegrityError), transaction.atomic():
        AlertSettings.objects.create(person=owner, recurring_price_percent=0)
    assert AlertSettings.objects.create(person=owner).recurring_price_percent == 10


def test_alert_settings_groups_show_every_field_once():
    grouped = [name for _label, names in AlertSettingsForm.KIND_GROUPS for name in names]
    assert sorted(grouped) == sorted(AlertSettingsForm.base_fields)


@pytest.mark.django_db
def test_daily_pass_purges_old_read_alerts():
    owner = make_person("owner")
    make_household(owner)
    alert = raise_alert(
        [owner],
        Alert.Kind.SYNC,
        "A SimpleFIN sync failed",
        reverse("simplefin-connections"),
        "sync:old:1",
    )[0]
    Alert.objects.filter(pk=alert.pk).update(
        read_at=timezone.now() - timedelta(days=10),
        created_at=timezone.now() - timedelta(days=181),
    )
    purge_old_read_alerts()
    assert not Alert.objects.filter(pk=alert.pk).exists()


@pytest.mark.django_db
def test_daily_pass_rechecks_sync_from_scheduler_command():
    from django.core.management import call_command

    owner = make_person("owner")
    make_household(owner)
    SimpleFinConnection.objects.create(
        owner=owner,
        encrypted_access_url=b"synthetic",
        disabled=True,
        last_sync_result="SimpleFIN access was denied.",
    )
    call_command("sync_simplefin")
    assert Alert.objects.filter(recipient=owner, kind=Alert.Kind.SYNC).count() == 1


@pytest.mark.django_db
def test_account_with_large_transaction_alert_can_be_deleted():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    txn = make_transaction(owner, checking, amount_minor=-80_000)
    AlertSettings.objects.create(person=owner, large_transaction_minor=50_000)
    raise_large_transaction_alerts([txn])
    assert Alert.objects.filter(recipient=owner, account=checking).count() == 1
    account_id = checking.pk

    delete_account(owner, account_id)

    assert not Account.objects.filter(pk=account_id).exists()
    assert not Alert.objects.filter(recipient=owner, kind=Alert.Kind.LARGE_TRANSACTION).exists()
    assert alerts_for(owner).count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("batch", [False, True])
def test_budget_raises_no_alert_before_its_first_amount(batch):
    """#851: a budget effective next month raises no 90%/100% alert this month."""
    owner = make_person("owner")
    household = make_household(owner)
    checking = make_account(owner)
    groceries = household.categories.get(name="Groceries")
    txn = make_transaction(owner, checking, amount_minor=-12_000, transaction_date=date(2026, 12, 2))
    assign_category(owner, txn.pk, groceries.pk)
    budget = add_budget(owner, category=groceries, amount_minor=30_000, month=date(2027, 1, 1))
    if batch:
        evaluate_active_budget_alerts(today=date(2026, 12, 3))
    else:
        evaluate_budget_alert(budget, today=date(2026, 12, 3))

    assert not Alert.objects.filter(kind=Alert.Kind.BUDGET).exists()
