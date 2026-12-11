"""Full local quality gate. Run before every commit: `uv run python scripts/check.py`.

Runs every step even if an earlier one fails, prints a summary and exits non-zero if any step
failed. Cross-platform: tools run as argv lists from the current environment, never via a shell.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def _tool(name: str) -> str:
    """Resolve a console script from the active environment (bin/ or Scripts/)."""
    found = shutil.which(name, path=str(Path(PY).parent)) or shutil.which(name)
    if found is None:
        raise SystemExit(f"check: tool '{name}' not found. Run `uv sync --all-extras` first.")
    return found


STEPS: list[tuple[str, list[str]]] = [
    ("ruff check", [PY, "-m", "ruff", "check", "."]),
    ("ruff format --check", [PY, "-m", "ruff", "format", "--check", "."]),
    ("mypy --strict src", [PY, "-m", "mypy", "--strict", "src"]),
    ("lint-imports", [_tool("lint-imports")]),
    (
        "pytest + coverage",
        [
            PY,
            "-m",
            "pytest",
            "-q",
            "--cov=benchwarden",
            "--cov-branch",
            "--cov-report=term",
            "--cov-report=json:coverage.json",
            "--ignore=tests/perf",
        ],
    ),
    ("coverage gates", [PY, str(ROOT / "scripts" / "coverage_gate.py"), "coverage.json"]),
    # Benchmarks run without coverage tracing, which would otherwise dominate the timings.
    ("perf benchmarks", [PY, "-m", "pytest", "-q", "-p", "no:cov", "tests/perf"]),
    ("schema check", [_tool("benchwarden"), "schema", "export", "--check"]),
    ("generated docs check", [PY, str(ROOT / "scripts" / "gen_docs.py"), "--check"]),
    ("console build check", [PY, str(ROOT / "scripts" / "console_build.py"), "--check"]),
]
# The open-source tree has no web console (scripts/export_public.py): no build to check there.
if not (ROOT / "console").is_dir():
    STEPS = [step for step in STEPS if step[0] != "console build check"]


def main() -> int:
    results: list[tuple[str, int, float]] = []
    for name, argv in STEPS:
        print(f"\n=== {name} ===", flush=True)
        start = time.monotonic()
        code = subprocess.run(argv, cwd=ROOT, check=False).returncode
        results.append((name, code, time.monotonic() - start))

    print("\n=== summary ===")
    for name, code, secs in results:
        print(f"  {'PASS' if code == 0 else 'FAIL'}  {name}  ({secs:.1f} s)")
    failed = [name for name, code, _ in results if code != 0]
    if failed:
        print(f"\ncheck FAILED: {', '.join(failed)}")
        return 1
    print("\ncheck passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
