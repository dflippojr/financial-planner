"""Note lines a categorization rule or a recurring series adds to transactions (#684).

A rule or a confirmed series may carry a one-line note. The line is appended
below whatever note a transaction already has, the way chat notes append
(#680), and is skipped when that exact line is already one of the note's lines
or when the combined note would pass the 2,000-character limit. Each added line
writes a correction-history row whose new value names its source, for example
"(rule: GOODYEAR)" or "(recurring: Synthetic Streaming)". A reader who cannot
see the recurring bill gets "(recurring bill)" instead of its name. A note goes
only to transactions whose readers can all see the rule (`with_rule_note`) or
the bill (`recurring_services._without_note`).

Adding or editing a rule's or series' note only reaches new transactions on its
own. Existing transactions get it only through the explicit preview-then-apply
step, which can be undone like a bulk edit.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import defaultdict
from datetime import timedelta
from typing import NamedTuple

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from .access import visible_rows
from .bulk_edit_services import ACTION_APPEND_NOTE, UNDO_MINUTES
from .input_limits import AUTO_NOTE_MAX_CHARS, MAX_NOTE_CHARS
from .models import (
    Account,
    BulkEditUndo,
    CategoryRule,
    Membership,
    Person,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
    TransactionCorrectionHistory,
    person_for,
)
from .note_sources import recurring_source_text, rule_source_text

NOTE_LINE_TOO_LONG = f"Notes must be {AUTO_NOTE_MAX_CHARS:,} characters or fewer."
NOTE_PREVIEW_CHANGED = "The matching transactions changed since the preview. Check the preview and apply again."
NO_NOTE_TO_ADD = "Add a note first."
NOTHING_TO_ADD = "No transactions need this note."


def clean_note_line(value):
    """One line: surrounding space trimmed and any run of whitespace (including line breaks) made one space."""
    return " ".join((value or "").split())


def validate_note_line(value):
    line = clean_note_line(value)
    if len(line) > AUTO_NOTE_MAX_CHARS:
        raise ValidationError(NOTE_LINE_TOO_LONG)
    return line


def has_line(note, line):
    return line in (note or "").splitlines()


def appended_note(note, line):
    """The note with the line added below it, or None when nothing should change."""
    if not line or has_line(note, line):
        return None
    combined = f"{note}\n{line}" if note else line
    if len(combined) > MAX_NOTE_CHARS:
        return None
    return combined


def rule_source(rule):
    return rule_source_text(rule.description_contains)


def recurring_source(series):
    return recurring_source_text(series.display_name)


def with_rule_note(matches):
    """The (rule, transaction) pairs among `matches` whose transaction gets the rule's note.

    A household rule's note goes to every transaction it applies to: all members
    see both. Only its owner sees a personal rule, whoever imports the
    transaction, so its note goes only where no other household member can see
    the transaction's account.
    """
    matches = list(matches)
    owners = {rule.owner_person_id for rule, _txn in matches if rule.owner_person_id}
    if not owners:
        return matches
    accounts = {txn.account_id for rule, txn in matches if rule.owner_person_id}
    households = Membership.objects.filter(person_id__in=owners, ended_at__isnull=True).values("household_id")
    readers = defaultdict(set)
    for person in Person.objects.filter(
        memberships__household_id__in=households, memberships__ended_at__isnull=True
    ).distinct():
        for account_id in visible_rows(Account, person).filter(pk__in=accounts).values_list("pk", flat=True):
            readers[account_id].add(person.pk)
    return [
        (rule, txn) for rule, txn in matches
        if not rule.owner_person_id or readers[txn.account_id] <= {rule.owner_person_id}
    ]


def bills_shared_with(person, bill_ids):
    """The ids among `bill_ids` of other members' bills this member can see (`shared_with`, the Recurring page's rule)."""
    shared = RecurringSeries.objects.shared_with(person)  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for visible_to
    return set(shared.filter(pk__in=bill_ids).values_list("pk", flat=True))


def _written_by_rules(person, others):
    """The ids of the (entry, note) pairs in `others` whose exact line a categorization rule writes.

    Only a rule of this household or of the entry's actor counts, last saved
    before the entry was made. The text it matches must not itself read like a
    bill's source.
    """
    longest = CategoryRule._meta.get_field("description_contains").max_length
    matched = {text for _entry, note in others for _line, text in note.rule_splits if len(text) <= longest}
    households = Membership.objects.filter(person=person, ended_at__isnull=True).values("household_id")
    members = Membership.objects.filter(
        household_id__in=households, ended_at__isnull=True, person__isnull=False
    ).values("person_id")
    actor_ids = {entry.actor_id for entry, _note in others}
    last_saved = defaultdict(list)
    for text, contains, updated_at in CategoryRule.objects.filter(
        Q(owner_household_id__in=households) | Q(owner_person_id__in=members) | Q(owner_person_id__in=actor_ids),
        description_contains__in=matched,
    ).exclude(note="").values_list("note", "description_contains", "updated_at"):
        last_saved[f"{text}{rule_source_text(contains)}"].append(updated_at)
    return {
        entry.pk for entry, note in others
        if any(updated_at < entry.recorded_at for updated_at in last_saved.get(note.line, ()))
    }


class _Bill(NamedTuple):
    pk: int
    person_id: int
    display_name: str
    note: str
    status: str


def _bills_behind(others):
    """The bills that can have added the lines of the (entry, note) pairs: (holding, named).

    Both hold lists of bills: `holding` the confirmed ones by owner and charge,
    `named` those of any status by owner and present name.
    """
    longest = RecurringSeries._meta.get_field("display_name").max_length
    names = {name for _entry, note in others for _text, name in note.bill_splits if len(name) <= longest}
    bills = RecurringSeries.objects.filter(person_id__in={entry.actor_id for entry, _note in others})
    holding, named = defaultdict(list), defaultdict(list)
    for charge_id, *row in RecurringSeriesMember.objects.filter(
        transaction_id__in={entry.transaction_id for entry, _note in others},
        series__in=bills.filter(status=RecurringSeries.Status.CONFIRMED),
    ).order_by("series__display_name", "series_id").values_list(
        "transaction_id", *(f"series__{field}" for field in _Bill._fields)
    ):
        bill = _Bill(*row)
        holding[bill.person_id, charge_id].append(bill)
    for row in bills.filter(display_name__in=names).order_by("display_name", "pk").values_list(*_Bill._fields):
        bill = _Bill(*row)
        named[bill.person_id, bill.display_name].append(bill)
    return holding, named


def name_recurring_sources(entries, principal):
    """The correction-history entries as a list, each naming its recurring bill if the reader can see that bill.

    A bill adds its note as its owner, so the member who made the entry sees
    the line as recorded. An entry stores no source, so for another reader the
    line is compared with what its actor has now, and every way to read it counts:

    - A line that a rule writes (`_written_by_rules`) is shown as recorded when
      the app finds no bill that could have added it: none of a fitting name
      that the reader cannot see, and no line in the charge's note that such a
      bill adds.
    - Otherwise its bill is the confirmed one that holds the charge, or for a
      charge on none the one with a recorded name. When the reader can see
      every such bill, `RecurringNote.named` puts the name it has now in its
      place. The bill's present note helps to find that place.

    Any other line stays unnamed.
    """
    entries = list(entries)
    person = person_for(principal)
    others = []
    for entry in entries:
        note = entry.recurring_note
        if note is None or person is None:
            continue
        if entry.actor_id == person.pk:
            entry.new_value_for_reader = entry.new_description
        elif entry.actor_id is not None:
            others.append((entry, note))
    if not others:
        return entries
    by_rules = _written_by_rules(person, others)
    charge_notes = dict(Transaction.objects.filter(
        pk__in={entry.transaction_id for entry, _note in others if entry.pk in by_rules}
    ).values_list("pk", "note"))
    holding, named = _bills_behind(others)
    visible = bills_shared_with(person, {bill.pk for bills in (*holding.values(), *named.values()) for bill in bills})
    for entry, note in others:
        texts, names = map(set, zip(*note.bill_splits, strict=True))
        fitting = [bill for name in sorted(names) for bill in named.get((entry.actor_id, name), ())]
        hidden_fits = any(bill.pk not in visible for bill in fitting)
        has_bills_line = any(has_line(charge_notes.get(entry.transaction_id), text) for text in texts)
        if entry.pk in by_rules and not hidden_fits and not has_bills_line:
            entry.new_value_for_reader = entry.new_description
            continue
        bills = holding.get((entry.actor_id, entry.transaction_id)) or [
            bill for bill in fitting if bill.status == RecurringSeries.Status.CONFIRMED
        ]
        if all(bill.pk in visible for bill in bills):
            entry.new_value_for_reader = note.named([(bill.display_name, bill.note) for bill in bills])
    return entries


def append_note_lines(actor, items, *, now=None):
    """Append each (transaction, line, source) in place and record its history; returns the changed rows.

    Callers pass rows they hold locked or just created. Writes are batched for
    imports: rows without a note take one UPDATE per line, the rest one bulk update.
    """
    now = now or timezone.now()
    changed, history, blank_by_line, with_note = [], [], {}, []
    for txn, line, source in items:
        previous = txn.note or ""
        combined = appended_note(previous, line)
        if combined is None:
            continue
        txn.note = combined
        txn.updated_at = now
        changed.append(txn)
        (with_note.append(txn) if previous else blank_by_line.setdefault(line, []).append(txn.pk))
        history.append(TransactionCorrectionHistory(
            transaction=txn, actor=actor, recorded_at=now, field_name=TransactionCorrectionHistory.Field.NOTE,
            previous_description=previous, new_description=f"{combined}{source}",
        ))
    for line, ids in blank_by_line.items():
        Transaction.objects.filter(pk__in=ids).update(note=line, updated_at=now)
    if with_note:
        Transaction.objects.bulk_update(with_note, ("note", "updated_at"), batch_size=500)
    TransactionCorrectionHistory.objects.bulk_create(history)
    return changed


def rows_needing_line(rows, line):
    """The rows the line would be added to: not already there and still within the length limit."""
    return [txn for txn in rows if appended_note(txn.note or "", line) is not None]


def preview_token(rows):
    """One bounded form value naming exactly the previewed rows, however many there are.

    The confirm form posts this instead of one field per row (a large rule
    would pass Django's 1,000-field limit); the apply recomputes it from the
    rows it reads under lock and refuses when they differ.
    """
    ids = ",".join(str(pk) for pk in sorted(txn.pk for txn in rows))
    return hashlib.sha256(ids.encode("ascii")).hexdigest()


def apply_line_to_existing(actor, locked, line, source, expected_token):
    """The confirm step: add the line to exactly the previewed rows, with a bulk-edit undo record.

    `locked` holds the rows re-read under lock. If the rows that need the line
    are not exactly the ones the member previewed (`expected_token`, from
    `preview_token`), nothing is written.
    """
    if not line:
        raise ValidationError(NO_NOTE_TO_ADD)
    targets = rows_needing_line(locked, line)
    if not targets:
        raise ValidationError(NOTHING_TO_ADD)
    if preview_token(targets) != expected_token:
        raise ValidationError(NOTE_PREVIEW_CHANGED)
    previous = {txn.pk: txn.note or "" for txn in targets}
    now = timezone.now()
    changed = append_note_lines(actor, [(txn, line, source) for txn in targets], now=now)
    # Bulk edit's snapshot shape and undo window, so `undo_bulk_edit` restores these rows too.
    undo = BulkEditUndo.objects.create(
        id=uuid.uuid4(),
        actor=actor,
        expires_at=now + timedelta(minutes=UNDO_MINUTES),
        snapshot={"action": ACTION_APPEND_NOTE, "rows": [
            {
                "id": txn.pk,
                "applied_updated_at": now.isoformat(),
                "action": ACTION_APPEND_NOTE,
                "previous_note": previous[txn.pk],
            }
            for txn in changed
        ]},
    )
    return changed, undo
