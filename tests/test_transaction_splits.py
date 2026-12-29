from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.db import transaction as database_transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from finance import category_services, refund_links, splits
from finance.category_services import assign_category, ensure_household_categories
from finance.ledger_counting import income_and_spending_totals
from finance.refund_links import link_refund, SPLIT_PART_REQUIRED
from finance.splits import (
    SPLIT_AMOUNT_ERROR,
    SPLIT_COUNT_ERROR,
    SPLIT_REFUND_ERROR,
    SPLIT_SIGN_ERROR,
    SPLIT_SUM_ERROR,
    assign_split_part_category,
    split_transaction,
    SPLIT_TRANSFER_ERROR,
    unsplit_transaction,
)
from finance.transfer_pairing import refresh_transfer_pairs
from finance.models import (
    Account,
    Household,
    ImportBatch,
    Membership,
    Person,
    RefundLink,
    Transaction,
    TransactionCorrectionHistory,
    TransferPair,
)
from tests.lock_races import race_two_transactions


PASSWORD = "Synthetic-passphrase-42!"


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_household(*people, name="Synthetic Household"):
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
    share_mode=None,
):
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


def make_transaction(
    owner,
    account,
    *,
    transaction_date=date(2026, 1, 2),
    amount_minor=-10000,
    description="Synthetic warehouse",
    fingerprint=None,
    kind=Transaction.Kind.CASH_FLOW,
):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="b" * 64,
        date_range_start=date(2026, 1, 1),
        date_range_end=date(2026, 1, 31),
    )
    digest = fingerprint or (f"{account.pk}-{amount_minor}-{transaction_date}-{description}".encode().hex().ljust(64, "a")[:64])
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        currency="USD",
        description=description,
        kind=kind,
        source_row_number=1,
        fingerprint=digest,
        original_fields={"Description": description},
    )


@pytest.mark.django_db
def test_split_moves_spending_between_categories_without_changing_cash_flow():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    household_cat = household.categories.get(name="Housing")
    account = make_account(owner)
    txn = make_transaction(owner, account, amount_minor=-10000)
    assign_category(owner, txn.pk, groceries.pk)
    before = income_and_spending_totals(owner, by_category=True)

    split_transaction(
        owner,
        txn.pk,
        (
            {"category_id": groceries.pk, "amount_minor": -6000},
            {"category_id": household_cat.pk, "amount_minor": -4000},
        ),
    )

    after = income_and_spending_totals(owner, by_category=True)
    txn.refresh_from_db()
    assert after.income_minor == before.income_minor
    assert after.spending_minor == before.spending_minor
    assert after.net_minor == before.net_minor
    assert after.spending_by_category_id[groceries.pk] == before.spending_by_category_id[groceries.pk] - 4000
    assert after.spending_by_category_id[household_cat.pk] == 4000
    assert txn.category_id is None
    assert txn.category_source == Transaction.CategorySource.SPLIT
    history = TransactionCorrectionHistory.objects.filter(transaction=txn, field_name="category").latest("pk")
    assert history.new_description == "Split: Groceries $60.00, Housing $40.00"


@pytest.mark.django_db
def test_split_refusals():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    checking = make_account(owner, name="Synthetic Checking")
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    purchase = make_transaction(owner, checking, amount_minor=-5000, description="Synthetic store")
    refund = make_transaction(owner, checking, amount_minor=1500, description="Synthetic refund")
    outflow = make_transaction(owner, checking, amount_minor=-3100, description="Synthetic transfer out")
    make_transaction(owner, savings, amount_minor=3100, description="Synthetic transfer in")
    refresh_transfer_pairs(owner)
    link_refund(owner, refund.pk, purchase.pk)

    with pytest.raises(ValidationError, match=SPLIT_TRANSFER_ERROR):
        split_transaction(
            owner,
            outflow.pk,
            (
                {"category_id": groceries.pk, "amount_minor": -2000},
                {"category_id": housing.pk, "amount_minor": -1100},
            ),
        )
    with pytest.raises(ValidationError, match=SPLIT_REFUND_ERROR):
        split_transaction(
            owner,
            refund.pk,
            (
                {"category_id": groceries.pk, "amount_minor": 500},
                {"category_id": housing.pk, "amount_minor": 1000},
            ),
        )
    with pytest.raises(ValidationError, match=SPLIT_SUM_ERROR):
        split_transaction(
            owner,
            purchase.pk,
            (
                {"category_id": groceries.pk, "amount_minor": -2000},
                {"category_id": housing.pk, "amount_minor": -2000},
            ),
        )
    with pytest.raises(ValidationError, match=SPLIT_SIGN_ERROR):
        split_transaction(
            owner,
            purchase.pk,
            (
                {"category_id": groceries.pk, "amount_minor": -6000},
                {"category_id": housing.pk, "amount_minor": 1000},
            ),
        )
    with pytest.raises(ValidationError, match=SPLIT_COUNT_ERROR):
        split_transaction(owner, purchase.pk, ({"category_id": groceries.pk, "amount_minor": -5000},))
    with pytest.raises(ValidationError, match=SPLIT_PART_REQUIRED):
        split_transaction(
            owner,
            purchase.pk,
            (
                {"category_id": groceries.pk, "amount_minor": -3000},
                {"category_id": housing.pk, "amount_minor": -2000},
            ),
        )


