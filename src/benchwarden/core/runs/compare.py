"""Compare two runs (RUN-13): new failures, fixed, still failing, new flaky, DUT metadata diff.

Cases are matched by instance name (`startup[voltage=9.0]#2`). "Failing" means `failed` or
`error`. Pure.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

FAILING = frozenset({"failed", "error"})


def compare(
    current: Mapping[str, str],
    baseline: Mapping[str, str],
    current_dut: Mapping[str, Any],
    baseline_dut: Mapping[str, Any],
) -> dict[str, Any]:
    """`current`/`baseline`: case instance name -> status."""
    names = sorted(set(current) | set(baseline))
    now_bad = {n for n in names if current.get(n) in FAILING}
    was_bad = {n for n in names if baseline.get(n) in FAILING}
    keys = sorted(set(current_dut) | set(baseline_dut))
    return {
        "dut_diff": {
            k: {"baseline": baseline_dut.get(k), "current": current_dut.get(k)}
            for k in keys
            if current_dut.get(k) != baseline_dut.get(k)
        },
        "new_failures": sorted(now_bad - was_bad),
        "fixed": sorted(n for n in was_bad - now_bad if n in current),
        "still_failing": sorted(now_bad & was_bad),
        "new_flaky": sorted(
            n for n in names if current.get(n) == "flaky" and baseline.get(n) != "flaky"
        ),
    }
