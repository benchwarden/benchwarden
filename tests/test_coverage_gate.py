"""The coverage gate script (NFR-MAINT-2) must fail on low coverage of critical modules."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "coverage_gate", ROOT / "scripts" / "coverage_gate.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _file(stmts: int, covered: int, branches: int = 0, cov_branches: int = 0) -> dict[str, Any]:
    return {
        "summary": {
            "num_statements": stmts,
            "covered_lines": covered,
            "num_branches": branches,
            "covered_branches": cov_branches,
        }
    }


def _report(files: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {"files": {f"src/benchwarden/{k}": v for k, v in files.items()}}


def test_empty_critical_module_is_skipped() -> None:
    gate = _load()
    assert (
        gate.check(_report({"core/executor.py": _file(0, 0), "cli/main.py": _file(10, 10)})) == []
    )


def test_critical_module_below_branch_threshold_fails() -> None:
    gate = _load()
    failures = gate.check(_report({"core/safety.py": _file(100, 100, 20, 18)}))
    assert len(failures) == 1
    assert "core/safety.py" in failures[0]


def test_policy_package_files_are_critical() -> None:
    gate = _load()
    failures = gate.check(_report({"core/policy/engine.py": _file(100, 90, 10, 10)}))
    assert any("core/policy/engine.py" in f for f in failures)


def test_non_critical_module_only_counts_towards_overall() -> None:
    gate = _load()
    assert (
        gate.check(_report({"cli/main.py": _file(100, 86), "drivers/base.py": _file(0, 0)})) == []
    )
    failures = gate.check(_report({"cli/main.py": _file(100, 80)}))
    assert failures == ["overall line coverage 80.0 % < 85 %"]


def test_windows_paths_are_recognised() -> None:
    gate = _load()
    report = {"files": {"C:\\repo\\src\\benchwarden\\core\\audit.py": _file(10, 5)}}
    assert any("core/audit.py" in f for f in gate.check(report))
