"""Build the standalone `benchwarden-analysis` wheel for the browser (Pyodide).

    uv run python scripts/build_analysis_wheel.py [--out DIR]

The wheel holds only what the Trace Triage tool needs: `benchwarden/__init__.py` (a minimal
copy that exposes `__version__`, nothing of the server) and `benchwarden/analysis/**`, plus
LICENSE and NOTICE in the dist-info. `benchwarden.analysis` imports only the standard library,
so the wheel has no dependencies and is tagged `py3-none-any`. The build is deterministic
(sorted entries, fixed timestamps): the same sources give the same bytes. Standard library only;
prints the path of the wheel.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "benchwarden"
NAME = "benchwarden_analysis"
DIST_NAME = "benchwarden-analysis"
STAMP = (1980, 1, 1, 0, 0, 0)  # the earliest zip date: reproducible builds


def version() -> str:
    """BenchWarden's version, read from the package without importing it."""
    text = (SRC / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__ = "([^"]+)"$', text, re.MULTILINE)
    if m is None:
        raise SystemExit("src/benchwarden/__init__.py has no __version__ line.")
    return m.group(1)


def init_module(ver: str) -> str:
    return (
        '"""BenchWarden (the standalone analysis distribution): only `benchwarden.analysis`.\n\n'
        "BenchWarden is an operational guardrail, not a safety function (see its README).\n"
        '"""\n\n'
        f'__version__ = "{ver}"\n\n'
        '__all__ = ["__version__"]\n'
    )


def metadata(ver: str) -> str:
    return (
        "Metadata-Version: 2.4\n"
        f"Name: {DIST_NAME}\n"
        f"Version: {ver}\n"
        "Summary: BenchWarden's pure CAN-trace and DBC analysis (standard library only), "
        "for the browser.\n"
        "License-Expression: Apache-2.0\n"
        "License-File: LICENSE\n"
        "License-File: NOTICE\n"
        "Requires-Python: >=3.11\n"
        "Classifier: Programming Language :: Python :: 3\n"
        "Classifier: Topic :: Scientific/Engineering\n"
    )


WHEEL = (
    "Wheel-Version: 1.0\n"
    "Generator: benchwarden scripts/build_analysis_wheel.py\n"
    "Root-Is-Purelib: true\n"
    "Tag: py3-none-any\n"
)


def entries(ver: str) -> dict[str, bytes]:
    """{path in the wheel: content}, without RECORD."""
    files: dict[str, bytes] = {"benchwarden/__init__.py": init_module(ver).encode("utf-8")}
    # `engine/` rides along for the free trace converter (ADR-0033): it imports only the
    # standard library and `analysis`; `engine/mf4.py` imports python-can lazily and is never
    # called in the browser.
    # `disclaimer.py` is imported by `engine/report.py`.
    files["benchwarden/disclaimer.py"] = (SRC / "disclaimer.py").read_bytes()
    for package in ("analysis", "engine"):
        for path in sorted((SRC / package).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            files[f"benchwarden/{path.relative_to(SRC).as_posix()}"] = path.read_bytes()
    info = f"{NAME}-{ver}.dist-info"
    files[f"{info}/METADATA"] = metadata(ver).encode("utf-8")
    files[f"{info}/WHEEL"] = WHEEL.encode("utf-8")
    files[f"{info}/licenses/LICENSE"] = (ROOT / "LICENSE").read_bytes()
    files[f"{info}/licenses/NOTICE"] = (ROOT / "NOTICE").read_bytes()
    return files


def _hash(data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
    return "sha256=" + digest.decode("ascii")


def build(out_dir: Path) -> Path:
    """Write the wheel into `out_dir` (created if needed) and return its path."""
    ver = version()
    files = entries(ver)
    record_path = f"{NAME}-{ver}.dist-info/RECORD"
    record = "".join(f"{p},{_hash(d)},{len(d)}\n" for p, d in files.items())
    files[record_path] = (record + f"{record_path},,\n").encode("utf-8")
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel = out_dir / f"{NAME}-{ver}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, data in files.items():  # RECORD last, as the wheel spec recommends
            info = zipfile.ZipInfo(path, date_time=STAMP)
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
    return wheel


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "dist", help="output directory")
    args = parser.parse_args()
    print(build(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
