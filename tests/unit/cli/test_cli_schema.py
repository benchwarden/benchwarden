"""`benchwarden schema export [--check]` (CFG-5, CLI-5)."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from benchwarden.cli.main import app

runner = CliRunner()


def test_export_then_check(tmp_path: Path) -> None:
    out = tmp_path / "schemas"
    result = runner.invoke(app, ["schema", "export", "--out", str(out)])
    assert result.exit_code == 0
    assert (out / "policy.schema.json").is_file()
    assert runner.invoke(app, ["schema", "export", "--out", str(out), "--check"]).exit_code == 0


def test_check_stale_exits_2(tmp_path: Path) -> None:
    out = tmp_path / "schemas"
    runner.invoke(app, ["schema", "export", "--out", str(out)])
    (out / "bench.schema.json").write_text("{}", encoding="utf-8")
    result = runner.invoke(app, ["schema", "export", "--out", str(out), "--check"])
    assert result.exit_code == 2
    assert "stale" in result.output


def test_json_output_global_and_local(tmp_path: Path) -> None:
    out = tmp_path / "s"
    local = runner.invoke(app, ["schema", "export", "--out", str(out), "--json"])
    assert json.loads(local.output)["ok"] is True
    global_ = runner.invoke(app, ["--json", "schema", "export", "--out", str(out), "--check"])
    payload = json.loads(global_.output)
    assert payload == {"dir": str(out), "ok": True, "problems": []}
