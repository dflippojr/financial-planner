import json
from datetime import date

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.models.signals import post_init
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from tests.fake_harness import start_fake_harness
from tests.helpers import stamp_recent_auth

from finance.ai_jobs import process_due_jobs
from finance.ai_services import connect_harness, set_defaults
from finance.category_services import assign_category, ensure_household_categories
from finance.category_suggestion_services import (
    BATCH_SIZE,
    FEATURE,
    accept_suggestion,
    eligible_uncategorized,
    queue_category_suggestions_for,
    queue_remaining_uncategorized,
    snapshot_hash,
)
from finance.csv_import.services import categorize_imported_batch
from finance.models import (
    Account,
    AiJob,
    Category,
    CategorySuggestion,
    Household,
    ImportBatch,
    Membership,
    Person,
    Transaction,
)
from finance.policy_services import accept_policy, current_policy, publish_policy
from finance.rule_services import apply_rule, save_category_rule
from finance.simplefin_services import save_account_links, sync_connection
from tests.test_simplefin import account_payload, connect_owner, posted_txn


PASSWORD = "Synthetic-passphrase-42!"
TOKEN = "ha-synthetic-app-token"


def make_member(username, household=None):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    person = Person.objects.create(user=user, display_name=f"{username.title()} Example")
    if household is None:
        household = Household.objects.create(name="Synthetic Household")
    Membership.objects.create(person=person, household=household)
    ensure_household_categories(household)
    policy = current_policy(create_if_missing=False)
    if policy is None:
        policy = publish_policy(material=True, body="Synthetic privacy policy for AI tests")
    accept_policy(person, policy)
    return user, person, household


def make_account(owner, *, name="Synthetic Checking", scope=Account.Scope.PRIVATE, household=None):
    return Account.objects.create(
        name=name,
        account_type=Account.Type.CHECKING,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else "",
    )


def make_transaction(
    owner,
    account,
    *,
    description="Synthetic coffee",
    amount_minor=-500,
    fingerprint=None,
    transaction_date=date(2026, 1, 2),
):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="b" * 64,
        date_range_start=date(2026, 1, 1),
        date_range_end=date(2026, 1, 31),
    )
    digest = fingerprint or (f"{account.pk}-{amount_minor}-{description}".encode().hex().ljust(64, "a")[:64])
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        currency="USD",
        description=description,
        kind=Transaction.Kind.CASH_FLOW,
        source_row_number=1,
        fingerprint=digest,
        original_fields={"synthetic": description},
    )


def groceries(household):
    return Category.objects.get(household=household, name="Groceries")


@pytest.fixture
def harness():
    state, url, server = start_fake_harness()
    try:
        yield state, url
    finally:
        server.shutdown()
        server.server_close()


def connect_ai(person, url):
    connect_harness(person, base_url=url, token=TOKEN)
    set_defaults(person, chat_backend="local", background_backend="local")


def suggestion_json(mapping):
    return json.dumps(
        {
            "suggestions": [
                {"transaction_id": txn_id, "category_id": category_id} for txn_id, category_id in mapping.items()
            ]
        }
    )


@pytest.mark.django_db
def test_import_queues_uncategorized_and_skips_rule_rows(harness):
    state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    account = make_account(person)
    groceries_cat = groceries(household)
    rule = save_category_rule(
        person,
        owner_kind="personal",
        description_contains="KROGER",
        account_id=None,
        min_amount_minor=None,
        max_amount_minor=None,
        category_id=groceries_cat.pk,
        priority=0,
    )
    apply_rule(person, rule.pk)
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=person,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256="c" * 64,
        date_range_start=date(2026, 1, 1),
        date_range_end=date(2026, 1, 31),
    )
    ruled = Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=date(2026, 1, 2),
        amount_minor=-1200,
        currency="USD",
        description="SYNTHETIC KROGER",
        kind=Transaction.Kind.CASH_FLOW,
        source_row_number=1,
        fingerprint="d" * 64,
        original_fields={"synthetic": "kroger"},
    )
    leftover = Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=date(2026, 1, 3),
        amount_minor=-400,
        currency="USD",
        description="Synthetic unknown cafe",
        kind=Transaction.Kind.CASH_FLOW,
        source_row_number=2,
        fingerprint="e" * 64,
        original_fields={"synthetic": "cafe"},
    )
    categorize_imported_batch(person, batch)
    ruled.refresh_from_db()
    leftover.refresh_from_db()
    assert ruled.category_source == Transaction.CategorySource.RULE
    job = AiJob.objects.get(member=person, feature=FEATURE)
    assert leftover.pk in job.input_refs["transaction_ids"]
    assert ruled.pk not in job.input_refs["transaction_ids"]
    assert job.status == AiJob.Status.QUEUED
    assert state.session_prompts == []


