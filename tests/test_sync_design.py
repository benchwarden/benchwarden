"""scripts/sync_design.py (ADR-0026): copies the design system into other checkouts and detects
stale or hand-edited copies."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "sync_design", ROOT / "scripts" / "sync_design.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up while it loads
    spec.loader.exec_module(module)
    return module


def test_every_master_file_exists() -> None:
    sd = _load()
    for short, path in sd.MASTER.items():
        assert (ROOT / path).is_file(), f"{short}: {path}"


def test_every_target_copies_known_master_files() -> None:
    sd = _load()
    for target in sd.TARGETS:
        for path, short in target.files.items():
            assert short in sd.MASTER, f"{target.name}: {path} -> {short}"


def test_sync_then_check_then_detect_edit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sd = _load()
    target = next(t for t in sd.TARGETS if t.name == "Website")
    (tmp_path / target.checkout).mkdir(parents=True)

    assert sd.main(["--root", str(tmp_path)]) == 0
    assert sd.main(["--check", "--root", str(tmp_path)]) == 0

    copy = tmp_path / target.checkout / "brand/tokens.css"
    copy.write_text(copy.read_text(encoding="utf-8") + "/* hand edit */\n", encoding="utf-8")
    capsys.readouterr()
    assert sd.main(["--check", "--root", str(tmp_path)]) == 1
    assert "differs brand/tokens.css" in capsys.readouterr().out

    assert sd.main(["--root", str(tmp_path)]) == 0  # sync repairs it
    assert sd.main(["--check", "--root", str(tmp_path)]) == 0


def test_missing_checkouts_are_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sd = _load()
    assert sd.main(["--check", "--root", str(tmp_path)]) == 0
    assert capsys.readouterr().out.count("skip") == len(sd.TARGETS)


def test_lock_is_stable() -> None:
    sd = _load()
    target = sd.TARGETS[0]
    assert sd.lock_text(target) == sd.lock_text(target)
    assert "sha256" in sd.lock_text(target)
