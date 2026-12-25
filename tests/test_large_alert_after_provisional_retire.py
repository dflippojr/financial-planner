"""One purchase raises one alert when SimpleFIN replaces its provisional row (#1034).

An alert names a transaction by id. The SimpleFIN row that replaces a file row
has a new id, so the alert must follow the purchase to it. All data is synthetic.
"""

from contextlib import contextmanager
from datetime import date

import pytest
from django.urls import reverse

from finance import alert_services, monthly_review, unusual_spending
from finance.alert_services import after_new_transactions, evaluate_recent_large_transactions, mark_alert_read
from finance.models import Alert, AlertSettings, MonthlyReview, Transaction
from finance.monthly_review import store_monthly_review
from finance.unusual_spending import compute_unusual_flags, raise_unusual_alerts
from tests.properties import harness as ledger
from tests.properties.strategies import APPLE_CARD, Row
from tests.sync_races import run_during_sync, run_sync_during

SOFA = Row(date(2026, 10, 5), -90_000, "SYN SOFA", "", "")


class Card:
    def __init__(self, run_on_commit, *, alone=False):
        self.run_on_commit = run_on_commit
        self.owner = ledger.make_member()
        self.partner = ledger.make_member("partner")
        self.account = ledger.make_account(
            self.owner, "credit_card", household=None if alone else ledger.make_household(self.owner, self.partner)
        )
        self.connection = ledger.link_simplefin(self.owner, self.account, date(2026, 10, 1))
        self.alert_from(self.owner, 50_000)
        self.alert_from(self.partner, None)

    def alert_from(self, person, minor):
        AlertSettings.objects.update_or_create(
            person=person, defaults={"large_transaction_enabled": minor is not None, "large_transaction_minor": minor}
        )

    def file(self, *rows):
        with self.run_on_commit(execute=True):
            ledger.import_rows(self.owner, self.account, APPLE_CARD, list(rows))

    def sync(self, *rows):
        with self.run_on_commit(execute=True):
            ledger.sync(self.owner, self.connection, [(f"sf-{index}", row) for index, row in enumerate(rows)])

    def edit_link(self):
        row = Transaction.objects.get(account=self.account, status="active")
        return reverse("transaction-edit", args=[row.pk])


@pytest.fixture
def card(db, django_capture_on_commit_callbacks):
    return Card(django_capture_on_commit_callbacks)


def large_alerts(person):
    return Alert.objects.filter(recipient=person, kind="large_transaction")


def test_one_purchase_raises_one_large_transaction_alert_that_links_to_the_active_row(card):
    card.file(SOFA)
    first = large_alerts(card.owner).get()

    card.sync(SOFA)
    evaluate_recent_large_transactions()  # the daily pass looks at the new row again

    alert = large_alerts(card.owner).get()
    assert (alert.pk, alert.link) == (first.pk, card.edit_link())


def test_a_read_alert_stays_read_after_the_sync(card):
    card.file(SOFA)
    mark_alert_read(card.owner, large_alerts(card.owner).get().pk)

    card.sync(SOFA)

    assert large_alerts(card.owner).get().read_at is not None


def test_a_simplefin_row_that_replaced_nothing_still_raises_its_alert(card):
    card.file(SOFA)
    card.sync(SOFA, Row(SOFA.day, SOFA.amount_minor, "SYN SF SECOND SOFA", "", ""))
    assert large_alerts(card.owner).count() == 2


def test_a_purchase_below_the_threshold_when_imported_alerts_if_it_qualifies_at_the_sync(card):
    card.alert_from(card.owner, 100_000)
    card.file(SOFA)
    assert not large_alerts(card.owner).exists()

    card.alert_from(card.owner, 50_000)
    card.sync(SOFA)

    assert large_alerts(card.owner).get().link == card.edit_link()


def test_each_member_is_judged_on_their_own_alerts(card):
    card.file(SOFA)
    card.alert_from(card.partner, 50_000)

    card.sync(SOFA)

    assert large_alerts(card.owner).get().link == card.edit_link()
    assert large_alerts(card.partner).get().link == card.edit_link()


# The unusual-spending merchant alerts name a transaction too -----------------