@pytest.mark.django_db
def test_sync_queues_suggestions(harness, monkeypatch):
    _state, url = harness
    _user, person, _household = make_member("owner")
    connect_ai(person, url)
    checking = make_account(person)
    payload = account_payload(transactions=[posted_txn(txn_id="new-1", day=16, amount="-3.00")])
    connection = connect_owner(person, monkeypatch, payload)
    save_account_links(
        person,
        connection.pk,
        [
            {
                "simplefin_account_id": "CON-1:sf-checking",
                "action": "link",
                "account_id": checking.pk,
                "cutover_date": date(2026, 3, 11),
            }
        ],
    )
    sync_connection(person, connection.pk, ignore_rate_limit=True)
    job = AiJob.objects.get(member=person, feature=FEATURE)
    assert job.input_refs["transaction_ids"]
    assert Transaction.objects.get(pk=job.input_refs["transaction_ids"][0]).description == "Synthetic Stream"


@pytest.mark.django_db
def test_fake_provider_valid_unknown_and_malformed(harness, monkeypatch):
    state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    valid = make_transaction(person, account, description="Synthetic grocer A", fingerprint="1" * 64)
    unknown = make_transaction(person, account, description="Synthetic grocer B", fingerprint="2" * 64)
    malformed = make_transaction(person, account, description="Synthetic grocer C", fingerprint="3" * 64)
    groceries_cat = groceries(household)

    state.session_answer = suggestion_json({valid.pk: groceries_cat.pk})
    queue_category_suggestions_for(person, [valid])
    process_due_jobs()
    stored = CategorySuggestion.objects.get(transaction=valid)
    assert stored.category_id == groceries_cat.pk
    assert stored.status == CategorySuggestion.Status.PENDING

    CategorySuggestion.objects.all().delete()
    AiJob.objects.all().delete()
    state.session_answer = suggestion_json({unknown.pk: 999999})
    queue_category_suggestions_for(person, [unknown])
    process_due_jobs()
    assert CategorySuggestion.objects.filter(transaction=unknown).count() == 0

    AiJob.objects.all().delete()
    state.session_answer = "not-json {please suggest groceries}"
    queue_category_suggestions_for(person, [malformed])
    process_due_jobs()
    assert CategorySuggestion.objects.filter(transaction=malformed).count() == 0


@pytest.mark.django_db
def test_accept_never_overwrites_hand_or_rule_category(harness, monkeypatch):
    state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    groceries_cat = groceries(household)
    dining = Category.objects.get(household=household, name="Dining")
    hand = make_transaction(person, account, description="Synthetic hand", fingerprint="4" * 64)
    ruled = make_transaction(person, account, description="Synthetic rule", fingerprint="5" * 64)
    state.session_answer = suggestion_json({hand.pk: groceries_cat.pk, ruled.pk: groceries_cat.pk})
    queue_category_suggestions_for(person, [hand, ruled])
    process_due_jobs()
    assign_category(person, hand.pk, dining.pk)
    ruled.category = dining
    ruled.category_source = Transaction.CategorySource.RULE
    ruled.save(update_fields=("category", "category_source", "updated_at"))
    hand_sug = CategorySuggestion.objects.get(transaction=hand)
    rule_sug = CategorySuggestion.objects.get(transaction=ruled)
    accept_suggestion(person, hand_sug.pk)
    accept_suggestion(person, rule_sug.pk)
    hand.refresh_from_db()
    ruled.refresh_from_db()
    assert hand.category_id == dining.pk
    assert hand.category_source == Transaction.CategorySource.MANUAL
    assert ruled.category_id == dining.pk
    assert ruled.category_source == Transaction.CategorySource.RULE


