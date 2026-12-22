"""Note lines a categorization rule or a recurring series adds to transactions (#684).

A rule or a confirmed series may carry a one-line note. The line is appended
below whatever note a transaction already has, the way chat notes append
(#680), and is skipped when that exact line is already one of the note's lines
or when the combined note would pass the 2,000-character limit. Each added line
writes a correction-history row whose new value names its source, for example
"(rule: GOODYEAR)" or "(recurring: Synthetic Streaming)". A reader who cannot
see the recurring bill gets "(recurring bill)" instead of its name.

Adding or editing a rule's or series' note only reaches new transactions on its
own. Existing transactions get it only through the explicit preview-then-apply
step, which can be undone like a bulk edit.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import defaultdict
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from .bulk_edit_services import ACTION_APPEND_NOTE, UNDO_MINUTES
from .input_limits import AUTO_NOTE_MAX_CHARS, MAX_NOTE_CHARS
from .models import (
    BulkEditUndo,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
    TransactionCorrectionHistory,
    person_for,
)
from .note_sources import recurring_source_text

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
    return f" (rule: {rule.description_contains})"


def recurring_source(series):
    return recurring_source_text(series.display_name)


def bills_shared_with(person, bill_ids):
    """The ids among `bill_ids` of other members' bills this member can see (`shared_with`, the Recurring page's rule)."""
    shared = RecurringSeries.objects.shared_with(person)  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for visible_to
    return set(shared.filter(pk__in=bill_ids).values_list("pk", flat=True))


def name_recurring_sources(entries, principal):
    """The correction-history entries as a list, each naming its recurring bill if the reader can see that bill.

    A bill adds its note as its owner, so the member who made the entry sees
    the name as recorded. Another reader sees the name the bill has now, when
    `shared_with` gives them the bill. An entry stores no bill id, so its bill
    is the confirmed one of that owner's that holds the charge; a charge on
    none is matched by the recorded name. If the reader cannot see every bill
    that matches, the entry stays unnamed.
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
    bills = RecurringSeries.objects.filter(
        person_id__in={entry.actor_id for entry, _note in others}, status=RecurringSeries.Status.CONFIRMED,
    )
    # Each bill as {id: name}, by owner and the charge it holds or the name it has.
    holding, named = defaultdict(dict), defaultdict(dict)
    for owner_id, charge_id, bill_id, name in RecurringSeriesMember.objects.filter(
        transaction_id__in={entry.transaction_id for entry, _note in others}, series__in=bills,
    ).values_list("series__person_id", "transaction_id", "series_id", "series__display_name"):
        holding[owner_id, charge_id][bill_id] = name
    for owner_id, bill_id, name in bills.filter(
        display_name__in={note.bill_name for _entry, note in others}
    ).values_list("person_id", "pk", "display_name"):
        named[owner_id, name][bill_id] = name
    visible = bills_shared_with(person, {pk for match in (*holding.values(), *named.values()) for pk in match})
    for entry, note in others:
        match = holding.get((entry.actor_id, entry.transaction_id)) or named.get((entry.actor_id, note.bill_name))
        if match and match.keys() <= visible:
            names = sorted(match.values())
            entry.new_value_for_reader = note.shown(note.bill_name if note.bill_name in names else names[0])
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
