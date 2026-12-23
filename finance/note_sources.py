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
    """A recorded note value whose last line a recurring bill can have added.

    `before` is the earlier note with its line break, `line` the added line,
    `ending` a chat card's. The line's text alone does not always say what
    added it, or where the note stops: a note can contain " (recurring: " or
    " (rule: ", and so can a bill's name. A bill's name can also end like a
    chat card's ending, so the bill's side is read with and without `ending`.
    """

    before: str
    line: str
    ending: str

    @property
    def rule_splits(self):
        """The (note, matched text) pairs of a rule, none whose matched text itself reads like a bill's source."""
        return [split for split in _splits(self.line, _RULE) if _NAMED not in f" {split[1]}"]

    @property
    def bill_splits(self):
        """The (note, bill name) pairs of a bill, the shortest note first."""
        lines = {self.line, f"{self.line}{self.ending}"}
        return sorted((split for line in lines for split in _splits(line, _NAMED)), key=lambda split: len(split[0]))

    def unnamed(self):
        """Cut at the first " (recurring: ", so no part of a bill's name is taken for the member's own text."""
        return f"{self.before}{self.line[:self.line.index(_NAMED)]}{_UNNAMED}{self.ending}"

    def named(self, bills):
        """The value with the name one of `bills` has now, or None when that bill's place in the line is not certain.

        `bills` are (name, note) pairs. A bill fits a split of the line when it
        has that name, or when it has that note and so was renamed since. Its
        name alone fits only the shortest note, which `unnamed` shows as well.
        A renamed bill without that note fits a line that has only one split.
        """
        splits = self.bill_splits
        shortest = splits[0][0]
        for name, note in bills:
            if any(split == (note, name) or split == (shortest, name) for split in splits):
                return f"{self.before}{self.line}{self.ending}"
        only = splits[-1][0] == shortest and _RULE not in self.line
        for name, note in bills:
            for text, recorded_name in splits:
                if (text == note or only) and _RULE not in recorded_name:
                    return f"{self.before}{text}{recurring_source_text(name)}{self.ending}"
        return None


def split_recurring_note(previous, new):
    """The recorded value as a RecurringNote, or None when no recurring bill can have added its last line."""
    before = f"{previous}\n" if previous else ""
    ending = VIA_CHAT if new.endswith(f"){VIA_CHAT}") else ""
    line = new.removeprefix(before).removesuffix(ending)
    if not new.startswith(before) or _NAMED not in line or not line.endswith(")"):
        return None
    return RecurringNote(before, line, ending)
