"""When recurring detection runs, and what a member can do before it has run (#958).

An answer that changes no charge does not run it, a sync runs it only for new
charges and after its commit, and a sync the daily pass follows leaves it to
that pass. Until it has run, a bill can still hold a charge SimpleFIN has
replaced; a member's choice made then must last. All data is synthetic.
"""

import logging
import re
import threading
from contextlib import nullcontext
from datetime import UTC, date, datetime
from functools import partial
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import connection as database
from django.db import IntegrityError, connections, transaction
from django.test import Client
from django.urls import reverse

from finance import recurring_services, simplefin_services
from finance.alert_services import refresh_all_recurring_series
from finance.auto_notes import preview_token
from finance.lifecycle_services import lock_ledger_writer
from finance.models import (
    Alert,
    Person,
    RecurringExclusion,
    RecurringSeries,
    RecurringSeriesMember,
    SimpleFinConnection,
    Transaction,
)
from finance.pass_isolation import MemberFailures
from finance.recurring_services import (
    add_recurring_members,
    apply_recurring_note_to_existing,
    cancel_recurring_series,
    confirm_recurring_series,
    dismiss_recurring_series,
    keep_cancelled_recurring_series,
    merge_recurring_series,
    note_version,
    recurring_note_preview,
    refresh_recurring_series,
    remove_recurring_member,
    set_recurring_series_note,
)
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row, simplefin_payload
from tests.sync_races import run_during_sync
from tests.test_recurring import add_monthly_charges, make_account, make_household, make_person, make_transaction

NAME = "SYN GYM"
pytestmark = pytest.mark.django_db


@pytest.fixture
def detections(monkeypatch):
    """One entry per detection run: whether a transaction was open."""
    runs = []
    real = recurring_services.detect_recurring_series_with_skips

    def counting(rows):
        runs.append(database.in_atomic_block)
        return real(rows)

    monkeypatch.setattr(recurring_services, "detect_recurring_series_with_skips", counting)
    return runs


# Answers on the Recurring page ----------------------------------------------


class Page:
    """The Recurring page of a member with bills of every kind the detection treats differently."""

    def __init__(self):
        self.owner = make_person("owner")
        make_household(self.owner)
        account = make_account(self.owner)
        add_monthly_charges(self.owner, account, description="Synthetic Stream", count=6)
        make_transaction(
            self.owner, account, transaction_date=date(2026, 7, 15), amount_minor=-1899, description="Synthetic Stream"
        )
        # The same merchant with another amount, and a merchant with a skipped month.
        add_monthly_charges(
            self.owner, account, description="Synthetic Stream", amount_minor=-9900, start=date(2026, 1, 3), count=5
        )
        for month in (1, 2, 3, 5, 6, 7):
            make_transaction(
                self.owner, account, transaction_date=date(2026, month, 9), amount_minor=-4200, description="Synthetic Gap"
            )
        self.client = Client()
        self.client.force_login(self.owner.user)
        self.html()

    def html(self):
        content = self.client.get(reverse("recurring-review")).content.decode()
        return re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "", content)

    def series(self, name, amount_minor):
        return RecurringSeries.objects.get(person=self.owner, display_name=name, typical_amount_minor=-amount_minor)

    def post(self, action, series, **fields):
        response = self.client.post(
            reverse("recurring-review"), {"action": action, "series_id": series.pk, **fields}, follow=True
        )
        assert response.status_code == 200


BILLS = [("Synthetic Stream", 1599), ("Synthetic Stream", 9900), ("Synthetic Gap", 4200)]
ANSWERS = {
    "confirm": {},
    "dismiss": {},
    "cancel": {},
    "undo_cancel": {},
    "confirm_resume": {},
    "set_kind": {"kind": "subscription"},
    "dismiss_price": {},
}


@pytest.mark.parametrize("bill", BILLS, ids=lambda bill: f"{bill[0]} {bill[1]}")
@pytest.mark.parametrize("action", ANSWERS)
def test_an_answer_that_changes_no_charge_runs_no_detection_and_shows_the_same_page(action, bill, detections):
    page = Page()
    series = page.series(*bill)
    if action not in ("confirm", "dismiss"):
        confirm_recurring_series(page.owner, series.pk)
    if action in ("undo_cancel", "confirm_resume"):
        cancel_recurring_series(page.owner, series.pk)
    page.html()
    detections.clear()

    page.post(action, series, **ANSWERS[action])

    assert detections == []
    # The page a full refresh would have shown, as it did after every action before #958.
    shown = page.html()
    refresh_recurring_series(page.owner)
    assert page.html() == shown


