"""Failure triage stays close to plain triage (docs/tools/TRACE_TRIAGE.md §4): `analyze_failure`
on a failing trace plus a passing reference of the same size, with a DBC, takes at most 2.5
times `analyze_trace` on the failing trace alone (measured at 1M + 1M frames: 1.9x; here 200k
+ 200k frames to keep the suite short). Both read the same text, so the ratio is stable across
machines; with `CI` set it is relaxed to 3.5x.
"""

from __future__ import annotations

import os
import time

import pytest

from benchwarden.analysis import analyze_failure, analyze_trace, load_dbc, read_trace
from benchwarden.analysis.sample import DBC, sample_trace

LIMIT = 3.5 if os.environ.get("CI") else 2.5
SECONDS = 910.0  # about 200k frames per trace


@pytest.mark.slow
def test_failure_triage_costs_at_most_a_small_multiple_of_triage() -> None:
    failing = sample_trace(failing=True, duration_s=SECONDS).encode()
    passing = sample_trace(failing=False, duration_s=SECONDS).encode()
    dbc = load_dbc(DBC)
    start = time.perf_counter()
    summary, _ = analyze_trace(read_trace(failing, "asc"), dbc, bitrate=500_000)
    plain = time.perf_counter() - start
    start = time.perf_counter()
    report = analyze_failure(failing, "asc", dbc=dbc, reference=passing, bitrate=500_000)
    full = time.perf_counter() - start
    assert summary.frames > 190_000 and report.causes[0].kind == "ecu_reset"
    assert full <= LIMIT * plain, f"{full:.2f} s vs {plain:.2f} s"
