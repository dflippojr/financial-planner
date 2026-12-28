"""Ask before a save from a page that was opened earlier replaces a newer value.

An edit form carries a mark of what it showed when it was opened: per field a short
hash of the value, worked out for the member, so a link they can't see counts as blank.
The save compares the marks with the record as stored, under its locks. A field is
asked about when the stored value is neither what the page showed nor what was sent.
Then nothing is written, and the form comes back with the question. A field of that page
gets a new mark only if the page shows its stored value, in the form or in a question.
A choice that is gone is refused with its message, and the field shows the stored value again.

A member who forges the mark only skips their own question, so it is not signed.
"""

import hashlib
import logging
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from django import forms
from django.core.exceptions import ValidationError
from django.utils.formats import date_format

from .money_display import format_minor_input
from .money_input import MoneyField

logger = logging.getLogger(__name__)

# Every word of the question, in one place.
WORDS = SimpleNamespace(
    title="Something on this page changed after you opened it. Nothing was saved.",
    hint="Choose what to keep, then save again:",
    changed="Changed after you opened this page.",
    newer_value="Newer value:",
    gone="What this page had here can't be chosen any more.",
    keep_one="Keep the newer value",
    keep_all="Keep the newer values",
    replace_one="Replace it with what is entered above",
    replace_all="Replace them with what is entered above",
    unanswered="Choose one of the two.",
    blank="Blank",
    none="None",
    checked="Checked",
    not_checked="Not checked",
)

MARK_FIELD = "opened"
ASKED_FIELD = "asked"
KEPT_FIELD = "kept"
CHOICE_PREFIX = "choice-"
KEEP, REPLACE = "keep", "replace"
_ATTEMPTS = 3


class ChangedSinceOpened(Exception):
    """The stored record has `values` that the member's page did not show. Nothing was written."""

    def __init__(self, values):
        super().__init__("The record changed after the page was opened.")
        self.values = values


def _text(value):
    """One text for a value however it is held: typed, cleaned or stored. Blank, None and unchecked are the same."""
    if value is None or value is False:
        return ""
    if value is True:
        return "1"
    if isinstance(value, Decimal):
        return format(value.quantize(Decimal("0.01")) + 0, "f")  # Adding 0 makes -0 a plain 0.
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value.replace("\r\n", "\n").strip()
    if hasattr(value, "pk"):
        return str(value.pk)
    if hasattr(value, "__iter__"):
        return ",".join(sorted(_text(item) for item in value))
    return str(value)


def _mark(value):
    return hashlib.sha256(_text(value).encode()).hexdigest()[:16]


def _shown(field, value):
    """A stored value in words, as the form would offer it to this member."""
    if isinstance(field, forms.ModelMultipleChoiceField):
        rows = field.queryset.filter(pk__in=value)
        return ", ".join(field.label_from_instance(row) for row in rows) or WORDS.none
    if isinstance(field, forms.ModelChoiceField):
        row = field.queryset.filter(pk=value).first() if value is not None else None
        if row is not None:
            return field.label_from_instance(row)
        label = str(field.empty_label or "")
        return label if label.strip("-") else WORDS.none
    if isinstance(field, forms.BooleanField):
        return WORDS.checked if value else WORDS.not_checked
    if value is None or value == "":
        return WORDS.blank
    if isinstance(field, forms.ChoiceField):
        return str(dict(field.choices).get(value, value))  # pyright: ignore[reportArgumentType, reportCallIssue] - flat choices
    if isinstance(field, MoneyField):
        return format_minor_input(int(value * 100))
    if isinstance(value, date):
        return date_format(value)
    return str(value)


