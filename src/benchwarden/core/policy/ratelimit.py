"""Token-bucket rate limits evaluated against an immutable bucket snapshot (POLICY_SPEC §7.5).

One bucket per (principal, device, op); runs use the principal `run:<run_id>`. Capacity is `max`
and the bucket refills continuously at `max / per`. The engine never stores a bucket: it returns
the updated bucket and the executor commits it only if the decision is applied.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from benchwarden.config.policy import RateLimit

RateKey = tuple[str, str, str]  # (principal or "run:<id>", device, op)
# Float slack so a bucket refilled to exactly one token is not denied by rounding.
_EPSILON = 1e-9


@dataclass(frozen=True, slots=True)
class Bucket:
    tokens: float
    updated: float  # monotonic seconds


RateState = Mapping[RateKey, Bucket]


@dataclass(frozen=True, slots=True)
class RateCheck:
    allowed: bool
    bucket: Bucket  # the bucket after taking a token (allowed) or unchanged (denied)
    retry_after_s: float


def take(limit: RateLimit, current: Bucket | None, now: float) -> RateCheck:
    """Try to take one token at monotonic time `now`. Pure: `current` is not modified."""
    capacity = float(limit.max)
    rate = capacity / limit.per.seconds
    if current is None:
        tokens = capacity
    else:
        elapsed = max(0.0, now - current.updated)
        tokens = min(capacity, current.tokens + elapsed * rate)
    if tokens >= 1.0 - _EPSILON:
        return RateCheck(True, Bucket(max(0.0, tokens - 1.0), now), 0.0)
    unchanged = current if current is not None else Bucket(tokens, now)
    return RateCheck(False, unchanged, (1.0 - tokens) / rate)
