"""Shared pytest configuration: platform markers and Hypothesis profiles."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from hypothesis import settings

# Property-test sizes. `default` keeps the local gate fast; CI and the nightly job pick a
# larger profile with BW_HYPOTHESIS_PROFILE=ci|nightly (TEST_PLAN §8).
settings.register_profile("default", max_examples=100)
settings.register_profile("ci", max_examples=300)
settings.register_profile("nightly", max_examples=3000)
settings.load_profile(os.environ.get("BW_HYPOTHESIS_PROFILE", "default"))


# The web console's sources; the open-source tree leaves them out (scripts/export_public.py).
CONSOLE = Path(__file__).resolve().parents[1] / "console"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip `posix_only` tests on Windows, `windows_only` tests elsewhere, and `console_ui` tests
    where the console's sources are not in the tree."""
    on_windows = sys.platform == "win32"
    skip_posix = pytest.mark.skip(reason="POSIX-only test")
    skip_windows = pytest.mark.skip(reason="Windows-only test")
    skip_console = pytest.mark.skip(reason="the web console is not in this tree")
    has_console = CONSOLE.is_dir()
    for item in items:
        if not has_console and "console_ui" in item.keywords:
            item.add_marker(skip_console)
        if on_windows and "posix_only" in item.keywords:
            item.add_marker(skip_posix)
        if not on_windows and "windows_only" in item.keywords:
            item.add_marker(skip_windows)