@pytest.mark.django_db
def test_split_skips_transfer_pairing_and_hides_from_outsiders():
    owner = make_person("owner")
    outsider = make_person("outsider")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    checking = make_account(owner, name="Synthetic Checking")
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    outflow = make_transaction(owner, checking, amount_minor=-3100, description="Synthetic transfer out")
    make_transaction(owner, savings, amount_minor=3100, description="Synthetic transfer in")
    split_transaction(
        owner,
        outflow.pk,
        (
            {"category_id": groceries.pk, "amount_minor": -2000},
            {"category_id": housing.pk, "amount_minor": -1100},
        ),
    )
    refresh_transfer_pairs(owner)
    assert not TransferPair.objects.filter(leg_a=outflow).exists()
    assert not TransferPair.objects.filter(leg_b=outflow).exists()
    with pytest.raises(PermissionDenied):
        split_transaction(
            outsider,
            outflow.pk,
            (
                {"category_id": groceries.pk, "amount_minor": -2000},
                {"category_id": housing.pk, "amount_minor": -1100},
            ),
        )


@pytest.mark.django_db
def test_split_and_unsplit_pages_and_amount_edit_refusal():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    account = make_account(owner)
    txn = make_transaction(owner, account, amount_minor=-10000)
    client = Client()
    client.force_login(owner.user)

    edit = client.get(reverse("transaction-edit", args=(txn.pk,)))
    assert edit.status_code == 200
    assert b"Split" in edit.content

    response = client.post(
        reverse("transaction-split", args=(txn.pk,)),
        {
            "part_count": "2",
            "part_0_category": str(groceries.pk),
            "part_0_amount": "-60.00",
            "part_1_category": str(housing.pk),
            "part_1_amount": "-40.00",
        },
    )
    assert response.status_code == 302
    txn.refresh_from_db()
    assert txn.category_source == Transaction.CategorySource.SPLIT

    listed = client.get(reverse("transaction-list"))
    assert b"Split (2)" in listed.content
    assert b"Groceries" in listed.content
    assert b"Housing" in listed.content

    amount_response = client.post(
        reverse("transaction-edit", args=(txn.pk,)),
        {
            "transaction_date": "2026-01-02",
            "description": "Synthetic warehouse",
            "amount": "-50.00",
        },
    )
    assert amount_response.status_code == 200
    assert SPLIT_AMOUNT_ERROR.encode() in amount_response.content
    txn.refresh_from_db()
    assert txn.amount_minor == -10000

    unsplit = client.post(
        reverse("transaction-unsplit", args=(txn.pk,)),
        {"category": str(groceries.pk)},
    )
    assert unsplit.status_code == 302
    txn.refresh_from_db()
    assert txn.category_id == groceries.pk
    assert txn.splits.count() == 0


@pytest.mark.django_db
def test_rules_and_ai_skip_split_transactions():
    from finance.category_suggestion_services import eligible_uncategorized
    from finance.rule_services import apply_rule, preview_rule, save_category_rule

    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    dining = household.categories.get(name="Dining")
    account = make_account(owner)
    split_txn = make_transaction(owner, account, amount_minor=-10000, description="SYNTHETIC KROGER")
    open_txn = make_transaction(
        owner,
        account,
        amount_minor=-1200,
        description="SYNTHETIC KROGER extra",
        fingerprint="c" * 64,
    )
    split_transaction(
        owner,
        split_txn.pk,
        (
            {"category_id": groceries.pk, "amount_minor": -6000},
            {"category_id": housing.pk, "amount_minor": -4000},
        ),
    )
    rule = save_category_rule(
        owner,
        owner_kind="personal",
        description_contains="kroger",
        account_id=None,
        min_amount_minor=None,
        max_amount_minor=None,
        category_id=dining.pk,
        priority=1,
    )
    _, matches = preview_rule(owner, rule.pk)
    assert {item.pk for item in matches} == {open_txn.pk}
    apply_rule(owner, rule.pk)
    split_txn.refresh_from_db()
    open_txn.refresh_from_db()
    assert split_txn.category_source == Transaction.CategorySource.SPLIT
    assert open_txn.category_id == dining.pk
    assert list(eligible_uncategorized(owner).values_list("pk", flat=True)) == []


