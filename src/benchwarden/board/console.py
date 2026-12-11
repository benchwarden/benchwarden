"""Console output for the six steps (it is filmed: short lines, real units, clear verdicts).

Colour goes on the verdict word only (DESIGN.md §5), from the dark state set, and only when the
stream is a TTY and NO_COLOR is unset. The plain text stays greppable.
"""

from __future__ import annotations

import os
import sys
import time
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import TextIO

# DESIGN.md §4, dark set: allow, deny, unknown, pending, warn, probe
_RGB = {
    "PASS": (76, 195, 138),
    "OK": (76, 195, 138),
    "FAIL": (255, 106, 77),
    "DENIED": (255, 106, 77),
    "REJECTED": (255, 106, 77),
    "NOT TESTED": (138, 148, 154),
    "APPROVAL NEEDED": (106, 174, 255),
    "APPROVED": (106, 174, 255),
    "FAKE MODEL": (244, 183, 64),
    "RUNNING": (212, 245, 60),
    "PASSED": (76, 195, 138),
    "FAILED": (255, 106, 77),
    "ERROR": (255, 106, 77),
    "FLAKY": (244, 183, 64),
    "SKIPPED": (138, 148, 154),
    "ABORTED": (138, 148, 154),
}
GLYPH = {"PASS": "✓", "FAIL": "✕", "NOT TESTED": "?"}


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


class Console:
    def __init__(self, stream: TextIO | None = None, *, color: bool | None = None) -> None:
        self.stream = stream or sys.stdout
        if color is None:
            color = (
                hasattr(self.stream, "isatty")
                and self.stream.isatty()
                and not os.environ.get("NO_COLOR")
                and os.environ.get("TERM") != "dumb"
            )
        self.color = bool(color)
        self._t0 = time.monotonic()

    # -------------------------------------------------------------- primitives
    def word(self, text: str) -> str:
        """A verdict or state word, coloured when colour is on."""
        rgb = _RGB.get(text.upper())
        if not self.color or rgb is None:
            return text
        r, g, b = rgb
        return f"\x1b[1;38;2;{r};{g};{b}m{text}\x1b[0m"

    def dim(self, text: str) -> str:
        return f"\x1b[2m{text}\x1b[0m" if self.color else text

    def out(self, text: str = "") -> None:
        print(text, file=self.stream, flush=True)

    def line(self, text: str, indent: int = 6) -> None:
        self.out(" " * indent + text)

    def banner(self, title: str, sub: str) -> None:
        self.out(f"{title}")
        self.out(self.dim(sub))
        self.out()

    @contextmanager
    def step(self, n: int, name: str, what: str) -> Iterator[None]:
        """`[n/6] NAME  what` ... then the body's lines, then the time it took."""
        self.out(f"[{n}/6] {name:<8} {what}")
        t = time.monotonic()
        try:
            yield
        finally:
            self.line(self.dim(f"({time.monotonic() - t:.1f} s)"))
            self.out()

    def table(
        self,
        headers: Sequence[str],
        rows: Sequence[Sequence[str]],
        *,
        verdict_col: int | None = None,
        indent: int = 6,
        max_widths: Sequence[int] | None = None,
    ) -> None:
        """A plain aligned table; only the verdict column is coloured."""
        cells = [[str(c) for c in r] for r in rows]
        if max_widths:
            cells = [
                [
                    c
                    if i >= len(max_widths) or _width(c) <= max_widths[i]
                    else c[: max(1, max_widths[i] - 1)] + "…"
                    for i, c in enumerate(r)
                ]
                for r in cells
            ]
        widths = [_width(h) for h in headers]
        for r in cells:
            for i, c in enumerate(r):
                widths[i] = max(widths[i], _width(c))
        pad = " " * indent

        def fmt(row: Sequence[str], colored: bool) -> str:
            parts = []
            for i, c in enumerate(row):
                fill = " " * (widths[i] - _width(c))
                if colored and i == verdict_col:
                    word = c
                    for v in GLYPH:
                        if c.endswith(v):
                            word = c[: -len(v)] + self.word(v)
                            break
                    parts.append(word + fill)
                else:
                    parts.append(c + fill)
            return (pad + "  ".join(parts)).rstrip()

        self.out(fmt(headers, False))
        self.out(pad + "  ".join("─" * w for w in widths))
        for r in cells:
            self.out(fmt(r, True))

    def elapsed(self) -> float:
        return time.monotonic() - self._t0
