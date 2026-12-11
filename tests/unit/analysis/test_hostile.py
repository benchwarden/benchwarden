"""Hostile inputs (ADR-0020): every case of tests/fixtures/analysis/hostile.py ends within its
time budget with the documented error or bounded output (the same cases run under Pyodide in
scripts/pyodide_check.mjs), plus limits that only pytest exercises."""

from __future__ import annotations

import importlib.util
import struct
import sys
import time
import zlib
from pathlib import Path
from types import ModuleType

import pytest

import benchwarden.analysis as analysis
from benchwarden.analysis import Limits, TraceFormatError, analyze_trace, read_blf, read_trace

HOSTILE_PATH = Path(__file__).parents[2] / "fixtures" / "analysis" / "hostile.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bw_hostile_cases", HOSTILE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up while building the class
    spec.loader.exec_module(module)
    return module


hostile = _load()
CASES = hostile.cases()


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_hostile_case(case: object) -> None:
    # Budgets are for an unloaded machine; CI and a laptop running other work get 3x.
    assert hostile.run_case(case, analysis, budget_factor=3.0) is None


def test_the_small_hostile_files_are_small() -> None:
    small = {c.name: len(c.trace) + len(c.dbc or b"") for c in CASES}
    assert small["blf_zero_size_unknown_version"] == 256
    assert small["blf_zero_size_can_message"] == 256
    assert small["dbc_signal_of_4_billion_bits"] == 88


def test_inflation_is_capped_in_total() -> None:
    """Containers under the per-container cap still add up to the total cap."""
    marker = struct.pack("<4sHHLL", b"LOBJ", 32, 1, 1 << 16, 96)  # skipped object type
    payload = (marker + bytes((1 << 16) - len(marker))) * 16  # 1 MiB of valid objects
    deflated = zlib.compress(payload, 9)
    body = struct.pack("<H6xL4x", 2, 1 << 20) + deflated
    size = 16 + len(body)
    one = struct.pack("<4sHHLL", b"LOBJ", 16, 1, size, 10) + body + bytes(size % 4)
    data = hostile.blf_header() + one * 10
    with pytest.raises(TraceFormatError, match="inflate to more than 4194304 bytes"):
        list(read_blf(data, limits=Limits(max_blf_inflated_bytes=4 << 20)))
    assert list(read_blf(data)) == []  # only skipped objects, within the default caps


def test_cancelling_a_large_trace_stops_early() -> None:
    lines = "".join(f" {i * 0.001:.6f} 1  100 Rx d 1 00\n" for i in range(50_000)).encode()
    calls: list[int] = []

    def progress(n: int) -> bool:
        calls.append(n)
        return n < 20_000

    start = time.perf_counter()
    with pytest.raises(analysis.AnalysisCancelled):
        analyze_trace(read_trace(hostile.ASC_HEADER + lines, "asc", progress=progress))
    assert calls == [10_000, 20_000] and time.perf_counter() - start < 3.0


@pytest.mark.slow
def test_many_unique_ids_stay_bounded() -> None:
    """The audit's 1M distinct ids gave a 126 MB summary and a 223 MB triage; 200k here."""
    lines = b"".join(
        b" %.6f 1  %Xx Rx d 1 00\n" % (i * 0.0002, 0x10000 + i) for i in range(200_000)
    )
    start = time.perf_counter()
    summary, triage = analyze_trace(read_trace(hostile.ASC_HEADER + lines, "asc"),
                                    analysis.load_dbc(hostile.DBC))  # fmt: skip
    elapsed = time.perf_counter() - start
    assert len(summary.per_id) == 4096 and summary.omitted_ids == 200_000 - 4096
    unknown = [f for f in triage.findings if f.kind == "unknown_id"]
    assert len(unknown) == 500 and triage.omitted_findings == {"unknown_id": 4096 - 500}
    assert elapsed < 15.0


FAILURE_CASES = hostile.failure_cases()


@pytest.mark.parametrize("case", FAILURE_CASES, ids=[c.name for c in FAILURE_CASES])
def test_hostile_failure_case(case: object) -> None:
    """Hostile test logs and traces through `analyze_failure`: the documented error or a
    bounded report, within the time budget (also under Pyodide)."""
    assert hostile.run_failure_case(case, analysis, budget_factor=3.0) is None