@pytest.mark.django_db
def test_export_includes_split_parts_and_refund_part_links():
    from finance.export import collect_export_tables

    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-8000)
    refund = make_transaction(owner, account, amount_minor=2000, description="Synthetic refund")
    split_transaction(
        owner,
        purchase.pk,
        (
            {"category_id": groceries.pk, "amount_minor": -5000},
            {"category_id": housing.pk, "amount_minor": -3000},
        ),
    )
    part = purchase.splits.get(category=housing)
    link_refund(owner, refund.pk, purchase.pk, original_part_id=part.pk)
    tables = collect_export_tables(owner)
    split_rows = {row["id"]: row for row in tables["transaction_splits"]}
    assert len(split_rows) == 2
    assert {row["amount_minor"] for row in split_rows.values()} == {-5000, -3000}
    refund_row = next(row for row in tables["transactions"] if row["id"] == refund.pk)
    assert refund_row["refund_original_id"] == purchase.pk
    assert refund_row["refund_original_part_id"] == part.pk


@pytest.mark.django_db
def test_deleting_account_removes_splits_and_repairs_refund_links():
    from finance.lifecycle_services import delete_account
    from finance.models import TransactionSplit

    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    doomed = make_account(owner, name="Synthetic Doomed")
    kept = make_account(owner, name="Synthetic Kept")
    purchase = make_transaction(owner, doomed, amount_minor=-8000)
    refund = make_transaction(owner, kept, amount_minor=2000, description="Synthetic refund")
    split_transaction(
        owner,
        purchase.pk,
        (
            {"category_id": groceries.pk, "amount_minor": -5000},
            {"category_id": housing.pk, "amount_minor": -3000},
        ),
    )
    part = purchase.splits.get(category=groceries)
    link_refund(owner, refund.pk, purchase.pk, original_part_id=part.pk)
    delete_account(owner, doomed.pk)
    assert not TransactionSplit.objects.exists()
    assert not RefundLink.objects.exists()
    refund.refresh_from_db()
    assert refund.category_id == groceries.pk


@pytest.mark.django_db
def test_split_hides_other_member_private_refund_and_assigns_largest_part():
    from finance.forms import SplitTransactionForm

    member_a = make_person("member_a")
    member_b = make_person("member_b")
    household = make_household(member_a, member_b)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    shared = make_account(
        member_a,
        name="Synthetic Shared Checking",
        scope=Account.Scope.HOUSEHOLD,
        household=household,
    )
    private_a = make_account(member_a, name="Synthetic A Private")
    purchase = make_transaction(
        member_a,
        shared,
        amount_minor=-9000,
        description="Synthetic shared warehouse",
    )
    refund = make_transaction(
        member_a,
        private_a,
        transaction_date=date(2026, 3, 17),
        amount_minor=1234,
        description="Synthetic A private refund XYZ",
    )
    assign_category(member_a, purchase.pk, groceries.pk)
    link_refund(member_a, refund.pk, purchase.pk)

    form = SplitTransactionForm(principal=member_b, transaction=purchase)
    assert form.refund_fields == []
    form_text = " ".join(str(field.label) for field in form.fields.values())
    assert "Synthetic A private refund XYZ" not in form_text
    assert "2026-03-17" not in form_text
    assert "12.34" not in form_text

    client = Client()
    client.force_login(member_b.user)
    page = client.get(reverse("transaction-edit", args=(purchase.pk,)))
    assert page.status_code == 200
    body = page.content.decode()
    assert "Synthetic A private refund XYZ" not in body
    assert "2026-03-17" not in body
    assert "12.34" not in body

    response = client.post(
        reverse("transaction-split", args=(purchase.pk,)),
        {
            "part_count": "2",
            "part_0_category": str(groceries.pk),
            "part_0_amount": "-60.00",
            "part_1_category": str(housing.pk),
            "part_1_amount": "-30.00",
        },
    )
    assert response.status_code == 302
    assert "Synthetic A private refund XYZ" not in response.content.decode()
    purchase.refresh_from_db()
    refund.refresh_from_db()
    link = RefundLink.objects.get(refund=refund)
    assert purchase.category_source == Transaction.CategorySource.SPLIT
    assert refund.category_id == groceries.pk
    assert link.original_part.category_id == groceries.pk


