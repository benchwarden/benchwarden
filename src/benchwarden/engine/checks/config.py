"""Thresholds of the checks (ENGINE_SPEC §8). Every default is written down in the spec."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from benchwarden.analysis.signals import words
from benchwarden.engine.model import Json

COUNTER_WORDS = frozenset(("counter", "cnt", "alive", "rolling", "seq"))
CHECKSUM_WORDS = frozenset(("crc", "checksum", "chk"))


def is_counter(name: str) -> bool:
    """A signal named like a rolling counter (whole words: `AliveCounter`, `Msg_Cnt`)."""
    return any(w in COUNTER_WORDS for w in words(name))


def is_checksum(name: str) -> bool:
    return any(w in CHECKSUM_WORDS for w in words(name))


@dataclass(frozen=True, slots=True)
class CheckConfig:
    cycle_tolerance: float = 0.25  # early below P·(1 - tol), late above P·(1 + tol)
    timeout_cycles: float = 3.0  # a gap of k·P or more is a timeout
    burst_gap_ms: float = 100.0  # error frames closer than this belong to one burst
    burst_min_frames: int = 2
    burst_error_frames: int = 16  # a burst this long is an error (TEC +8 each passes 128)
    stuck_frames: int = 5  # a counter holding one value this many frames is stuck
    stuck_signals: tuple[str, ...] = ()  # "Message.Signal" names checked for holding a value
    stuck_for_s: float = 2.0
    max_runs_per_signal: int = 50  # out-of-range or stuck runs listed per signal

    def to_dict(self) -> dict[str, Json]:
        out = asdict(self)
        out["stuck_signals"] = list(self.stuck_signals)
        return out
