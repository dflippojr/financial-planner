"""How a correction-history line names the recurring bill that added a note (#684).

A bill's note line is recorded as "<note> (recurring: <bill name>)", with
VIA_CHAT after it when a chat card made the change. Only a reader who can see
the bill sees its name; `auto_notes.name_recurring_sources` decides that when
the history is read, and every other use of a line gets "(recurring bill)".
"""

from typing import NamedTuple

VIA_CHAT = " (via chat suggestion)"
_NAMED = " (recurring: "
_UNNAMED = " (recurring bill)"


def recurring_source_text(name):
    return f"{_NAMED}{name})"


class RecurringNote(NamedTuple):
    """A recorded note value, split around the bill that added its last line."""

    text: str
    bill_name: str
    ending: str

    def shown(self, bill_name=None):
        source = _UNNAMED if bill_name is None else recurring_source_text(bill_name)
        return f"{self.text}{source}{self.ending}"


def split_recurring_note(previous, new):
    """The recorded value as a RecurringNote, or None when no recurring bill added its last line.

    The line is what follows the previous note. When it could be split in more
    than one place, the first is used, so no part of a bill's name is taken for
    the member's own text.
    """
    line_start = 0
    if previous:
        if not new.startswith(f"{previous}\n"):
            return None
        line_start = len(previous) + 1
    ending = VIA_CHAT if new.endswith(VIA_CHAT) else ""
    body = new.removesuffix(ending)
    source_start = body.find(_NAMED, line_start)
    if source_start < 0 or not body.endswith(")"):
        return None
    return RecurringNote(body[:source_start], body[source_start + len(_NAMED):-1], ending)