@pytest.mark.django_db
def test_splitting_suggested_transfer_leg_drops_pair_and_allows_rematch():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    checking = make_account(owner, name="Synthetic Checking")
    savings = make_account(owner, name="Synthetic Savings", account_type=Account.Type.SAVINGS)
    extra = make_account(owner, name="Synthetic Extra", account_type=Account.Type.SAVINGS)
    outflow_a = make_transaction(owner, checking, amount_minor=-4000, description="Synthetic moved out a")
    inflow = make_transaction(owner, savings, amount_minor=4000, description="Synthetic transfer in")
    outflow_b = make_transaction(owner, extra, amount_minor=-4000, description="Synthetic moved out b")
    refresh_transfer_pairs(owner)
    pair = TransferPair.objects.get(status=TransferPair.Status.SUGGESTED)
    occupied = {pair.leg_a_id, pair.leg_b_id}
    split_leg = outflow_a if outflow_a.pk in occupied else outflow_b
    leftover = outflow_b if split_leg.pk == outflow_a.pk else outflow_a

    split_transaction(
        owner,
        split_leg.pk,
        (
            {"category_id": groceries.pk, "amount_minor": -2500},
            {"category_id": housing.pk, "amount_minor": -1500},
        ),
    )

    pair.refresh_from_db()
    assert pair.status == TransferPair.Status.UNDONE
    rematch = TransferPair.objects.exclude(pk=pair.pk).get()
    rematch_ids = {rematch.leg_a_id, rematch.leg_b_id}
    assert rematch.status in (TransferPair.Status.SUGGESTED, TransferPair.Status.AUTO_MARKED)
    assert rematch_ids == {inflow.pk, leftover.pk}


@pytest.mark.django_db
def test_link_refund_page_requires_a_part_of_the_split_purchase():
    from finance.refund_links import SPLIT_PART_MISMATCH

    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-9000, description="Synthetic split purchase")
    other = make_transaction(owner, account, amount_minor=-4000, description="Synthetic other purchase")
    refund = make_transaction(owner, account, amount_minor=1000, description="Synthetic refund")
    parts = ({"category_id": groceries.pk, "amount_minor": -4000}, {"category_id": housing.pk, "amount_minor": -5000})
    split_transaction(owner, purchase.pk, parts)
    split_transaction(
        owner,
        other.pk,
        ({"category_id": groceries.pk, "amount_minor": -1000}, {"category_id": housing.pk, "amount_minor": -3000}),
    )
    client = Client()
    client.force_login(owner.user)
    url = reverse("transaction-link-refund", args=(refund.pk,))

    # The page checks the part before the service does; the service refuses on its own too.
    with pytest.raises(ValidationError, match=SPLIT_PART_REQUIRED):
        link_refund(owner, refund.pk, purchase.pk)
    missing = client.post(url, {"original": str(purchase.pk)})
    assert missing.status_code == 200
    assert SPLIT_PART_REQUIRED.encode() in missing.content
    wrong = client.post(url, {"original": str(purchase.pk), "original_part": str(other.splits.first().pk)})
    assert wrong.status_code == 200
    assert SPLIT_PART_MISMATCH.encode() in wrong.content
    assert not RefundLink.objects.filter(refund=refund).exists()

    housing_part = purchase.splits.get(category=housing)
    linked = client.post(url, {"original": str(purchase.pk), "original_part": str(housing_part.pk)})
    assert linked.status_code == 302
    refund.refresh_from_db()
    assert refund.category_id == housing.pk
    assert RefundLink.objects.get(refund=refund).original_part_id == housing_part.pk


@pytest.mark.django_db
def test_split_page_assigns_a_visible_refund_to_the_chosen_part():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-8000, description="Synthetic purchase")
    refund = make_transaction(owner, account, amount_minor=2000, description="Synthetic refund")
    assign_category(owner, purchase.pk, groceries.pk)
    link_refund(owner, refund.pk, purchase.pk)
    client = Client()
    client.force_login(owner.user)

    edit = client.get(reverse("transaction-edit", args=(purchase.pk,)))
    assert f'name="refund_{refund.pk}_part"'.encode() in edit.content

    response = client.post(
        reverse("transaction-split", args=(purchase.pk,)),
        {
            "part_count": "2",
            "part_0_category": str(groceries.pk),
            "part_0_amount": "-50.00",
            "part_1_category": str(housing.pk),
            "part_1_amount": "-30.00",
            f"refund_{refund.pk}_part": "1",
        },
    )
    assert response.status_code == 302
    refund.refresh_from_db()
    assert refund.category_id == housing.pk
    link = RefundLink.objects.get(refund=refund)
    assert link.original_part.category_id == housing.pk
    totals = income_and_spending_totals(owner, by_category=True)
    assert totals.spending_by_category_id[groceries.pk] == 5000
    assert totals.spending_by_category_id[housing.pk] == 1000

    unsplit = client.post(reverse("transaction-unsplit", args=(purchase.pk,)), {"category": str(groceries.pk)})
    assert unsplit.status_code == 302
    purchase.refresh_from_db()
    refund.refresh_from_db()
    link.refresh_from_db()
    assert purchase.category_id == groceries.pk
    assert purchase.category_source == Transaction.CategorySource.MANUAL
    assert purchase.splits.count() == 0
    assert refund.category_id == groceries.pk
    assert link.original_part_id is None


