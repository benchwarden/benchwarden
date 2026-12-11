"""CLI output helpers: exit codes, global options and text/JSON rendering (ARCHITECTURE §13)."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any, NoReturn

import typer


class ExitCode(IntEnum):
    """Process exit codes shared by every command (ARCHITECTURE §13, CLI-5)."""

    OK = 0
    ERROR = 1
    VALIDATION_FAILED = 2
    DENIED = 3
    SERVER_UNREACHABLE = 4


@dataclass(frozen=True)
class GlobalOptions:
    """Options given before the command name (`benchwarden --json validate ...`)."""

    data_dir: Path | None = None
    json: bool = False
    token: str | None = None


def global_options(ctx: typer.Context) -> GlobalOptions:
    obj = ctx.find_root().obj
    return obj if isinstance(obj, GlobalOptions) else GlobalOptions()


DEFAULT_DATA_DIR = Path(".benchwarden")


def data_dir(ctx: typer.Context) -> Path:
    """The data directory: --data-dir / BENCHWARDEN_DATA_DIR, else ./.benchwarden."""
    return global_options(ctx).data_dir or DEFAULT_DATA_DIR


def want_json(ctx: typer.Context, local: bool) -> bool:
    """True if JSON output was requested globally or on the command itself."""
    return local or global_options(ctx).json


def print_json(payload: dict[str, Any]) -> None:
    """Write one JSON document to stdout (stable key order)."""
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def echo(message: str = "", *, err: bool = False) -> None:
    typer.echo(message, err=err)


# ------------------------------------------------------------------ untrusted text
# Bidirectional overrides and isolates (Trojan Source): they reorder what a terminal shows.
_BIDI = frozenset(range(0x202A, 0x202F)) | frozenset(range(0x2066, 0x206A))


def _escape(ch: str) -> str:
    code = ord(ch)
    return f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}"


def safe(value: object) -> str:
    """`str(value)` made safe to print on a terminal: every C0 and C1 control character
    (ESC, BEL, CR, newline and tab included), DEL, the Unicode line/paragraph separators and
    the bidi override characters are shown as visible escapes like `\\x1b`.

    Apply it to every piece of data that came from the store, the audit, a server or a device
    (agent-controlled text), never to our own formatting or colour codes. Pure.
    """
    text = str(value)
    if text.isprintable():
        return text
    return "".join(
        _escape(ch)
        if (ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ord(ch) in _BIDI or ch in "\u2028\u2029")
        else ch
        for ch in text
    )


def finish(code: ExitCode) -> NoReturn:
    """Exit with the given code (raises typer.Exit)."""
    raise typer.Exit(int(code))


# ------------------------------------------------------------------ verdict colour (DESIGN.md §5)
# Only the verdict word is coloured, with the dark-theme state colours; everything else stays
# plain so the text form is identical when piped, redirected, under NO_COLOR or in --json mode.
_RGB = {
    "allow": (76, 195, 138),
    "deny": (255, 106, 77),
    "pending": (106, 174, 255),
    "warn": (244, 183, 64),
    "latch": (209, 46, 25),
}
_BOLD = frozenset({"deny", "latch"})
_RUN_KIND = {
    "completed": "allow",
    "passed": "allow",
    "rejected": "deny",
    "failed": "deny",
    "error": "deny",
    "pending_approval": "pending",
    "aborted": "warn",
    "deadline_exceeded": "warn",
    "flaky": "warn",
}
_IN_LINE = re.compile(r"^[✔✘]|\b(?:DENIED|APPROVAL REQUIRED|LATCHED|FAILED|OK)\b")
_IN_LINE_KIND = {
    "✔": "allow",
    "✘": "deny",
    "DENIED": "deny",
    "APPROVAL REQUIRED": "pending",
    "LATCHED": "latch",
    "FAILED": "deny",
    "OK": "allow",
}


def colour_enabled() -> bool:
    """True only for a terminal on stdout without NO_COLOR (https://no-color.org) or TERM=dumb."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    isatty = getattr(sys.stdout, "isatty", None)
    return bool(isatty is not None and isatty())


def verdict(word: str, kind: str | None) -> str:
    """`word` in its state colour when colour is enabled, else unchanged. `kind` is allow, deny,
    pending, warn or latch; None (or any other value) leaves the word plain."""
    rgb = _RGB.get(kind or "")
    if rgb is None or not colour_enabled():
        return word
    bold = "1;" if kind in _BOLD else ""
    return f"\x1b[{bold}38;2;{rgb[0]};{rgb[1]};{rgb[2]}m{word}\x1b[0m"


def status_verdict(status: str, width: int = 0) -> str:
    """A run or case status coloured by its state, padded to `width` visible characters."""
    return verdict(status, _RUN_KIND.get(status)) + " " * max(0, width - len(status))


def verdicts_in(line: str) -> str:
    """Colour the leading ✔/✘ and the verdict words of a demo or status line."""
    if not colour_enabled():
        return line
    return _IN_LINE.sub(lambda m: verdict(m.group(0), _IN_LINE_KIND[m.group(0)]), line)
