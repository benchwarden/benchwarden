"""Plan wait accuracy (NFR-PERF-4, SHOULD, informational): ±20 ms, best effort.

The runner's `wait` is an interruptible `Event.wait`; the OS scheduler decides the jitter. The
assertion uses the CI relaxation (x3) of the other benchmarks; the measured error is printed.
"""

from __future__ import annotations

import statistics
import time
from pathlib import Path

from tests.unit.runs.test_runner import Env, p

TARGET_S = 0.2
N = 10


def test_wait_accuracy(tmp_path: Path) -> None:
    env = Env(tmp_path)
    try:
        runner = env.runner(p("      - wait: {duration: 200ms}\n"))
        step = runner.expanded.cases[0].steps[0]
        errors = []
        for _ in range(N):
            t0 = time.perf_counter()
            assert runner._step(step, {}).ok
            errors.append(abs(time.perf_counter() - t0 - TARGET_S) * 1000)
    finally:
        env.store.close()
    worst = max(errors)
    print(f"wait 200 ms x{N}: mean error {statistics.mean(errors):.2f} ms, worst {worst:.2f} ms")
    assert worst <= 60.0  # 20 ms x 3 (CI relaxation, NFR-PERF-1 convention)
