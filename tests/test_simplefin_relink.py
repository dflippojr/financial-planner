"""An account that comes back under a new SimpleFIN id keeps its history, once (#837).

When a bank reconnects in SimpleFIN Bridge, its accounts can get new ids. The
member unlinks the old id and links the new one to the same app account. The
rows the old id supplied stay, so the new link must be possible after them, and
the days it reads again must not count twice. The steps go through the real
Connections page; only SimpleFIN's answer is replaced. Synthetic data only.
"""

import re
from html import unescape
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.csv_import.services import undo_import_batch
from finance.models import AccountLink, ImportBatch, SimpleFinConnection, Transaction
from finance.simplefin_services import SimpleFinError, save_account_links, sync_connection
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.test_simplefin import (
    account_payload,
    connect_owner,
    epoch,
    make_account,
    make_household,
    make_person,
    signed_in,
)

OLD, NEW = "sf-old", "sf-new"
HEADER = b"Date,Reference Number,Payee Name,Memo,Amount,Category Name,Transaction Number\n"


def txn(txn_id, day, amount="-10.00", description="Synthetic Grocer"):
    return {"id": txn_id, "posted": epoch(day.year, day.month, day.day), "amount": amount, "description": description}


def march(day):
    return date(2026, 3, day)


def huntington(*rows):
    """A bank file; its descriptions differ from SimpleFIN's, as a real bank's do."""
    return HEADER + b"".join(
        f"{day:%m/%d/%Y},R{n},{payee},Purchase,{amount},Food,T-{n}\n".encode()
        for n, (day, amount, payee) in enumerate(rows, 1)
    )


class Bank:
    """One synthetic account whose SimpleFIN id the bank can change, used through the Connections page."""

    def __init__(self, monkeypatch, settings):
        settings.SIMPLEFIN_SYNC_MIN_INTERVAL_SECONDS = 1
        self.monkeypatch = monkeypatch
        self.owner = make_person("owner")
        make_household(self.owner)
        self.account = make_account(self.owner)
        self.connection = connect_owner(self.owner, monkeypatch)
        self.client = signed_in(self.owner)

    def sends(self, account_id, *transactions, **fields):
        payload = account_payload(account_id=account_id, transactions=list(transactions))
        payload["accounts"][0].update(fields)
        self.monkeypatch.setattr("finance.simplefin_services.fetch_accounts", lambda *args, **kwargs: payload)

    def _ready(self):
        """The 15-minute wait between requests is over."""
        SimpleFinConnection.objects.update(last_sync_at=None)

    def sync(self):
        self._ready()
        return sync_connection(self.owner, self.connection.pk, ignore_rate_limit=True)["imported"]

    def link(self, account_id, cutover=None, **extra):
        """Save the link form as a member does; the page syncs at once."""
        self._ready()
        return self.client.post(reverse("simplefin-connections"), {
            "intent": "link", "sf_id_0": f"CON-1:{account_id}", "action_0": "link",
            "account_id_0": str(self.account.pk), "cutover_0": cutover.isoformat() if cutover else "", **extra,
        }, follow=True)

    def unlink_old(self):
        """Unlink under "No longer reported by SimpleFIN"."""
        response = self.client.post(reverse("simplefin-connections"), {
            "intent": "orphans", "orphan_id_0": f"CON-1:{OLD}", "orphan_action_0": "unlink",
        }, follow=True)
        assert "Its transactions were kept." in response.content.decode()

    def reconnects(self, *transactions, **fields):
        """The bank comes back as a new account; the next read lists only that one, and the old link goes."""
        self.sends(NEW, *transactions, **fields)
        self.sync()
        self.unlink_old()

    def import_file(self, *rows):
        return ledger.import_file(self.owner, self.account, huntington(*rows), profile="huntington")

    def rows(self):
        return Transaction.objects.filter(account=self.account, status=Transaction.Status.ACTIVE)

    def days(self):
        return sorted(self.rows().values_list("transaction_date", flat=True))

    def totals(self):
        amounts = list(self.rows().values_list("amount_minor", flat=True))
        return len(amounts), sum(amounts)

    def cutover(self):
        return AccountLink.objects.filter(account=self.account).values_list("cutover_date", flat=True).first()


@pytest.fixture
def bank(db, monkeypatch, settings):
    return Bank(monkeypatch, settings)


def _text(response):
    return " ".join(re.sub(r"<[^>]+>", " ", response.content.decode()).split())


