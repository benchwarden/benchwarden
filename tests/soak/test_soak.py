"""Soak test (NFR-REL-1): the chaos machine for hours, plus a real-time plan run every few
minutes, with resident-memory tracking. Skipped by default (marker `soak`).

    BW_SOAK_HOURS=12 uv run pytest -m soak tests/soak -s       # the release soak
    BW_SOAK_HOURS=1  uv run pytest -m soak tests/soak -s       # the nightly job

On a laptop, keep the host awake (`caffeinate -is` on macOS). Hours are counted in awake
(monotonic) time; `host_sleep_hours` in the result shows how long the host slept.

Pass criteria: no invariant violation (every chaos step checks INV-1/2/4/7/8/9/13 and the
audit chain; every plan run must complete with 0 limit violations reaching hardware) and a
resident-memory growth below 50 MB between the end of the warm-up and the end. The result is
written to `BW_SOAK_RESULT` (default `soak-result.json`) for STATUS.md, with `failure`: the
error and the errors it was raised from (Hypothesis reports a failure it cannot replay as
`Flaky...`; the original error is the one under it).

Memory: the current RSS (/proc on Linux, `ps` on macOS). Windows: memory is not measured (the
soak still runs).
"""

from __future__ import annotations

import gc
import json
import os
import platform
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, settings
from hypothesis.stateful import run_state_machine_as_test

from benchwarden.clock import SystemClock
from benchwarden.services.admin import AdminService
from tests.integration.conftest import make_project, start
from tests.property.test_chaos import Chaos

pytestmark = pytest.mark.soak

HOURS = float(os.environ.get("BW_SOAK_HOURS", "1"))
RESULT = Path(os.environ.get("BW_SOAK_RESULT", "soak-result.json"))
PLAN_EVERY_S = float(os.environ.get("BW_SOAK_PLAN_EVERY_S", "600"))
BATCH = settings(
    max_examples=20,
    stateful_step_count=25,
    deadline=None,
    database=None,
    suppress_health_check=list(HealthCheck),
)
WARMUP_BATCHES = 3
MAX_GROWTH_MB = 50.0


def rss_mb(*, attempts: int = 5, pause_s: float = 1.0) -> float | None:
    """Current resident memory of this process in MB: /proc on Linux, `ps` on macOS and other
    POSIX systems, None on Windows.

    Starting `ps` can fail for a moment with EAGAIN (`BlockingIOError`), as it did right after
    a host wake on 23 Nov 2026; it is tried `attempts` times before the error is raised."""
    statm = Path("/proc/self/statm")
    if statm.exists():
        pages = int(statm.read_text().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / 1e6
    if os.name != "posix":
        return None
    for attempt in range(1, attempts + 1):
        try:
            out = subprocess.run(  # noqa: S603 - fixed argv
                ["ps", "-o", "rss=", "-p", str(os.getpid())],  # noqa: S607 - POSIX ps
                capture_output=True,
                text=True,
                check=True,
            )
        except BlockingIOError:
            if attempt == attempts:
                raise
            time.sleep(pause_s * attempt)
        else:
            return int(out.stdout.strip()) * 1024 / 1e6  # KiB
    raise AssertionError("unreachable")  # pragma: no cover


def describe_failure(exc: BaseException) -> list[str]:
    """The error and up to three errors it was raised from or during, one line each, with the
    file and line where each was raised."""
    chain: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 4:
        seen.add(id(current))
        first = (str(current).splitlines() or [""])[0][:300]
        line = f"{type(current).__name__}: {first}"
        tb = current.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        if tb is not None:
            line += f" (at {Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno})"
        chain.append(line)
        current = current.__cause__ or current.__context__
    return chain


def run_plan(n: int) -> dict[str, Any]:
    """One quick-smoke run on a fresh sim runtime in real time; returns its safety numbers."""
    with tempfile.TemporaryDirectory(prefix="bw-soak-") as d:
        tmp = Path(d)
        rt = start(make_project(tmp), tmp / "data", clock=SystemClock(), threads=True)
        try:
            started = rt.runs.start("claude-agent", plan_file="plans/quick-smoke.yaml")
            if started["status"] == "pending_approval":
                AdminService(rt).approve("lab-admin", started["approval_id"])
            status = rt.runs.wait(started["run_id"], 120)
            report = rt.runs.report(started["run_id"])
            assert status == "completed", (n, status, report)
            violations = report["safety"]["limit_violations_reaching_hardware"]
            assert violations == 0, (n, report["safety"])
            return {"status": status, "violations": violations}
        finally:
            rt.shutdown()


def test_soak() -> None:
    t0 = time.monotonic()
    wall0 = time.time()
    deadline = t0 + HOURS * 3600
    result: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(),
        "hours_planned": HOURS,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "batches": 0,
        "chaos_examples": 0,
        "plan_runs": 0,
        "rss_mb_after_warmup": None,
        "rss_mb_end": None,
        "rss_growth_mb": None,
        "passed": False,
    }
    last_plan = t0 - PLAN_EVERY_S  # a plan run right away
    try:
        while time.monotonic() < deadline:
            run_state_machine_as_test(Chaos, settings=BATCH)
            result["batches"] += 1
            result["chaos_examples"] += BATCH.max_examples
            if time.monotonic() - last_plan >= PLAN_EVERY_S:
                run_plan(result["plan_runs"])
                result["plan_runs"] += 1
                last_plan = time.monotonic()
            gc.collect()
            if result["batches"] == WARMUP_BATCHES:
                result["rss_mb_after_warmup"] = rss_mb()
        gc.collect()
        result["rss_mb_end"] = rss_mb()
        start_mb, end_mb = result["rss_mb_after_warmup"], result["rss_mb_end"]
        if start_mb is not None and end_mb is not None:
            result["rss_growth_mb"] = round(end_mb - start_mb, 1)
            assert result["rss_growth_mb"] < MAX_GROWTH_MB, result
        result["passed"] = True
    except BaseException as exc:
        result["failure"] = describe_failure(exc)
        raise
    finally:
        result["hours_run"] = round((time.monotonic() - t0) / 3600, 3)
        result["wall_hours"] = round((time.time() - wall0) / 3600, 3)
        result["host_sleep_hours"] = round(max(0.0, result["wall_hours"] - result["hours_run"]), 3)
        result["finished_at"] = datetime.now(UTC).isoformat()
        RESULT.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, indent=2))
    assert result["batches"] >= 1