def test_an_action_that_changes_charges_still_runs_detection(detections):
    page = Page()
    stream, other = page.series("Synthetic Stream", 1599), page.series("Synthetic Stream", 9900)
    charge = stream.members.first().transaction_id
    for action, fields in (
        ("remove", {"transaction_id": charge}),
        ("add", {"transaction_id": charge}),
        ("merge", {"target_id": other.pk}),
    ):
        detections.clear()
        page.post(action, stream, **fields)
        assert len(detections) == 1, action


def test_keeping_a_bill_cancelled_still_runs_detection(detections):
    page = Page()
    gap = page.series("Synthetic Gap", 4200)
    confirm_recurring_series(page.owner, gap.pk)
    cancel_recurring_series(page.owner, gap.pk)
    # Cancelled in June, so July's charge came later.
    RecurringSeries.objects.filter(pk=gap.pk).update(cancelled_at=datetime(2026, 6, 20, 12, tzinfo=UTC))
    detections.clear()

    page.post("keep_cancelled", gap)

    assert len(detections) == 1
    assert len(charges(gap)) == 5


# Syncs ----------------------------------------------------------------------


def gym(month):
    return Row(date(2026, month, 5), -4000, NAME, "", "")


def items(*months):
    return [(f"m{month}", gym(month)) for month in months]


class Card:
    """A synced card with file charges from July to October, all provisional, that form one suggestion."""

    def __init__(self, owner=None, household=None):
        self.owner = owner or ledger.make_member()
        self.account = ledger.make_account(self.owner, "credit_card", household=household)
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 7, 1))
        ledger.import_rows(self.owner, self.account, APPLE_CARD, [gym(month) for month in (7, 8, 9, 10)])
        refresh_recurring_series(self.owner)

    def sync(self, *months):
        return ledger.sync(self.owner, self.connection, items(*months))

    def sync_without_refresh(self, *months):
        """A sync whose refresh after the commit fails."""
        with patch("finance.recurring_services.refresh_recurring_series", side_effect=RuntimeError("synthetic")):
            return self.sync(*months)

    def ids(self):
        rows = Transaction.objects.filter(account=self.account, status="active").order_by("transaction_date")
        return list(rows.values_list("pk", flat=True))


def charges(series):
    rows = RecurringSeriesMember.objects.filter(series=series).order_by("transaction__transaction_date")
    return list(rows.values_list("transaction_id", flat=True))


def only_series(person):
    return RecurringSeries.objects.get(person=person)


def test_a_sync_with_nothing_new_runs_no_detection(detections):
    card = Card()
    card.sync(10)
    detections.clear()

    card.sync(10)

    assert detections == []


@pytest.mark.django_db(transaction=True)
def test_a_sync_with_a_new_charge_updates_the_bills_after_its_commit(detections):
    card = Card()
    detections.clear()

    card.sync(11)

    assert detections == [False]
    assert charges(only_series(card.owner)) == card.ids()
    assert len(card.ids()) == 5


def test_a_fix_check_with_a_new_charge_updates_the_bills():
    """It skips the 15-minute wait as a scheduled sync does, but no daily pass follows it."""
    card = Card()
    with patch.object(simplefin_services, "fetch_accounts", return_value=simplefin_payload(items(11))):
        simplefin_services.sync_connection(card.owner, card.connection.pk, ignore_rate_limit=True, scheduled=False)
    assert charges(only_series(card.owner)) == card.ids()


def test_a_failed_refresh_keeps_the_sync_and_the_next_page_view_catches_up(caplog):
    card = Card()
    client = Client()
    client.force_login(card.owner.user)
    SimpleFinConnection.objects.filter(pk=card.connection.pk).update(last_sync_at=None)
    secret = "synthetic merchant detail"

    with (
        caplog.at_level(logging.ERROR),
        patch.object(simplefin_services, "fetch_accounts", return_value=simplefin_payload(items(11))),
        patch("finance.recurring_services.refresh_recurring_series", side_effect=RuntimeError(secret)),
    ):
        page = client.post(reverse("simplefin-sync"), follow=True)

    assert [str(message) for message in page.context["messages"]] == ["Synced 1 new transaction(s)."]
    assert len(card.ids()) == 5
    assert "RuntimeError" in caplog.text
    assert secret not in caplog.text
    assert len(charges(only_series(card.owner))) == 4
    client.get(reverse("recurring-review"))
    assert charges(only_series(card.owner)) == card.ids()


