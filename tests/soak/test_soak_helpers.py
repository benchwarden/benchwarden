"""The soak harness helpers, run in the normal gate (the soak itself is marker `soak`)."""

from __future__ import annotations

from itertools import pairwise

import pytest

from tests.soak import test_soak
from tests.soak.test_soak import describe_failure


def test_describe_failure_keeps_the_original_error_under_a_wrapper() -> None:
    """Soak run 3 recorded only `passed: false`; the AssertionError under Hypothesis's
    FlakyStrategyDefinition was only in the console log."""
    original = AssertionError("the run did not finish\nstacks...")
    wrapper = RuntimeError("Inconsistent data generation!")
    wrapper.__context__ = original
    assert describe_failure(wrapper) == [
        "RuntimeError: Inconsistent data generation!",
        "AssertionError: the run did not finish",
    ]


def test_describe_failure_stops_on_a_cycle_and_after_four_errors() -> None:
    a, b = ValueError("a"), ValueError("b")
    a.__context__, b.__context__ = b, a
    assert describe_failure(a) == ["ValueError: a", "ValueError: b"]
    errors = [KeyError(str(i)) for i in range(6)]
    for outer, inner in pairwise(errors):
        outer.__cause__ = inner
    assert len(describe_failure(errors[0])) == 4


def test_describe_failure_names_where_the_error_was_raised() -> None:
    try:
        raise BlockingIOError(35, "Resource temporarily unavailable")
    except BlockingIOError as exc:
        (line,) = describe_failure(exc)
    assert line.startswith("BlockingIOError: [Errno 35] Resource temporarily unavailable (at ")
    assert "test_soak_helpers.py:" in line


@pytest.mark.posix_only
def test_rss_mb_retries_a_ps_start_that_fails_with_eagain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Soak, 23 Nov 2026: right after a host wake, starting `ps` failed once with EAGAIN."""
    monkeypatch.setattr(test_soak, "Path", _NoProc)
    real_run = test_soak.subprocess.run
    calls = {"n": 0}

    def flaky_run(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] < 3:
            raise BlockingIOError(35, "Resource temporarily unavailable")
        return real_run(*args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(test_soak.subprocess, "run", flaky_run)
    rss = test_soak.rss_mb(pause_s=0.0)
    assert rss is not None
    assert rss > 0
    assert calls["n"] == 3


@pytest.mark.posix_only
def test_rss_mb_raises_when_ps_keeps_failing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The memory criterion is never skipped silently."""
    monkeypatch.setattr(test_soak, "Path", _NoProc)

    def always_fails(*args: object, **kwargs: object) -> object:
        raise BlockingIOError(35, "Resource temporarily unavailable")

    monkeypatch.setattr(test_soak.subprocess, "run", always_fails)
    with pytest.raises(BlockingIOError):
        test_soak.rss_mb(attempts=3, pause_s=0.0)


class _NoProc:
    """Stands in for pathlib.Path so /proc/self/statm looks absent (the `ps` path runs)."""

    def __init__(self, *args: object) -> None:
        pass

    def exists(self) -> bool:
        return False