@pytest.mark.django_db
def test_private_transactions_are_never_sent_or_shown(harness, monkeypatch):
    state, url = harness
    user_a, person_a, household = make_member("alpha")
    user_b, person_b, _ = make_member("beta", household=household)
    connect_ai(person_a, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    shared = make_account(person_a, name="Shared Checking", scope=Account.Scope.HOUSEHOLD, household=household)
    private_b = make_account(person_b, name="Beta Private")
    shared_txn = make_transaction(person_a, shared, description="Shared rent", fingerprint="6" * 64)
    private_txn = make_transaction(person_b, private_b, description="Beta private grocery", fingerprint="7" * 64)
    groceries_cat = groceries(household)
    state.session_answer = suggestion_json({shared_txn.pk: groceries_cat.pk, private_txn.pk: groceries_cat.pk})
    queue_remaining_uncategorized(person_a)
    process_due_jobs()
    prompt = "\n".join(state.session_prompts)
    assert "Shared rent" in prompt
    assert "Beta private grocery" not in prompt
    assert not CategorySuggestion.objects.filter(transaction=private_txn).exists()
    assert CategorySuggestion.objects.filter(member=person_a, transaction=shared_txn).exists()
    client_a = Client()
    client_a.force_login(user_a)
    page = client_a.get(reverse("transaction-list") + "?category=uncategorized")
    body = page.content.decode()
    assert "Shared rent" in body
    assert "Beta private grocery" not in body
    assert "AI · Agent Harness · Local model" in body
    client_b = Client()
    client_b.force_login(user_b)
    other = client_b.get(reverse("transaction-list") + "?category=uncategorized")
    other_body = other.content.decode()
    assert "Beta private grocery" in other_body
    assert "AI · Agent Harness" not in other_body


@pytest.mark.django_db
def test_ai_off_changes_nothing(harness):
    _state, url = harness
    user, person, _household = make_member("solo")
    account = make_account(person)
    txn = make_transaction(person, account)
    categorize_imported_batch(person, txn.import_batch)
    assert AiJob.objects.count() == 0
    assert CategorySuggestion.objects.count() == 0
    client = Client()
    client.force_login(user)
    page = client.get(reverse("transaction-list") + "?category=uncategorized")
    assert b"Suggest categories" not in page.content
    assert b"suggestions pending" not in page.content.lower()
    queued = client.post(reverse("suggest-categories"), {"category": "uncategorized", "next": "/transactions/?category=uncategorized"})
    assert queued.status_code == 302
    assert AiJob.objects.count() == 0


@pytest.mark.django_db
def test_reload_does_not_rerun_the_model(harness, monkeypatch):
    state, url = harness
    user, person, household = make_member("owner")
    connect_ai(person, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    txn = make_transaction(person, account)
    groceries_cat = groceries(household)
    state.session_answer = suggestion_json({txn.pk: groceries_cat.pk})
    queue_category_suggestions_for(person, [txn])
    process_due_jobs()
    assert len(state.session_prompts) == 1
    client = Client()
    client.force_login(user)
    first = client.get(reverse("transaction-list") + "?category=uncategorized")
    second = client.get(reverse("transaction-list") + "?category=uncategorized")
    assert first.status_code == 200
    assert second.status_code == 200
    assert len(state.session_prompts) == 1
    txn.description = "Synthetic coffee changed"
    txn.save(update_fields=("description", "updated_at"))
    page = client.get(reverse("transaction-list") + "?category=uncategorized")
    assert b"Accept" not in page.content


@pytest.mark.django_db
def test_accept_sets_category_and_offers_rule(harness, monkeypatch):
    state, url = harness
    user, person, household = make_member("owner")
    connect_ai(person, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    groceries_cat = groceries(household)
    rows = [
        make_transaction(person, account, description="SYNTHETIC KROGER 1", fingerprint="a" * 64, amount_minor=-110),
        make_transaction(person, account, description="SYNTHETIC KROGER 2", fingerprint="b" * 64, amount_minor=-120),
        make_transaction(person, account, description="SYNTHETIC KROGER 3", fingerprint="c" * 64, amount_minor=-130),
    ]
    state.session_answer = suggestion_json({row.pk: groceries_cat.pk for row in rows})
    queue_category_suggestions_for(person, rows)
    process_due_jobs()
    client = Client()
    client.force_login(user)
    stamp_recent_auth(client)
    suggestion = CategorySuggestion.objects.get(transaction=rows[0])
    accept = client.post(
        reverse("suggestion-accept", args=[suggestion.pk]),
        {"next": "/transactions/?category=uncategorized"},
    )
    assert accept.status_code == 302
    rows[0].refresh_from_db()
    assert rows[0].category_id == groceries_cat.pk
    assert rows[0].category_source == Transaction.CategorySource.MANUAL
    shown = CategorySuggestion.objects.filter(status=CategorySuggestion.Status.PENDING)
    accept_all = client.post(
        reverse("suggestion-accept-all"),
        {
            "next": "/transactions/?category=uncategorized",
            "suggestion_id": [str(item.pk) for item in shown],
        },
    )
    assert accept_all.status_code == 302
    page = client.get(reverse("transaction-list") + "?category=uncategorized")
    assert b"SYNTHETIC KROGER" in page.content
    assert b"Preview rule" in page.content
    rules = client.get(reverse("category-rule-list") + "?description_contains=SYNTHETIC+KROGER&category=" + str(groceries_cat.pk))
    assert rules.status_code == 200
    assert b"SYNTHETIC KROGER" in rules.content


@pytest.mark.django_db
def test_reject_leaves_uncategorized(harness, monkeypatch):
    state, url = harness
    user, person, household = make_member("owner")
    connect_ai(person, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    txn = make_transaction(person, account)
    groceries_cat = groceries(household)
    state.session_answer = suggestion_json({txn.pk: groceries_cat.pk})
    queue_category_suggestions_for(person, [txn])
    process_due_jobs()
    suggestion = CategorySuggestion.objects.get(transaction=txn)
    client = Client()
    client.force_login(user)
    client.post(reverse("suggestion-reject", args=[suggestion.pk]), {"next": "/transactions/?category=uncategorized"})
    txn.refresh_from_db()
    suggestion.refresh_from_db()
    assert txn.category_id is None
    assert suggestion.status == CategorySuggestion.Status.REJECTED


def _uncategorized_rows(owner, account, count, start=0):
    return [
        make_transaction(
            owner,
            account,
            description=f"Synthetic uncategorized {index}",
            amount_minor=-(100 + index),
            fingerprint=f"{index:064d}",
        )
        for index in range(start, start + count)
    ]


def _job_id_lists(person):
    jobs = list(AiJob.objects.filter(member=person, feature=FEATURE).order_by("pk"))
    return jobs, [job.input_refs["transaction_ids"] for job in jobs]


@pytest.mark.django_db
def test_eighty_five_uncategorized_rows_split_into_three_jobs(harness):
    _state, url = harness
    _user, person, _household = make_member("owner")
    connect_ai(person, url)
    account = make_account(person)
    _uncategorized_rows(person, account, 85)
    queue_remaining_uncategorized(person)
    jobs, id_lists = _job_id_lists(person)
    assert [len(ids) for ids in id_lists] == [BATCH_SIZE, BATCH_SIZE, 5]
    queued_ids = [pk for ids in id_lists for pk in ids]
    assert len(queued_ids) == 85
    assert len(set(queued_ids)) == 85
    queue_remaining_uncategorized(person)
    jobs_again, id_lists_again = _job_id_lists(person)
    assert len(jobs_again) == 3
    assert id_lists_again == id_lists
    assert jobs_again == jobs


@pytest.mark.django_db
def test_partly_filled_queued_job_tops_up_only_to_batch_size(harness):
    _state, url = harness
    _user, person, _household = make_member("owner")
    connect_ai(person, url)
    account = make_account(person)
    _uncategorized_rows(person, account, BATCH_SIZE - 2)
    queue_remaining_uncategorized(person)
    jobs, id_lists = _job_id_lists(person)
    assert len(jobs) == 1
    assert len(id_lists[0]) == BATCH_SIZE - 2
    _uncategorized_rows(person, account, 10, start=BATCH_SIZE - 2)
    queue_remaining_uncategorized(person)
    jobs, id_lists = _job_id_lists(person)
    assert [len(ids) for ids in id_lists] == [BATCH_SIZE, 8]
    assert jobs[0].status == AiJob.Status.QUEUED
    queued_ids = [pk for ids in id_lists for pk in ids]
    assert len(queued_ids) == BATCH_SIZE + 8
    assert len(set(queued_ids)) == len(queued_ids)


@pytest.mark.django_db
def test_top_up_skips_a_job_the_runner_already_claimed(harness):
    _state, url = harness
    _user, person, _household = make_member("owner")
    connect_ai(person, url)
    account = make_account(person)
    _uncategorized_rows(person, account, 3)
    queue_remaining_uncategorized(person)
    jobs, id_lists = _job_id_lists(person)
    claimed = jobs[0]
    claimed.status = AiJob.Status.RUNNING
    claimed.save(update_fields=("status", "updated_at"))

    later = _uncategorized_rows(person, account, 2, start=3)
    queue_remaining_uncategorized(person)

    claimed.refresh_from_db()
    assert claimed.input_refs["transaction_ids"] == id_lists[0]
    jobs, id_lists = _job_id_lists(person)
    assert [job.pk for job in jobs][0] == claimed.pk
    assert id_lists[1:] == [[row.pk for row in later]]


@pytest.mark.django_db
def test_accept_rechecks_after_locking_and_keeps_a_concurrent_manual_category(harness, monkeypatch):
    import finance.category_suggestion_services as suggestions

    state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    groceries_cat = groceries(household)
    dining = Category.objects.get(household=household, name="Dining")
    txn = make_transaction(person, account, description="Synthetic race", fingerprint="6" * 64)
    state.session_answer = suggestion_json({txn.pk: groceries_cat.pk})
    queue_category_suggestions_for(person, [txn])
    process_due_jobs()
    suggestion = CategorySuggestion.objects.get(transaction=txn)
    original = suggestions._locked_pending

    def read_then_someone_else_categorizes(principal, suggestion_id):
        result = original(principal, suggestion_id)
        Transaction.objects.filter(pk=txn.pk).update(
            category=dining, category_source=Transaction.CategorySource.MANUAL
        )
        return result

    monkeypatch.setattr(suggestions, "_locked_pending", read_then_someone_else_categorizes)
    accept_suggestion(person, suggestion.pk)

    txn.refresh_from_db()
    assert txn.category_id == dining.pk
    assert txn.category_source == Transaction.CategorySource.MANUAL


@pytest.mark.django_db
def test_resumed_answer_is_dropped_for_a_transaction_changed_since_the_prompt(harness, monkeypatch):
    import finance.category_suggestion_services as suggestions
    from finance.ai_types import ProviderResult

    _state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    account = make_account(person)
    groceries_cat = groceries(household)
    kept = make_transaction(person, account, description="Synthetic kept", fingerprint="7" * 64)
    edited = make_transaction(person, account, description="Synthetic before", fingerprint="8" * 64)
    queue_category_suggestions_for(person, [kept, edited])
    job = AiJob.objects.get(member=person, feature=FEATURE)
    answer = suggestion_json({kept.pk: groceries_cat.pk, edited.pk: groceries_cat.pk})
    monkeypatch.setattr(
        suggestions,
        "run_structured",
        lambda *args, **kwargs: ProviderResult(ok=False, failure_code="unavailable", session_id="sess-1"),
    )
    suggestions.run_category_suggestion_job(person, job, backend="local")
    job.refresh_from_db()
    assert set(job.input_refs["snapshots"]) == {str(kept.pk), str(edited.pk)}

    Transaction.objects.filter(pk=edited.pk).update(description="Synthetic after")
    monkeypatch.setattr(
        suggestions,
        "run_structured",
        lambda *args, **kwargs: ProviderResult(ok=True, answer=answer, session_id="sess-1"),
    )
    suggestions.run_category_suggestion_job(person, job, backend="local", session_id="sess-1")

    assert CategorySuggestion.objects.filter(transaction=kept).exists()
    assert not CategorySuggestion.objects.filter(transaction=edited).exists()


@pytest.mark.django_db
def test_top_up_skips_a_retry_that_will_resume_its_session(harness):
    _state, url = harness
    _user, person, _household = make_member("owner")
    connect_ai(person, url)
    account = make_account(person)
    _uncategorized_rows(person, account, 3)
    queue_remaining_uncategorized(person)
    jobs, id_lists = _job_id_lists(person)
    retry = jobs[0]
    retry.harness_session_id = "sess-timed-out"
    retry.input_refs = {**retry.input_refs, "snapshots": {"1": "synthetic"}}
    retry.save(update_fields=("harness_session_id", "input_refs", "updated_at"))

    later = _uncategorized_rows(person, account, 1, start=3)
    queue_remaining_uncategorized(person)

    retry.refresh_from_db()
    assert retry.input_refs["transaction_ids"] == id_lists[0]
    assert retry.input_refs["snapshots"] == {"1": "synthetic"}
    jobs, id_lists = _job_id_lists(person)
    assert id_lists[1:] == [[row.pk for row in later]]


@pytest.mark.django_db
def test_reject_does_not_overwrite_a_concurrent_accept(harness, monkeypatch):
    import finance.category_suggestion_services as suggestions

    state, url = harness
    _user, person, household = make_member("owner")
    connect_ai(person, url)
    monkeypatch.setattr("finance.ai_jobs.in_quiet_window", lambda moment=None: True)
    account = make_account(person)
    groceries_cat = groceries(household)
    txn = make_transaction(person, account, description="Synthetic reject race", fingerprint="9" * 64)
    state.session_answer = suggestion_json({txn.pk: groceries_cat.pk})
    queue_category_suggestions_for(person, [txn])
    process_due_jobs()
    suggestion = CategorySuggestion.objects.get(transaction=txn)
    original = suggestions._locked_pending

    def read_then_accepted_elsewhere(principal, suggestion_id):
        result = original(principal, suggestion_id)
        CategorySuggestion.objects.filter(pk=suggestion.pk).update(status=CategorySuggestion.Status.ACCEPTED)
        return result

    monkeypatch.setattr(suggestions, "_locked_pending", read_then_accepted_elsewhere)
    with pytest.raises(PermissionDenied):
        suggestions.reject_suggestion(person, suggestion.pk)

    suggestion.refresh_from_db()
    assert suggestion.status == CategorySuggestion.Status.ACCEPTED


@pytest.mark.django_db
def test_former_member_does_not_see_live_household_category_name_on_pending_suggestion(harness):
    from finance.category_services import rename_category
    from finance.category_suggestion_services import _store_suggestion, pending_suggestions_for
    from finance.lifecycle_services import leave_household

    _state, url = harness
    _u, owner, household = make_member("owner")
    member_user, member, _ = make_member("member", household=household)
    connect_harness(member, base_url=url, token=TOKEN)
    mine = make_account(member, name="Member Private")
    txn = make_transaction(member, mine, amount_minor=-2_500, description="Synthetic corner shop")
    _store_suggestion(member, txn, groceries(household).pk, provider="agent_harness", backend="claude")
    assert txn.pk in pending_suggestions_for(member, [txn])

    leave_household(member)
    rename_category(owner, groceries(household).pk, "ZQ Surprise party for member")
    client = Client()
    client.force_login(member_user)
    body = client.get(reverse("transaction-list")).content.decode()
    assert "ZQ Surprise party" not in body
    assert pending_suggestions_for(member, [txn]) == {}


def _measure_loaded_rows(call):
    """Run call; return its result, the rows of each model it built from the database, and its query count."""
    loaded = {CategorySuggestion: 0, Transaction: 0}

    def count(sender, **_kwargs):
        loaded[sender] += 1

    for model in loaded:
        post_init.connect(count, sender=model)
    try:
        with CaptureQueriesContext(connection) as queries:
            result = call()
    finally:
        for model in loaded:
            post_init.disconnect(count, sender=model)
    return result, loaded, len(queries)


def _add_past_suggestions(person, account, category, start, count):
    for index in range(start, start + count):
        past = make_transaction(
            person, account, description=f"Synthetic past {index}", fingerprint=f"{index:064x}"
        )
        CategorySuggestion.objects.create(
            member=person,
            transaction=past,
            category=category,
            provider="agent_harness",
            backend="local",
            snapshot_hash=snapshot_hash(past),
        )


@pytest.mark.django_db
def test_eligibility_for_asked_rows_does_not_load_the_whole_suggestion_history():
    _user, person, household = make_member("owner")
    account = make_account(person)
    category = groceries(household)
    target = make_transaction(person, account, description="Synthetic target", fingerprint="0" * 64)

    def eligible_for_target():
        return list(eligible_uncategorized(person, [target.pk]).values_list("pk", flat=True))

    _add_past_suggestions(person, account, category, start=1, count=5)
    small, small_loaded, small_queries = _measure_loaded_rows(eligible_for_target)
    _add_past_suggestions(person, account, category, start=6, count=55)
    large, large_loaded, large_queries = _measure_loaded_rows(eligible_for_target)

    assert small == large == [target.pk]
    # Ten times the history loads the same rows and runs the same queries.
    assert large_loaded == small_loaded
    assert large_queries == small_queries
    assert large_loaded[CategorySuggestion] == 0


@pytest.mark.django_db
def test_eligibility_for_asked_rows_keeps_current_excluded_and_stale_eligible():
    _user, person, household = make_member("owner")
    _member_user, other, _ = make_member("member", household=household)
    category = groceries(household)
    private = make_account(person)
    shared = make_account(person, name="Synthetic Shared", scope=Account.Scope.HOUSEHOLD, household=household)
    current = make_transaction(person, private, description="Synthetic current", fingerprint="1" * 64)
    stale = make_transaction(person, private, description="Synthetic stale", fingerprint="2" * 64)
    shared_txn = make_transaction(person, shared, description="Synthetic shared", fingerprint="3" * 64)
    CategorySuggestion.objects.create(
        member=person, transaction=current, category=category, provider="agent_harness",
        backend="local", snapshot_hash=snapshot_hash(current),
    )
    CategorySuggestion.objects.create(
        member=person, transaction=stale, category=category, provider="agent_harness",
        backend="local", snapshot_hash=snapshot_hash(stale),
    )
    # The member edits the stale row after its suggestion was stored, so the stored hash no longer matches.
    Transaction.objects.filter(pk=stale.pk).update(description="Synthetic stale, edited")
    # Another member's suggestion on a shared transaction does not cover it for this member.
    CategorySuggestion.objects.create(
        member=other, transaction=shared_txn, category=category, provider="agent_harness",
        backend="local", snapshot_hash=snapshot_hash(shared_txn),
    )
    asked = [current.pk, stale.pk, shared_txn.pk]

    scoped = list(eligible_uncategorized(person, asked).values_list("pk", flat=True))
    full = set(eligible_uncategorized(person).values_list("pk", flat=True))
    assert scoped == [stale.pk, shared_txn.pk]
    assert full & set(asked) == set(scoped)
    # An empty list asks about nothing, and None means no list was given: both behave as they did before.
    assert list(eligible_uncategorized(person, []).values_list("pk", flat=True)) == []
    assert stale.pk in full and shared_txn.pk in full
    assert current.pk not in full
    assert list(eligible_uncategorized(other, [shared_txn.pk]).values_list("pk", flat=True)) == []