# Charges that change while a refresh detects ---------------------------------


@pytest.mark.django_db(transaction=True)
def test_a_syncs_refresh_does_not_undo_a_newer_one():
    """The sync's refresh has detected, then an import and another refresh finish before it writes."""
    card = Card()
    bill = only_series(card.owner)
    confirm_recurring_series(card.owner, bill.pk)

    def import_december():
        ledger.import_rows(card.owner, card.account, APPLE_CARD, [gym(12)])
        refresh_recurring_series(card.owner)

    outcomes = run_during_sync(
        import_december, lambda: card.sync(11), module=recurring_services, pause_at="_write_detected"
    )

    assert outcomes == {"action": "ok", "sync": "ok"}
    assert len(card.ids()) == 6
    assert charges(bill) == card.ids()


def in_another_connection(work):
    """Run work and commit it from its own connection; SQLite, which has no row locks, runs it in this one."""
    if database.vendor != "postgresql":
        work()
        return
    errors = []

    def run():
        try:
            with transaction.atomic():
                with database.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                work()
        except Exception as exc:  # Raised in the test's own thread below.
            errors.append(exc)
        finally:
            connections.close_all()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]


def before_detections(monkeypatch, *steps):
    """Before the nth detection, run the nth step in another connection. Returns a list that counts detections."""
    runs = []
    real = recurring_services.detect_recurring_series_with_skips

    def hooked(rows):
        runs.append(len(rows))
        if len(runs) <= len(steps):
            in_another_connection(steps[len(runs) - 1])
        return real(rows)

    monkeypatch.setattr(recurring_services, "detect_recurring_series_with_skips", hooked)
    return runs


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("alone", [True, False], ids=["no household", "household"])
def test_detection_runs_again_without_locks_inside_a_callers_transaction(alone, monkeypatch):
    """The daily pass holds a transaction per member; the locks of the refused write must not outlive it."""
    owner = ledger.make_member()
    card = Card(owner, None if alone else ledger.make_household(owner))
    card.sync_without_refresh(11)
    runs = before_detections(
        monkeypatch,
        lambda: ledger.import_rows(owner, card.account, APPLE_CARD, [gym(12)]),
        lambda: lock_ledger_writer(owner),
    )

    with transaction.atomic():
        refresh_recurring_series(owner)

    assert runs == [5, 6]
    assert charges(only_series(owner)) == card.ids()


@pytest.mark.django_db(transaction=True)
def test_a_refresh_whose_charges_keep_changing_writes_nothing_and_the_next_one_catches_up(monkeypatch, caplog):
    card = Card()
    bill = only_series(card.owner)
    held, stored = charges(bill), Person.objects.get(pk=card.owner.pk).recurring_inputs_signature
    Alert.objects.all().delete()
    steps = [
        partial(ledger.import_rows, card.owner, card.account, APPLE_CARD, [Row(date(2026, 11, day), -700, "SYN CAFE", "", "")])
        for day in (3, 11, 24)
    ]
    runs = before_detections(monkeypatch, *steps)
    ledger.import_rows(card.owner, card.account, APPLE_CARD, [gym(11)])

    refresh_recurring_series(card.owner)

    assert len(runs) == 3
    assert charges(bill) == held
    assert Person.objects.get(pk=card.owner.pk).recurring_inputs_signature == stored
    assert not Alert.objects.exists()
    assert "kept changing" in caplog.text
    refresh_recurring_series(card.owner, only_if_changed=True)
    assert len(runs) == 4
    gym_ids = Transaction.objects.filter(account=card.account, description=NAME).order_by("transaction_date")
    assert charges(bill) == list(gym_ids.values_list("pk", flat=True))


