"""Packaged data: device profiles ship inside the package and match the examples."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PROFILES = REPO_ROOT / "examples" / "profiles"
PROFILE_FILES = ["generic_scpi_psu.yaml", "rigol_dp832.yaml", "sim_psu_30v5a.yaml"]


def test_profiles_are_package_data() -> None:
    root = resources.files("benchwarden.profiles")
    names = sorted(p.name for p in root.iterdir() if p.name.endswith(".yaml"))
    assert names == PROFILE_FILES


def test_packaged_profiles_match_examples() -> None:
    """The packaged copies and examples/profiles must never drift apart (CFG-10 seeds)."""
    root = resources.files("benchwarden.profiles")
    for name in PROFILE_FILES:
        packaged = root.joinpath(name).read_bytes()
        example = (EXAMPLE_PROFILES / name).read_bytes()
        assert packaged == example, f"{name} differs from examples/profiles/{name}"


TEMPLATES = {
    "sim": REPO_ROOT / "examples" / "sim-bench",
    "scpi-can": REPO_ROOT / "examples" / "real-bench-template",
}


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def test_packaged_templates_match_examples() -> None:
    """`benchwarden init` templates are byte-identical copies of examples/ (CLI-2)."""
    root = Path(str(resources.files("benchwarden.templates")))
    for name, example in TEMPLATES.items():
        assert _tree(root / name) == _tree(example), f"template {name} differs from {example}"
