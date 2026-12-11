"""`benchwarden audit verify|tail|export` on a data dir, offline (AUD-4, AUD-7, CLI-1)."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from benchwarden.cli.main import app
from benchwarden.clock import FakeClock
from benchwarden.core.audit import AuditKind, AuditWriter, audit_files

runner = CliRunner()
ACT = {
    "op": "psu.set",
    "device": "psu1",
    "channel": "ch1",
    "params": {"channel": "ch1", "voltage": 24.0},
    "request_hash": "sha256:" + "ab" * 32,
}
DENY = {
    "outcome": "deny",
    "reasons": [{"code": "LIMIT_EXCEEDED", "message": "m", "rule_id": "r", "details": {}}],
    "policy_hash": "sha256:" + "cd" * 32,
}


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Two days of audit: genesis + allow on day 1; deny, run result and lease on day 2."""
    root = tmp_path / ".benchwarden"
    clock = FakeClock(datetime(2026, 10, 1, 20, 0, tzinfo=UTC))
    with AuditWriter.open(root / "audit", clock, bench_name="sim", version="0") as writer:
        writer.append(
            AuditKind.DECISION, principal="agent1", command=ACT, decision={"outcome": "allow"}
        )
        clock.advance(timedelta(days=1))
        writer.append(AuditKind.DECISION, principal="agent1", command=ACT, decision=DENY)
        writer.append(
            AuditKind.RESULT,
            principal="agent1",
            run_id="run_0000abcd",
            command=ACT,
            result={"ok": False, "error_code": "DRIVER_TIMEOUT"},
        )
        writer.append(AuditKind.LEASE, event="renewed", principal="agent1")
    return root


def invoke(data_dir: Path, *args: str) -> Any:
    return runner.invoke(app, ["--data-dir", str(data_dir), "audit", *args])


def tamper(data_dir: Path) -> None:
    path = audit_files(data_dir / "audit")[-1][1]
    path.write_bytes(path.read_bytes().replace(b'"voltage":24.0', b'"voltage":12.0'))


# ---------------------------------------------------------------- verify
def test_verify_ok_exits_0(data_dir: Path) -> None:
    result = invoke(data_dir, "verify")
    assert result.exit_code == 0, result.output
    out = result.output
    assert out.startswith("Audit chain OK: 5 records (seq 0-4) in 2 file(s); head ")


def test_verify_tampered_exits_1_with_the_first_bad_seq(data_dir: Path) -> None:
    tamper(data_dir)
    result = invoke(data_dir, "verify")
    assert result.exit_code == 1
    first = result.output.splitlines()[0]
    assert first == (
        "Audit chain BROKEN at seq 2: the record does not match its hash "
        "(it was changed) (audit-2026-10-02.jsonl:1)."
    )


def test_verify_lists_further_problems(data_dir: Path) -> None:
    path = audit_files(data_dir / "audit")[-1][1]
    lines = path.read_bytes().split(b"\n")
    path.write_bytes(b"\n".join([lines[0], lines[2], b"junk", b""]))
    result = invoke(data_dir, "verify")
    assert result.exit_code == 1
    out = result.output
    assert "Audit chain BROKEN at seq 4: seq 3 missing before seq 4" in out
    assert "  - unreadable: the line is not valid JSON (audit-2026-10-02.jsonl:3)" in out


def test_verify_json(data_dir: Path) -> None:
    tamper(data_dir)
    result = runner.invoke(app, ["--data-dir", str(data_dir), "--json", "audit", "verify"])
    assert result.exit_code == 1
    data = json.loads(result.output)
    assert data["ok"] is False
    assert data["first_bad_seq"] == 2
    assert data["issues"][0]["kind"] == "modified"
    assert data["audit_dir"].endswith("audit")


def test_verify_date_range(data_dir: Path) -> None:
    tamper(data_dir)
    result = invoke(data_dir, "verify", "--to", "2026-10-01")
    assert result.exit_code == 0
    result = invoke(data_dir, "verify", "--from", "2026-10-02", "--json")
    data = json.loads(result.output)
    assert data["anchor_seq"] == 1
    assert data["first_bad_seq"] == 2


def test_verify_from_anchor_is_shown(data_dir: Path) -> None:
    result = invoke(data_dir, "verify", "--from", "2026-10-02")
    assert result.exit_code == 0
    assert "anchored at seq 1" in result.output


def test_verify_without_an_audit_log_exits_1(tmp_path: Path) -> None:
    result = invoke(tmp_path / "nothing", "verify")
    assert result.exit_code == 1
    out = result.output
    assert "Audit chain NOT VERIFIED: no audit records were found in the range" in out
    assert "Hint: check --data-dir" in out