class Importer:
    """A member with no household and no bank connection, so lock_ledger_writer locks nothing for them."""

    def __init__(self, *months, confirmed=False):
        self.owner = ledger.make_member()
        self.account = ledger.make_account(self.owner, "credit_card")
        self.file(*months)
        if confirmed:
            refresh_recurring_series(self.owner)
            confirm_recurring_series(self.owner, only_series(self.owner).pk)

    def file(self, *months):
        ledger.import_rows(self.owner, self.account, APPLE_CARD, [gym(month) for month in months])

    def file_and_refresh(self, *months):
        self.file(*months)
        refresh_recurring_series(self.owner, only_if_changed=True)

    def ids(self):
        rows = Transaction.objects.filter(account=self.account).order_by("transaction_date")
        return list(rows.values_list("pk", flat=True))


def after_the_check(monkeypatch, work):
    """Run work in another connection once, right after a refresh has checked the charges under its locks."""
    real = recurring_services._inputs_signature
    pending = [work]

    def checked(person):
        signature = real(person)
        # Only the check runs inside the write's transaction.
        if database.in_atomic_block and pending:
            in_another_connection(pending.pop())
        return signature

    monkeypatch.setattr(recurring_services, "_inputs_signature", checked)
    return pending


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("in_callers_transaction", [True, False], ids=["callers transaction", "own transaction"])
@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed bill", "first refresh"])
def test_a_refresh_no_lock_protects_does_not_undo_a_newer_one(confirmed, in_callers_transaction, monkeypatch):
    member = Importer(7, 8, 9, 10, confirmed=confirmed)
    member.file(11)
    Alert.objects.all().delete()

    pending = after_the_check(monkeypatch, partial(member.file_and_refresh, 12))

    with transaction.atomic() if in_callers_transaction else nullcontext():
        refresh_recurring_series(member.owner)

    assert not pending
    assert charges(only_series(member.owner)) == member.ids()
    assert not Alert.objects.filter(title__contains="2026-12-05").exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stored", ["empty", "current"])
def test_two_refreshes_from_the_same_signature_store_one_suggestion(stored):
    """One stores the suggestion as the other is about to; with a current signature neither write changes it."""
    member = Importer(7, 8, 9, 10)
    if stored == "current":
        signature = recurring_services._inputs_signature(member.owner)
        Person.objects.filter(pk=member.owner.pk).update(recurring_inputs_signature=signature)

    outcomes = run_during_sync(
        lambda: refresh_recurring_series(member.owner),
        lambda: refresh_recurring_series(member.owner),
        module=recurring_services,
        pause_at="_create_series",
    )

    assert outcomes == {"action": "ok", "sync": "ok"}
    assert charges(only_series(member.owner)) == member.ids()


@pytest.mark.django_db(transaction=True)
def test_a_refresh_that_detects_again_after_a_duplicate_logs_member_and_error_type(monkeypatch, caplog):
    """The error is raised by hand: SQLite lets one refresh write at a time, so no race gives it there."""
    member = Importer(7, 8, 9, 10)
    real = recurring_services._create_series
    failures = [IntegrityError("SYN GYM is a stored value")]

    def fails_once(*args):
        if failures:
            raise failures.pop()
        return real(*args)

    monkeypatch.setattr(recurring_services, "_create_series", fails_once)
    refresh_recurring_series(member.owner)

    assert charges(only_series(member.owner)) == member.ids()
    [record] = [record for record in caplog.records if record.name == "finance.recurring_services"]
    assert record.getMessage() == f"Recurring refresh for member {member.owner.pk} detects again (IntegrityError)."
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    assert "SYN GYM" not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_a_charge_marked_only_while_the_refresh_reads_is_not_lost(monkeypatch):
    """Marked as a transfer as detection reads the charges, and unmarked before the write checks them."""
    card = Card()
    october = card.ids()[-1]

    def mark(untracked):
        Transaction.objects.filter(pk=october).update(untracked_transfer=untracked)

    real = recurring_services.candidate_transactions
    reads = []

    def marked_while_read(person):
        reads.append(1)
        if len(reads) > 1:
            return real(person)
        in_another_connection(partial(mark, True))
        rows = real(person)
        in_another_connection(partial(mark, False))
        return rows

    monkeypatch.setattr(recurring_services, "candidate_transactions", marked_while_read)
    refresh_recurring_series(card.owner)

    assert len(reads) == 2
    assert charges(only_series(card.owner)) == card.ids()


