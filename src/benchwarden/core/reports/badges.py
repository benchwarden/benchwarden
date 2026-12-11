"""State badges for rendered reports (DESIGN.md §4, §5, §9; ADR-0023).

Every status a report shows maps to one of the design system's states: a badge style, a glyph
and a word, so a state never reads by colour alone (greyscale print must still read). New
statuses map to an existing state; there are no new colours. The admin console carries the same
table for run statuses (in `console/src`).
"""

from __future__ import annotations

from typing import NamedTuple

from markupsafe import Markup


class Badge(NamedTuple):
    style: str  # bw-badge--<style>; "" is the neutral badge
    glyph: str | None  # a key of GLYPHS; None for RUNNING (its pulsing dot is the glyph)
    word: str


# 16 x 16 viewBox, 1.5 px stroke, round caps and joins (DESIGN.md §9).
GLYPHS: dict[str, str] = {
    "allow": '<path d="M3.5 8.5l3 3 6-7"/>',
    "deny": '<circle cx="8" cy="8" r="5.5"/><path d="M4.2 11.8l7.6-7.6"/>',
    "fail": '<path d="M4.5 4.5l7 7M11.5 4.5l-7 7"/>',
    "pending": '<circle cx="8" cy="8" r="5.5"/><path d="M8 5v3.2l2 1.3"/>',
    "warn": '<path d="M8 2.5l6 10.5H2z"/><path d="M8 6.5v3"/><path d="M8 11.3v.2"/>',
    "flaky": '<path d="M3 6.5c1.7-1.3 3.3-1.3 5 0s3.3 1.3 5 0M3 10.5c1.7-1.3 3.3-1.3 5 0s3.3 '
    '1.3 5 0"/>',
    "latch": '<rect x="3.5" y="7" width="9" height="6.5" rx="1"/>'
    '<path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"/>',
    "unknown": '<circle cx="8" cy="8" r="5.5" stroke-dasharray="2 2"/>'
    '<path d="M6.6 6.4a1.5 1.5 0 1 1 2.1 1.4c-.5.2-.7.6-.7 1.1"/><path d="M8 10.9v.2"/>',
}

CASE_BADGES: dict[str, Badge] = {
    "pending": Badge("unknown", "unknown", "PENDING"),
    "running": Badge("running", None, "RUNNING"),
    "passed": Badge("allow", "allow", "PASSED"),
    "failed": Badge("deny", "fail", "FAILED"),
    "flaky": Badge("warn", "flaky", "FLAKY"),
    "error": Badge("deny", "fail", "ERROR"),
    "skipped": Badge("unknown", "unknown", "SKIPPED"),
    "aborted": Badge("unknown", "unknown", "ABORTED"),
}

RUN_BADGES: dict[str, Badge] = {
    "validating": Badge("unknown", "unknown", "VALIDATING"),
    "rejected": Badge("deny", "deny", "REJECTED"),
    "pending_approval": Badge("pending", "pending", "APPROVAL NEEDED"),
    "queued": Badge("unknown", "unknown", "QUEUED"),
    "running": Badge("running", None, "RUNNING"),
    "completed": Badge("allow", "allow", "COMPLETED"),
    "aborted": Badge("warn", "warn", "ABORTED"),
    "deadline_exceeded": Badge("warn", "warn", "DEADLINE EXCEEDED"),
    "error": Badge("deny", "fail", "ERROR"),
}

TABLES = {"case": CASE_BADGES, "run": RUN_BADGES}


def glyph_svg(name: str) -> Markup:
    """An inline state glyph (decorative: the word next to it carries the meaning)."""
    return Markup(  # noqa: S704 - constant SVG from GLYPHS, no data
        '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">'
        f"{GLYPHS[name]}</svg>"
    )


def badge_html(badge: Badge, *, small: bool = False) -> Markup:
    """A `bw-badge` span: glyph + word, styled by the state."""
    classes = ["bw-badge"]
    if badge.style:
        classes.append(f"bw-badge--{badge.style}")
    if small:
        classes.append("bw-badge--sm")
    icon = glyph_svg(badge.glyph) if badge.glyph else Markup("")
    return Markup('<span class="{}">{}{}</span>').format(" ".join(classes), icon, badge.word)


def status_badge(status: object, kind: str = "case", *, small: bool = True) -> Markup:
    """The badge for a case or run status; an unmapped value shows as UNKNOWN with its text."""
    text = "" if status is None else str(status)
    badge = TABLES[kind].get(text) or Badge(
        "unknown", "unknown", text.upper().replace("_", " ") or "UNKNOWN"
    )
    return badge_html(badge, small=small)
