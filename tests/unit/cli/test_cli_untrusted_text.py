"""Agent-controlled text on a human's terminal and in CSV exports (SEC-4, AUD-7, CLI-1).

Device names, params, approval summaries, reasons and labels can come from an agent. Printed
raw, an ESC sequence could rewrite the terminal (hide a line, fake a verdict, set the title);
in a CSV, `=HYPERLINK(...)` would run as a spreadsheet formula. The text output escapes every
control character; the CSV neutralises formula-like cells; JSON stays exact.
"""

from __future__ import annotations

import csv
import io
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from benchwarden.admin.client import AdminClient
from benchwarden.cli import output
from benchwarden.cli.main import app
from benchwarden.clock import FakeClock
from benchwarden.core.audit import AuditKind, AuditWriter

runner = CliRunner()
EVIL = "psu1\x1b]0;owned\x07\x1b[2K\rDENIED\nfake line\x9b31m\u202eevil"


def assert_inert(text: str) -> None:
    for ch in ("\x1b", "\x07", "\r", "\x9b", "\u202e"):
        assert ch not in text, repr(ch)
    assert "\\x1b" in text


# ---------------------------------------------------------------- the helper
def test_safe_escapes_control_characters() -> None:
    assert output.safe("plain ä ✔ text") == "plain ä ✔ text"
    assert output.safe(42) == "42"
    assert output.safe("a\x1b[31mb") == "a\\x1b[31mb"
    assert output.safe("\x07\r\n\t\x00\x7f\x9b") == "\\x07\\x0d\\x0a\\x09\\x00\\x7f\\x9b"
    assert output.safe("x\u202ey\u2066z\u2028") == "x\\u202ey\\u2066z\\u2028"


def test_colour_wraps_escaped_data(monkeypatch: pytest.MonkeyPatch) -> None:
    """Our own verdict colour still works; injected sequences in the data do not."""

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdout", Tty())
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    line = output.verdicts_in(output.safe("✘ relay_set \x1b[32mOK\x1b[0m → DENIED"))
    assert line.startswith("\x1b[1;38;2;255;106;77m✘\x1b[0m")
    assert "\\x1b[32m" in line and "\x1b[32m" not in line
    assert output.status_verdict(output.safe("failed")).startswith("\x1b[1;38;2;255;106;77m")


# ---------------------------------------------------------------- audit tail and export
@pytest.fixture
def audit_dir(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    clock = FakeClock(datetime(2026, 10, 1, 20, 0, tzinfo=UTC))
    command = {
        "op": "psu.set",
        "device": '=HYPERLINK("http://x","click")',
        "channel": "+cmd|' /C calc'!A0",
        "params": {"channel": "ch1"},
        "request_hash": "sha256:" + "ab" * 32,
    }
    deny = {
        "outcome": "deny",
        "reasons": [{"code": "UNKNOWN_DEVICE", "message": "m", "rule_id": "r", "details": {}}],
    }
    with AuditWriter.open(root / "audit", clock, bench_name="sim", version="0") as w:
        w.append(AuditKind.DECISION, principal="@agent", command=command, decision=deny)
        w.append(
            AuditKind.DECISION,
            principal="agent1",
            command={**command, "device": EVIL, "channel": "-ch1"},
            decision=deny,
        )
    return root


def test_audit_tail_escapes_agent_text(audit_dir: Path) -> None:
    result = runner.invoke(app, ["--data-dir", str(audit_dir), "audit", "tail"])
    assert result.exit_code == 0, result.output
    assert_inert(result.stdout)
    assert "psu1\\x1b]0;owned\\x07" in result.stdout
    assert len(result.stdout.splitlines()) == 3  # genesis + 2: no injected line break


def test_audit_tail_json_is_exact(audit_dir: Path) -> None:
    result = runner.invoke(app, ["--data-dir", str(audit_dir), "--json", "audit", "tail"])
    devices = [r["device"] for r in json.loads(result.stdout)["records"]]
    assert EVIL in devices


def test_csv_export_neutralises_formulas(audit_dir: Path) -> None:
    result = runner.invoke(
        app, ["--data-dir", str(audit_dir), "audit", "export", "--format", "csv"]
    )
    assert result.exit_code == 0, result.output
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    assert rows[1]["device"] == '\'=HYPERLINK("http://x","click")'
    assert rows[1]["channel"] == "'+cmd|' /C calc'!A0"
    assert rows[1]["principal"] == "'@agent"
    assert rows[2]["channel"] == "'-ch1"
    assert rows[1]["seq"] == "1" and rows[1]["kind"] == "decision"  # ordinary cells unchanged
    exported = runner.invoke(app, ["--data-dir", str(audit_dir), "audit", "export"])
    devices = [r["command"]["device"] for r in json.loads(exported.stdout)[1:]]
    assert devices == ['=HYPERLINK("http://x","click")', EVIL]  # JSON stays exact


def test_export_help_documents_the_csv_rule() -> None:
    result = runner.invoke(app, ["audit", "export", "--help"], env={"COLUMNS": "200"})
    assert "formulas" in result.stdout


# ---------------------------------------------------------------- admin commands
class FakeClient:
    """The admin API answering with agent-controlled text in every field."""

    def status(self) -> dict[str, Any]:
        return {
            "bench": "sim",
            "safety_state": "LATCHED",
            "trigger": "agent_safe_state",
            "reason": EVIL,
            "mode": "assisted",
            "energized": False,
            "lock_holder": EVIL,
            "pending_approvals": 1,
            "sessions": [{"principal": EVIL, "lease_expires_in_s": 10}],
            "disabled_devices": {EVIL: EVIL},
            "warnings": [{"message": EVIL}],
        }

    def approvals(self, status: str | None) -> list[dict[str, Any]]:
        return [self.approval("apr_00000001")]

    def approval(self, approval_id: str) -> dict[str, Any]:
        return {
            "approval_id": approval_id,
            "status": "pending",
            "kind": "command",
            "requested_by": "agent1",
            "expires_at": "2026-10-01T21:00:00Z",
            "summary": {"op": "serial.write", "device": EVIL, "params": {"data": EVIL}},
        }

    def tokens(self, all_: bool) -> list[dict[str, Any]]:
        return [
            {
                "token_id": "tok_00000001",
                "principal": "agent1",
                "label": EVIL,
                "revoked_at": None,
                "last_used_at": None,
            }
        ]

    def lock_release(self) -> dict[str, Any]:
        return {"released": True, "previous_holder": EVIL, "warnings": [{"message": EVIL}]}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(AdminClient, "for_data_dir", classmethod(lambda cls, d, t: FakeClient()))
    return tmp_path


@pytest.mark.parametrize(
    "args",
    [
        ["status"],
        ["approvals", "list"],
        ["approvals", "show", "apr_00000001"],
        ["token", "list"],
        ["lock", "release"],
    ],
)
def test_admin_commands_escape_server_data(fake: Path, args: list[str]) -> None:
    result = runner.invoke(app, ["--data-dir", str(fake), "--token", "t", *args])
    assert result.exit_code == 0, result.output
    assert_inert(result.stdout)
    assert "fake line" in result.stdout  # shown, on the same line as its field


def test_admin_json_is_exact(fake: Path) -> None:
    result = runner.invoke(app, ["--data-dir", str(fake), "--token", "t", "--json", "status"])
    assert json.loads(result.stdout)["reason"] == EVIL
