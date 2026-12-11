"""The checks (ENGINE_SPEC §8): pure functions from a Timeline to sorted findings."""

from __future__ import annotations

from benchwarden.engine.checks.config import CheckConfig, is_checksum, is_counter
from benchwarden.engine.checks.cycle_time import check_cycle_time
from benchwarden.engine.checks.error_frames import check_error_frames
from benchwarden.engine.checks.signal_range import check_signal_range
from benchwarden.engine.model import Finding
from benchwarden.engine.timeline import Timeline


def run_checks(tl: Timeline, config: CheckConfig | None = None) -> list[Finding]:
    """Every check on `tl`, sorted by time, rule and subject (untimed findings last)."""
    cfg = config or CheckConfig()
    found = check_cycle_time(tl, cfg) + check_error_frames(tl, cfg) + check_signal_range(tl, cfg)
    return sorted(found, key=Finding.order)


__all__ = [
    "CheckConfig",
    "check_cycle_time",
    "check_error_frames",
    "check_signal_range",
    "is_checksum",
    "is_counter",
    "run_checks",
]
