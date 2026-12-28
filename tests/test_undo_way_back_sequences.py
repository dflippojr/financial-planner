"""Whatever an import page says after a SimpleFIN undo is true when a member does exactly that.

Each seed draws purchases and a member's steps over some days: syncs, files,
undos, unlinking and linking again. After an undo the test reads the text on
the page and follows it to the letter, through the pages, or ignores it. The
purchases it drew are the only thing it knows about the right ledger:

- no purchase ever counts more often than it was made. Purchases of one day and
  amount are counted together, since files and SimpleFIN are compared by these
  alone; a row added by hand must be right by name as well;
- the text before the undo names the same rows and the same way back as after it;
- a purchase a file had stored is named by its day, and counts again, by name,
  once the text was followed; the only exceptions are the two documented gaps,
  a purchase the file had skipped and one with a look-alike of its day and amount;
- a purchase of 0.00 that only adding by hand would bring back is said to need no
  entry instead, nothing of 0.00 is listed, and the undo did not change the total
  when it says so of every row;
- Add transaction takes every row the page lists, exactly as listed.

Bridge sends 90 days and moves on: some purchases are 80 to 92 days old, and up
to a week passes between an undo and the step its text asks for, with the
scheduled syncs at 06:30 that the computer was on for. A sync the page promised
may itself come that late.

UNDO_WAY_BACK_SEEDS="0:400" runs other seeds. Synthetic data only.
"""

import os
import random
import re
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from html import unescape

import pytest
from django.urls import reverse
from django.utils import timezone

from finance.models import AccountLink, ImportBatch, SimpleFinConnection, Transaction
from finance.simplefin_services import disconnect_connection
from finance.transaction_services import correct_transaction
from tests.properties import harness as ledger
from tests.test_simplefin import connect_owner, make_account, signed_in
from tests.test_simplefin_relink import NEW, OLD, _text, huntington, txn
from tests.test_undo_replaced_file_rows import SHOWN_ONCE, Undo, capped_bridge, local

FIRST, LAST = (int(part) for part in os.environ.get("UNDO_WAY_BACK_SEEDS", "0:40").split(":"))
AMOUNTS = ("-10.00", "-20.00", "5.00", "0.00")
CARD_HEADER = "Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
NAMED = re.compile(r"(\d+) (?:removed )?rows? dated ([-0-9, and]+?(?: more days?)?) (?:(?:is|are) still marked as covered by|from) "
                   r"the (?:Huntington Bank|Capital One) import for (\S+) to ([-0-9]+)")
LATER = ("If SimpleFIN or a file import has brought one of them since this undo, do not add it. "
         "If one comes after you added it, delete the one you added. "
         "SimpleFIN may describe it differently, so compare the day and amount.")
BACK = {
    "sync, or import first": r"The next SimpleFIN sync brings (?:it|them) back\. To unlink the account or disconnect before that, import that file again first",
    "sync only": r"The next SimpleFIN sync brings (?:it|them) back\. Wait for it before you unlink",
    "import while linked": r"Import that file again to restore (?:it|them), before you unlink",
    "by hand": r"Do not import that file again, because it can count other rows twice\. (?:Add (?:it|them) by hand|.* imported as 0\.00, so )",
    # The two texts of the first version of this page; a run on that version is the control.
    "sync, or import after": r"The next SimpleFIN sync brings (?:it|them) back\. If you unlink the account or disconnect first, import that file again\.",
    "import": r"Import that file again to restore (?:it|them)\.",
}


NO_ENTRY = re.compile(r"(That row was|Those rows were|(\d+) of those rows (?:was|were)) imported as 0\.00, so "
                      r"(?:it changes no total and needs no entry|they change no total and need no entry)\."
                      r"( Add the other (?:row|\d+ rows) by hand instead)?")


class Purchase:
    def __init__(self, number, posted, made, amount, name, same_words):
        self.number, self.posted, self.made, self.amount, self.name = number, posted, made, amount, name
        self.same_words = same_words
        # The day SimpleFIN first sends it; paid in cash, so neither the bank nor a file knows it.
        self.sent, self.cash = posted, False


