"""Bounded regular-expression matching for patterns or text an agent controls (ADR-0022).

Python's `re` holds the GIL for a whole match, so a catastrophically backtracking pattern
(`(a|aa)+$` on a few dozen characters) freezes *every* thread for seconds to days, including the
lease watchdog and the safe-state pass (second Phase 8 audit, finding 1). These helpers use the
`regex` module instead: `concurrent=True` releases the GIL while matching and `timeout` stops a
runaway match. Used for `serial.read` / `serial.expect` patterns and for action parameter
patterns matched against agent-supplied values.
"""

from __future__ import annotations

from typing import Any

import regex

MATCH_TIMEOUT_S = 0.05  # one match on at most 64 KiB of text


class PatternTooSlow(ValueError):
    """A pattern did not finish matching within the time budget."""

    def __init__(self, pattern: str, timeout: float) -> None:
        super().__init__(
            f"the pattern {pattern!r} took longer than {timeout * 1000:g} ms to match; "
            "use a simpler pattern (no nested repetition such as (a+)+)."
        )
        self.pattern = pattern


def compile_pattern(pattern: str) -> Any:
    """Compile with the `regex` module (the syntax of `re`). Raises regex.error."""
    return regex.compile(pattern)


def search(compiled: Any, text: str, *, timeout: float = MATCH_TIMEOUT_S) -> Any:
    """`compiled.search(text)` without holding the GIL, at most `timeout` s. Raises
    PatternTooSlow."""
    try:
        return compiled.search(text, timeout=timeout, concurrent=True)
    except TimeoutError:
        raise PatternTooSlow(compiled.pattern, timeout) from None


def fullmatch(pattern: str, text: str, *, timeout: float = MATCH_TIMEOUT_S) -> bool:
    """Whether `text` fully matches `pattern`, bounded like `search`. Raises PatternTooSlow."""
    try:
        return regex.fullmatch(pattern, text, timeout=timeout, concurrent=True) is not None
    except TimeoutError:
        raise PatternTooSlow(pattern, timeout) from None
