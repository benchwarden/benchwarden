"""The design system (ADR-0023): packaged copies match docs/design, surfaces use tokens only, and
the console never parses agent-controlled text as HTML."""

from __future__ import annotations

import re
from importlib import resources
from pathlib import Path

import pytest

from benchwarden.admin.assets import STATIC_FILES, read_static

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "design"
PACKAGE = Path(str(resources.files("benchwarden")))
DESIGN = PACKAGE / "design"
SHARED = [
    "tokens.css",
    "components.css",
    "assets/mark.svg",
    "assets/mark-mono.svg",
    "assets/favicon.svg",
]
HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.mark.parametrize("name", SHARED)
def test_packaged_design_files_match_docs(name: str) -> None:
    assert (DESIGN / name).read_bytes() == (DOCS / name).read_bytes(), (
        f"src/benchwarden/design/{name} differs from docs/design/{name}"
    )


@pytest.mark.parametrize(
    "path",
    [
        PACKAGE / "core" / "reports" / "templates" / "report.css",
        pytest.param(
            ROOT / "console" / "src" / "style.css", marks=pytest.mark.console_ui, id="style.css"
        ),
    ],
    ids=lambda p: p.name,
)
def test_surface_css_uses_tokens_only(path: Path) -> None:
    """DESIGN.md: never hard-code a hex value in a component; use the --bw-* tokens."""
    assert HEX.findall(path.read_text(encoding="utf-8")) == []


@pytest.mark.console_ui
def test_console_never_parses_html() -> None:
    sources = sorted((ROOT / "console" / "src").rglob("*.ts"))
    assert sources
    for path in sources:
        script = path.read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            assert sink not in script, f"{path.name} uses {sink}"


@pytest.mark.console_ui
def test_console_page_has_no_inline_code() -> None:
    """The page CSP has no 'unsafe-inline', so inline script, style or handlers would not run."""
    page = (PACKAGE / "admin" / "ui" / "dist" / "index.html").read_text(encoding="utf-8")
    assert re.search(r"<script(?![^>]*\bsrc=)", page) is None
    assert "<style" not in page and " style=" not in page
    assert re.search(r"\son[a-z]+=", page) is None


@pytest.mark.console_ui
def test_console_references_only_served_files() -> None:
    page = (PACKAGE / "admin" / "ui" / "dist" / "index.html").read_text(encoding="utf-8")
    for name in re.findall(r"/admin/ui/static/([^\"']+)", page):
        assert name in STATIC_FILES, name
    fonts = (DESIGN / "fonts.css").read_text(encoding="utf-8")
    for name in re.findall(r'url\("([^"]+)"\)', fonts):
        assert name in STATIC_FILES, name


@pytest.mark.parametrize("name", sorted(STATIC_FILES))
def test_every_static_file_exists(name: str) -> None:
    found = read_static(name)
    assert found is not None and found[0]


def test_fonts_ship_with_their_licenses() -> None:
    fonts = DESIGN / "fonts"
    for name in ("OFL-Barlow.txt", "OFL-BarlowCondensed.txt", "OFL-JetBrainsMono.txt"):
        assert "SIL Open Font License, Version 1.1" in (fonts / name).read_text(encoding="utf-8")
    assert "SIL Open Font License" in (ROOT / "NOTICE").read_text(encoding="utf-8")


def _ts_block(source: str, name: str) -> str:
    """The body of a TS object literal `export const <name> ... = { ... };`."""
    start = source.index(f"export const {name}")
    return source[start : source.index("};", start)]


@pytest.mark.console_ui
def test_console_maps_every_run_status() -> None:
    """console/src mirrors core/reports/badges.py for run statuses: style, glyph and word."""
    from benchwarden.core.reports.badges import RUN_BADGES

    src = ROOT / "console" / "src"
    ui = (src / "ui.ts").read_text(encoding="utf-8")
    strings = (src / "strings.ts").read_text(encoding="utf-8")
    pair = re.compile(r'^\s*(\w+): "([^"]*)",$', re.MULTILINE)
    words = dict(pair.findall(_ts_block(strings, "RUN_WORDS")))
    run_state = dict(pair.findall(_ts_block(ui, "RUN_STATE")))
    styles = {
        state: (cls, glyph or None)
        for state, cls, glyph in re.findall(
            r'^\s*(\w+): \["(\w*)", (?:"(\w+)"|null)\],$',
            _ts_block(ui, "STATE_STYLE"),
            re.MULTILINE,
        )
    }
    for status, badge in RUN_BADGES.items():
        assert words.get(status) == badge.word, status
        assert styles[run_state[status]] == (badge.style, badge.glyph), status


@pytest.mark.console_ui
def test_console_maps_every_case_status() -> None:
    """console/src mirrors core/reports/badges.py for case statuses: style, glyph and word."""
    from benchwarden.core.reports.badges import CASE_BADGES

    src = ROOT / "console" / "src"
    ui = (src / "ui.ts").read_text(encoding="utf-8")
    strings = (src / "strings.ts").read_text(encoding="utf-8")
    pair = re.compile(r'^\s*(\w+): "([^"]*)",$', re.MULTILINE)
    words = dict(pair.findall(_ts_block(strings, "CASE_WORDS")))
    case_state = dict(pair.findall(_ts_block(ui, "CASE_STATE")))
    styles = {
        state: (cls, glyph or None)
        for state, cls, glyph in re.findall(
            r'^\s*(\w+): \["(\w*)", (?:"(\w+)"|null)\],$',
            _ts_block(ui, "STATE_STYLE"),
            re.MULTILINE,
        )
    }
    assert set(case_state) == set(CASE_BADGES)
    for status, badge in CASE_BADGES.items():
        assert words.get(status) == badge.word, status
        assert styles[case_state[status]] == (badge.style, badge.glyph), status
