"""Every card surface uses the shared app-card class (#863).

app-card in static/src/app.css owns the card border, radius and background, so a later style
change happens in one place. This scan fails when a template styles a card-like container
with its own border or shadow utilities instead.
"""

import re
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
APP_CSS = Path(__file__).resolve().parent.parent / "static" / "src" / "app.css"

ELEMENT = re.compile(r"<([a-zA-Z][\w-]*)\s[^<>]*?\bclass=\"([^\"]*)\"", re.S)
TEMPLATE_TAG = re.compile(r"{%.*?%}|{{.*?}}", re.S)
SHADOW = re.compile(r"shadow(-(2xs|xs|sm|md|lg|xl|2xl))?")

# Containers that look like cards but are something else, each with its reason.
NOT_CARD_TAGS = {
    "nav": "segmented controls (month, date range, digest week) share the outline but are not cards",
    "dialog": "overlay dialogs float above the page and keep their own shadow",
}
# Small outlined pieces that are not card surfaces, by template and element.
NOT_CARD_ELEMENTS = {
    ("_chat_messages.html", "article"): "chat message bubbles, tinted by who wrote them",
    ("_chat_messages.html", "li"): "attachment chips inside a chat turn",
}
# Chrome that app-card now supplies; on an app-card element these tokens are ad hoc styling.
CARD_CHROME = {"border", "border-base-300", "rounded-box", "bg-base-100"}


def card_violations(tag: str, raw_class: str, filename: str) -> list[str]:
    """Return why one element's class list breaks the shared card rule (empty when it is fine)."""
    tokens = set(TEMPLATE_TAG.sub(" ", raw_class).split())
    if tag.lower() in NOT_CARD_TAGS or (filename, tag.lower()) in NOT_CARD_ELEMENTS:
        return []
    shadows = sorted(t for t in tokens if SHADOW.fullmatch(t))
    is_card = "card" in tokens
    outlined_panel = {"rounded-box", "border", "bg-base-100"} <= tokens
    shadow_panel = "rounded-box" in tokens and bool(shadows)
    problems = []
    if is_card and "app-card" not in tokens:
        problems.append("card without app-card")
    if (outlined_panel or shadow_panel) and "app-card" not in tokens:
        problems.append("card-like panel styled with border or shadow utilities instead of app-card")
    if (is_card or "app-card" in tokens) and shadows:
        problems.append(f"card with a shadow utility {shadows}")
    if "app-card" in tokens and tokens & CARD_CHROME:
        problems.append(f"app-card repeats its own chrome {sorted(tokens & CARD_CHROME)}")
    return problems


def mask_template_tags(text: str) -> str:
    """Blank out Django tags, keeping newlines, so quotes or > inside a tag cannot cut a class attribute short."""
    return TEMPLATE_TAG.sub(lambda tag: re.sub(r"[^\n]", " ", tag.group()), text)


def scan_text(text: str, filename: str) -> tuple[int, list[str]]:
    """Return how many class attributes one template has and each card rule it breaks, by line."""
    masked = mask_template_tags(text)
    seen = 0
    failures = []
    for match in ELEMENT.finditer(masked):
        seen += 1
        line = masked.count("\n", 0, match.start()) + 1
        for problem in card_violations(match.group(1), match.group(2), filename):
            failures.append(f"{line}: {problem}: {text[match.start(2):match.end(2)]!r}")
    return seen, failures


def scan() -> tuple[int, list[str]]:
    seen = 0
    failures = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        count, problems = scan_text(path.read_text(encoding="utf-8"), path.name)
        seen += count
        failures += [f"{path.relative_to(TEMPLATES)}:{problem}" for problem in problems]
    return seen, failures


def test_every_card_uses_the_shared_class():
    seen, failures = scan()
    assert seen > 500, "the scan matched too few elements to be meaningful"
    assert not failures, "\n".join(failures)


def test_shared_class_is_defined_once_in_the_stylesheet():
    css = APP_CSS.read_text(encoding="utf-8")
    rules = re.findall(r"^\s*\.app-card\s*{([^}]*)}", css, re.M)
    assert len(rules) == 1
    assert "border:" in rules[0] and "var(--color-base-300)" in rules[0]
    assert "background-color: var(--color-base-100)" in rules[0]


@pytest.mark.parametrize(
    ("tag", "classes", "filename", "expected"),
    [
        ("div", "card bg-base-100 shadow-sm", "x.html", ["card without app-card", "card with a shadow utility"]),
        ("section", "card border border-base-300 bg-base-100 p-4", "x.html", ["card without app-card", "app-card"]),
        ("section", "rounded-box border border-base-300 bg-base-100 p-4", "x.html", ["card-like panel"]),
        ("div", "h-72 rounded-box bg-base-100 p-2 shadow", "x.html", ["card-like panel"]),
        ("li", "flex rounded-box border border-warning bg-base-100 px-4", "x.html", ["card-like panel"]),
        ("section", "app-card border border-base-300", "x.html", ["app-card repeats"]),
        ("div", "card w-full {% if wide %}max-w-3xl{% endif %} bg-base-100 shadow-xl", "x.html", ["card without app-card"]),
        ("div", "card bg-base-200 mb-6", "invite.html", ["card without app-card"]),
    ],
)
def test_scanner_rejects_ad_hoc_card_styles(tag, classes, filename, expected):
    problems = card_violations(tag, classes, filename)
    for fragment in expected:
        assert any(fragment in problem for problem in problems), (fragment, problems)


@pytest.mark.parametrize(
    ("tag", "classes", "filename"),
    [
        ("div", "card app-card max-w-lg", "x.html"),
        ("li", "card app-card {% if day.below_threshold %}border-warning{% endif %}", "x.html"),
        ("section", "app-card px-4 md:px-5", "x.html"),
        ("li", "flex app-card border-warning px-4 py-3", "x.html"),
        ("nav", "flex rounded-box border border-base-300 bg-base-100 p-1", "x.html"),
        ("section", "mb-6 rounded-box border border-base-300 p-4", "x.html"),
        ("section", "md:rounded-box md:border md:border-base-300 md:bg-base-100", "x.html"),
        ("article", "stats bg-base-100 shadow", "x.html"),
        ("li", "flex rounded-box border border-base-300 bg-base-100 pl-2", "_chat_messages.html"),
        ("div", "card app-card bg-base-200 mb-6", "invite.html"),
    ],
)
def test_scanner_accepts_the_shared_class_and_documented_exceptions(tag, classes, filename):
    assert card_violations(tag, classes, filename) == []


@pytest.mark.parametrize(
    "template",
    [
        '<div class="{% if show == "yes" %}card bg-base-100 shadow-sm{% endif %}">x</div>',
        '<section data-x="{{ a|default:">" }}" class="rounded-box border border-base-300 bg-base-100">x</section>',
        '<div class="card {% if wide %}max-w-3xl{% else %}max-w-md{% endif %}\n  bg-base-100 shadow-xl">x</div>',
    ],
)
def test_full_scan_sees_through_template_tags(template):
    seen, failures = scan_text(template, "x.html")
    assert seen == 1
    assert failures, template


def test_full_scan_keeps_line_numbers_and_accepts_conditional_status_borders():
    template = '{% if a == "b" %}\n{% endif %}\n<li class="card app-card {% if low == "y" %}border-warning{% endif %}">x</li>\n<p class="card">y</p>'
    seen, failures = scan_text(template, "x.html")
    assert seen == 2
    assert len(failures) == 1 and failures[0].startswith("4: card without app-card")
