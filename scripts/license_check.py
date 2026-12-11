"""License gate (NFR-COMP-1): runtime dependencies must be compatible with Apache-2.0.

Inspects the distributions installed for a given interpreter (a venv holding only the runtime
dependencies and extras, no dev tools) via pip-licenses. Fails on:
- GPL or AGPL licenses
- LGPL licenses not in the reviewed allowlist below
- packages whose license is unknown

Usage: python scripts/license_check.py <path-to-runtime-python>
"""

from __future__ import annotations

import json
import re
import subprocess
import sys

# LGPL dependencies that were reviewed. Each is used unmodified, as a separately installed
# library imported at runtime; it is never vendored or statically combined into BenchWarden.
REVIEWED_LGPL: dict[str, str] = {
    "python-can": "LGPL-3.0-only; mandated CAN stack (ARCHITECTURE §20), imported, not vendored",
    "asammdf": "LGPL-3.0-or-later; optional `mf4` extra, imported only to read MF4 (ADR-0033 D2)",
}

LGPL = re.compile(r"\bLGPL|Lesser General Public License", re.IGNORECASE)
GPL = re.compile(r"\bA?GPL|General Public License", re.IGNORECASE)
UNKNOWN = {"", "UNKNOWN", "LICENSE"}


def classify(name: str, license_text: str) -> str | None:
    """Return a failure message for this package, or None if its license is acceptable."""
    text = license_text.strip()
    if text.upper() in UNKNOWN:
        return f"{name}: license unknown ({text!r}); review it and record the result here"
    if LGPL.search(text):
        if name.lower() in REVIEWED_LGPL:
            return None
        return f"{name}: {text} is not in the reviewed LGPL allowlist"
    if GPL.search(text):
        return f"{name}: {text} is not compatible with an Apache-2.0 core"
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: license_check.py <path-to-runtime-python>")
        return 2
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "piplicenses",
            f"--python={argv[1]}",
            "--from=mixed",
            "--format=json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(proc.stderr)
        print("license_check: pip-licenses failed.")
        return 1
    packages = json.loads(proc.stdout)
    failures = [
        msg
        for pkg in packages
        if (msg := classify(pkg["Name"], pkg["License"])) is not None
        and pkg["Name"].lower() != "benchwarden"
    ]
    for pkg in packages:
        if pkg["Name"].lower() in REVIEWED_LGPL:
            print(f"reviewed LGPL: {pkg['Name']} ({REVIEWED_LGPL[pkg['Name'].lower()]})")
    for msg in failures:
        print(f"LICENSE {msg}")
    if failures:
        print(f"license_check FAILED: {len(failures)} package(s).")
        return 1
    print(f"license_check passed ({len(packages)} runtime packages).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
