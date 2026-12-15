"""The image's css stage builds from the same sources as CI (#953).

Tailwind emits a rule only for a class it finds in a scanned source, and says
nothing when a source is missing. app.css turns off automatic detection and
lists its sources with @source; the Dockerfile's css stage must copy each one,
or the image's stylesheet silently loses the classes found only there.
"""

from pathlib import PurePosixPath, Path
import re

ROOT = Path(__file__).parents[1]
APP_CSS = ROOT / "static" / "src" / "app.css"
DOCKERFILE = ROOT / "Dockerfile"


def css_sources(css):
    """Repo-relative paths of app.css's @source lines; `@source not` and inline() are left out."""
    base = PurePosixPath("static/src")
    paths = []
    for relative in re.findall(r'^@source\s+"([^"]+)"\s*;', css, re.M):
        parts = []
        for part in (base / relative).parts:
            if part == "..":
                parts.pop()
            elif part != ".":
                parts.append(part)
        paths.append(PurePosixPath(*parts))
    return paths


def css_stage_copies(dockerfile):
    """(source, destination) of each COPY in the css stage; destinations are relative to WORKDIR."""
    stage = re.search(r"^FROM\s+\S+\s+AS\s+css\s*$(.*?)(?=^FROM\s)", dockerfile, re.M | re.S | re.I)
    assert stage, "the Dockerfile has no css stage"
    copies = []
    for line in re.findall(r"^COPY\s+(.+)$", stage.group(1), re.M):
        args = [arg for arg in line.split() if not arg.startswith("--")]
        *sources, destination = args
        copies.extend((PurePosixPath(source), PurePosixPath(destination)) for source in sources)
    return copies


def uncopied(sources, copies):
    """The sources no COPY puts at the same path in the stage."""
    return [
        source for source in sources
        if not any(source.is_relative_to(src) and src == dest for src, dest in copies)
    ]


def test_tailwind_scans_only_the_listed_sources():
    css = APP_CSS.read_text(encoding="utf-8")

    assert re.search(r'^@import\s+"tailwindcss"\s+source\(none\)\s*;', css, re.M)


def test_the_css_stage_copies_every_source_app_css_scans():
    sources = css_sources(APP_CSS.read_text(encoding="utf-8"))
    copies = css_stage_copies(DOCKERFILE.read_text(encoding="utf-8"))

    assert PurePosixPath("finance/templatetags") in sources
    for source in sources:
        assert (ROOT / source).exists(), source
    assert uncopied(sources, copies) == []


def test_a_source_the_stage_leaves_out_is_reported():
    # The css stage as it was before #953: templates, but not the template tags.
    dockerfile = (
        "FROM debian AS css\nWORKDIR /src\nCOPY static/src static/src\nCOPY templates templates\n"
        "RUN build\nFROM python AS app\nCOPY finance/templatetags finance/templatetags\n"
    )
    css = '@import "tailwindcss" source(none);\n@source "../../templates";\n@source "../../finance/templatetags";\n'

    assert uncopied(css_sources(css), css_stage_copies(dockerfile)) == [PurePosixPath("finance/templatetags")]


def test_a_source_copied_to_another_path_is_reported():
    dockerfile = "FROM debian AS css\nCOPY finance/templatetags tags\nFROM python\n"
    css = '@source "../../finance/templatetags";\n@source not "./vendor";\n@source "../js/app.js";\n'

    assert css_sources(css) == [PurePosixPath("finance/templatetags"), PurePosixPath("static/js/app.js")]
    assert uncopied(css_sources(css), css_stage_copies(dockerfile)) == [
        PurePosixPath("finance/templatetags"),
        PurePosixPath("static/js/app.js"),
    ]
