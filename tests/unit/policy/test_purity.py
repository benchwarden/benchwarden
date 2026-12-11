"""The policy engine is pure: no I/O, no clock reads, no global state (POL-1, ARCHITECTURE §7).

import-linter keeps core.policy away from drivers and transports; this test also keeps it away
from the standard library's I/O, process, network and time modules, and from mutable globals.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3] / "src" / "benchwarden"
PURE_MODULES = [
    *sorted((SRC / "core" / "policy").glob("*.py")),
    SRC / "core" / "state.py",
    SRC / "core" / "commands.py",
]

FORBIDDEN_IMPORTS = {
    "asyncio", "anyio", "glob", "http", "io", "logging", "os", "pathlib", "random", "requests",
    "secrets", "shutil", "socket", "sqlite3", "subprocess", "sys", "tempfile", "threading",
    "time", "urllib", "uuid",
    "benchwarden.drivers", "benchwarden.mcp_server", "benchwarden.admin", "benchwarden.services",
    "benchwarden.cli", "benchwarden.core.executor", "benchwarden.core.audit",
    "benchwarden.core.store",
}  # fmt: skip
FORBIDDEN_CALLS = {"open", "print", "input", "exec", "eval", "breakpoint"}
FORBIDDEN_ATTRS = {("datetime", "now"), ("datetime", "utcnow"), ("datetime", "today"),
                   ("date", "today"), ("time", "time"), ("time", "monotonic")}  # fmt: skip


def _ids(paths: list[Path]) -> list[str]:
    return [str(p.relative_to(SRC)) for p in paths]


def _problems(path: Path) -> list[str]:
    """Purity violations in one module, as 'line N: ...' strings."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
            for name in names:
                if name and any(name == f or name.startswith(f + ".") for f in FORBIDDEN_IMPORTS):
                    problems.append(f"line {node.lineno}: imports {name}")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in FORBIDDEN_CALLS:
                problems.append(f"line {node.lineno}: calls {func.id}()")
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and (func.value.id, func.attr) in FORBIDDEN_ATTRS
            ):
                problems.append(f"line {node.lineno}: calls {func.value.id}.{func.attr}()")
        elif isinstance(node, ast.Global | ast.Nonlocal):
            problems.append(f"line {node.lineno}: uses global/nonlocal")
    # Module-level containers must be immutable (MappingProxyType, frozenset, tuple).
    for stmt in tree.body:
        value = stmt.value if isinstance(stmt, ast.Assign | ast.AnnAssign) else None
        targets = (
            [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            if isinstance(stmt, ast.Assign)
            else [stmt.target.id]
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
            else []
        )
        if "__all__" in targets:
            continue
        if isinstance(value, ast.List | ast.Dict | ast.Set | ast.ListComp | ast.DictComp):
            problems.append(f"line {stmt.lineno}: mutable module-level {', '.join(targets)}")
    return problems


@pytest.mark.parametrize("path", PURE_MODULES, ids=_ids(PURE_MODULES))
def test_module_is_pure(path: Path) -> None:
    assert _problems(path) == []


def test_scan_finds_violations(tmp_path: Path) -> None:
    """The scanner itself works (guards against a test that can never fail)."""
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import os\nfrom datetime import datetime\nCACHE = {}\n"
        "def f():\n    global CACHE\n    print(datetime.now())\n",
        encoding="utf-8",
    )
    assert _problems(bad) == [
        "line 1: imports os",
        "line 5: uses global/nonlocal",
        "line 6: calls print()",
        "line 6: calls datetime.now()",
        "line 3: mutable module-level CACHE",
    ]
