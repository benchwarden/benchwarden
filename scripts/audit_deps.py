"""Dependency vulnerability gate (SEC-6): fail on known vulnerabilities that have a fix.

Runs pip-audit on a fully pinned, hashed requirements file (from `uv export`). A vulnerability
with a released fix fails the gate. One without a fix is reported as a warning so it stays
visible without blocking.

Usage: python scripts/audit_deps.py requirements.txt
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: audit_deps.py <requirements.txt>")
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "audit.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip_audit",
                "-r",
                argv[1],
                "--disable-pip",
                "--progress-spinner=off",
                "--format=json",
                "-o",
                str(out),
            ],
            check=False,
        )
        if not out.is_file():
            print(f"audit_deps: pip-audit produced no report (exit {proc.returncode}).")
            return 1
        report = json.loads(out.read_text(encoding="utf-8"))

    fixable: list[str] = []
    unfixed: list[str] = []
    for dep in report.get("dependencies", []):
        for vuln in dep.get("vulns", []):
            line = f"{dep['name']} {dep.get('version', '?')}: {vuln['id']}"
            if vuln.get("fix_versions"):
                fixable.append(f"{line} (fixed in {', '.join(vuln['fix_versions'])})")
            else:
                unfixed.append(f"{line} (no fix released)")

    for line in unfixed:
        print(f"WARNING {line}")
    for line in fixable:
        print(f"VULNERABLE {line}")
    if fixable:
        print(f"audit_deps FAILED: {len(fixable)} fixable vulnerabilit(y/ies); upgrade the lock.")
        return 1
    print(f"audit_deps passed ({len(unfixed)} unfixed warning(s)).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
