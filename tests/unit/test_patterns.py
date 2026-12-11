"""Bounded regex matching for agent-controlled patterns and text (ADR-0022, second audit)."""

from __future__ import annotations

import itertools
import threading
import time

import pytest

from benchwarden import patterns

SLOW = r"(a|aa)+$"  # backtracks exponentially even in the regex module
SLOW_TEXT = "a" * 60 + "b"


def test_search_and_fullmatch() -> None:
    compiled = patterns.compile_pattern(r"BOOT fw=\d+")
    assert patterns.search(compiled, "x\nBOOT fw=4\n") is not None
    assert patterns.search(compiled, "nothing") is None
    assert patterns.fullmatch(r"[a-z]+", "abc") and not patterns.fullmatch(r"[a-z]+", "ab1")


def test_a_runaway_pattern_is_stopped() -> None:
    start = time.monotonic()
    with pytest.raises(patterns.PatternTooSlow, match="simpler pattern") as err:
        patterns.search(patterns.compile_pattern(SLOW), SLOW_TEXT)
    assert time.monotonic() - start < 0.5 and err.value.pattern == SLOW
    with pytest.raises(patterns.PatternTooSlow):
        patterns.fullmatch(SLOW, SLOW_TEXT)


def test_other_threads_keep_running_during_a_match() -> None:
    """The GIL is released while matching: the lease watchdog and safe-state can run."""
    ticks: list[float] = []
    stop = threading.Event()

    def ticker() -> None:
        while not stop.is_set():
            ticks.append(time.monotonic())
            time.sleep(0.005)

    t = threading.Thread(target=ticker)
    t.start()
    time.sleep(0.02)
    with pytest.raises(patterns.PatternTooSlow):
        patterns.search(patterns.compile_pattern(SLOW), SLOW_TEXT, timeout=0.5)
    stop.set()
    t.join()
    gaps = [b - a for a, b in itertools.pairwise(ticks)]
    assert max(gaps) < 0.2
