"""Copy the BenchWarden design system into the other surfaces and check that the copies match.

The core repo is the master (ADR-0026): tokens, components and logo files live in
docs/design/, the self-hosted fonts in src/benchwarden/design/fonts/ and the shared report layout
in src/benchwarden/core/reports/templates/report.css. Every other surface (Trace Triage, the
website, the demo video) holds byte-identical copies plus a `design.lock.json`
that lists each copy's SHA-256, so a hand edit in a copy fails that repo's own test.

Usage:
    python scripts/sync_design.py            # write every copy that is out of date, and its lock
    python scripts/sync_design.py --check    # change nothing; exit 1 if a copy is stale or edited
    python scripts/sync_design.py --root DIR # where the sibling checkouts live (default: ..)

A target whose checkout is missing is skipped with a note, so the script also works on a machine
that has only some of the repos.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
LOCK = "design.lock.json"

FONTS = [
    "barlow-latin-400-normal.woff2",
    "barlow-latin-500-normal.woff2",
    "barlow-latin-600-normal.woff2",
    "barlow-latin-700-normal.woff2",
    "barlow-condensed-latin-600-normal.woff2",
    "jetbrains-mono-latin-400-normal.woff2",
    "jetbrains-mono-latin-500-normal.woff2",
    "OFL-Barlow.txt",
    "OFL-BarlowCondensed.txt",
    "OFL-JetBrainsMono.txt",
]

# Master files, by short name -> path in the core repo.
MASTER: dict[str, str] = {
    "tokens.css": "docs/design/tokens.css",
    "components.css": "docs/design/components.css",
    "mark.svg": "docs/design/assets/mark.svg",
    "mark-mono.svg": "docs/design/assets/mark-mono.svg",
    "favicon.svg": "docs/design/assets/favicon.svg",
    **{f"fonts/{f}": f"src/benchwarden/design/fonts/{f}" for f in FONTS},
}


def _fonts(prefix: str) -> dict[str, str]:
    return {f"{prefix}{f}": f"fonts/{f}" for f in FONTS}


@dataclass(frozen=True)
class Target:
    name: str
    checkout: str  # directory under --root
    lock_dir: str  # where design.lock.json goes, relative to the checkout
    files: dict[str, str]  # path in the checkout -> master short name


TARGETS = [
    Target(
        "Trace Triage",
        "benchwarden-tools",
        "src/styles",
        {
            "src/styles/tokens.css": "tokens.css",
            "src/styles/components.css": "components.css",
            "src/mark.svg": "mark.svg",
            "public/favicon.svg": "favicon.svg",
            **_fonts("public/fonts/"),
        },
    ),
    Target(
        "Website",
        "benchwarden-application/website",
        "brand",
        {
            "brand/tokens.css": "tokens.css",
            "brand/components.css": "components.css",
            "brand/mark.svg": "mark.svg",
            "brand/mark-mono.svg": "mark-mono.svg",
            "brand/favicon.svg": "favicon.svg",
            **_fonts("brand/fonts/"),
        },
    ),
    Target(
        "Demo video",
        "benchwarden-application/video",
        "brand",
        {
            "brand/tokens.css": "tokens.css",
            "brand/mark.svg": "mark.svg",
            **_fonts("brand/fonts/"),
        },
    ),
]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def master_bytes(short: str) -> bytes:
    return (CORE / MASTER[short]).read_bytes()


def lock_for(target: Target) -> dict[str, object]:
    """The lock a target should hold: one entry per copy, sorted, no dates (so it is stable)."""
    files = {
        path: {"from": MASTER[short], "sha256": sha256(master_bytes(short))}
        for path, short in sorted(target.files.items())
    }
    return {
        "about": "Copies of the BenchWarden design system. Do not edit them here: change the "
        "master in the benchwarden repo and run scripts/sync_design.py there.",
        "files": files,
    }


def lock_text(target: Target) -> str:
    return json.dumps(lock_for(target), indent=2, sort_keys=True) + "\n"


def problems(target: Target, base: Path) -> list[str]:
    """Every way the target differs from the master (empty when in sync)."""
    found: list[str] = []
    for path, short in sorted(target.files.items()):
        copy = base / path
        if not copy.is_file():
            found.append(f"missing {path}")
        elif copy.read_bytes() != master_bytes(short):
            found.append(f"differs {path} (master {MASTER[short]})")
    lock = base / target.lock_dir / LOCK
    if not lock.is_file():
        found.append(f"missing {target.lock_dir}/{LOCK}")
    elif lock.read_text(encoding="utf-8") != lock_text(target):
        found.append(f"stale {target.lock_dir}/{LOCK}")
    return found


def sync(target: Target, base: Path) -> list[str]:
    """Write the copies and lock that are out of date; return what was written."""
    written: list[str] = []
    for path, short in sorted(target.files.items()):
        copy = base / path
        data = master_bytes(short)
        if not copy.is_file() or copy.read_bytes() != data:
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(data)
            written.append(path)
    lock = base / target.lock_dir / LOCK
    text = lock_text(target)
    if not lock.is_file() or lock.read_text(encoding="utf-8") != text:
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(text, encoding="utf-8")
        written.append(f"{target.lock_dir}/{LOCK}")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="change nothing; exit 1 on drift")
    parser.add_argument("--root", type=Path, default=CORE.parent, help="where the checkouts live")
    args = parser.parse_args(argv)

    failed = False
    for target in TARGETS:
        base = args.root / target.checkout
        if not base.is_dir():
            print(f"skip  {target.name}: no checkout at {base}")
            continue
        if args.check:
            found = problems(target, base)
            failed |= bool(found)
            print(f"{'FAIL' if found else 'ok  '}  {target.name}")
            for line in found:
                print(f"        {line}")
        else:
            written = sync(target, base)
            print(f"sync  {target.name}: {len(written)} file(s) written")
            for line in written:
                print(f"        {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