class OpenedPage:
    """One edit form: what it shows now, what it showed when it was opened, and the question if they differ.

    `kind` names the record in the log. `values` maps the form's fields to the values
    the page shows this member now. `groups` lists the fields that share one question.
    """

    words = WORDS

    def __init__(self, kind, values, post=None, *, groups=()):
        self.values = values
        self.groups = groups
        self.questions = []
        self.form = forms.Form()
        self.refused = False
        self.marks = " ".join(f"{name}:{_mark(value)}" for name, value in values.items())
        self.opened = None
        self.data = post
        self._asked = set()
        self._choices = {}
        self._sent = self._typed = {}
        self.kept_blanks = set()
        if post is None:
            return
        posted = post.get(MARK_FIELD, "")
        if posted:
            self.opened = dict(part.partition(":")[::2] for part in posted.split())
        else:
            logger.warning("An edit form arrived without the mark of what it showed: %s", kind)
        self.marks = posted  # Kept over a validation error: the member has not seen a newer value.
        self._asked = set(post.get(ASKED_FIELD, "").split())
        self._choices = {name: post.get(CHOICE_PREFIX + self.group_of(name)[0]) for name in values}
        self.data = self._with_kept_values(post)
        kept = {name for name in self._asked if self._choices.get(name) == KEEP}
        kept.update(post.get(KEPT_FIELD, "").split())
        # Fields that the member chose to leave blank, so the save must not fill them from another record.
        # The page carries them on, as the choice itself is not on the next page.
        self.kept_blanks = {
            name for name in kept & set(values)
            if not _text(values[name]) and not self.data.get(name) and not self._moved(name, values[name])
        }

    def group_of(self, name):
        return next((group for group in self.groups if name in group), (name,))

    def _choice(self, name):
        return self._choices.get(name)

    def _moved(self, name, value):
        """Whether the page showed something else for this field when it was opened."""
        return self.opened is not None and self.opened.get(name) != _mark(value)

    def _with_kept_values(self, post):
        """The sent data with the newer value in each field where the member chose to keep it."""
        data = post.copy()
        for name in self._asked & set(self.values):
            value = self.values[name]
            # A value that changed once more is not the one they chose to keep.
            if self._choice(name) != KEEP or self._moved(name, value):
                continue
            if isinstance(value, (list, tuple, set)):
                data.setlist(name, [_text(item) for item in value])
            else:
                data[name] = value if isinstance(value, str) else _text(value)
        return data

    def read(self, form, fill=None):
        """Take the values that the form was sent with; `fill` completes blanks that the save would fill."""
        self.form = form
        sent = {}
        cleaned = form.cleaned_data if form.errors is not None else {}
        for name in self.values:
            if name not in form.fields:
                continue
            sent[name] = cleaned[name] if name in cleaned else self._as_typed(form, name)
        self._typed = sent
        self._sent = sent if fill is None else {**sent, **fill(form, self)}

    @staticmethod
    def _as_typed(form, name):
        raw = form[name].value()
        try:
            return form.fields[name].clean(raw)
        except ValidationError:
            return raw

    def _changed(self, values):
        """The fields to ask about: stored now is neither what the page showed nor what was sent."""
        if self.opened is None:
            return []
        return [
            name for name, sent in self._sent.items()
            if _text(sent) != _text(values[name])
            and (self._moved(name, values[name]) or (name in self._asked and self._choice(name) not in (KEEP, REPLACE)))
        ]

    def check(self, values):
        """Stop the save when the member must be asked. Call it under the locks, before anything is written."""
        if self._changed(values):
            raise ChangedSinceOpened(values)

    def ask(self):
        """Put the questions on the form; False when there is nothing to ask."""
        changed = self._changed(self.values)
        if not changed:
            return False
        for group in dict.fromkeys(self.group_of(name) for name in self._sent):
            # The other fields of a group that would change with it are named too.
            if any(name in changed for name in group):
                self.questions.append(self._question(group, changed))
        self.marks = self._marks_of_what_is_shown()
        self.refused = True
        return True

    def come_back(self):
        """Prepare the form of a page that is not saved, so that the next send checks what was typed.

        The answers to the questions can change every value, so the other messages go: the
        form shows what was typed, and the next send checks it again. A choice that is gone
        is the exception, as the page can't show it: it would come back as a blank and
        count as the member's own. It keeps its message, and the field shows the stored value.
        """
        form = self.form
        named = {name for question in self.questions for name in question.names}
        refused = {name: form.errors[name] for name in form.errors if name not in named and self._gone(name)}
        if self.questions:
            form.errors.clear()
            form.errors.update(refused)
        for name in refused:
            field = form.fields[name]
            if isinstance(field, forms.ModelMultipleChoiceField):
                offered = {str(pk) for pk in field.queryset.values_list("pk", flat=True)}
                form.data.setlist(name, [pk for pk in form.data.getlist(name) if pk in offered])  # pyright: ignore[reportAttributeAccessIssue] - the QueryDict copied in _with_kept_values
            elif name in self.values:
                form.data[name] = _text(self.values[name])  # pyright: ignore[reportIndexIssue] - the QueryDict copied in _with_kept_values

    def _marks_of_what_is_shown(self):
        """A field whose stored value is neither in the form nor in a question keeps its older mark.

        It was equal only through `fill`, so the member hasn't seen it on any page.
        """
        named = {name for question in self.questions for name in question.names}
        marks = dict(self.opened or {})
        for name, value in self.values.items():
            if name in named or (name in self._typed and _text(self._typed[name]) == _text(value)):
                marks[name] = _mark(value)
        return " ".join(f"{name}:{marks[name]}" for name in self.values if name in marks)

    def _question(self, group, changed):
        form = self.form
        names = [
            name for name in group
            if name in self._sent and (name in changed or _text(self._sent[name]) != _text(self.values[name]))
        ]
        lines = [
            SimpleNamespace(name=name, label=form[name].label, newer=_shown(form.fields[name], self.values[name]),
                            gone=self._gone(name))
            for name in names
        ]
        return SimpleNamespace(
            key=group[0], names=names, lines=lines, after=[name for name in form.fields if name in group][-1],
            keep=WORDS.keep_one if len(names) == 1 else WORDS.keep_all,
            replace=WORDS.replace_one if len(names) == 1 else WORDS.replace_all,
            unanswered=any(name in self._asked for name in names) and self._choice(group[0]) not in (KEEP, REPLACE),
        )

    def _gone(self, name):
        """Whether the form had a choice here that it can't offer any more, for whatever reason."""
        field = self.form.fields.get(name)
        if not isinstance(field, forms.ChoiceField):
            return False
        raw = self.form[name].value()
        if not raw:
            return False
        try:
            field.clean(raw)
        except ValidationError:
            return True
        return False

    @property
    def asked(self):
        return " ".join(name for question in self.questions for name in question.names)

    @property
    def kept(self):
        return " ".join(sorted(self.kept_blanks))

    @property
    def rows(self):
        """The form's fields, each with the question that follows it or None."""
        after = {question.after: question for question in self.questions}
        return [(field, after.get(field.name)) for field in self.form]


def new_page(kind, values, form, *, groups=()):
    """The page of a record that is opened now."""
    page = OpenedPage(kind, values, groups=groups)
    page.form = form
    return page


def save_or_ask(kind, values, post, *, build, save, groups=(), fill=None):
    """Save what an edit form sent, unless the member must be asked first; returns (saved, page).

    `build(data)` makes the bound form, again for each try, from the record as last read.
    `save(form, page)` saves and returns whether it did; its service calls page.check under
    the locks. The first look, before the form is checked, is only there so that a choice
    that is gone brings the question and not "Select a valid choice".
    """
    page = OpenedPage(kind, values, post, groups=groups)
    for _ in range(_ATTEMPTS):
        form = build(page.data)
        page.read(form, fill)
        if page.ask() or not form.is_valid():
            page.come_back()
            return False, page
        try:
            return save(form, page), page
        except ChangedSinceOpened as exc:
            page = OpenedPage(kind, exc.values, post, groups=groups)
    page.form = form
    page.refused = True
    return False, page