def _history(prefix, count=30):
    return [txn(f"{prefix}-{n}", march(1) + timedelta(days=n)) for n in range(count)]


# The body of the issue: a file covers the gap, and every date was refused.

def test_a_new_id_links_after_a_file_that_covered_the_gap(bank):
    bank.sends(OLD, txn("x1", march(2)), txn("x2", march(5)))
    bank.link(OLD, march(1))
    after_gap = [txn("y1", march(5)), txn("y2", march(9)), txn("y3", march(12)), txn("y4", march(14))]
    bank.reconnects(*after_gap)
    bank.import_file((march(8), "-7.00", "SHOP 1"), (march(9), "-10.00", "GROCER 2"))

    bank.link(NEW, march(10))

    assert bank.cutover() == march(10)
    assert bank.days() == [march(2), march(5), march(8), march(9), march(12), march(14)]
    assert bank.sync() == 0


# The comment of the issue: no gap, and the history was imported a second time.

@pytest.mark.parametrize("cutover", [march(1), march(15), None], ids=["named-by-main", "middle", "blank"])
def test_the_overlap_of_a_new_id_is_not_imported_again(bank, cutover):
    bank.sends(OLD, *_history("x"))
    bank.link(OLD, march(1))
    assert bank.totals() == (30, -30000)
    bank.reconnects(*_history("y"))

    bank.link(NEW, cutover, overlap="again")

    assert bank.cutover() == (cutover or march(31))
    assert bank.totals() == (30, -30000)
    for _ in range(2):
        assert bank.sync() == 0
    assert bank.totals() == (30, -30000)


def _dates_named(text):
    return [date.fromisoformat(day) for day in re.findall(r"\d{4}-\d{2}-\d{2}", text)]


def test_every_date_a_message_of_the_flow_names_keeps_the_history_once(bank):
    """Follow each date the page names after a save, as a member would, until the link is saved."""
    history = [txn(f"x{n}", march(day), "-20.00") for n, day in enumerate((3, 6, 9))]
    bank.sends(OLD, *history)
    bank.link(OLD, march(1))
    bank.reconnects(*[{**row, "id": f"y{row['id']}"} for row in history])

    tried, waiting = set(), [march(20)]
    while waiting:
        day = waiting.pop()
        tried.add(day)
        page = bank.link(NEW, day)
        bank.link(NEW, day, overlap="again")
        assert bank.totals() == (3, -6000), day
        AccountLink.objects.all().delete()
        question = re.search(r'id="simplefin-overlap".*?</section>', page.content.decode(), re.S)
        shown = [str(message) for message in page.context["messages"]] + [question.group() if question else ""]
        waiting += [named for named in _dates_named(" ".join(shown)) if named not in tried]


# Two real purchases that look the same.

@pytest.mark.parametrize("stored", [0, 1, 2])
@pytest.mark.parametrize("reverse_order", [False, True])
def test_two_equal_purchases_of_the_new_id_both_count(bank, stored, reverse_order):
    bank.sends(OLD, txn("x0", march(1), "-1.00"), *[txn(f"x-same-{n}", march(4)) for n in range(stored)])
    bank.link(OLD, march(1))
    feed = [txn("y0", march(1), "-1.00"), txn("y-same-0", march(4)), txn("y-same-1", march(4))]
    bank.reconnects(*feed)
    bank.link(NEW, march(1), overlap="again")
    assert bank.totals() == (3, -2100)
    bank.sends(NEW, *(reversed(feed) if reverse_order else feed))
    assert bank.sync() == 0
    assert bank.totals() == (3, -2100)


def test_an_equal_purchase_that_posts_later_still_counts(bank):
    bank.sends(OLD, txn("x1", march(4)))
    bank.link(OLD, march(1))
    bank.reconnects(txn("y1", march(4)))
    bank.link(NEW, march(1), overlap="again")
    assert bank.totals() == (1, -1000)
    bank.sends(NEW, txn("y2", march(4)), txn("y1", march(4)))
    assert [bank.sync(), bank.sync()] == [1, 0]
    assert bank.totals() == (2, -2000)


def test_a_different_purchase_of_the_same_day_and_amount_counts(bank):
    bank.sends(OLD, txn("x1", march(4), description="Synthetic Bakery"))
    bank.link(OLD, march(1))
    bank.reconnects(txn("x1", march(4), description="Synthetic Grocer"))
    bank.link(NEW, march(1), overlap="again")
    assert bank.totals() == (2, -2000)