@pytest.mark.django_db
def test_part_category_page_recategorizes_one_part_and_its_refund():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    dining = household.categories.get(name="Dining")
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-9000)
    refund = make_transaction(owner, account, amount_minor=1000, description="Synthetic refund")
    split_transaction(
        owner,
        purchase.pk,
        ({"category_id": groceries.pk, "amount_minor": -4000}, {"category_id": housing.pk, "amount_minor": -5000}),
    )
    groceries_part = purchase.splits.get(category=groceries)
    link_refund(owner, refund.pk, purchase.pk, original_part_id=groceries_part.pk)
    client = Client()
    client.force_login(owner.user)

    field = f"part{groceries_part.pk}-category"
    edit = client.get(reverse("transaction-edit", args=(purchase.pk,)))
    assert f'name="{field}"'.encode() in edit.content
    response = client.post(
        reverse("transaction-split-part-category", args=(purchase.pk, groceries_part.pk)),
        {field: str(dining.pk)},
    )

    assert response.status_code == 302
    groceries_part.refresh_from_db()
    refund.refresh_from_db()
    assert groceries_part.category_id == dining.pk
    assert refund.category_id == dining.pk
    totals = income_and_spending_totals(owner, by_category=True)
    assert totals.spending_by_category_id[dining.pk] == 3000
    assert totals.spending_by_category_id[housing.pk] == 5000



def _split_race_case():
    owner = make_person("owner")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    dining = household.categories.get(name="Dining")
    purchase = make_transaction(owner, make_account(owner), amount_minor=-5000)
    parts = (
        {"category_id": groceries.pk, "amount_minor": -3000},
        {"category_id": housing.pk, "amount_minor": -2000},
    )
    return owner, purchase, parts, dining


@pytest.mark.django_db
def test_category_save_that_waited_on_a_split_is_refused_and_writes_nothing(monkeypatch):
    # #956: the split lands between the save's first read and its locked re-read.
    # One connection here, so the refused save's rollback also takes back the
    # split; the PostgreSQL test below checks that a committed split survives.
    owner, purchase, parts, dining = _split_race_case()
    source_before = purchase.category_source
    real_lock = category_services.lock_actor_household

    def split_before_lock(person):
        monkeypatch.setattr(category_services, "lock_actor_household", real_lock)
        split_transaction(owner, purchase.pk, parts)
        return real_lock(person)

    monkeypatch.setattr(category_services, "lock_actor_household", split_before_lock)

    with pytest.raises(ValidationError, match="Unsplit to assign a single category."):
        assign_category(owner, purchase.pk, dining.pk)

    purchase.refresh_from_db()
    assert purchase.category_id is None
    assert purchase.category_source == source_before
    assert not TransactionCorrectionHistory.objects.filter(transaction=purchase).exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_category_save_waiting_on_a_committed_split_is_refused_and_keeps_it():
    # #956: the split holds the household lock and commits while the save waits for it.
    if connection.vendor != "postgresql":
        pytest.skip("two committed transactions racing for the household lock require PostgreSQL")
    owner, purchase, parts, dining = _split_race_case()

    errors = race_two_transactions(
        lambda: split_transaction(owner, purchase.pk, parts),
        lambda: assign_category(owner, purchase.pk, dining.pk),
        splits,
        "lock_actor_household",
    )

    assert errors["first"] is None
    assert isinstance(errors["competing"], ValidationError)
    assert errors["competing"].messages == ["Unsplit to assign a single category."]
    purchase.refresh_from_db()
    assert purchase.category_source == Transaction.CategorySource.SPLIT
    assert purchase.category_id is None
    assert sorted(purchase.splits.values_list("amount_minor", flat=True)) == [-3000, -2000]
    assert not TransactionCorrectionHistory.objects.filter(transaction=purchase, new_description="Dining").exists()


def _split_case_for_unsplit():
    owner, purchase, parts, dining = _split_race_case()
    split_transaction(owner, purchase.pk, parts)
    housing_id = parts[1]["category_id"]
    return owner, purchase, dining, housing_id


@pytest.mark.django_db
def test_unsplit_that_waited_on_another_unsplit_is_refused(monkeypatch):
    # #956 audit: unsplit checks the split before its locks, as assign_category did.
    owner, purchase, dining, housing_id = _split_case_for_unsplit()
    real_lock = splits.lock_actor_household

    def unsplit_before_lock(person):
        monkeypatch.setattr(splits, "lock_actor_household", real_lock)
        unsplit_transaction(owner, purchase.pk, dining.pk)
        return real_lock(person)

    monkeypatch.setattr(splits, "lock_actor_household", unsplit_before_lock)

    with pytest.raises(PermissionDenied):
        unsplit_transaction(owner, purchase.pk, housing_id)


