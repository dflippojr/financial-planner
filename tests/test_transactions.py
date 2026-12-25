import re
import threading
from datetime import date
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import DatabaseError, connection, connections
from django.test import Client
from django.urls import reverse

from finance import transaction_views
from finance.forms import TransactionCorrectionForm
from finance.lifecycle_services import archive_account
from finance.splits import split_transaction
from finance.transaction_services import correct_transaction
from finance.models import Account, Category, Household, ImportBatch, Membership, Person, Transaction, TransactionCorrectionHistory
from tests.lock_races import backend_pid, wait_until_blocked_by


PASSWORD = "Synthetic-passphrase-42!"


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_transaction(owner, *, account=None, transaction_date=date(2026, 1, 2), amount_minor=-1234, description="Synthetic groceries", fingerprint="a" * 64):
    account = account or Account.objects.create(name="Synthetic Checking", account_type=Account.Type.CHECKING, owner=owner)
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="b" * 64,
        date_range_start=date(2026, 1, 1),
        date_range_end=date(2026, 1, 31),
    )
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        description=description,
        source_row_number=2,
        fingerprint=fingerprint,
        original_fields={"Synthetic Amount": str(amount_minor)},
    )


@pytest.mark.django_db
def test_transaction_pages_and_home_are_not_browser_cached():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    client = Client()
    client.force_login(owner.user)

    list_response = client.get(reverse("transaction-list"))
    edit_response = client.get(reverse("transaction-edit", args=(financial_transaction.pk,)))
    home_response = client.get(reverse("home"))

    assert "no-store" in list_response["Cache-Control"]
    assert "no-store" in edit_response["Cache-Control"]
    assert "no-store" in home_response["Cache-Control"]


@pytest.mark.django_db
def test_transaction_list_requires_sign_in():
    response = Client().get(reverse("transaction-list"))

    assert response.status_code == 302
    assert response.url.startswith(reverse("login"))


@pytest.mark.django_db
def test_transaction_list_shows_columns_provenance_and_newest_first():
    owner = make_person("owner")
    older = make_transaction(owner, description="Synthetic older", transaction_date=date(2026, 1, 2), fingerprint="c" * 64)
    newer = make_transaction(owner, description="Synthetic newer", transaction_date=date(2026, 1, 3), fingerprint="d" * 64)
    client = Client()
    client.force_login(owner.user)

    response = client.get(reverse("transaction-list"))

    assert response.status_code == 200
    assert list(response.context["transactions"]) == [newer, older]
    content = response.content.decode()
    # Account, source and scope are the second line of Description (issue #330).
    for heading in ("Date", "Description", "Category", "Amount"):
        assert f">{heading}</th>" in content
    for heading in ("Account", "Source", "Scope"):
        assert f">{heading}</th>" not in content
    assert "\N{MINUS SIGN}$12.34" in content
    assert "Uncategorized" in content
    assert "Huntington Bank" in content
    assert "Imported" in content
    assert "Private" in content


@pytest.mark.django_db
def test_transaction_list_never_exposes_another_persons_private_data_or_filter_choice():
    viewer = make_person("viewer")
    other = make_person("other")
    secret = make_transaction(other, description="PRIVATE SECRET TRANSACTION")
    client = Client()
    client.force_login(viewer.user)

    response = client.get(reverse("transaction-list"), {"account": secret.account_id, "q": "SECRET"})

    content = response.content.decode()
    assert response.status_code == 200
    assert "PRIVATE SECRET TRANSACTION" not in content
    assert secret.account.name not in content
    assert "Select a valid choice" in content
    assert not response.context["transactions"].exists()