class Member:
    """A member of one account, who knows their purchases and can read."""

    def __init__(self, bank, seed, monkeypatch):
        self.bank, self.draw, self.monkeypatch = bank, random.Random(seed), monkeypatch
        self.today = timezone.localdate()
        # Days that passed between an undo and the step after it, on top of the calendar of the test.
        self.passed = 0
        self.card = self.draw.random() < 0.3
        if self.card:
            bank.account = make_account(bank.owner, name="Synthetic Card", account_type="credit_card")
        self.purchases = []
        # Half of the members have mostly purchases near the end of the 90 days.
        self.old = self.draw.random() < 0.5
        for number in range(self.draw.randint(3, 7)):
            if self.purchases and self.draw.random() < 0.2:
                twin = self.draw.choice(self.purchases)
                self.purchases.append(Purchase(number, twin.posted, twin.made, twin.amount, twin.name, twin.same_words))
                continue
            edge = self.old and self.draw.random() < 0.7
            posted = self.today - timedelta(
                days=self.draw.randint(80, 92) if edge else self.draw.choice([2, 3, 4, 5, 6, 7, 95]))
            amount = self.draw.choice(AMOUNTS)
            if self.purchases and self.draw.random() < 0.3:
                other = self.draw.choice(self.purchases)
                posted, amount = other.posted, other.amount
            made = posted - timedelta(days=self.draw.randint(0, 2) if self.card else 0)
            self.purchases.append(Purchase(number, posted, made, amount, f"SHOP{number}",
                                           self.draw.random() < 0.25))
            self.purchases[-1].sent += timedelta(days=self.draw.random() < 0.25)
            if edge:
                # Banks may send their older days only some time after the account was linked, so a file has them first.
                self.purchases[-1].sent = self.today - timedelta(days=self.draw.randint(3, 7))
            self.purchases[-1].cash = self.draw.random() < 0.08 and amount != "0.00"
        self.sf_id = OLD
        self.true = Counter(purchase.name for purchase in self.purchases)
        self.files = {}
        self.log = []
        self.seen = Counter()

    # What the member can do.

    def at(self, days_ago, *clock_time):
        self.days_ago = days_ago
        self.clock = self.today - timedelta(days=days_ago - self.passed)
        moment = local(self.clock, *(clock_time or (20,)))
        self.monkeypatch.setattr(timezone, "now", lambda: moment)

    def wait(self, days, syncs):
        """`days` pass; each morning is a scheduled sync at 06:30 if `syncs(days left)` says the computer is on."""
        for left in reversed(range(days)):
            self.passed += 1
            self.at(self.days_ago, 6, 30)
            if self.linked() and syncs(left):
                self.sync()
                self.log.append(f"    {self.clock} 06:30 synced")
                self.delete_what_came_later("sync")
        if days:
            self.at(self.days_ago)
            self.bank.client = signed_in(self.bank.owner)

    def posted(self):
        return [purchase for purchase in self.purchases if purchase.posted <= self.clock and not purchase.cash]

    def feed(self):
        """What the bank has, in SimpleFIN's words, now and then the file's own; Bridge cuts it at 90 days."""
        def words(purchase):
            if not purchase.same_words:
                return f"Sf {purchase.name.lower()}"
            return purchase.name if self.card else f"{purchase.name} - Purchase"
        return [txn(f"{self.sf_id}-{p.number}", p.posted, p.amount, words(p)) for p in self.posted()
                if p.sent <= self.clock]

    def linked(self):
        return AccountLink.objects.filter(account=self.bank.account).exists()

    def sync(self):
        capped_bridge(self.monkeypatch, lambda: (self.sf_id, self.feed()))
        self.bank.sync()

    def link(self):
        if not SimpleFinConnection.objects.exists():
            self.bank.connection = connect_owner(self.bank.owner, self.monkeypatch)
        if self.draw.random() < 0.4:
            # The bank comes back under a new id (#837).
            self.sf_id = NEW if self.sf_id == OLD else OLD
        self.sync()
        self.bank.link(self.sf_id, self.today - timedelta(days=120), overlap="again")

    def unlink(self):
        if self.draw.random() < 0.5:
            # The page asks for a recent sign-in, which a moved clock does not have.
            disconnect_connection(self.bank.owner, self.bank.connection.pk)
        else:
            self.bank.client.post(reverse("simplefin-connections"), {
                "intent": "link", "sf_id_0": f"CON-1:{self.sf_id}", "action_0": "ignore",
            })
        assert not self.linked()

    def import_file(self, content=None):
        if content is None:
            first = self.clock - timedelta(days=self.draw.choice([2, 200, 200, 200] if self.old else [2, 4, 200]))
            # An export is cut by the day it shows, which for a card is not the posted day.
            rows = [p for p in self.posted() if p.made >= first]
            if not rows:
                return
            if self.card:
                content = CARD_HEADER + "".join(
                    f"{p.made},{p.posted},0000,{p.name},Merchandise,"
                    + (f"{p.amount[1:]},\n" if p.amount[0] == "-" else f",{p.amount}\n") for p in rows)
                content = content.encode()
            else:
                content = huntington(*[(p.posted, p.amount, p.name) for p in rows])
        result = ledger.import_file(self.bank.owner, self.bank.account, content,
                                    profile="capital_one" if self.card else "huntington")
        batch = result.batch
        self.files[str(batch.date_range_start), str(batch.date_range_end)] = content

    def active_files(self):
        ranges = ImportBatch.objects.filter(
            account=self.bank.account, status="active", source__in=("huntington", "capital_one")
        ).values_list("date_range_start", "date_range_end")
        return [self.files[str(start), str(end)] for start, end in ranges]

    def correct(self):
        """Change the amount of a row, which no import or sync may take for another purchase (#1031)."""
        rows = list(self.bank.rows().exclude(import_batch__source="manual").order_by("pk"))
        if rows:
            row = self.draw.choice(rows)
            correct_transaction(self.bank.owner, row, {
                "transaction_date": row.transaction_date, "description": row.description,
                "amount": Decimal(row.amount_minor - 1) / 100})

    def enter_cash(self):
        for purchase in self.purchases:
            if purchase.cash and purchase.posted == self.clock:
                self.add(purchase.made, purchase.amount.lstrip("-"), "out" if purchase.amount[0] == "-" else "in", purchase.name)

    def add(self, day, amount, direction, description):
        """Fill in Add transaction, and check its answer and the row it stored."""
        entries = self.bank.rows().filter(import_batch__source="manual")
        known = set(entries.values_list("pk", flat=True))
        reply = self.bank.client.post(reverse("transaction-add"), {
            "account": self.bank.account.pk, "transaction_date": str(day), "direction": direction,
            "amount": amount, "description": description, "category": "", "note": ""})
        assert reply.status_code == 302, f"the form refused {day}, {description}, {amount}: {_text(reply)}"
        [entry] = entries.exclude(pk__in=known)
        assert (str(entry.transaction_date), entry.description) == (str(day), description)
        assert entry.amount_minor == int(Decimal(amount) * 100) * (-1 if direction == "out" else 1)

    # What the ledger shows.

    def counts(self):
        shown = Counter(re.search(r"SHOP\d+", description.upper()).group()
                        for description in self.bank.rows().values_list("description", flat=True))
        twice = self.per_day_and_amount(shown) - self.per_day_and_amount(self.true)
        assert not twice, f"counted twice: {twice}\n" + "\n".join(self.log)
        return shown

    def per_day_and_amount(self, names):
        """The counts of `names`, a Counter, by posted day and amount."""
        places = {purchase.name: (str(purchase.posted), purchase.amount) for purchase in self.purchases}
        counts = Counter()
        for name, count in names.items():
            counts[places[name]] += count
        return counts

    def delete_what_came_later(self, step):
        """Do what the list of rows to add by hand says about later copies."""
        for row in self.bank.rows().filter(import_batch__source="manual"):
            name = re.search(r"SHOP\d+", row.description.upper()).group()
            if sum(name in text.upper() for text in self.bank.rows().values_list("description", flat=True)) > self.true[name]:
                self.bank.client.post(reverse("transaction-delete", args=[row.pk]))
                self.seen["hand entry deleted after " + ("a file import" if step == "file" else "SimpleFIN") + " brought it"] += 1

    # Undo, read, follow.

    def undo(self, source):
        batches = list(self.bank.batches().exclude(source="manual").filter(
            transactions__status="active").distinct()) if source == "simplefin" else list(
            ImportBatch.objects.filter(
                account=self.bank.account, status="active", source__in=("huntington", "capital_one")).order_by("pk"))
        if not batches:
            return
        batch = self.draw.choice(batches)
        if self.old and self.draw.random() < 0.6:
            batch = min(batches, key=lambda found: found.date_range_start)
        before, (_rows, total) = self.counts(), self.bank.totals()
        [announced] = [warnings for found, warnings in self.bank.page().context["undoable_imports"] if found.pk == batch.pk]
        response = self.bank.undo(batch)
        self.log.append(f"{self.clock} undo {source} {batch.date_range_start}..{batch.date_range_end}")
        after = self.counts()
        if source != "simplefin":
            text = _text(response)
            assert "Rows to add by hand" not in text and SHOWN_ONCE not in text and not announced
            return
        warnings = [unescape(re.sub(r"\s+", " ", text).strip()) for text in re.findall(
            r'<div role="alert" class="alert alert-warning mb-4">(.*?)</div>', response.content.decode(), re.S)]
        replaced = [text for text in warnings if "had replaced" in text]
        assert [self.read(text) for text in announced] == [self.read(text) for text in replaced], (
            f"announced {announced}\nthen said {replaced}\n" + "\n".join(self.log))
        self.log += [f"    says: {text}" for text in warnings]
        named = self.check_nothing_unsaid(before - after, warnings)
        if not warnings:
            return
        if (not self.rows_named(warnings, self.no_entry)
                and self.rows_named(warnings, lambda _text: 0) == (before - after).total()):
            assert self.bank.totals()[1] == total, "\n".join(self.log)
            self.seen["needs no entry: the total did not change"] += 1
        if self.draw.random() < 0.2:
            self.seen["ignored"] += 1
            return
        self.follow(warnings, response, before, after)
        shown = self.counts()
        lost = [name for name in named if shown[name] < before[name]]
        zero = {purchase.name for purchase in self.purchases if purchase.amount == "0.00"}
        if any(self.no_entry(text) for text in warnings):
            lost = [name for name in lost if name not in zero]
        assert not lost, f"{lost} named, but not back\n" + "\n".join(self.log)

    @staticmethod
    def read(text):
        """(the rows and the file a warning names, its way back)."""
        [way] = [way for way, pattern in BACK.items() if re.search(pattern, text)]
        return NAMED.search(text).groups(), way

    @staticmethod
    def no_entry(text):
        """How many of the rows a warning names it says need no entry."""
        said = NO_ENTRY.search(text)
        if not said:
            assert "0.00" not in text, text
            return 0
        rows = int(NAMED.search(text)[1])
        count = int(said[2]) if said[2] else rows
        assert ("by hand" in text) == bool(said[3]) == (count < rows), text
        return count

    @staticmethod
    def rows_named(warnings, without):
        """How many rows the warnings name, less `without(text)` of each one."""
        rows = [(text, int(NAMED.search(text)[1]) - without(text)) for text in warnings]
        # Each file that covers a removed row names it (#796), so those warnings may share their rows.
        return sum(count for text, count in rows if "had replaced" in text) + max(
            (count for text, count in rows if "had replaced" not in text), default=0)

    def check_nothing_unsaid(self, gone, warnings):
        """The purchases the undo took away that the text has to name, after checking that it names their days."""
        said = " ".join(NAMED.search(text)[2] for text in warnings)
        named = []
        for name in gone:
            [purchase, *_] = [p for p in self.purchases if p.name == name]
            stored = Transaction.objects.filter(
                account=self.bank.account, description__startswith=name, import_batch__status="active",
                import_batch__source__in=("huntington", "capital_one")).count()
            # Cash entered by hand is compared by the day in the file, which a card row's posted day follows.
            alike = {p.name for p in self.purchases if p.amount == purchase.amount and (
                p.posted == purchase.posted or (p.cash and p.made == purchase.made))}
            if not any(name.encode() in content for content in self.active_files()):
                self.seen["not named: only SimpleFIN ever had it"] += 1
            elif len(alike) > 1:
                self.seen["has a look-alike of its day and amount"] += 1
            elif stored < self.true[name]:
                self.seen["a file had skipped it"] += 1
            else:
                assert str(purchase.made) in said, f"{name} is gone without a word\n" + "\n".join(self.log)
                self.seen["named, by its day"] += 1
                named.append(name)
        return named

    def follow(self, warnings, response, before, after):
        """Do what every warning on the page says, in any order, up to a week later."""
        steps = []
        for text in warnings:
            (_count, _days, start, end), way = self.read(text)
            steps.append((way, self.files[start, end]))
        self.draw.shuffle(steps)
        ways = {way for way, _file in steps}
        leave = self.draw.random() < 0.35
        listed = response.content.decode().partition("data-add-by-hand")[2].partition("</section>")[0]
        by_hand = any("Add " in text and " by hand instead" in text for text in warnings)
        if not by_hand:
            assert not listed and not any("by hand" in text for text in warnings)
        if any(self.no_entry(text) for text in warnings):
            self.seen["needs no entry" if listed else "needs no entry, and nothing to add"] += 1
        assert (SHOWN_ONCE in _text(response)) == (ways != {"by hand"})
        for way in sorted(ways):
            self.seen[way] += 1
        imports_first = leave and "sync, or import first" in ways
        waits = not imports_first and any(way.startswith("sync") for way in ways) and not (
            leave and "sync, or import after" in ways)
        days = self.draw.choice([0, 0, 1, 2, 3, 5, 6, 7])
        if waits:
            # The promised sync itself is late: it is the first one, on the last morning, or the same evening.
            self.wait(days, lambda left: left == 0)
            if not days:
                self.sync()
                self.log.append("    synced")
        elif imports_first:
            # The text says to import before the next sync, so none has run yet.
            self.wait(days, lambda left: False)
        else:
            self.wait(days, lambda left: self.draw.random() < 0.5)
        self.seen[f"{'the sync' if waits else 'the step'} came {'the same day' if not days else 'days later'}"] += 1
        if by_hand:
            self.add_by_hand(listed, after)
        if "sync, or import after" in ways and leave:
            self.unlink()
            self.log.append("    unlinked, then imports")
        for way, content in steps:
            if way in ("import", "import while linked") or (leave and way.startswith("sync, or")):
                self.import_file(content)
                self.log.append(f"    imported again ({way})")
                self.delete_what_came_later("file")
        if leave and self.linked():
            self.unlink()
            self.log.append("    unlinked afterwards")
        # Other purchases may have come with a sync since, so only the ones the undo took away are counted.
        back = (self.per_day_and_amount(self.counts() - after) & self.per_day_and_amount(before - after)).total()
        named = self.rows_named(warnings, self.no_entry)
        shared = sum("had replaced" not in text for text in warnings) > 1
        exact = ways == {"by hand"} and not shared and not days
        assert back == named if exact else back >= named, f"{named} named, {back} back\n" + "\n".join(self.log)

    def add_by_hand(self, listed, after):
        assert LATER in listed
        entries = re.split(r"<li>", listed)[1:]
        assert entries
        for entry in entries:
            rows = [unescape(row).strip() for row in re.findall(r'class="break-words">([^<]+)<', entry)]
            choice = re.search(r"(\d+) of these, whichever Activity no longer shows", entry)
            if choice:
                self.seen["by hand, chosen by looking"] += 1
                missing = list((self.true - self.counts()).elements())
                picked = []
                for row in rows:
                    name = re.search(r"SHOP\d+", row.upper()).group()
                    if name in missing and len(picked) < int(choice[1]):
                        missing.remove(name)
                        picked.append(row)
                rows = picked
                assert len(rows) == int(choice[1]), "\n".join(self.log)
            clean = not after - self.true
            for row in rows:
                name = re.search(r"SHOP\d+", row.upper()).group()
                if self.counts()[name] >= self.true[name]:
                    self.seen["not added by hand, a sync had brought it"] += 1
                    continue
                day, description, amount = re.fullmatch(r"(\S+), (.+), (\S+ (?:in|out))", row).groups()
                amount, direction = amount.split()
                self.add(day, amount, direction, description)
                self.log.append(f"    added by hand: {row}")
                assert not clean or self.counts()[name] <= self.true[name], "\n".join(self.log)