@pytest.mark.django_db(transaction=True)
def test_postgres_unsplit_waiting_on_a_committed_unsplit_is_refused_and_keeps_its_category():
    if connection.vendor != "postgresql":
        pytest.skip("two committed transactions racing for the household lock require PostgreSQL")
    owner, purchase, dining, housing_id = _split_case_for_unsplit()

    errors = race_two_transactions(
        lambda: unsplit_transaction(owner, purchase.pk, dining.pk),
        lambda: unsplit_transaction(owner, purchase.pk, housing_id),
        splits,
        "lock_actor_household",
    )

    assert errors["first"] is None
    assert isinstance(errors["competing"], PermissionDenied)
    purchase.refresh_from_db()
    assert purchase.category_source == Transaction.CategorySource.MANUAL
    assert purchase.category_id == dining.pk
    assert not TransactionCorrectionHistory.objects.filter(transaction=purchase, new_description="Housing").exists()


def _part_edit_case():
    owner, purchase, parts, dining = _split_race_case()
    split_transaction(owner, purchase.pk, parts)
    part = purchase.splits.order_by("position").first()
    return owner, purchase, part, dining


def _unsplit(owner, purchase, dining):
    unsplit_transaction(owner, purchase.pk, None)


def _unsplit_and_split_again(owner, purchase, dining):
    unsplit_transaction(owner, purchase.pk, None)
    _split_anew(owner, purchase, dining)


def _split_anew(owner, purchase, dining):
    housing = dining.household.categories.get(name="Housing")
    split_transaction(owner, purchase.pk, (
        {"category_id": housing.pk, "amount_minor": -1000}, {"category_id": housing.pk, "amount_minor": -4000},
    ))


PART_GOES = pytest.mark.parametrize("part_goes", [_unsplit, _unsplit_and_split_again, _split_anew],
                                    ids=["unsplit", "unsplit and split again", "split anew"])


@pytest.mark.django_db
@PART_GOES
def test_a_part_edit_that_waited_until_its_part_was_gone_is_refused(monkeypatch, part_goes):
    # #979: the part goes between the edit's first read and its locks.
    owner, purchase, part, dining = _part_edit_case()
    real_lock = splits.lock_actor_household

    def part_goes_before_lock(person):
        monkeypatch.setattr(splits, "lock_actor_household", real_lock)
        part_goes(owner, purchase, dining)
        return real_lock(person)

    monkeypatch.setattr(splits, "lock_actor_household", part_goes_before_lock)

    with pytest.raises(PermissionDenied):
        assign_split_part_category(owner, part.pk, dining.pk)


@pytest.mark.django_db(transaction=True)
@PART_GOES
def test_postgres_part_edit_waiting_until_its_part_was_gone_answers_as_for_a_part_that_is_gone(part_goes):
    if connection.vendor != "postgresql":
        pytest.skip("two committed transactions racing for the household lock require PostgreSQL")
    owner, purchase, part, dining = _part_edit_case()
    ben = make_person("ben")
    Membership.objects.create(person=ben, household=dining.household)
    Account.objects.filter(pk=purchase.account_id).update(
        scope=Account.Scope.HOUSEHOLD, household=dining.household, share_mode=Account.ShareMode.CO_OWNED)
    client = Client()
    client.force_login(owner.user)
    answers = []

    def edit_part():
        answers.append(client.post(
            reverse("transaction-split-part-category", args=(purchase.pk, part.pk)),
            {f"part{part.pk}-category": str(dining.pk)},
        ))

    def in_one_transaction():
        with database_transaction.atomic():
            part_goes(ben, purchase, dining)

    errors = race_two_transactions(in_one_transaction, edit_part, splits, "lock_actor_household")
    after = list(purchase.splits.values_list("category__name", "amount_minor"))
    edit_part()

    assert errors == {"first": None, "competing": None}
    assert [answer.status_code for answer in answers] == [404, 404]
    assert answers[0].content == answers[1].content
    assert list(purchase.splits.values_list("category__name", "amount_minor")) == after
    assert "Dining" not in [name for name, _amount in after]
    assert not TransactionCorrectionHistory.objects.filter(
        transaction=purchase, new_description__contains="Dining").exists()


# #982: a refund linked while a split writer waits on the household lock.
def _shared_purchase_and_refund(*, split):
    member_a = make_person("member_a")
    member_b = make_person("member_b")
    household = make_household(member_a, member_b)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    dining = household.categories.get(name="Dining")
    account = make_account(member_a, scope=Account.Scope.HOUSEHOLD, household=household)
    purchase = make_transaction(member_a, account, amount_minor=-9000)
    refund = make_transaction(member_b, account, amount_minor=1000, description="Synthetic refund")
    parts = (
        {"category_id": groceries.pk, "amount_minor": -4000},
        {"category_id": housing.pk, "amount_minor": -5000},
    )
    if split:
        split_transaction(member_a, purchase.pk, parts)
    return member_a, member_b, purchase, refund, parts, groceries, dining


