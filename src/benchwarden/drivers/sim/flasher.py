"""Simulated firmware flasher, run as a real subprocess by the action runner.

    python -m benchwarden.drivers.sim.flasher --image firmware/fw-4.2.1.hex --data-dir .benchwarden

Parses the version from the image file name (`fw-4.2.1.hex` -> `4.2.1`), prints progress, waits
`--delay` seconds (default 3) and writes the version to `<data-dir>/sim/ecu_firmware.txt`
atomically. The sim ECU picks it up at its next boot. Exit codes: 0 flashed, 2 bad arguments or
image name, 1 any other error. It never touches the simulated world directly, so the action path
is the same as for a real flashing tool.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")
STEPS = 4


def version_from_image(image: Path) -> str | None:
    match = VERSION_RE.search(image.name)
    return match.group(1) if match else None


def flash(image: Path, data_dir: Path, delay: float) -> int:
    """Simulate flashing `image`. Side effect: writes the firmware file. Returns the exit code."""
    version = version_from_image(image)
    if version is None:
        print(f"error: cannot find a version like 4.2.1 in {image.name!r}", file=sys.stderr)
        return 2
    if not image.is_file():
        print(f"error: image {image} does not exist", file=sys.stderr)
        return 2
    print(f"SimFlasher: flashing {image.name} (fw {version})", flush=True)
    for step in range(1, STEPS + 1):
        time.sleep(delay / STEPS)
        print(f"SimFlasher: {step * 100 // STEPS} %", flush=True)
    target = data_dir / "sim" / "ecu_firmware.txt"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(version + "\n", encoding="utf-8")
        tmp.replace(target)
    except OSError as exc:
        print(f"error: cannot write {target}: {exc}", file=sys.stderr)
        return 1
    print(f"SimFlasher: done, fw {version} written", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchwarden-sim-flasher", description=__doc__)
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--delay", type=float, default=3.0, help="simulated flash time (s)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse: 0 for --help, 2 for bad arguments
        return 2 if exc.code else 0
    if args.delay < 0:
        print("error: --delay must be >= 0", file=sys.stderr)
        return 2
    return flash(args.image, args.data_dir, args.delay)


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    sys.exit(main())