@pytest.mark.django_db
def test_transaction_list_includes_shared_data_for_current_member_but_not_former_member():
    owner = make_person("owner")
    member = make_person("member")
    household = Household.objects.create(name="Synthetic Household")
    Membership.objects.create(person=owner, household=household)
    membership = Membership.objects.create(person=member, household=household)
    account = Account.objects.create(
        name="Synthetic Shared",
        account_type=Account.Type.CHECKING,
        owner=owner,
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    make_transaction(owner, account=account, description="Synthetic shared transaction")
    client = Client()
    client.force_login(member.user)

    current_response = client.get(reverse("transaction-list"))
    membership.ended_at = membership.joined_at
    membership.save(update_fields=("ended_at",))
    former_response = client.get(reverse("transaction-list"))

    assert "Synthetic shared transaction" in current_response.content.decode()
    assert "Synthetic shared transaction" not in former_response.content.decode()


@pytest.mark.django_db
def test_transaction_filters_are_inclusive_and_can_combine():
    owner = make_person("owner")
    account = Account.objects.create(name="Filter Account", account_type=Account.Type.CHECKING, owner=owner)
    matching = make_transaction(owner, account=account, transaction_date=date(2026, 1, 10), description="Synthetic Coffee", fingerprint="e" * 64)
    make_transaction(owner, account=account, transaction_date=date(2026, 1, 11), description="Synthetic Coffee", fingerprint="f" * 64)
    make_transaction(owner, transaction_date=date(2026, 1, 10), description="Synthetic Tea", fingerprint="1" * 64)
    client = Client()
    client.force_login(owner.user)

    response = client.get(
        reverse("transaction-list"),
        {"date_from": "2026-01-10", "date_to": "2026-01-10", "account": account.pk, "category": "uncategorized", "q": "coffee"},
    )

    assert list(response.context["transactions"]) == [matching]


@pytest.mark.django_db
def test_invalid_date_range_is_reported_without_exposing_transactions():
    owner = make_person("owner")
    make_transaction(owner)
    client = Client()
    client.force_login(owner.user)

    response = client.get(reverse("transaction-list"), {"date_from": "2026-02-01", "date_to": "2026-01-01"})

    assert "End date must be on or after start date." in response.content.decode()
    assert not response.context["transactions"].exists()


@pytest.mark.django_db
def test_authorized_owner_can_correct_user_controlled_fields_and_preserve_provenance():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    original_fields = financial_transaction.original_fields.copy()
    account_id = financial_transaction.account_id
    import_batch_id = financial_transaction.import_batch_id
    source_row_number = financial_transaction.source_row_number
    fingerprint = financial_transaction.fingerprint
    client = Client()
    client.force_login(owner.user)

    response = client.post(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-05", "description": "Corrected synthetic groceries", "amount": "-98.76"},
    )

    list_url = reverse("transaction-list")
    corrected_date = date(2026, 1, 5)

    assert response.status_code == 302
    assert response.url == list_url
    financial_transaction.refresh_from_db()
    assert financial_transaction.transaction_date == corrected_date
    assert financial_transaction.description == "Corrected synthetic groceries"
    assert financial_transaction.amount_minor == -9876
    assert financial_transaction.original_fields == original_fields
    assert financial_transaction.account_id == account_id
    assert financial_transaction.import_batch_id == import_batch_id
    assert financial_transaction.source_row_number == source_row_number
    assert financial_transaction.fingerprint == fingerprint


@pytest.mark.django_db
def test_current_household_member_can_correct_shared_transaction():
    owner = make_person("owner")
    member = make_person("member")
    household = Household.objects.create(name="Synthetic Household")
    Membership.objects.create(person=owner, household=household)
    Membership.objects.create(person=member, household=household)
    account = Account.objects.create(
        name="Synthetic Shared",
        account_type=Account.Type.CHECKING,
        owner=owner,
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    financial_transaction = make_transaction(owner, account=account)
    client = Client()
    client.force_login(member.user)

    response = client.post(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-02", "description": "Shared correction", "amount": "-12.34"},
    )

    assert response.status_code == 302
    financial_transaction.refresh_from_db()
    assert financial_transaction.description == "Shared correction"


@pytest.mark.django_db
def test_former_household_member_cannot_correct_shared_transaction():
    owner = make_person("owner")
    former_member = make_person("former-member")
    household = Household.objects.create(name="Synthetic Household")
    Membership.objects.create(person=owner, household=household)
    membership = Membership.objects.create(person=former_member, household=household)
    account = Account.objects.create(
        name="Synthetic Shared",
        account_type=Account.Type.CHECKING,
        owner=owner,
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    financial_transaction = make_transaction(owner, account=account)
    membership.ended_at = membership.joined_at
    membership.save(update_fields=("ended_at",))
    client = Client()
    client.force_login(former_member.user)

    response = client.post(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-02", "description": "Revoked correction", "amount": "-12.34"},
    )

    assert response.status_code == 404
    financial_transaction.refresh_from_db()
    assert financial_transaction.description == "Synthetic groceries"


@pytest.mark.django_db
@pytest.mark.parametrize("method", ("get", "post"))
def test_private_transaction_cannot_be_read_or_edited_by_another_person(method):
    owner = make_person("owner")
    viewer = make_person("viewer")
    financial_transaction = make_transaction(owner)
    client = Client()
    client.force_login(viewer.user)
    request = getattr(client, method)

    response = request(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-02", "description": "Unauthorized correction", "amount": "1.00"},
    )

    assert response.status_code == 404
    financial_transaction.refresh_from_db()
    assert financial_transaction.description == "Synthetic groceries"


@pytest.mark.django_db
def test_archived_transaction_is_not_listed_or_editable():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    Transaction.objects.filter(pk=financial_transaction.pk).update(status=Transaction.Status.ARCHIVED, archived_at="2026-01-04T12:00:00Z")
    client = Client()
    client.force_login(owner.user)

    list_response = client.get(reverse("transaction-list"))
    edit_response = client.get(reverse("transaction-edit", args=(financial_transaction.pk,)))

    assert financial_transaction.description not in list_response.content.decode()
    assert edit_response.status_code == 404


def test_correction_form_converts_money_exactly_and_rejects_bigint_overflow():
    exact = TransactionCorrectionForm({"transaction_date": "2026-01-02", "description": "Synthetic", "amount": "123456789012.34"})
    overflow = TransactionCorrectionForm({"transaction_date": "2026-01-02", "description": "Synthetic", "amount": "99999999999999999.99"})

    assert exact.is_valid()
    assert int(exact.cleaned_data["amount"] * 100) == 12_345_678_901_234
    assert not overflow.is_valid()
    assert "supported range" in overflow.errors["amount"][0]


@pytest.mark.django_db
def test_correction_edit_posts_large_amount_as_decimal_text():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner, amount_minor=9_007_199_254_740_993)
    client = Client()
    client.force_login(owner.user)
    url = reverse("transaction-edit", args=(financial_transaction.pk,))

    get_response = client.get(url)
    html = get_response.content.decode()
    assert 'name="amount"' in html
    assert 'type="text"' in html
    assert 'type="number"' not in html
    assert 'inputmode="decimal"' in html
    assert 'value="$90,071,992,547,409.93"' in html

    post_response = client.post(
        url,
        {
            "transaction_date": "2026-01-02",
            "description": financial_transaction.description,
            "amount": "90071992547409.93",
        },
    )

    assert post_response.status_code == 302
    financial_transaction.refresh_from_db()
    assert financial_transaction.amount_minor == 9_007_199_254_740_993


@pytest.mark.django_db(transaction=True)
def test_correction_cannot_be_saved_after_the_editor_is_evicted_from_the_household():
    # A correction must lock the membership that authorizes it, in the same
    # order as the lifecycle services (memberships, then accounts, then
    # transactions). Otherwise a member being evicted can pass the visibility
    # check, have the eviction commit, and still save their edit afterward.
    # SQLite ignores row locks, so this runs under scripts/test_postgres.sh.
    if connection.vendor != "postgresql":
        pytest.skip("row-lock ordering can only be exercised on PostgreSQL")

    owner = make_person("owner")
    editor = make_person("editor")
    household = Household.objects.create(name="Synthetic Household")
    Membership.objects.create(person=owner, household=household)
    Membership.objects.create(person=editor, household=household)
    account = Account.objects.create(
        name="Synthetic Shared",
        account_type=Account.Type.CHECKING,
        owner=owner,
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    financial_transaction = make_transaction(owner, account=account)

    editing_paused = threading.Event()
    removal_started = threading.Event()
    removal_committed = threading.Event()
    release_edit = threading.Event()
    pids = {}
    observed = {}
    errors = []
    original_apply = correct_transaction

    def pause_before_saving(actor, target, cleaned_data):
        pids["edit"] = backend_pid()
        editing_paused.set()
        # The test releases the edit only after PostgreSQL shows the removal
        # blocked on this transaction's membership lock.
        assert release_edit.wait(timeout=30)
        observed["removal_committed_before_save"] = removal_committed.is_set()
        return original_apply(actor, target, cleaned_data)

    def edit():
        try:
            client = Client()
            client.force_login(editor.user)
            client.post(
                reverse("transaction-edit", args=(financial_transaction.pk,)),
                {"transaction_date": "2026-01-05", "description": "Late correction", "amount": "-1.00"},
            )
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            connections.close_all()

    def evict():
        try:
            pids["evict"] = backend_pid()
            removal_started.set()
            call_command("evict_household_member", username="editor")
            removal_committed.set()
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            connections.close_all()

    with patch.object(transaction_views, "correct_transaction", pause_before_saving):
        editing = threading.Thread(target=edit)
        editing.start()
        assert editing_paused.wait(timeout=10)
        evicting = threading.Thread(target=evict)
        try:
            evicting.start()
            assert removal_started.wait(timeout=10)
            wait_until_blocked_by(pids["evict"], pids["edit"], removal_committed, errors)
        finally:
            release_edit.set()
            editing.join(timeout=30)
            evicting.join(timeout=30)

    assert errors == []
    assert observed["removal_committed_before_save"] is False


@pytest.mark.django_db
def test_correction_records_one_history_entry_per_changed_field():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    original_fields = financial_transaction.original_fields.copy()
    client = Client()
    client.force_login(owner.user)

    response = client.post(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-05", "description": "Corrected synthetic groceries", "amount": "-98.76"},
    )

    assert response.status_code == 302
    entries = list(TransactionCorrectionHistory.objects.order_by("field_name", "pk"))
    assert [entry.field_name for entry in entries] == [
        TransactionCorrectionHistory.Field.AMOUNT_MINOR,
        TransactionCorrectionHistory.Field.DESCRIPTION,
        TransactionCorrectionHistory.Field.TRANSACTION_DATE,
    ]
    assert {entry.actor_id for entry in entries} == {owner.pk}
    assert {entry.recorded_at for entry in entries} == {entries[0].recorded_at}
    date_entry = next(entry for entry in entries if entry.field_name == TransactionCorrectionHistory.Field.TRANSACTION_DATE)
    description_entry = next(entry for entry in entries if entry.field_name == TransactionCorrectionHistory.Field.DESCRIPTION)
    amount_entry = next(entry for entry in entries if entry.field_name == TransactionCorrectionHistory.Field.AMOUNT_MINOR)
    assert date_entry.previous_date == date(2026, 1, 2)
    assert date_entry.new_date == date(2026, 1, 5)
    assert description_entry.previous_description == "Synthetic groceries"
    assert description_entry.new_description == "Corrected synthetic groceries"
    assert amount_entry.previous_amount_minor == -1234
    assert amount_entry.new_amount_minor == -9876
    assert amount_entry.currency == "USD"
    assert date_entry.previous_display == "2026-01-02"
    assert date_entry.new_display == "2026-01-05"
    assert description_entry.previous_display == "Synthetic groceries"
    assert description_entry.new_display == "Corrected synthetic groceries"
    assert amount_entry.previous_display == "-12.34 USD"
    assert amount_entry.new_display == "-98.76 USD"
    assert not TransactionCorrectionHistory.objects.visible_to(None).exists()
    financial_transaction.refresh_from_db()
    assert financial_transaction.original_fields == original_fields


@pytest.mark.django_db
def test_noop_correction_adds_no_history():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    client = Client()
    client.force_login(owner.user)

    response = client.post(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-02", "description": "Synthetic groceries", "amount": "-12.34"},
    )

    assert response.status_code == 302
    assert TransactionCorrectionHistory.objects.count() == 0


@pytest.mark.django_db
def test_edit_page_shows_history_only_to_people_who_can_see_the_transaction():
    owner = make_person("owner")
    member = make_person("member")
    outsider = make_person("outsider")
    household = Household.objects.create(name="Synthetic Household")
    Membership.objects.create(person=owner, household=household)
    Membership.objects.create(person=member, household=household)
    account = Account.objects.create(
        name="Synthetic Shared",
        account_type=Account.Type.CHECKING,
        owner=owner,
        scope=Account.Scope.HOUSEHOLD,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED,
    )
    financial_transaction = make_transaction(owner, account=account)
    client = Client()
    client.force_login(owner.user)
    client.post(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-03", "description": "Household correction", "amount": "-12.34"},
    )

    member_client = Client()
    member_client.force_login(member.user)
    member_response = member_client.get(reverse("transaction-edit", args=(financial_transaction.pk,)))
    outsider_client = Client()
    outsider_client.force_login(outsider.user)
    outsider_response = outsider_client.get(reverse("transaction-edit", args=(financial_transaction.pk,)))
    missing_response = outsider_client.get(reverse("transaction-edit", args=(financial_transaction.pk + 999,)))

    page = member_response.content.decode()
    assert member_response.status_code == 200
    assert "Correction history" in page
    assert "Owner Example" in page
    assert "Household correction" in page
    assert outsider_response.status_code == 404
    assert outsider_response.content == missing_response.content
    assert TransactionCorrectionHistory.objects.visible_to(outsider).count() == 0
    assert TransactionCorrectionHistory.objects.visible_to(member).count() == 2


@pytest.mark.django_db
def test_history_remains_visible_on_archived_accounts_through_visible_to():
    owner = make_person("owner")
    outsider = make_person("outsider")
    financial_transaction = make_transaction(owner)
    client = Client()
    client.force_login(owner.user)
    client.post(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-06", "description": "Synthetic groceries", "amount": "-12.34"},
    )
    archive_account(owner.user, financial_transaction.account_id)

    owner_client = Client()
    owner_client.force_login(owner.user)
    archived_edit = owner_client.get(reverse("transaction-edit", args=(financial_transaction.pk,)))

    assert TransactionCorrectionHistory.objects.visible_to(owner).count() == 1
    assert TransactionCorrectionHistory.objects.visible_to(outsider).count() == 0
    assert archived_edit.status_code == 404


@pytest.mark.django_db(transaction=True)
def test_failed_correction_leaves_no_history_entry():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    client = Client()
    client.force_login(owner.user)

    def raise_on_save(*args, **kwargs):
        raise DatabaseError("synthetic failure")

    url = reverse("transaction-edit", args=(financial_transaction.pk,))
    payload = {"transaction_date": "2026-01-05", "description": "Corrected synthetic groceries", "amount": "-1.00"}
    with patch.object(Transaction, "save", side_effect=raise_on_save):
        with pytest.raises(DatabaseError, match="synthetic failure"):
            client.post(url, payload)

    financial_transaction.refresh_from_db()
    assert financial_transaction.description == "Synthetic groceries"
    assert TransactionCorrectionHistory.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_failed_history_write_rolls_back_the_correction():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    client = Client()
    client.force_login(owner.user)

    def raise_on_history(*args, **kwargs):
        raise DatabaseError("synthetic history failure")

    url = reverse("transaction-edit", args=(financial_transaction.pk,))
    payload = {"transaction_date": "2026-01-05", "description": "Corrected synthetic groceries", "amount": "-1.00"}
    with patch.object(TransactionCorrectionHistory.objects, "bulk_create", side_effect=raise_on_history):
        with pytest.raises(DatabaseError, match="synthetic history failure"):
            client.post(url, payload)

    financial_transaction.refresh_from_db()
    assert financial_transaction.description == "Synthetic groceries"
    assert TransactionCorrectionHistory.objects.count() == 0



@pytest.mark.django_db
def test_transaction_list_totals_say_which_filters_they_use():
    # The totals ignore search, category and the other More filters (issue #330 review), so the
    # side column must not call them totals "for these filters".
    owner = make_person("owner")
    make_transaction(owner, description="Synthetic coffee")
    client = Client()
    client.force_login(owner.user)

    response = client.get(reverse("transaction-list"), {"q": "coffee", "category": "uncategorized"})

    content = response.content.decode()
    assert response.context["list_totals"] is not None
    assert "Totals for these filters" not in content
    assert "Cash flow totals" in content
    assert "Search, category and the other filters don't change them." in content


# -- #726: the edit page leads with the category control; the amount reads as dollars --


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("amount_minor", "shown"),
    [(-1200, "-$12.00"), (123450, "$1,234.50"), (-5, "-$0.05"), (0, "$0.00")],
)
def test_correction_amount_renders_as_formatted_dollars(amount_minor, shown):
    owner = make_person("owner")
    financial_transaction = make_transaction(owner, amount_minor=amount_minor)
    client = Client()
    client.force_login(owner.user)

    html = client.get(reverse("transaction-edit", args=(financial_transaction.pk,))).content.decode()

    assert f'value="{shown}"' in html


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("typed", "amount_minor"),
    [("$1,234.50", 123450), ("-$12", -1200), ("-1,234.50", -123450), ("$-0.05", -5)],
)
def test_correction_amount_accepts_commas_and_dollar_sign(typed, amount_minor):
    owner = make_person("owner")
    financial_transaction = make_transaction(owner, amount_minor=-1)
    client = Client()
    client.force_login(owner.user)

    response = client.post(
        reverse("transaction-edit", args=(financial_transaction.pk,)),
        {"transaction_date": "2026-01-02", "description": financial_transaction.description, "amount": typed},
    )

    assert response.status_code == 302
    financial_transaction.refresh_from_db()
    assert financial_transaction.amount_minor == amount_minor


@pytest.mark.django_db
def test_unchanged_formatted_amount_saves_no_correction():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner, amount_minor=-123450)
    client = Client()
    client.force_login(owner.user)
    url = reverse("transaction-edit", args=(financial_transaction.pk,))
    form = client.get(url).context["form"]
    shown = form["amount"].value()

    client.post(
        url,
        {"transaction_date": "2026-01-02", "description": financial_transaction.description, "amount": form.fields["amount"].prepare_value(shown)},
    )

    financial_transaction.refresh_from_db()
    assert financial_transaction.amount_minor == -123450
    assert not TransactionCorrectionHistory.objects.filter(transaction=financial_transaction).exists()


