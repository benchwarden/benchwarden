"""NFR-PERF-2: executor overhead for actuation p99 ≤ 25 ms, including the fsynced decision record.

The sim driver is in-memory (microseconds), so the time of `Executor.submit` is an upper bound on
the executor's own overhead: gates, policy, lock, approval resolution, the write-ahead fsync,
the worker hand-off, the state update and the result record. The requirement is informational on
CI (shared runners have unpredictable disks): with `CI` set the result is printed, not asserted.
`scripts/check.py` runs `tests/perf` in its own step without coverage tracing.
"""

from __future__ import annotations

import os
import time
from datetime import timedelta
from pathlib import Path

import pytest

from tests.rig import ExecRig

N = 300
P99_LIMIT_MS = 25.0


@pytest.mark.slow
def test_executor_actuation_overhead_p99(tmp_path: Path) -> None:
    rig = ExecRig(tmp_path)
    try:
        rig.safety.boot()
        rig.power_up()  # also runs the device check, so it is not part of the samples
        samples: list[float] = []
        for i in range(N):
            rig.clock.advance(timedelta(seconds=1.1))  # stay under the 60/min rate limit
            params = {"channel": "ch1", "voltage": 11.0 + (i % 2), "current_limit": 2.0}
            start = time.perf_counter()
            result = rig.submit("psu.set", "psu1", params)
            samples.append(time.perf_counter() - start)
            assert result.ok, result.reasons
        samples.sort()
        p99_ms = samples[int(len(samples) * 0.99) - 1] * 1000
        median_ms = samples[len(samples) // 2] * 1000
        print(f"executor p99 = {p99_ms:.2f} ms, median {median_ms:.2f} ms (limit {P99_LIMIT_MS})")
        assert rig.world.psu_truth("psu1", "ch1").voltage_set == 12.0  # really applied
        if not os.environ.get("CI"):
            assert p99_ms <= P99_LIMIT_MS
    finally:
        rig.close()
