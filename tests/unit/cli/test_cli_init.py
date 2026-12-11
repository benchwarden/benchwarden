"""`benchwarden init` (CLI-2): scaffold, then validate round-trip."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from benchwarden.cli.main import app

runner = CliRunner()


@pytest.mark.parametrize(("template", "mode"), [("sim", "assisted"), ("scpi-can", "observe")])
def test_init_then_validate(
    tmp_path: Path, template: str, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "my-bench"
    result = runner.invoke(app, ["init", str(project), "--template", template])
    assert result.exit_code == 0, result.output
    for name in ("bench.yaml", "policy.yaml", ".gitignore"):
        assert (project / name).is_file()
    assert (project / "plans").is_dir()
    assert (project / "firmware").is_dir()
    ignored = (project / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".benchwarden/" in ignored
    assert ".env" in ignored
    policy = yaml.safe_load((project / "policy.yaml").read_text(encoding="utf-8"))
    assert policy["mode"] == mode
    assert f"Policy mode: {mode}." in result.output
    monkeypatch.chdir(project)
    plans = [str(p) for p in sorted(Path("plans").glob("*.yaml"))]
    args = ["validate"] + [a for p in plans for a in ("--plan", p)]
    check = runner.invoke(app, args)
    assert check.exit_code == 0, check.output
    assert "0 warning(s)" in check.output


def test_sim_template_ships_plans_and_firmware(tmp_path: Path) -> None:
    runner.invoke(app, ["init", str(tmp_path / "b")])
    assert sorted(p.name for p in (tmp_path / "b" / "plans").iterdir()) == [
        "quick-smoke.yaml",
        "startup-regression.yaml",
    ]
    assert (tmp_path / "b" / "firmware" / "fw-4.2.1.hex").is_file()


def test_init_refuses_non_empty_directory(tmp_path: Path) -> None:
    (tmp_path / "keep.txt").write_text("mine", encoding="utf-8")
    result = runner.invoke(app, ["init", str(tmp_path)])
    assert result.exit_code == 1
    assert "not empty" in result.output
    assert (tmp_path / "keep.txt").read_text(encoding="utf-8") == "mine"
    assert not (tmp_path / "bench.yaml").exists()


def test_init_accepts_empty_existing_directory(tmp_path: Path) -> None:
    assert runner.invoke(app, ["init", str(tmp_path), "--template", "scpi-can"]).exit_code == 0


def test_init_rejects_unknown_template(tmp_path: Path) -> None:
    result = runner.invoke(app, ["init", str(tmp_path / "x"), "--template", "labview"])
    assert result.exit_code != 0
    assert not (tmp_path / "x").exists()


def test_init_json(tmp_path: Path) -> None:
    result = runner.invoke(app, ["--json", "init", str(tmp_path / "j"), "--template", "scpi-can"])
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["template"] == "scpi-can"
    assert "bench.yaml" in payload["files"]
    assert payload["issues"] == []
    refused = runner.invoke(app, ["init", str(tmp_path / "j"), "--json"])
    assert json.loads(refused.output)["ok"] is False