def test_the_signature_of_the_charges_read_is_the_stored_one():
    """The two ways to compute it agree, so a deploy makes nobody detect again."""
    page = Page()
    rows = recurring_services.candidate_transactions(page.owner)
    assert len(rows) == 18
    assert recurring_services._signature_of(rows) == recurring_services._inputs_signature(page.owner)
    assert recurring_services._signature_of([]) == recurring_services._inputs_signature(make_person("newcomer"))


@pytest.mark.django_db(transaction=True)
def test_the_daily_pass_counts_a_member_whose_charges_kept_changing_as_failed(monkeypatch, caplog):
    first = Importer(7, 8, 9, 10)
    second = ledger.make_member("partner")
    other_card = ledger.make_account(second, "credit_card", name="Synthetic Other Card")
    ledger.import_rows(second, other_card, APPLE_CARD, [gym(month) for month in (7, 8, 9, 10)])
    real = recurring_services._inputs_signature

    def never_the_same(person):
        return "changed" if person.pk == first.owner.pk else real(person)

    monkeypatch.setattr(recurring_services, "_inputs_signature", never_the_same)

    with pytest.raises(MemberFailures, match=r"failed for 1 member"):
        refresh_all_recurring_series()

    assert not RecurringSeries.objects.filter(person=first.owner).exists()
    assert only_series(second).members.count() == 4
    assert caplog.text.count(f"member {first.owner.pk} failed (RefreshUnfinished)") == 1
    assert "kept changing" not in caplog.text


def daily_run(*months):
    with patch.object(simplefin_services, "fetch_accounts", return_value=simplefin_payload(items(*months))):
        call_command("sync_simplefin")


def test_the_daily_run_detects_once_per_member_and_a_later_sync_detects_again(detections):
    people = [ledger.make_member(), ledger.make_member("partner")]
    household = ledger.make_household(*people)
    cards = [Card(person, household) for person in people]
    for person in people:
        refresh_recurring_series(person)
    detections.clear()

    daily_run(11)

    assert len(detections) == 2
    held = {frozenset(charges(series)) for series in RecurringSeries.objects.filter(person=people[0])}
    assert set().union(*held) == {*cards[0].ids(), *cards[1].ids()}

    detections.clear()
    cards[0].sync(12)
    assert len(detections) == 2  # The syncing member's and the partner's (#1084).
    assert cards[0].ids()[-1] in set(
        RecurringSeriesMember.objects.filter(series__person=people[0]).values_list("transaction_id", flat=True)
    )


def test_the_daily_run_alerts_once_about_a_shared_bill_whose_charges_were_all_replaced():
    people = [ledger.make_member(), ledger.make_member("partner")]
    household = ledger.make_household(*people)
    cards = [Card(person, household) for person in people]
    RecurringSeries.objects.all().delete()
    # Only the first card's charges form a bill, which both members confirmed.
    Transaction.objects.filter(account=cards[1].account).update(untracked_transfer=True)
    for person in people:
        refresh_recurring_series(person)
        confirm_recurring_series(person, only_series(person).pk)

    daily_run(7, 8, 9, 10)

    raised = Alert.objects.filter(kind=Alert.Kind.RECURRING_MISSED).values_list("recipient_id", flat=True)
    assert sorted(raised) == sorted(person.pk for person in people)


@pytest.mark.parametrize("deactivated", ["owner", "partner"])
def test_the_daily_run_updates_the_bills_of_a_deactivated_member(deactivated, detections):
    """The pass after the sync skips them, so the sync refreshes them; the other member is refreshed once, by the pass."""
    people = {"owner": ledger.make_member(), "partner": ledger.make_member("partner")}
    card = Card(people["owner"], ledger.make_household(*people.values()))
    refresh_recurring_series(people["partner"])
    user = people[deactivated].user
    user.is_active = False
    user.save(update_fields=("is_active",))
    detections.clear()

    daily_run(11)

    assert len(detections) == 2
    for person in people.values():
        assert charges(only_series(person)) == card.ids()


# Between a sync's commit and the refresh -------------------------------------


@pytest.fixture(params=["owner", "partner"])
def replaced(request):
    """(member, card) after a sync replaced October's charge and nobody's bills were refreshed yet."""
    owner, partner = ledger.make_member(), ledger.make_member("partner")
    card = Card(owner, ledger.make_household(owner, partner))
    refresh_recurring_series(partner)
    return {"owner": owner, "partner": partner}[request.param], card


