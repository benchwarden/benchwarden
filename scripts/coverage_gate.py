"""Coverage gates of NFR-MAINT-2, applied to a coverage.py JSON report.

- Overall line coverage of the package must be at least 85 %.
- The safety-critical modules must reach at least 95 % branch coverage (and 95 % line coverage).
  A critical module with no statements yet (a Phase 0 skeleton) is reported as "not yet gated".
  The gate switches on by itself as soon as the module contains code.

Usage: python scripts/coverage_gate.py [coverage.json]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

OVERALL_LINE_MIN = 85.0
CRITICAL_MIN = 95.0

# Paths relative to src/benchwarden/. A trailing slash means "every file in this package".
CRITICAL = (
    "core/policy/",
    "core/executor.py",
    "core/safety.py",
    "core/audit.py",
    "core/sessions.py",
    "core/approvals.py",
    "core/runs/",
    "analysis/",
    "engine/",  # the release track (ADR-0033)
)


def _rel(path: str) -> str | None:
    """Return the path relative to the benchwarden package, or None if outside it."""
    norm = path.replace("\\", "/")
    marker = "benchwarden/"
    idx = norm.rfind("src/" + marker)
    if idx < 0:
        return None
    return norm[idx + len("src/" + marker) :]


def _is_critical(rel: str) -> bool:
    return any(rel.startswith(c) if c.endswith("/") else rel == c for c in CRITICAL)


def _pct(covered: int, total: int) -> float:
    return 100.0 if total == 0 else 100.0 * covered / total


def check(report: dict[str, Any]) -> list[str]:
    """Return a list of gate failures (empty means all gates pass). Prints a summary."""
    failures: list[str] = []
    lines_total = 0
    lines_covered = 0
    for path, data in sorted(report["files"].items()):
        rel = _rel(path)
        if rel is None:
            continue
        s = data["summary"]
        lines_total += s["num_statements"]
        lines_covered += s["covered_lines"]
        if not _is_critical(rel):
            continue
        if s["num_statements"] == 0:
            print(f"  [skip] {rel}: no statements yet (not yet gated)")
            continue
        line_pct = _pct(s["covered_lines"], s["num_statements"])
        branch_pct = _pct(s.get("covered_branches", 0), s.get("num_branches", 0))
        ok = line_pct >= CRITICAL_MIN and branch_pct >= CRITICAL_MIN
        print(
            f"  [{'ok' if ok else 'FAIL'}] {rel}: line {line_pct:.1f} %, branch {branch_pct:.1f} %"
        )
        if not ok:
            failures.append(
                f"{rel}: line {line_pct:.1f} % / branch {branch_pct:.1f} % "
                f"(need >= {CRITICAL_MIN:.0f} % both)"
            )
    overall = _pct(lines_covered, lines_total)
    print(f"  overall line coverage: {overall:.1f} % (need >= {OVERALL_LINE_MIN:.0f} %)")
    if overall < OVERALL_LINE_MIN:
        failures.append(f"overall line coverage {overall:.1f} % < {OVERALL_LINE_MIN:.0f} %")
    return failures


def main(argv: list[str]) -> int:
    path = Path(argv[1] if len(argv) > 1 else "coverage.json")
    if not path.is_file():
        print(f"coverage gate: report {path} not found; run pytest with --cov-report=json first.")
        return 1
    print("coverage gate (NFR-MAINT-2):")
    failures = check(json.loads(path.read_text(encoding="utf-8")))
    for f in failures:
        print(f"coverage gate FAILED: {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