def test_an_id_the_new_feed_repeats_is_matched_once(bank):
    bank.sends(OLD, txn("x1", march(4)))
    bank.link(OLD, march(1))
    bank.reconnects(txn("y1", march(4)), txn("y1", march(4)))
    bank.link(NEW, march(1), overlap="again")
    assert bank.totals() == (1, -1000)


# What happens to the old rows afterwards.

def test_a_corrected_old_row_still_matches_its_new_copy(bank):
    bank.sends(OLD, txn("x1", march(4)))
    bank.link(OLD, march(1))
    row = bank.rows().get()
    correct_transaction(bank.owner, row, {
        "transaction_date": march(6), "description": row.description, "amount": Decimal("-12.34"),
    })
    bank.reconnects(txn("y1", march(4)))
    bank.link(NEW, march(1), overlap="again")
    assert bank.totals() == (1, -1234)


def test_rows_from_before_ids_were_stored_count_as_an_earlier_id(bank):
    bank.sends(OLD, txn("x1", march(4)))
    bank.link(OLD, march(1))
    ImportBatch.objects.filter(account=bank.account).update(simplefin_account_id="")
    bank.reconnects(txn("y1", march(4)), txn("y2", march(8)))
    bank.link(NEW, march(1), overlap="again")
    assert bank.totals() == (2, -2000)


def test_undoing_the_old_imports_lets_the_new_id_supply_their_days(bank):
    bank.sends(OLD, *_history("x", 5))
    bank.link(OLD, march(1))
    bank.reconnects(*_history("y", 5))
    bank.link(NEW, march(1), overlap="again")
    for batch in ImportBatch.objects.filter(account=bank.account, simplefin_account_id=f"CON-1:{OLD}"):
        undo_import_batch(bank.owner, bank.account.pk, batch.pk)
    assert [bank.sync(), bank.sync()] == [5, 0]
    assert bank.totals() == (5, -5000)


def test_going_back_to_the_first_id_counts_every_row_once(bank):
    bank.sends(OLD, *_history("x", 5))
    bank.link(OLD, march(1))
    bank.reconnects(*_history("y", 8))
    bank.link(NEW)
    assert bank.totals() == (8, -8000)
    AccountLink.objects.all().delete()
    bank.sends(OLD, *_history("x", 10))
    save_account_links(bank.owner, bank.connection.pk, [{
        "simplefin_account_id": f"CON-1:{OLD}", "action": "link", "account_id": bank.account.pk,
        "cutover_date": march(1),
    }])
    assert [bank.sync(), bank.sync()] == [2, 0]
    assert bank.totals() == (10, -10000)


def test_a_converted_row_matches_by_the_amount_the_bank_sent(bank, monkeypatch):
    """The rate for a day can be published after its row synced, so the dollar amount may differ (#441)."""
    from finance.fx_rates import Rate

    rate = {"value": Decimal("1.10")}
    monkeypatch.setattr("finance.simplefin_services.RateBook.load", lambda *args: None)
    monkeypatch.setattr("finance.simplefin_services.RateBook.rate_on",
                        lambda self, currency, day: Rate(rate["value"], day))
    bank.sends(OLD, txn("x1", march(4)), currency="EUR")
    bank.link(OLD, march(1))
    assert bank.totals() == (1, -1100)
    rate["value"] = Decimal("1.20")
    bank.reconnects(txn("y1", march(4), "-10.0"), txn("y2", march(4), "-11.00"), currency="EUR")
    bank.link(NEW, march(1), overlap="again")
    assert bank.totals() == (2, -1100 - 1320)


# A file import after the relink.

def test_a_file_for_days_before_the_new_cutover_does_not_repeat_the_old_ids_rows(bank):
    bank.sends(OLD, txn("x1", march(4)), txn("x2", march(5), "-20.00"))
    bank.link(OLD, march(1))
    bank.reconnects()
    bank.link(NEW)
    assert bank.cutover() == march(6)
    rows = [(march(3), "-5.00", "BAKERY"), (march(4), "-10.00", "GROCER"), (march(4), "-10.00", "GROCER"),
            (march(5), "-20.00", "SHOP")]
    result = bank.import_file(*rows)
    assert (result.new_count, result.duplicate_count) == (2, 2)
    assert bank.totals() == (4, -4500)
    assert bank.import_file(*rows).new_count == 0