def _link_while_waiting(monkeypatch, link):
    """Run `link` just before the split writer takes the household lock, as if it committed while it waited."""
    real_lock = splits.lock_actor_household

    def link_before_lock(person):
        monkeypatch.setattr(splits, "lock_actor_household", real_lock)
        link()
        return real_lock(person)

    monkeypatch.setattr(splits, "lock_actor_household", link_before_lock)


@pytest.mark.django_db
def test_unsplit_includes_a_refund_linked_while_it_waited(monkeypatch):
    member_a, member_b, purchase, refund, _, groceries, dining = _shared_purchase_and_refund(split=True)
    groceries_part = purchase.splits.get(category=groceries)
    _link_while_waiting(
        monkeypatch, lambda: link_refund(member_b, refund.pk, purchase.pk, original_part_id=groceries_part.pk)
    )

    unsplit_transaction(member_a, purchase.pk, dining.pk)

    purchase.refresh_from_db()
    refund.refresh_from_db()
    assert purchase.category_id == dining.pk
    assert refund.category_id == dining.pk
    assert refund.category_source == Transaction.CategorySource.INHERITED
    assert RefundLink.objects.get(refund=refund).original_part_id is None


@pytest.mark.django_db
def test_split_refuses_when_a_refund_was_linked_while_it_waited(monkeypatch):
    member_a, member_b, purchase, refund, parts, _, _ = _shared_purchase_and_refund(split=False)
    _link_while_waiting(monkeypatch, lambda: link_refund(member_b, refund.pk, purchase.pk))

    with pytest.raises(ValidationError) as refused:
        split_transaction(member_a, purchase.pk, parts)

    assert refused.value.messages == [SPLIT_PART_REQUIRED]


@pytest.mark.django_db
def test_split_gives_a_part_to_a_refund_linked_while_it_waited(monkeypatch):
    member_a, member_b, purchase, refund, parts, groceries, _ = _shared_purchase_and_refund(split=False)
    _link_while_waiting(monkeypatch, lambda: link_refund(member_b, refund.pk, purchase.pk))

    split_transaction(member_a, purchase.pk, parts, refund_assignments={refund.pk: 0})

    link = RefundLink.objects.get(refund=refund)
    assert link.original_part is not None
    assert link.original_part.category_id == groceries.pk
    refund.refresh_from_db()
    assert refund.category_id == groceries.pk


@pytest.mark.django_db
def test_part_recategorize_includes_a_refund_linked_to_it_while_it_waited(monkeypatch):
    member_a, member_b, purchase, refund, _, groceries, dining = _shared_purchase_and_refund(split=True)
    groceries_part = purchase.splits.get(category=groceries)
    _link_while_waiting(
        monkeypatch, lambda: link_refund(member_b, refund.pk, purchase.pk, original_part_id=groceries_part.pk)
    )

    splits.assign_split_part_category(member_a, groceries_part.pk, dining.pk)

    refund.refresh_from_db()
    assert refund.category_id == dining.pk
    assert refund.category_source == Transaction.CategorySource.INHERITED


@pytest.mark.django_db(transaction=True)
def test_postgres_unsplit_waiting_on_a_committed_link_moves_the_refund_too():
    if connection.vendor != "postgresql":
        pytest.skip("two committed transactions racing for the household lock require PostgreSQL")
    member_a, member_b, purchase, refund, _, groceries, dining = _shared_purchase_and_refund(split=True)
    groceries_part = purchase.splits.get(category=groceries)

    errors = race_two_transactions(
        lambda: link_refund(member_b, refund.pk, purchase.pk, original_part_id=groceries_part.pk),
        lambda: unsplit_transaction(member_a, purchase.pk, dining.pk),
        refund_links,
        "lock_accounts_and_transactions",
    )

    assert errors == {"first": None, "competing": None}
    purchase.refresh_from_db()
    refund.refresh_from_db()
    assert purchase.category_id == dining.pk
    assert purchase.category_source == Transaction.CategorySource.MANUAL
    assert refund.category_id == dining.pk
    assert refund.category_source == Transaction.CategorySource.INHERITED
    assert RefundLink.objects.get(refund=refund).original_part_id is None


@pytest.mark.django_db(transaction=True)
def test_postgres_split_waiting_on_a_committed_link_is_refused():
    if connection.vendor != "postgresql":
        pytest.skip("two committed transactions racing for the household lock require PostgreSQL")
    member_a, member_b, purchase, refund, parts, _, _ = _shared_purchase_and_refund(split=False)

    errors = race_two_transactions(
        lambda: link_refund(member_b, refund.pk, purchase.pk),
        lambda: split_transaction(member_a, purchase.pk, parts),
        refund_links,
        "lock_accounts_and_transactions",
    )

    assert errors["first"] is None
    assert isinstance(errors["competing"], ValidationError)
    assert errors["competing"].messages == [SPLIT_PART_REQUIRED]
    purchase.refresh_from_db()
    assert purchase.category_source != Transaction.CategorySource.SPLIT
    assert RefundLink.objects.get(refund=refund).original_part_id is None


