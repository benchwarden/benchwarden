"""Repository files required by DOC-3, DOC-4, DOC-5 and SEC-7 exist and carry key content."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

import benchwarden

ROOT = Path(__file__).resolve().parents[1]

DISCLAIMER = (
    "BenchWarden is a software tool that applies operational limits, approvals and audit to "
    "commands sent to laboratory equipment. It is not a safety function, not a safety component, "
    "and not certified to any functional-safety standard."
)


@pytest.mark.parametrize(
    "name",
    [
        "LICENSE",
        "NOTICE",
        "README.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "CODE_OF_CONDUCT.md",
        "SECURITY.md",
        ".gitignore",
        ".editorconfig",
    ],
)
def test_repo_file_exists(name: str) -> None:
    path = ROOT / name
    assert path.is_file(), f"{name} is missing"
    assert path.read_text(encoding="utf-8").strip(), f"{name} is empty"


def test_license_is_apache_2() -> None:
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in text
    assert "Version 2.0, January 2004" in text
    assert "END OF TERMS AND CONDITIONS" in text


def test_readme_carries_disclaimer() -> None:
    """PRD §15 / CLI-6: the regulatory disclaimer is in the README, verbatim."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert DISCLAIMER in readme


def test_gitignore_excludes_data_dir() -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".benchwarden/" in lines
    assert ".env" in lines
    assert ".env.*" in lines


def test_contributing_requires_dco() -> None:
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "Signed-off-by" in text
    assert "scripts/check.py" in text


def test_security_policy_has_private_channel() -> None:
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "Report a vulnerability" in text
    assert "Supported versions" in text


@pytest.mark.parametrize("number", [f"{n:04d}" for n in range(1, 39)])
def test_adr_exists(number: str) -> None:
    """DOC-4: ADRs for ARCHITECTURE §21 (0001-0009) and the later decisions (0010-0038)."""
    matches = list((ROOT / "docs" / "adr").glob(f"{number}-*.md"))
    assert len(matches) == 1, f"expected exactly one ADR {number}, found {matches}"
    text = matches[0].read_text(encoding="utf-8")
    for heading in ("## Context", "## Decision", "## Consequences"):
        assert heading in text, f"{matches[0].name} lacks {heading}"


@pytest.mark.skipif(
    not (ROOT / "docs" / "STATUS.md").is_file(), reason="docs/STATUS.md is internal"
)
def test_status_tracks_every_requirement() -> None:
    """DOC-5 / TEST_PLAN §9: every requirement and invariant appears in docs/STATUS.md."""
    requirements = (ROOT / "docs" / "REQUIREMENTS.md").read_text(encoding="utf-8")
    status = (ROOT / "docs" / "STATUS.md").read_text(encoding="utf-8")
    req_ids = re.findall(r"^\| ((?:[A-Z]+-)+\d+) \| (?:MUST|SHOULD|COULD) \|", requirements, re.M)
    assert len(req_ids) == 141
    status_ids = set(re.findall(r"^\| ((?:[A-Z]+-)+\d+) \|", status, re.M))
    missing = [r for r in req_ids if r not in status_ids]
    assert not missing, f"requirements missing from STATUS.md: {missing}"
    for n in range(1, 15):
        assert f"| INV-{n} |" in status, f"INV-{n} missing from STATUS.md"


class _UniqueKeyLoader(yaml.SafeLoader):
    """A safe loader that fails on a repeated mapping key (plain safe_load keeps the last one)."""


def _construct_unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r}", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)

WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def _load_unique(text: str) -> Any:
    return yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - a SafeLoader subclass


def test_unique_key_loader_rejects_a_repeated_key() -> None:
    with pytest.raises(yaml.constructor.ConstructorError, match="duplicate key 'steps'"):
        _load_unique("job:\n  steps: []\n  steps: []\n")


def test_workflows_exist() -> None:
    assert [p.name for p in WORKFLOWS] == ["ci.yml", "nightly.yml", "release.yml"]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_is_valid(path: Path) -> None:
    """A workflow with a duplicate key or a broken job is rejected by GitHub, so no job runs."""
    data = _load_unique(path.read_text(encoding="utf-8"))
    jobs = data["jobs"]
    assert jobs, f"{path.name} has no jobs"
    for name, job in jobs.items():
        assert "runs-on" in job, f"{path.name}: job {name} has no runs-on"
        assert job.get("steps"), f"{path.name}: job {name} has no steps"
        needs = job.get("needs", [])
        for need in [needs] if isinstance(needs, str) else needs:
            assert need in jobs, f"{path.name}: job {name} needs unknown job {need}"


def test_ci_has_every_job() -> None:
    data = _load_unique((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    assert list(data["jobs"]) == [
        "lint",
        "dco",
        "test",
        "perf",
        "coverage-gates",
        "console",
        "schemas-docs",
        "security",
        "e2e",
        "emulator",
        "build",
    ]


def test_mcp_registry_entry_matches_the_package() -> None:
    """server.json (MCP Registry) names this version, and README carries its ownership line."""
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert server["version"] == benchwarden.__version__
    assert [p["version"] for p in server["packages"]] == [benchwarden.__version__]
    assert server["packages"][0]["identifier"] == "benchwarden"
    assert len(server["description"]) <= 100  # the registry's limit
    readme = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    assert f"<!-- mcp-name: {server['name']} -->" in readme[:3]


def test_workflow_actions_are_pinned_to_commits() -> None:
    """Third-party actions run by full commit SHA, with the release in a comment."""
    for path in WORKFLOWS:
        for line in path.read_text(encoding="utf-8").splitlines():
            if "uses:" in line:
                assert re.search(r"uses: [\w./-]+@[0-9a-f]{40} # v\d", line), f"{path.name}: {line}"