def test_the_file_a_capped_first_sync_asks_for_does_not_repeat_the_old_ids_rows(bank):
    """Bridge sends 90 days; the sync then asks for a file for the days before them (#640)."""
    today = timezone.localdate()
    old_day, gap_day, new_day = today - timedelta(days=120), today - timedelta(days=110), today - timedelta(days=5)
    bank.sends(OLD, txn("x1", old_day))
    bank.link(OLD, old_day)
    capped = [{"code": "gen.api", "msg": "Requested date range exceeds limit of 90 days and was capped."}]
    bank.reconnects(txn("y1", new_day, "-3.00"))
    payload = account_payload(account_id=NEW, transactions=[txn("y1", new_day, "-3.00")])
    payload["errlist"] = capped
    bank.monkeypatch.setattr("finance.simplefin_services.fetch_accounts", lambda *args, **kwargs: payload)
    bank.link(NEW)
    assert bank.cutover() > gap_day
    bank.connection.refresh_from_db()
    assert "Import a file for the days before it." in bank.connection.last_sync_result
    bank.import_file((old_day, "-10.00", "GROCER"), (gap_day, "-2.00", "SHOP"))
    assert bank.totals() == (3, -1500)


# What the member sees.

def test_an_overlap_is_shown_before_anything_is_saved(bank):
    bank.sends(OLD, *_history("x", 9))
    bank.link(OLD, march(1))
    bank.reconnects(*_history("y", 12))

    page = bank.link(NEW, march(4))

    text = _text(page)
    assert "Nothing is saved yet" in text
    assert "6 transactions from 2026-03-04 to 2026-03-09" in text
    assert "start on 2026-03-10" in text
    assert not AccountLink.objects.exists()
    assert bank.totals() == (9, -9000)
    assert 'name="cutover_0" value="2026-03-04"' in page.content.decode()

    bank.link(NEW, march(4), overlap="after")
    assert bank.cutover() == march(10)
    assert bank.totals() == (12, -12000)


def test_no_start_day_is_offered_that_the_save_would_refuse(bank):
    """The new id's own row on 2026-03-05 bounds its cut-over, so it cannot start after the old rows (#671)."""
    bank.sends(OLD, *_history("x", 9))
    bank.link(OLD, march(1))
    bank.reconnects(*_history("y", 9), txn("y-own", march(5), "-2.00"))
    bank.link(NEW, march(4), overlap="again")
    assert bank.totals() == (10, -9200)

    page = bank.link(NEW, march(3))

    assert "7 transactions from 2026-03-03 to 2026-03-09" in _text(page)
    assert "start on" not in _text(page)
    assert "Start after them" not in _text(page)
    assert "Nothing is saved yet" in _text(bank.link(NEW, march(3), overlap="after"))
    assert bank.cutover() == march(4)
    bank.link(NEW, march(3), overlap="again")
    assert bank.cutover() == march(3)
    assert bank.totals() == (10, -9200)


def test_a_date_after_the_old_rows_needs_no_question(bank):
    bank.sends(OLD, *_history("x", 9))
    bank.link(OLD, march(1))
    bank.reconnects(*_history("y", 12))
    assert "Nothing is saved yet" not in _text(bank.link(NEW, march(10)))
    assert bank.cutover() == march(10)


def test_after_an_undo_a_blank_date_says_from_which_day_rows_come(bank):
    bank.sends(OLD, *_history("x", 3))
    bank.link(OLD, march(1))
    bank.reconnects(*_history("y", 3))
    for batch in ImportBatch.objects.filter(account=bank.account):
        undo_import_batch(bank.owner, bank.account.pk, batch.pk)

    page = bank.link(NEW)

    today = timezone.localdate()
    assert bank.totals() == (0, 0)
    assert f"Synthetic Checking: transactions dated {today.isoformat()} or later come from this SimpleFIN link" in _text(page)
    # An unchanged link is not announced again.
    assert "come from this SimpleFIN link" not in _text(bank.link(NEW, today))


