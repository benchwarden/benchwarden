"""Token-bucket rate limits on an immutable snapshot (POL-5, POLICY_SPEC §7.5)."""

from __future__ import annotations

import pytest

from benchwarden.config.policy import RateLimit
from benchwarden.core.policy.ratelimit import Bucket, take

PER_MINUTE = RateLimit.model_validate({"max": 3, "per": "60s"})  # refill 1 token / 20 s


def test_new_bucket_starts_full() -> None:
    check = take(PER_MINUTE, None, now=100.0)
    assert check.allowed
    assert check.bucket == Bucket(tokens=2.0, updated=100.0)


def test_drains_then_denies_with_retry_after() -> None:
    bucket = None
    for _ in range(3):
        check = take(PER_MINUTE, bucket, now=0.0)
        assert check.allowed
        bucket = check.bucket
    denied = take(PER_MINUTE, bucket, now=0.0)
    assert not denied.allowed
    assert denied.retry_after_s == pytest.approx(20.0)
    assert denied.bucket == bucket  # a denial does not change the bucket


def test_refill_is_continuous_and_capped() -> None:
    empty = Bucket(tokens=0.0, updated=0.0)
    assert not take(PER_MINUTE, empty, now=19.0).allowed
    assert take(PER_MINUTE, empty, now=19.0).retry_after_s == pytest.approx(1.0)
    check = take(PER_MINUTE, empty, now=20.0)
    assert check.allowed and check.bucket.tokens == pytest.approx(0.0)
    capped = take(PER_MINUTE, empty, now=10_000.0)
    assert capped.bucket.tokens == pytest.approx(2.0)  # capacity 3, one taken


def test_take_does_not_mutate_the_snapshot() -> None:
    bucket = Bucket(tokens=1.0, updated=0.0)
    take(PER_MINUTE, bucket, now=0.0)
    assert bucket == Bucket(tokens=1.0, updated=0.0)


def test_clock_going_backwards_never_adds_tokens() -> None:
    bucket = Bucket(tokens=0.0, updated=50.0)
    assert not take(PER_MINUTE, bucket, now=10.0).allowed


def test_fast_rate_float_edge() -> None:
    fifty = RateLimit.model_validate({"max": 50, "per": "1s"})
    bucket = Bucket(tokens=0.0, updated=0.0)
    assert take(fifty, bucket, now=0.02).allowed  # exactly one token refilled