def test_a_dismissal_covers_the_replacement(replaced):
    member, card = replaced
    bill = only_series(member)
    card.sync_without_refresh(10)

    dismiss_recurring_series(member, bill.pk)
    refresh_recurring_series(member)

    assert only_series(member).status == "dismissed"
    assert charges(bill) == card.ids()


def test_removing_the_replaced_charge_is_refused(replaced):
    member, card = replaced
    bill = only_series(member)
    october = card.ids()[-1]
    card.sync_without_refresh(10)

    with pytest.raises(PermissionDenied):
        remove_recurring_member(member, bill.pk, october)

    assert not RecurringExclusion.objects.exists()
    refresh_recurring_series(member)
    assert charges(bill) == card.ids()


def test_keeping_a_bill_cancelled_removes_the_replacement(replaced):
    member, card = replaced
    bill = only_series(member)
    confirm_recurring_series(member, bill.pk)
    cancel_recurring_series(member, bill.pk)
    RecurringSeries.objects.filter(pk=bill.pk).update(cancelled_at=datetime(2026, 9, 20, 12, tzinfo=UTC))
    card.sync_without_refresh(10)

    keep_cancelled_recurring_series(member, bill.pk)
    refresh_recurring_series(member)

    assert charges(bill) == card.ids()[:3]


def test_a_note_applied_to_past_charges_reaches_the_replacement(replaced):
    member, card = replaced
    bill = only_series(member)
    confirm_recurring_series(member, bill.pk)
    card.sync_without_refresh(10)
    client = Client()
    client.force_login(member.user)
    page = reverse("recurring-note", args=(bill.pk,))
    client.post(page, {"action": "save", "note": "Synthetic note"})
    shown = client.get(page).context

    client.post(
        page, {"action": "apply", "note_version": shown["note_version"], "preview_token": shown["preview_token"]}
    )

    assert sorted(row.pk for row in shown["rows"]) == sorted(card.ids())
    noted = Transaction.objects.filter(note__contains="Synthetic note")
    assert sorted(noted.values_list("pk", flat=True)) == sorted(card.ids())


def test_a_note_preview_from_before_a_replacement_is_still_refused(replaced):
    member, card = replaced
    bill = only_series(member)
    confirm_recurring_series(member, bill.pk)
    set_recurring_series_note(member, bill.pk, "Synthetic note")
    series, rows = recurring_note_preview(member, bill.pk)
    version, token = note_version(series), preview_token(rows)
    card.sync_without_refresh(10)

    with pytest.raises(ValidationError, match="changed since the preview"):
        apply_recurring_note_to_existing(member, bill.pk, previewed_version=version, expected_token=token)
    assert not Transaction.objects.filter(note__contains="Synthetic note").exists()
    client = Client()
    client.force_login(member.user)
    page = client.post(
        reverse("recurring-note", args=(bill.pk,)),
        {"action": "apply", "note_version": version, "preview_token": token},
    )

    assert "changed since the preview" in page.context["apply_error"]
    # The refused apply wrote nothing: the replacement came after the note was set, so it got the note on joining.
    *older, october = card.ids()
    assert list(Transaction.objects.filter(note__contains="Synthetic note").values_list("pk", flat=True)) == [october]
    assert sorted(row.pk for row in page.context["rows"]) == older


@pytest.mark.parametrize("change", ["remove", "add", "merge"])
def test_changing_a_bill_keeps_its_replaced_charges(replaced, change):
    member, card = replaced
    bill = only_series(member)
    others = [
        make_transaction(member, card.account, transaction_date=day, amount_minor=-4000, description="Other").pk
        for day in (date(2026, 5, 5), date(2026, 6, 5))
    ]
    # Every charge but July's is replaced, so the bill would be left with one.
    card.sync_without_refresh(8, 9, 10)
    july, *rest = card.ids()[2:]

    if change == "remove":
        remove_recurring_member(member, bill.pk, july)
        expected = rest
    elif change == "add":
        add_recurring_members(member, bill.pk, others)
        expected = [*others, july, *rest]
    else:
        target = recurring_services.create_manual_series(member, "Other", "monthly", others)
        merge_recurring_series(member, bill.pk, target.pk)
        bill, expected = target, [*others, july, *rest]

    assert charges(bill) == expected
