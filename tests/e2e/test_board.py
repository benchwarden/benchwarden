"""End to end in fake mode against a real BenchWarden server (started and stopped by the test).

- the packaged SN-B example (revision rev-b) on the sensor-node sim bench: the verdicts must
  match the simulator's planted faults (rev-c: tests/unit/board/test_example_rev_c.py);
- the generic sim bench (no meter) with SN-B-like limits: the pipeline runs end to end, fails
  closed nowhere, marks what it cannot measure NOT TESTED and reports 0 limit violations;
- `benchwarden board demo` through the Typer app.

Marked e2e (about 20 s each); deselect with -m "not e2e".
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from benchwarden.board.run import EXAMPLE_BENCH, EXAMPLE_BOARD, EXAMPLE_POLICY, run_board

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parents[2]
SIM_BENCH = ROOT / "examples" / "sim-bench"

# Verdicts for the simulated SN-B board. The two assembly faults come from the simulator's
# ground truth (example-board/sim-truth/README.md), which the product never reads; only this
# assertion is derived from it. The ground truth expects only PWR-03 and PWR-06 to fail, but read
# against the requirements its two faults fail four requirements:
# - R4 15.0 kOhm: the board is off at 9.0 V, so REQ-PWR-01 ("operates from 9.0 V") fails with
#   REQ-PWR-06;
# - the wrong LDO variant (3.17 V at every input): REQ-PWR-07 ("both rails within tolerance at
#   16.0 V") fails with REQ-PWR-03.
# The validator reports what the documents say; the conflict is raised with the owner.
EXPECTED = {
    "REQ-PWR-01": "FAIL",
    "REQ-PWR-02": "PASS",
    "REQ-PWR-03": "FAIL",
    "REQ-PWR-04": "PASS",
    "REQ-PWR-05": "PASS",
    "REQ-PWR-06": "FAIL",
    "REQ-PWR-07": "FAIL",
    "REQ-BOOT-01": "PASS",
    "REQ-SNS-01": "PASS",
    "REQ-SNS-02": "PASS",
    "REQ-FW-01": "PASS",  # the modelled firmware answers the release; real firmware does not
    "REQ-CLK-01": "NOT TESTED",
}
# With real firmware in the emulator (ADR-0029): the image is the release candidate (REQ-FW-01
# fails) and an emulated boot takes about a second on a laptop, more than the 500 ms of
# REQ-BOOT-01 (an emulator artefact, documented in docs/EMULATION.md). Everything else is the
# analog model's business and keeps its verdict.
EXPECTED_FIRMWARE = {**EXPECTED, "REQ-FW-01": "FAIL", "REQ-BOOT-01": "FAIL"}


def _verdicts(out: Path) -> dict[str, str]:
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    return {r["requirement"]["id"]: r["verdict"] for r in results}


def test_fake_run_on_the_snb_sim_bench(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "out"
    code = run_board(
        EXAMPLE_BOARD,
        EXAMPLE_BENCH,
        EXAMPLE_POLICY,
        out=out,
        fake=True,
        auto_approve=True,
        revision="rev-b",
    )
    console = capsys.readouterr().out
    assert code == 1, console  # requirements fail
    assert _verdicts(out) == EXPECTED
    md = (out / "report.md").read_text(encoding="utf-8")
    assert "0 limit violations reached hardware" in md
    assert "FAKE MODEL" in md and "AI hypothesis" in md
    assert "demo: auto-approved" in console
    html = (out / "report.html").read_text(encoding="utf-8")
    assert not re.search(r"""(src|href)=["']https?://""", html)


def test_fake_pipeline_on_the_generic_sim_bench(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bench_dir = tmp_path / "bench"
    shutil.copytree(SIM_BENCH, bench_dir)
    policy = bench_dir / "policy.yaml"
    text = policy.read_text(encoding="utf-8")
    text = text.replace("voltage: {min: 0.0, max: 14.5}", "voltage: {min: 0.0, max: 16.5}")
    text = text.replace(
        "current_limit: {min: 0.05, max: 3.0}", "current_limit: {min: 0.05, max: 0.25}"
    )
    policy.write_text(text, encoding="utf-8")
    out = tmp_path / "out"
    code = run_board(
        EXAMPLE_BOARD, bench_dir / "bench.yaml", policy, out=out, fake=True, auto_approve=True
    )
    console = capsys.readouterr().out
    assert code in (0, 1), console
    v = _verdicts(out)
    # no meter on this bench: rail requirements are NOT TESTED, never guessed
    for rid in ("REQ-PWR-02", "REQ-PWR-03", "REQ-PWR-06", "REQ-PWR-07", "REQ-CLK-01"):
        assert v[rid] == "NOT TESTED"
    assert "0 limit violations reached hardware" in (out / "report.md").read_text("utf-8")
    assert "APPROVAL NEEDED" in console and "approvals approve apr_" in console
    assert "BenchWarden server stopped" in console


def test_board_demo_command(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from benchwarden.cli.main import app

    result = CliRunner().invoke(app, ["board", "demo", "--out", str(tmp_path), "--json"])
    assert result.exit_code == 1, result.output  # the example board has planted faults
    assert (tmp_path / "sn-b" / "revisions" / "rev-b" / "docs" / "requirements.md").is_file()
    summary = json.loads(result.output)  # --json: the summary alone, no console lines
    assert summary["exit_code"] == 1 and summary["ok"] is False
    assert summary["verdicts"] == {"PASS": 7, "FAIL": 4, "NOT TESTED": 1}
    assert Path(summary["report_html"]).is_file() and Path(summary["report_md"]).is_file()


@pytest.mark.emulator
def test_board_demo_with_real_firmware_in_qemu(tmp_path: Path) -> None:
    """`benchwarden board demo --firmware`: the SN-B firmware runs in Espressif's QEMU
    (ADR-0029). Skipped when qemu-system-xtensa is not on PATH."""
    from typer.testing import CliRunner

    from benchwarden.cli.main import app

    if shutil.which("qemu-system-xtensa") is None:
        pytest.skip("qemu-system-xtensa is not on PATH (docs/EMULATION.md)")
    result = CliRunner().invoke(
        app, ["board", "demo", "--firmware", "--out", str(tmp_path), "--json"]
    )
    assert result.exit_code == 1, result.output
    summary = json.loads(result.output)
    assert _verdicts(tmp_path / "out") == EXPECTED_FIRMWARE
    assert summary["verdicts"] == {"PASS": 5, "FAIL": 6, "NOT TESTED": 1}
    md = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    assert "no “SN-B fw 2.1.0” within the window" in md
    assert (tmp_path / "out" / "benchwarden-data" / "sim" / "snb" / "emulator.log").is_file()


def test_board_demo_with_firmware_but_no_emulator_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from benchwarden.cli.main import app

    monkeypatch.setenv("PATH", str(tmp_path))  # nothing on it
    result = CliRunner().invoke(app, ["board", "demo", "--firmware", "--out", str(tmp_path)])
    assert result.exit_code == 2, result.output
    assert "qemu-system-xtensa" in result.output and "EMULATION.md" in result.output
