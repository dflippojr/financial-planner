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
NOT_CARD_TAGS = {"dialog": "overlay dialogs float above the page and keep their own shadow"}
# Outlined pieces that are not card surfaces, by template and element.
NOT_CARD_ELEMENTS = {
    ("_chat_messages.html", "article"): "chat message bubbles, tinted by who wrote them",
    ("_chat_messages.html", "li"): "attachment chips inside a chat turn",
    ("_range_filters.html", "nav"): "segmented date-range control",
    ("budgets.html", "nav"): "segmented month control",
    ("_weekly_digest.html", "nav"): "segmented digest-week control",
}
# Chrome that app-card now supplies; beside app-card (at the same variant) these tokens are ad hoc.
CARD_CHROME = {"border", "border-base-300", "rounded-box", "bg-base-100"}


def split_variant(token: str) -> tuple[str, str]:
    """Split md:rounded-box into ("md:", "rounded-box"), ignoring colons inside [arbitrary values]."""
    depth = 0
    cut = 0
    for index, char in enumerate(token):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        elif char == ":" and depth == 0:
            cut = index + 1
    return token[:cut], token[cut:]


def card_violations(tag: str, raw_class: str, filename: str) -> list[str]:
    """Return why one element's class list breaks the shared card rule (empty when it is fine).

    Each variant (none, md:, xl:, max-md:, hover: and so on) is checked on its own, so a card
    surface shown only at some widths still has to come from app-card at that variant.
    """
    if tag.lower() in NOT_CARD_TAGS or (filename, tag.lower()) in NOT_CARD_ELEMENTS:
        return []
    groups: dict[str, set[str]] = {}
    for token in TEMPLATE_TAG.sub(" ", raw_class).split():
        variant, utility = split_variant(token)
        groups.setdefault(variant, set()).add(utility)
    base = groups.get("", set())
    problems = []
    if "card" in base and "app-card" not in base:
        problems.append("card without app-card")
    for variant, tokens in sorted(groups.items()):
        shadows = sorted(variant + t for t in tokens if SHADOW.fullmatch(t))
        has_app_card = "app-card" in tokens or "app-card" in base
        outlined_panel = {"rounded-box", "border", "bg-base-100"} <= tokens
        shadow_panel = "rounded-box" in tokens and bool(shadows)
        if (outlined_panel or shadow_panel) and not has_app_card:
            problems.append(f"card-like panel styled with {variant or 'unprefixed '}border or shadow utilities instead of {variant}app-card")
        if ("card" in base or has_app_card) and shadows:
            problems.append(f"card with a shadow utility {shadows}")
        if "app-card" in tokens and tokens & CARD_CHROME:
            problems.append(f"app-card repeats its own chrome {sorted(variant + t for t in tokens & CARD_CHROME)}")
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
    rules = re.findall(r"^@utility app-card\s*{([^}]*)}", css, re.M)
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
        ("section", "md:rounded-box md:border md:border-base-300 md:bg-base-100", "x.html", ["instead of md:app-card"]),
        ("section", "xl:rounded-box xl:border xl:border-base-300 xl:bg-base-100 xl:p-4", "x.html", ["instead of xl:app-card"]),
        ("details", "flex max-md:rounded-box max-md:border max-md:border-base-300 max-md:bg-base-100", "x.html", ["instead of max-md:app-card"]),
        ("nav", "lg:flex lg:rounded-box lg:border lg:border-base-300 lg:bg-base-100 lg:p-3", "_chat_thread.html", ["instead of lg:app-card"]),
        ("section", "md:app-card md:border md:border-base-300", "x.html", ["app-card repeats"]),
        ("div", "lg:app-card lg:shadow-sm", "x.html", ["shadow utility"]),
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
        ("section", "mb-6 rounded-box border border-base-300 p-4", "x.html"),
        ("section", "md:app-card", "x.html"),
        ("section", "xl:app-card xl:p-4 [&>td]:border-0", "x.html"),
        ("nav", "flex rounded-box border border-base-300 bg-base-100 p-1", "budgets.html"),
        ("article", "stats bg-base-100 shadow", "x.html"),
        ("li", "flex rounded-box border border-base-300 bg-base-100 pl-2", "_chat_messages.html"),
        ("li", "flex rounded-box border border-base-300 bg-base-100 hover:bg-base-200", "_chat_messages.html"),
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


CSS_RULE = re.compile(r"([^{}]+){([^{}]*)}")
# Rules outside app-card that may draw the card outline, each with its reason.
CSS_OUTLINE_ALLOWED = {".filters-panel": "a dropdown overlay with its own shadow, not a card on the page"}


def card_outline_redeclarations(css: str) -> list[str]:
    """Return selectors other than app-card that declare the card border or radius themselves.

    A rule that re-declares them on a card (as .ai-tile once did on desktop) overrides app-card,
    so a later change to the shared class would not reach those cards.
    """
    found = []
    for match in CSS_RULE.finditer(css):
        selector = " ".join(match.group(1).split()).split("*/")[-1].strip()
        body = match.group(2)
        if selector.startswith("@utility app-card") or selector in CSS_OUTLINE_ALLOWED:
            continue
        outline = re.search(r"(^|;|\s)border\s*:[^;]*var\(--color-base-300\)", body)
        radius = re.search(r"border-radius\s*:\s*var\(--radius-box\)", body)
        if (outline and radius) or (".ai-tile" in selector and re.search(r"(^|;|\s)border(-radius)?\s*:", body)):
            found.append(selector)
    return found


def test_no_other_rule_redeclares_the_card_outline():
    assert card_outline_redeclarations(APP_CSS.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "css",
    [
        "@media (min-width: 1024px) {\n  .ai-tile { border: 1px solid var(--color-base-300); border-radius: var(--radius-box); }\n}",
        ".ai-tile { border-radius: 4px; }",
        ".tile-box { border: 1px solid var(--color-base-300); border-radius: var(--radius-box); }",
    ],
)
def test_outline_check_catches_a_redeclaration(css):
    assert card_outline_redeclarations(css)


def test_outline_check_allows_the_shared_utility_and_unrelated_borders():
    css = (
        "@utility app-card {\n  border: 1px solid var(--color-base-300);\n  border-radius: var(--radius-box);\n}\n"
        ".ai-tile { position: relative; }\n.range-control { border: 1px solid var(--color-base-300); border-radius: 0.625rem; }"
    )
    assert card_outline_redeclarations(css) == []
