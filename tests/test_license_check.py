"""The license gate (NFR-COMP-1) rejects GPL-family and unknown licenses."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "license_check", ROOT / "scripts" / "license_check.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_permissive_licenses_pass() -> None:
    lc = _load()
    for text in ["MIT", "BSD-3-Clause", "Apache Software License", "MPL-2.0", "ISC License (ISCL)"]:
        assert lc.classify("pkg", text) is None


def test_gpl_and_agpl_fail() -> None:
    lc = _load()
    for text in ["GPL-3.0-only", "GNU General Public License v2 (GPLv2)", "AGPL-3.0"]:
        assert lc.classify("pkg", text) is not None


def test_lgpl_needs_review() -> None:
    lc = _load()
    assert lc.classify("python-can", "LGPL-3.0-only") is None
    assert lc.classify("other-lib", "GNU Lesser General Public License v3 (LGPLv3)") is not None


def test_unknown_license_fails() -> None:
    lc = _load()
    assert lc.classify("pkg", "UNKNOWN") is not None