def _unnamed_forms(html):
    """Attributes of the main content's forms that take input but have no section name for the warning (#941).

    _form_field.html wraps every visible field in a form-field box, which is how a form with input is spotted.
    """
    main = html[html.index('<main id="main-content"'):html.index("</main>")]
    forms = re.findall(r"<form\b([^>]*)>(.*?)</form>", main, flags=re.DOTALL)
    assert forms
    return [
        attributes for attributes, body in forms
        if "form-field" in body and "data-unsaved-section=" not in attributes
    ]


@pytest.mark.django_db
def test_every_section_with_input_is_named_for_the_unsaved_changes_warning():
    owner = make_person("owner")
    purchase = make_transaction(owner)
    refund = make_transaction(owner, account=purchase.account, amount_minor=1234, fingerprint="c" * 64)
    client = Client()
    client.force_login(owner.user)
    edit = reverse("transaction-edit", args=(purchase.pk,))
    linking = reverse("transaction-edit", args=(refund.pk,)) + f"?original={purchase.pk}"

    whole, linked = client.get(edit).content.decode(), client.get(linking).content.decode()
    household = Household.objects.create(name="Synthetic Household")
    Membership.objects.create(person=owner, household=household)
    category = Category.objects.create(household=household, name="Synthetic Category")
    split_transaction(owner.user, purchase.pk, [
        {"category_id": category.pk, "amount_minor": -1000}, {"category_id": category.pk, "amount_minor": -234},
    ])
    split = client.get(edit).content.decode()

    assert "Link refund" in linked and "Save part category" in split
    for html in (whole, linked, split):
        assert 'id="unsaved-sections"' in html
        assert _unnamed_forms(html) == []