@pytest.mark.django_db(transaction=True)
def test_postgres_unsplit_without_a_household_waiting_on_a_committed_link_moves_the_refund_too():
    # Without a household, lock_actor_household locks nothing; the purchase's
    # account lock, which link_refund also takes, orders the two writers.
    if connection.vendor != "postgresql":
        pytest.skip("two committed transactions racing for the account lock require PostgreSQL")
    owner = make_person("solo")
    household = make_household(owner)
    groceries = household.categories.get(name="Groceries")
    housing = household.categories.get(name="Housing")
    account = make_account(owner)
    purchase = make_transaction(owner, account, amount_minor=-9000)
    refund = make_transaction(owner, account, amount_minor=1000, description="Synthetic refund")
    split_transaction(
        owner,
        purchase.pk,
        ({"category_id": groceries.pk, "amount_minor": -4000}, {"category_id": housing.pk, "amount_minor": -5000}),
    )
    groceries_part = purchase.splits.get(category=groceries)
    Membership.objects.filter(person=owner).update(ended_at=timezone.now())

    errors = race_two_transactions(
        lambda: link_refund(owner, refund.pk, purchase.pk, original_part_id=groceries_part.pk),
        lambda: unsplit_transaction(owner, purchase.pk, None),
        refund_links,
        "lock_accounts_and_transactions",
    )

    assert errors == {"first": None, "competing": None}
    purchase.refresh_from_db()
    refund.refresh_from_db()
    assert purchase.category_source == Transaction.CategorySource.MANUAL
    assert RefundLink.objects.get(refund=refund).original_part_id is None
    assert refund.category_id is None
    assert refund.category_source == Transaction.CategorySource.INHERITED


def _split_page():
    owner = make_person("owner")
    household = make_household(owner)
    txn = make_transaction(owner, make_account(owner), amount_minor=-10000)
    client = Client()
    client.force_login(owner.user)
    return owner, household, txn, client


@pytest.mark.django_db
def test_split_form_reads_the_number_of_parts_before_it_builds_its_fields():
    from finance.forms import SplitTransactionForm

    owner, _household, txn, _client = _split_page()

    def bound(part_count):
        return SplitTransactionForm({"part_count": part_count}, principal=owner, transaction=txn)

    largest = bound("20")
    assert largest.part_indexes == list(range(20))
    assert "part_count" not in largest.errors

    refused = bound("500")
    assert len(refused.fields) <= len(largest.fields)
    assert refused.errors["part_count"] == ["Ensure this value is less than or equal to 20."]


@pytest.mark.django_db
@pytest.mark.parametrize("part_count", ["9" * 30, "9" * 5000, "21", "1", "0", "-3", "two", ""])
def test_split_page_answers_a_refused_number_of_parts_with_the_form(part_count):
    _owner, _household, txn, client = _split_page()

    response = client.post(reverse("transaction-split", args=(txn.pk,)), {"part_count": part_count})

    assert response.status_code == 200
    form = response.context["split_form"]
    assert "part_count" in form.errors
    assert form.part_indexes == [0, 1]
    txn.refresh_from_db()
    assert txn.category_source != Transaction.CategorySource.SPLIT


@pytest.mark.django_db
def test_refused_number_of_parts_keeps_the_fields_of_the_saved_split():
    owner, household, txn, client = _split_page()
    groceries = household.categories.get(name="Groceries")
    split_transaction(
        owner,
        txn.pk,
        [{"category_id": groceries.pk, "amount_minor": amount} for amount in (-5000, -3000, -2000)],
    )

    response = client.post(reverse("transaction-split", args=(txn.pk,)), {"part_count": "21"})

    assert response.status_code == 200
    assert response.context["split_form"].part_indexes == [0, 1, 2]
    assert txn.splits.count() == 3


@pytest.mark.django_db
@pytest.mark.parametrize("part_count", [2, 3, 20])
def test_split_page_saves_every_allowed_number_of_parts(part_count):
    _owner, household, txn, client = _split_page()
    groceries = household.categories.get(name="Groceries")
    amounts = [-100] * (part_count - 1)
    amounts.append(-10000 - sum(amounts))
    data = {"part_count": str(part_count)}
    for index, amount in enumerate(amounts):
        data[f"part_{index}_category"] = str(groceries.pk)
        data[f"part_{index}_amount"] = f"{amount / 100:.2f}"

    response = client.post(reverse("transaction-split", args=(txn.pk,)), data)

    assert response.status_code == 302
    assert list(txn.splits.order_by("position").values_list("amount_minor", flat=True)) == amounts
