"""Ask before a save from a page that was opened earlier replaces a newer value.

An edit form carries a mark of what it showed when it was opened: per field a short
hash of the value, worked out for the member, so a link they can't see counts as blank.
The save compares the marks with the record as stored, under its locks. A field is
asked about when the stored value is neither what the page showed nor what was sent.
Then nothing is written, and the form comes back with the question. A field of that page
gets a new mark only if the page shows its stored value, in the form or in a question.
A choice that is gone is refused with its message, and the field shows the stored value again.
"Keep" counts for the value that the question was about: with a value typed anew it asks once more.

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
ABOUT = "about"  # In `asked`: what the questions were about besides the record; see OpenedPage.about.
ALL_TOGETHER = "all together"  # For `groups`: every field shares one question.
_ATTEMPTS = 3


class WholeForm(forms.Form):
    """A form whose fields hold one value together, such as the parts of a split, so it is asked about as one.

    `whole` is the name of that value in the marks, and `whole_label` its name in the question.
    """

    whole = ""
    whole_label = ""

    def whole_fields(self):
        """The names of the fields that make up the value."""
        raise NotImplementedError

    def whole_value(self, read):
        """The value as it is entered; `read(name)` gives one field."""
        raise NotImplementedError

    def words(self, name, value):
        """A stored value in words, for the whole or for another field of the form."""
        raise NotImplementedError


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
        return format(value.normalize() + 0, "f")  # Adding 0 makes -0 a plain 0.
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value.replace("\r\n", "\n").strip()
    if hasattr(value, "pk"):
        return str(value.pk)
    if isinstance(value, tuple):  # Its order counts, as for the parts of a split.
        return "(" + ",".join(_text(item) for item in value) + ")" if value else ""
    if hasattr(value, "__iter__"):
        return ",".join(sorted(_text(item) for item in value))
    return str(value)


def mark_of(value):
    return hashlib.sha256(_text(value).encode()).hexdigest()[:16]


BLANK_MARK = mark_of(None)


def _parts(text):
    """The names of a mark field, each with what follows its colon."""
    return dict(part.partition(":")[::2] for part in text.split())


def asked_about(post):
    """What the questions of the page that was sent were about besides the record; see OpenedPage.about."""
    return _parts(post.get(ASKED_FIELD, "")).get(ABOUT, "")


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
    `about` is what the questions are about besides the record, such as the month of a
    budget; it is one word, and comes back with the answers.
    """

    words = WORDS

    def __init__(self, kind, values, post=None, *, groups=()):
        self.values = values
        self.groups = (tuple(values),) if groups is ALL_TOGETHER else groups
        self.questions = []
        self.form = forms.Form()
        self.refused = False
        self.marks = " ".join(f"{name}:{mark_of(value)}" for name, value in values.items())
        self.opened = None
        self.data = post
        self.about = ""
        self._asked = {}
        self._typed_anew = set()
        self._choices = {}
        self._sent = self._typed = {}
        self.kept_blanks = set()
        if post is None:
            return
        posted = post.get(MARK_FIELD, "")
        if posted:
            self.opened = _parts(posted)
        else:
            logger.warning("An edit form arrived without the mark of what it showed: %s", kind)
        self.marks = posted  # Kept over a validation error: the member has not seen a newer value.
        self._asked = {name: mark for name, mark in _parts(post.get(ASKED_FIELD, "")).items() if name in values}
        self._choices = {name: post.get(CHOICE_PREFIX + self.group_of(name)[0]) for name in values}

    def take_answers(self, build):
        """Put the newer value in each field where the member chose to keep it; `build` makes the form as it was sent."""
        post, values = self.data, self.values
        if post is None:
            return
        if any(self._choice(name) == KEEP for name in self._asked):
            form = build(post)
            entered = self._entered(form, lambda name: self._as_typed(form, name))
            changed = {name for name, mark in self._asked.items() if mark != mark_of(entered.get(name))}
            # One answer is for all fields of its question.
            self._typed_anew = {name for name in self._asked if changed & set(self.group_of(name))}
        self.data = self._with_kept_values(post)
        kept = {name for name in self._asked if self.kept_newer(name)}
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
        """Whether the page showed something else for this field when it was opened; a field it didn't have was blank."""
        return self.opened is not None and self.opened.get(name, BLANK_MARK) != mark_of(value)

    def kept_newer(self, name):
        """Whether the member chose to keep the stored value of this field.

        It has to be still the one they were shown, and the field has to hold what the question was
        about: a value typed anew was in no question, so it must not go without a word.
        """
        return (
            name in self._asked and self._choice(name) == KEEP and name not in self._typed_anew
            and not self._moved(name, self.values[name])
        )

    def _with_kept_values(self, post):
        """The sent data with the newer value in each field where the member chose to keep it."""
        data = post.copy()
        for name in self._asked:
            value = self.values[name]
            # A value that changed once more is not the one they chose to keep. A whole has no field of its own.
            if not self.kept_newer(name) or isinstance(value, tuple):
                continue
            if isinstance(value, (list, set)):
                data.setlist(name, [_text(item) for item in value])
            else:
                data[name] = value if isinstance(value, str) else _text(value)
        return data

    def read(self, form, fill=None):
        """Take the values that the form was sent with; `fill` completes blanks that the save would fill."""
        self.form = form
        cleaned = form.cleaned_data if form.errors is not None else {}
        self._typed = self._entered(
            form, lambda name: cleaned[name] if name in cleaned else self._as_typed(form, name))
        self._sent = self._typed if fill is None else {**self._typed, **fill(form, self)}

    def _entered(self, form, read):
        """The values that the form holds; `read(name)` reads one field."""
        entered = {}
        for name in self.values:
            if isinstance(form, WholeForm) and name == form.whole:
                entered[name] = form.whole_value(read)
            elif name in form.fields:
                entered[name] = read(name)
        return entered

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
            and (self._moved(name, values[name]) or (name in self._asked and not self._answered(name)))
        ]

    def _answered(self, name):
        return self._choice(name) == REPLACE or (self._choice(name) == KEEP and name not in self._typed_anew)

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
                form.data.setlist(name, self._offered(name))  # pyright: ignore[reportAttributeAccessIssue] - the QueryDict copied in _with_kept_values
            elif name in self.values:
                form.data[name] = _text(self.values[name])  # pyright: ignore[reportIndexIssue] - the QueryDict copied in _with_kept_values

    def _marks_of_what_is_shown(self):
        """A field whose stored value is neither in the form nor in a question keeps its older mark.

        It was equal only through `fill`, so the member hasn't seen it on any page. A mark
        without a stored value stays too: a budget has one for each month that was asked about.
        """
        named = {name for question in self.questions for name in question.names}
        marks = dict(self.opened or {})
        for name, value in self.values.items():
            if name in named or (name in self._typed and _text(self._typed[name]) == _text(value)):
                marks[name] = mark_of(value)
        return " ".join(f"{name}:{mark}" for name, mark in marks.items())

    def _question(self, group, changed):
        form = self.form
        whole = form if isinstance(form, WholeForm) else None
        names = [
            name for name in group
            if name in self._sent and (
                whole is not None or name in changed or _text(self._sent[name]) != _text(self.values[name]))
        ]
        lines = [
            SimpleNamespace(
                name=name, gone=self._gone(name),
                label=whole.whole_label if whole is not None and name == whole.whole else form[name].label,
                newer=whole.words(name, self.values[name]) if whole is not None
                else _shown(form.fields[name], self.values[name]),
            )
            for name in names
        ]
        return SimpleNamespace(
            key=group[0], names=names, lines=lines,
            after=[name for name in form.fields if whole is not None or name in group][-1],
            keep=WORDS.keep_one if len(names) == 1 else WORDS.keep_all,
            replace=WORDS.replace_one if len(names) == 1 else WORDS.replace_all,
            unanswered=any(name in self._asked for name in names) and self._choice(group[0]) not in (KEEP, REPLACE),
        )

    def _gone(self, name):
        """Whether the form had a choice here that it can't offer any more, for whatever reason."""
        if isinstance(self.form, WholeForm) and name == self.form.whole:
            return any(self._gone(part) for part in self.form.whole_fields())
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

    def _offered(self, name):
        """The choices of a field with several that the form can still show."""
        offered = {str(pk) for pk in self.form.fields[name].queryset.values_list("pk", flat=True)}  # pyright: ignore[reportAttributeAccessIssue] - a ModelMultipleChoiceField, typed as Field
        return [pk for pk in self.form.data.getlist(name) if pk in offered]  # pyright: ignore[reportAttributeAccessIssue] - the QueryDict copied in _with_kept_values

    def _as_shown(self, name):
        """What the page that comes back sends for a field that is left alone: a list can't show a choice that is gone."""
        field = self.form.fields[name]
        if not self._gone(name):
            return self._as_typed(self.form, name)
        if isinstance(field, forms.ModelMultipleChoiceField):
            return self._offered(name)
        return next((str(value) for value, _label in field.widget.choices), "")  # pyright: ignore[reportAttributeAccessIssue] - the widget of a ChoiceField

    @property
    def asked(self):
        """The fields of the questions, each with a mark of what the page shows as entered, and what they are about."""
        entered = self._entered(self.form, self._as_shown)
        names = [f"{name}:{mark_of(entered.get(name))}" for question in self.questions for name in question.names]
        return " ".join([*names, *([f"{ABOUT}:{self.about}"] if self.about else [])])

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
        page.take_answers(build)
        form = build(page.data)
        page.read(form, fill)
        asked = page.ask()
        if not asked and isinstance(form, WholeForm) and page.kept_newer(form.whole):
            return True, page  # The form holds nothing else, so there is nothing to check or to write.
        if asked or not form.is_valid():
            page.come_back()
            return False, page
        try:
            return save(form, page), page
        except ChangedSinceOpened as exc:
            page = OpenedPage(kind, exc.values, post, groups=groups)
    page.form = form
    page.refused = True
    return False, page