@pytest.mark.django_db
def test_a_selected_refund_purchase_and_a_refused_search_are_marked_as_unsaved():
    owner = make_person("owner")
    purchase = make_transaction(owner)
    refund = make_transaction(owner, account=purchase.account, amount_minor=1234, fingerprint="c" * 64)
    client = Client()
    client.force_login(owner.user)
    url = reverse("transaction-edit", args=(refund.pk,))
    chosen = 'data-unsaved="Selected purchase"'
    refused = 'data-unsaved-section="Link a refund" data-unsaved>'

    plain, ran = (client.get(url + query).content.decode() for query in ("", "?refund_search=Synthetic"))
    assert not [page for page in (plain, ran) if chosen in page or refused in page]
    assert chosen in client.get(f"{url}?original={purchase.pk}").content.decode()
    assert refused in client.get(url + "?refund_search=&refund_amount=wrong").content.decode()


@pytest.mark.django_db
def test_a_refused_correction_comes_back_marked_as_unsaved():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    client = Client()
    client.force_login(owner.user)
    url = reverse("transaction-edit", args=(financial_transaction.pk,))
    mark = 'data-unsaved-section="Correction" data-unsaved>'

    assert mark not in client.get(url).content.decode()
    refused = client.post(url, {"transaction_date": "", "description": "Synthetic typed text", "amount": "-12.34"})
    assert mark in refused.content.decode()


@pytest.mark.django_db
def test_category_control_comes_before_the_correction_form():
    owner = make_person("owner")
    financial_transaction = make_transaction(owner)
    client = Client()
    client.force_login(owner.user)

    html = client.get(reverse("transaction-edit", args=(financial_transaction.pk,))).content.decode()

    categorize = html.index("Save category")
    correction = html.index("Save correction")
    assert categorize < correction