def test_verify_issue_list_is_capped(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 10, 1, tzinfo=UTC))
    with AuditWriter.open(tmp_path / "audit", clock, bench_name="b", version="0") as writer:
        for i in range(150):
            writer.append(AuditKind.SYSTEM, event=f"e{i}")
    path = audit_files(tmp_path / "audit")[0][1]
    path.write_bytes(path.read_bytes().replace(b'"event":"e', b'"event":"x'))
    result = invoke(tmp_path, "verify")
    assert "  - ... more problems not shown" in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--from", "yesterday"], "--from is not a date"),
        (["--to", "2026-13-01"], "--to is not a date"),
        (["--from", "2026-10-03", "--to", "2026-10-01"], "is after --to"),
    ],
)
def test_bad_dates_exit_1(data_dir: Path, args: list[str], message: str) -> None:
    result = invoke(data_dir, "verify", *args)
    assert result.exit_code == 1
    assert message in result.output


def test_data_dir_from_environment(data_dir: Path) -> None:
    result = runner.invoke(app, ["audit", "verify"], env={"BENCHWARDEN_DATA_DIR": str(data_dir)})
    assert result.exit_code == 0, result.output


def test_default_data_dir_is_dot_benchwarden(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(data_dir.parent)
    monkeypatch.delenv("BENCHWARDEN_DATA_DIR", raising=False)
    result = runner.invoke(app, ["audit", "verify"])
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------- tail
def test_tail_compact_lines(data_dir: Path) -> None:
    result = invoke(data_dir, "tail", "-n", "3")
    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "#2 2026-10-02T20:00:00.000000Z decision agent1 psu.set psu1 deny LIMIT_EXCEEDED",
        "#3 2026-10-02T20:00:00.000000Z result agent1 psu.set psu1 failed DRIVER_TIMEOUT",
        "#4 2026-10-02T20:00:00.000000Z lease.renewed agent1",
    ]


def test_tail_filters_like_the_demo(data_dir: Path) -> None:
    result = invoke(data_dir, "tail", "--kind", "decision", "--outcome", "deny")
    lines = result.output.splitlines()
    assert len(lines) == 1 and "LIMIT_EXCEEDED" in lines[0]
    by_run = invoke(data_dir, "tail", "--run", "run_0000abcd")
    assert len(by_run.output.splitlines()) == 1
    assert "No matching" in invoke(data_dir, "tail", "--principal", "nobody").output


def test_tail_shows_ok_results(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 10, 1, tzinfo=UTC))
    with AuditWriter.open(tmp_path / "audit", clock, bench_name="b", version="0") as writer:
        writer.append(AuditKind.RESULT, command=ACT, result={"ok": True})
    out = invoke(tmp_path, "tail", "-n", "1").output
    assert out.strip().endswith("psu.set psu1 ok")


def test_tail_json(data_dir: Path) -> None:
    result = invoke(data_dir, "tail", "-n", "2", "--json")
    records = json.loads(result.output)["records"]
    assert [r["seq"] for r in records] == [3, 4]
    assert records[0]["error_code"] == "DRIVER_TIMEOUT"


def test_tail_rejects_zero(data_dir: Path) -> None:
    assert invoke(data_dir, "tail", "-n", "0").exit_code == 2


# ---------------------------------------------------------------- export
def test_export_json_to_stdout(data_dir: Path) -> None:
    result = invoke(data_dir, "export")
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert [r["seq"] for r in data] == [0, 1, 2, 3, 4]


def test_export_csv_with_filters(data_dir: Path) -> None:
    args = ["--format", "csv", "--from", "2026-10-02", "--kind", "decision"]
    result = invoke(data_dir, "export", *args)
    rows = list(csv.DictReader(io.StringIO(result.output)))
    assert [(r["seq"], r["outcome"], r["codes"]) for r in rows] == [("2", "deny", "LIMIT_EXCEEDED")]


def test_export_by_run_and_outcome(data_dir: Path) -> None:
    data = json.loads(invoke(data_dir, "export", "--run", "run_0000abcd").output)
    assert [r["seq"] for r in data] == [3]
    data = json.loads(invoke(data_dir, "export", "--outcome", "allow").output)
    assert [r["seq"] for r in data] == [1]


def test_export_to_a_file(data_dir: Path, tmp_path: Path) -> None:
    target = tmp_path / "audit.csv"
    result = invoke(data_dir, "export", "--format", "csv", "-o", str(target))
    assert result.exit_code == 0
    assert "Exported 5 records to" in result.output
    assert target.read_text(encoding="utf-8").startswith("seq,ts,kind,")


def test_export_to_an_unwritable_file(data_dir: Path, tmp_path: Path) -> None:
    result = invoke(data_dir, "export", "-o", str(tmp_path / "missing" / "x.json"))
    assert result.exit_code == 1
    assert "cannot write" in result.output


def test_export_bad_format(data_dir: Path) -> None:
    assert invoke(data_dir, "export", "--format", "xml").exit_code == 2


def test_cli_never_writes_to_the_log(data_dir: Path) -> None:
    files = audit_files(data_dir / "audit")
    before = [p.read_bytes() for _, p in files]
    for args in (["verify"], ["tail"], ["export"], ["export", "--format", "csv"]):
        invoke(data_dir, *args)
    assert [p.read_bytes() for _, p in files] == before
