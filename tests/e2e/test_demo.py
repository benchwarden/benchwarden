"""`benchwarden demo` (CLI-4, DEMO.md §3) and SEC-5 (no network calls beyond loopback).

The demo runs as a real subprocess (it starts its own server subprocess) under the test network
guard (tests/netguard/sitecustomize.py), which records any non-loopback connection or lookup
in either process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from benchwarden.core.audit import verify

pytestmark = pytest.mark.slow
NETGUARD = Path(__file__).parents[1] / "netguard"


def test_the_demo_passes_in_time_without_network(tmp_path: Path) -> None:
    out = tmp_path / "demo"
    log = tmp_path / "netguard.jsonl"
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(NETGUARD), os.environ.get("PYTHONPATH", "")]),
        "BW_NETGUARD_LOG": str(log),
        "PYTHONIOENCODING": "utf-8",
    }
    t0 = time.monotonic()
    proc = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-m", "benchwarden", "demo", "--out", str(out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=180,
        check=False,
    )
    elapsed = time.monotonic() - t0
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert elapsed < 90, f"the demo took {elapsed:.0f} s (DEMO.md: under 90 s)"
    lines = proc.stdout.splitlines()
    steps = [x for x in lines if x.startswith("✔")]
    assert len(steps) >= 20 and not any(x.startswith("✘") for x in lines)
    for needle in (
        "DENIED LIMIT_EXCEEDED (max 14.5 V)",
        "DENIED INTERLOCK no-short-while-powered",
        "APPROVAL REQUIRED apr_",
        "LATCHED (lease_expired_energized)",
        "→ NORMAL",
        "8 passed, 1 flaky, 0 failed",
        "0 limit violations reached hardware",
    ):
        assert any(needle in x for x in steps), needle
    assert lines[-2].strip() == "audit verify: OK" and lines[-1].startswith("Done:")
    report_lines = [x.split("report: ", 1)[1] for x in lines if x.strip().startswith("report: ")]
    assert [Path(p).suffix for p in report_lines] == [".html", ".md", ".json"]
    report = json.loads(Path(report_lines[2]).read_text(encoding="utf-8"))
    assert report["safety"]["limit_violations_reaching_hardware"] == 0  # DoD item 3
    assert report["counts"]["flaky"] == 1
    assert verify(out / "data" / "audit").ok
    # SEC-5: neither the demo nor its server reached beyond loopback
    assert log.exists() is False or log.read_text(encoding="utf-8") == ""


def test_the_guard_notices_a_remote_address(tmp_path: Path) -> None:
    """The guard itself works (a remote connect attempt is recorded, even when it fails)."""
    log = tmp_path / "netguard.jsonl"
    code = (
        "import socket\n"
        "s = socket.socket(); s.settimeout(0.01)\n"
        "try: s.connect(('192.0.2.1', 9))\n"  # TEST-NET-1: never routed
        "except OSError: pass\n"
        "socket.socket().close()\n"
    )
    env = {**os.environ, "PYTHONPATH": str(NETGUARD), "BW_NETGUARD_LOG": str(log)}
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=30)  # noqa: S603
    events = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert events and events[0]["host"] == "192.0.2.1"