def test_the_start_day_is_said_when_the_sync_waits_or_fails(bank, monkeypatch):
    bank.sends(OLD)
    monkeypatch.setattr(bank, "_ready", lambda: None)
    SimpleFinConnection.objects.update(last_sync_at=timezone.now())
    page = bank.link(OLD, march(2))
    assert "They sync on the next scheduled run" in _text(page)
    assert "transactions dated 2026-03-02 or later" in _text(page)

    def down(*args, **kwargs):
        raise SimpleFinError("SimpleFIN could not be reached.")

    SimpleFinConnection.objects.update(last_sync_at=None)
    monkeypatch.setattr("finance.simplefin_services.fetch_accounts", down)
    page = bank.link(OLD, march(1))
    assert "SimpleFIN could not be reached." in _text(page)
    assert "transactions dated 2026-03-01 or later" in _text(page)


# A purchase of the last synced day that the earlier id never sent (#1118).

MAY_BE_MISSING = "can be missing"


def _late_purchase(bank):
    """The old id sends one of two equal purchases of 9 March; the bank then comes back under a new id with both."""
    bank.sends(OLD, txn("x1", march(8), "-20.00"), txn("x2", march(9)))
    bank.link(OLD, march(1))
    bank.reconnects(txn("y1", march(8), "-20.00"), txn("y2", march(9)), txn("y3", march(9)), txn("y4", march(12), "-3.00"))


def test_a_blank_start_date_says_that_the_last_synced_day_can_be_incomplete(bank):
    _late_purchase(bank)

    text = unescape(_text(bank.link(NEW)))

    assert bank.cutover() == march(10)
    assert bank.totals() == (3, -3300)
    assert ("Synthetic Checking: a purchase that posted on 2026-03-09 after the last sync of the earlier link can be missing. "
            "To bring it in, import the bank's file for that day: what SimpleFIN or a file already supplied is left out as a "
            "duplicate, but a purchase you added by hand in other words is not.") in text
    # What the page asks for brings the missing one only.
    bank.import_file((march(8), "-20.00", "SHOP"), (march(9), "-10.00", "GROCER"), (march(9), "-10.00", "GROCER"))
    assert bank.totals() == (4, -4300)
    assert bank.sync() == 0
    assert bank.totals() == (4, -4300)


def test_a_typed_start_date_says_nothing_about_the_last_synced_day(bank):
    _late_purchase(bank)
    assert MAY_BE_MISSING not in _text(bank.link(NEW, march(10)))
    assert bank.cutover() == march(10)
    assert bank.totals() == (3, -3300)


def test_the_days_up_to_a_later_start_are_named_too(bank):
    """A row entered by hand after the last sync moves the start past days nothing supplied."""
    _late_purchase(bank)
    assert bank.client.post(reverse("transaction-add"), {
        "account": bank.account.pk, "transaction_date": "2026-03-11", "direction": "out", "amount": "1.00",
        "description": "Cash", "category": "", "note": "",
    }).status_code == 302
    text = _text(bank.link(NEW))
    assert bank.cutover() == march(12)
    assert "a purchase that posted from 2026-03-09 to 2026-03-11 after the last sync of the earlier link can be missing" in text


def test_a_file_past_the_last_synced_day_leaves_nothing_to_say(bank):
    _late_purchase(bank)
    bank.import_file((march(8), "-20.00", "SHOP"), (march(9), "-10.00", "GROCER"), (march(9), "-10.00", "GROCER"),
                     (march(12), "-3.00", "KIOSK"))
    assert bank.totals() == (4, -4300)
    assert MAY_BE_MISSING not in _text(bank.link(NEW))
    assert bank.totals() == (4, -4300)


def test_a_first_link_and_a_saved_one_say_nothing_about_an_earlier_link(bank):
    bank.sends(OLD, txn("x1", march(9)))
    bank.import_file((march(2), "-1.00", "KIOSK"))
    assert MAY_BE_MISSING not in _text(bank.link(OLD))
    assert MAY_BE_MISSING not in _text(bank.link(OLD))


# The refusals of #671 still hold for the rows of the link being saved, and for file rows.

def test_the_new_links_own_rows_and_file_rows_still_bound_its_cutover(bank):
    bank.sends(OLD, txn("x1", march(2)))
    bank.link(OLD, march(1))
    bank.reconnects(txn("y1", march(8)), txn("y2", march(9)))
    bank.import_file((march(5), "-7.00", "SHOP"))
    assert "after 2026-03-05" in _text(bank.link(NEW, march(4)))
    assert not AccountLink.objects.exists()
    bank.link(NEW, march(6))
    assert "on or before 2026-03-08" in _text(bank.link(NEW, march(9)))
    assert bank.cutover() == march(6)
    assert Counter(bank.days()) == Counter([march(2), march(5), march(8), march(9)])
