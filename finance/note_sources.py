"""How a correction-history line names the rule or recurring bill that added a note (#684).

A rule's note line is recorded as "<note> (rule: <text it matches>)", a bill's
as "<note> (recurring: <bill name>)", with VIA_CHAT after it when a chat card
made the change. Only a reader who can see the bill sees its name;
`auto_notes.name_recurring_sources` decides that when the history is read, and
every other use of a line that can be a bill's gets "(recurring bill)".
"""

from typing import NamedTuple

VIA_CHAT = " (via chat suggestion)"
_RULE = " (rule: "
_NAMED = " (recurring: "
_UNNAMED = " (recurring bill)"


def recurring_source_text(name):
    return f"{_NAMED}{name})"


def rule_source_text(contains):
    return f"{_RULE}{contains})"


def _splits(line, opening):
    """Every (note, source) that `line` can be read as, one for each place `opening` occurs."""
    return [(line[:at], line[at + len(opening):-1]) for at in range(len(line)) if line.startswith(opening, at)]


class RecurringNote(NamedTuple):
    """A recorded note value, split around the bill that added its last line.

    `line` is that last line without `ending`. Its text alone does not always
    say what added it: a rule's note can contain " (recurring: ", and a bill's
    name " (rule: ". A bill's name can also end like a chat card's ending, so
    the bill's side is read with and without `ending`.
    """

    text: str
    bill_name: str
    ending: str
    line: str

    @property
    def reads_like_a_rules(self):
        return _RULE in self.line

    @property
    def rule_splits(self):
        """The (note, matched text) pairs of a rule, none whose matched text itself reads like a bill's source."""
        return [split for split in _splits(self.line, _RULE) if _NAMED not in f" {split[1]}"]

    @property
    def bill_splits(self):
        """The (note, bill name) pairs of a bill."""
        lines = {self.line, f"{self.line}{self.ending}"}
        return [split for line in lines for split in _splits(line, _NAMED)]

    @property
    def bill_names(self):
        """`bill_name`, and the name that includes `ending`."""
        return {self.bill_name, f"{self.bill_name}){self.ending}"[:-1]}

    def shown(self, bill_name=None):
        source = _UNNAMED if bill_name is None else recurring_source_text(bill_name)
        return f"{self.text}{source}{self.ending}"


def split_recurring_note(previous, new):
    """The recorded value as a RecurringNote, or None when no recurring bill can have added its last line.

    The line is what follows the previous note. When it could be split in more
    than one place, the first is used, so no part of a bill's name is taken for
    the member's own text.
    """
    line_start = 0
    if previous:
        if not new.startswith(f"{previous}\n"):
            return None
        line_start = len(previous) + 1
    ending = VIA_CHAT if new.endswith(f"){VIA_CHAT}") else ""
    body = new.removesuffix(ending)
    source_start = body.find(_NAMED, line_start)
    if source_start < 0 or not body.endswith(")"):
        return None
    return RecurringNote(body[:source_start], body[source_start + len(_NAMED):-1], ending, body[line_start:])