@pytest.fixture
def bank(db, monkeypatch, settings):
    return Undo(monkeypatch, settings)


@pytest.mark.parametrize("seed", range(FIRST, LAST))
def test_following_the_page_restores_what_it_names_and_counts_nothing_twice(bank, monkeypatch, seed, record_property):
    member = Member(bank, seed, monkeypatch)
    member.at(8)
    member.link()
    # Half of the members sync and import in turn, so files keep landing between two syncs.
    rhythm = {7: "sync", 6: "file", 5: "sync", 4: "file", 3: "sync"} if member.draw.random() < 0.6 else {}
    leaves = member.draw.choice([None, 2, 3])
    for days_ago in range(7, -1, -1):
        member.at(days_ago)
        if days_ago == leaves and member.linked():
            member.log.append(f"{member.clock} leaves")
            member.unlink()
        member.enter_cash()
        for _ in range(member.draw.randint(1, 2)):
            if member.linked() and days_ago in rhythm:
                step = rhythm.pop(days_ago)
            elif member.linked():
                step = member.draw.choices(["sync", "file", "undo", "undo file", "unlink", "correct"], [5, 4, 3, 1, 1.5, 1])[0]
            else:
                # A file imported unasked without a link repeats what SimpleFIN still supplies, whatever this page says.
                file = "wait" if member.bank.rows().filter(import_batch__source="simplefin").exists() else "file"
                step = member.draw.choices(["undo", "undo file", "link", file, "correct"], [6, 1, 3, 2, 1])[0]
            member.log.append(f"{member.clock} {step}")
            if step == "sync":
                member.sync()
            elif step == "file":
                member.import_file()
            elif step == "undo":
                member.undo("simplefin")
            elif step == "undo file":
                member.undo("file")
            elif step == "unlink":
                member.unlink()
            elif step == "link":
                member.link()
            elif step == "correct":
                member.correct()
            member.delete_what_came_later(step)
            member.counts()
    for what, count in sorted(member.seen.items()):
        record_property(what, count)