LUNCHES = [Row(date(2026, 9, day), -1000, "SYN DINER", "", "") for day in (3, 8, 13, 18, 23)]
FEAST = Row(date(2026, 10, 5), -20_000, "SYN DINER", "", "")


def raise_unusual(card):
    october = date(2026, 10, 1)
    raise_unusual_alerts(card.owner, october, compute_unusual_flags(card.owner, october))
    alerts = Alert.objects.filter(recipient=card.owner, kind="unusual_spending", link__endswith="/edit/")
    return list(alerts.values_list("title", "link"))


@pytest.mark.parametrize("sent", ["SYN DINER", "SYNDINER DOWNTOWN"], ids=["same-name", "other-name"])
def test_an_unusual_charge_raises_one_alert(card, sent):
    card.file(*LUNCHES, FEAST)
    card.alert_from(card.owner, 15_000)
    assert [title for title, _link in raise_unusual(card)] == ["Unusual charge at SYN DINER"]

    card.sync(Row(FEAST.day, FEAST.amount_minor, sent, "", ""))

    active = Transaction.objects.get(account=card.account, status="active", transaction_date=FEAST.day)
    assert raise_unusual(card) == [("Unusual charge at SYN DINER", reverse("transaction-edit", args=[active.pk]))]


def test_a_new_merchant_raises_one_alert_though_simplefin_names_it_differently(card):
    card.file(SOFA)
    assert len(raise_unusual(card)) == 1

    card.sync(Row(SOFA.day, SOFA.amount_minor, "SYNSOFA HOME STORE", "", ""))

    assert raise_unusual(card) == [
        ("New merchant SYN SOFA above your large-transaction threshold", card.edit_link())
    ]


# The alert step while a sync replaces the row (#1047) -----------------------


@contextmanager
def really_commits(*, execute):
    """In a transaction=True test the alert steps run on their own when a file or sync commits."""
    yield


def _step_starts_during_the_sync(card):
    """The import is in, and its alert step starts just before the sync moves the row's alerts."""
    card.alert_from(card.owner, None)
    card.file(SOFA)
    card.alert_from(card.owner, 50_000)
    imported = Transaction.objects.filter(account=card.account)
    return run_during_sync(lambda: after_new_transactions(imported), lambda: card.sync(SOFA))


