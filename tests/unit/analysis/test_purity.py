"""ADR-0020: `benchwarden.analysis` stays pure so it can run in a public browser tool (Pyodide).

import-linter (contract `analysis-is-pure`) keeps other BenchWarden packages and python-can /
cantools out; this test keeps the imports to a list of standard-library modules without a
clock, file, network, process or logging side effect, and checks in a fresh interpreter that
importing the package loads nothing outside the standard library (python-can is LGPL and pulls
asyncio, ssl, socket, subprocess, sqlite3...; none of it may reach the browser bundle).
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import benchwarden.analysis

PACKAGE = Path(benchwarden.analysis.__file__).parent
STDLIB_ALLOWED = {
    "__future__",
    "array",
    "binascii",
    "bisect",
    "collections",
    "csv",
    "dataclasses",
    "difflib",  # close matches of a misspelt name (ask.py)
    "io",
    "itertools",
    "json",  # tool arguments and result sizes (ask.py)
    "math",
    "operator",
    "re",
    "struct",
    "typing",
    "xml",  # xml.parsers.expat only, for JUnit test logs (no DTDs: testlog.py)
    "zlib",
}
FORBIDDEN_THIRD_PARTY = {"can", "cantools", "bitstruct", "textparser"}


def imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            out.add(node.module.split(".")[0])
    return out


def test_only_pure_imports() -> None:
    files = sorted(PACKAGE.glob("*.py"))
    assert len(files) >= 11
    for path in files:
        found = imports(path)
        assert not found & FORBIDDEN_THIRD_PARTY, f"{path.name} imports {found}"
        bad = found - STDLIB_ALLOWED - {"benchwarden"}
        assert not bad, f"{path.name} imports {sorted(bad)}"


def test_benchwarden_imports_stay_inside_the_package() -> None:
    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module == "benchwarden":
                assert [a.name for a in node.names] == ["__version__"], path.name
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("benchwarden")
            ):
                assert node.module.startswith("benchwarden.analysis"), (path.name, node.module)


def test_no_print_open_or_clock_calls() -> None:
    forbidden = {"print", "open", "input", "eval", "exec", "compile", "__import__"}
    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden, (path.name, node.func.id)


PROBE = """
import json, sys
before = set(sys.modules)
import benchwarden.analysis
new = sorted(set(sys.modules) - before)
stdlib = sys.stdlib_module_names
foreign = [m for m in new if m.split(".")[0] not in stdlib and m.split(".")[0] != "benchwarden"]
ours = [m for m in new if m.split(".")[0] == "benchwarden"]
print(json.dumps({"new": new, "foreign": foreign, "ours": ours}))
"""


def test_importing_the_package_loads_only_the_standard_library() -> None:
    out = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a constant probe
        [sys.executable, "-c", PROBE], capture_output=True, text=True, check=True, timeout=60
    )
    result = json.loads(out.stdout)
    assert result["foreign"] == []
    assert all(m == "benchwarden" or m.startswith("benchwarden.analysis") for m in result["ours"])
    heavy = {"asyncio", "ssl", "socket", "subprocess", "sqlite3", "logging", "threading"}
    assert not heavy & {m.split(".")[0] for m in result["new"]}
    assert len(result["new"]) < 100  # python-can made it 232; ~50-65 stdlib modules today