def _sync_starts_during_the_step(card):
    """The import's alert step has read the row as active and has not written the alert."""
    return run_sync_during(
        lambda: card.file(SOFA), lambda: card.sync(SOFA), module=alert_services, pause_at="_raise_large_alerts"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("race", [_step_starts_during_the_sync, _sync_starts_during_the_step])
@pytest.mark.parametrize("alone", [True, False], ids=["no-household", "household"])
def test_an_import_alert_step_during_a_sync_raises_one_alert(alone, race):
    card = Card(really_commits, alone=alone)

    assert race(card) == {"action": "ok", "sync": "ok"}

    alert = large_alerts(card.owner).get()
    assert (alert.link, alert.dedupe_key) == (card.edit_link(), f"large:{alert.link.split('/')[-3]}")
    evaluate_recent_large_transactions()
    assert large_alerts(card.owner).count() == 1


# The monthly review while a sync replaces the row (#1051) --------------------

OCTOBER = date(2026, 10, 1)


def _review(person):
    return store_monthly_review(person, OCTOBER, today=date(2026, 11, 3), force=True)


def _review_starts_during_the_sync(card, reader):
    """The sync has moved the row's alerts and has not retired the row: an alert written now stays behind."""
    return run_during_sync(
        lambda: _review(reader), lambda: card.sync(FEAST), pause_at="track_deleted_refund_counting"
    )


def _sync_starts_during_the_review(card, reader):
    """The review has worked out the unusual charges and has not written their alerts."""
    return run_sync_during(
        lambda: _review(reader), lambda: card.sync(FEAST), module=unusual_spending, pause_at="raise_unusual_alerts"
    )


def unusual_charge_links(person):
    return list(
        Alert.objects.filter(recipient=person, kind="unusual_spending", link__endswith="/edit/")
        .values_list("link", flat=True)
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("race", [_review_starts_during_the_sync, _sync_starts_during_the_review])
@pytest.mark.parametrize("who", ["no-household", "owner", "partner"])
def test_a_monthly_review_during_a_sync_raises_one_unusual_charge_alert(who, race, caplog):
    card = Card(really_commits, alone=who == "no-household")
    card.alert_from(card.owner, None)
    reader = card.partner if who == "partner" else card.owner
    card.file(*LUNCHES, FEAST)

    assert race(card, reader) == {"action": "ok", "sync": "ok"}

    active = Transaction.objects.get(account=card.account, status="active", transaction_date=FEAST.day)
    assert unusual_charge_links(reader) == [reverse("transaction-edit", args=[active.pk])]
    # A later review finds the purchase already alerted on.
    _review(reader)
    assert unusual_charge_links(reader) == [reverse("transaction-edit", args=[active.pk])]
    assert "DINER" not in caplog.text and "200.00" not in caplog.text and "20000" not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_an_opened_review_that_waited_for_another_returns_it_and_builds_none():
    card = Card(really_commits)
    card.file(*LUNCHES, FEAST)
    opened = {}

    def open_review(name):
        opened[name] = store_monthly_review(card.owner, OCTOBER, today=date(2026, 11, 3))

    # The first has worked out its facts and has not finished; the second found no review and waits.
    outcomes = run_sync_during(
        lambda: open_review("first"), lambda: open_review("second"),
        module=unusual_spending, pause_at="raise_unusual_alerts",
    )

    assert outcomes == {"action": "ok", "sync": "ok"}
    assert {name: wrote for name, (_review, wrote) in opened.items()} == {"first": True, "second": False}
    assert opened["second"][0].generated_at == opened["first"][0].generated_at


@pytest.mark.parametrize("force", [False, True], ids=["opened", "regenerated"])
def test_only_a_regenerated_review_is_built_again_after_the_wait(card, monkeypatch, force):
    card.file(*LUNCHES, FEAST)
    real = monthly_review.lock_ledger_writer

    def wait_while_another_request_stores_the_review(person):
        monkeypatch.setattr(monthly_review, "lock_ledger_writer", real)
        review, _wrote = store_monthly_review(person, OCTOBER, today=date(2026, 11, 3))
        MonthlyReview.objects.filter(pk=review.pk).update(ai_paragraph="Synthetic summary.")
        return real(person)

    monkeypatch.setattr(monthly_review, "lock_ledger_writer", wait_while_another_request_stores_the_review)

    review, wrote = store_monthly_review(card.owner, OCTOBER, today=date(2026, 11, 3), force=force)

    assert (wrote, review.ai_paragraph) == ((True, "") if force else (False, "Synthetic summary."))


# The monthly review while the large-purchase pass writes alerts about the same account (#1051) ---


@pytest.mark.django_db(transaction=True)
def test_a_review_and_the_large_purchase_pass_do_not_deadlock_over_a_missing_settings_row():
    """The review adds the member's settings row and then needs the account; the pass holds the account."""
    card = Card(really_commits)
    card.alert_from(card.owner, None)
    card.file(*LUNCHES, FEAST)
    card.alert_from(card.owner, 15_000)
    # Someone who has just joined: a settings row is only made on first use.
    AlertSettings.objects.filter(person=card.partner).delete()

    outcomes = run_sync_during(
        lambda: _review(card.partner), evaluate_recent_large_transactions,
        module=unusual_spending, pause_at="raise_unusual_alerts",
    )

    # The pass stands where the helper has a sync.
    assert outcomes == {"action": "ok", "sync": "ok"}
    assert large_alerts(card.owner).count() == 1
    assert not large_alerts(card.partner).exists()
    assert len(unusual_charge_links(card.partner)) == 1


def test_the_large_purchase_pass_writes_no_settings(card):
    card.file(SOFA)
    AlertSettings.objects.filter(person=card.partner).delete()
    Alert.objects.all().delete()

    evaluate_recent_large_transactions()

    assert large_alerts(card.owner).count() == 1
    assert not AlertSettings.objects.filter(person=card.partner).exists()
