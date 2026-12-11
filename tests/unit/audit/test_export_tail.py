"""export() (json/csv) and tail() over the audit log (AUD-7 core, MCP audit_tail groundwork)."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from benchwarden.core.audit import (
    CSV_COLUMNS,
    AuditKind,
    RecordFilter,
    compact,
    export,
    tail,
)

from .helpers import ACTUATION, ALLOW, DENY, READ, clock, edit_lines, fill, only_file, open_writer


def make(audit_dir: Path) -> None:
    """Two days: day 1 has genesis, an allow and a deny; day 2 a run result and a read."""
    fake = clock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    with open_writer(audit_dir, fake) as writer:
        writer.append(
            AuditKind.DECISION, principal="agent1", command=ACTUATION, decision=ALLOW, event=None
        )
        writer.append(AuditKind.DECISION, principal="agent2", command=ACTUATION, decision=DENY)
        fake.advance(timedelta(days=1))
        writer.append(
            AuditKind.RESULT,
            principal="agent1",
            run_id="run_0000abcd",
            command=ACTUATION,
            result={"ok": False, "error_code": "DRIVER_TIMEOUT"},
        )
        writer.append(AuditKind.DECISION, principal="agent1", command=READ, decision=ALLOW)


def run_export(audit_dir: Path, **kwargs: object) -> tuple[int, str]:
    buf = io.StringIO()
    count = export(audit_dir, buf, **kwargs)  # type: ignore[arg-type]
    return count, buf.getvalue()


def test_json_export_is_the_full_records(tmp_path: Path) -> None:
    make(tmp_path)
    count, text = run_export(tmp_path)
    data = json.loads(text)
    assert count == len(data) == 5
    assert [r["seq"] for r in data] == [0, 1, 2, 3, 4]
    assert data[2]["decision"]["reasons"][0]["code"] == "LIMIT_EXCEEDED"


def test_json_export_of_nothing_is_an_empty_array(tmp_path: Path) -> None:
    make(tmp_path)
    count, text = run_export(tmp_path, filt=RecordFilter(kind="lease"))
    assert (count, json.loads(text)) == (0, [])


def test_csv_export_has_compact_columns(tmp_path: Path) -> None:
    make(tmp_path)
    count, text = run_export(tmp_path, fmt="csv")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert count == len(rows) == 5
    assert tuple(rows[0]) == CSV_COLUMNS
    deny = rows[2]
    assert deny["outcome"] == "deny"
    assert deny["codes"] == "LIMIT_EXCEEDED"
    assert deny["op"] == "psu.output"
    assert deny["principal"] == "agent2"
    result = rows[3]
    assert (result["ok"], result["error_code"], result["run_id"]) == (
        "false",
        "DRIVER_TIMEOUT",
        "run_0000abcd",
    )
    assert rows[0]["op"] == ""  # genesis: empty cells, not "None"


def test_export_filters(tmp_path: Path) -> None:
    make(tmp_path)
    assert run_export(tmp_path, filt=RecordFilter(outcome="deny"))[0] == 1
    assert run_export(tmp_path, fmt="csv", filt=RecordFilter(outcome="deny"))[0] == 1
    assert run_export(tmp_path, filt=RecordFilter(run_id="run_0000abcd"))[0] == 1
    assert run_export(tmp_path, filt=RecordFilter(principal="agent1"))[0] == 3
    assert run_export(tmp_path, filt=RecordFilter(kind="decision", principal="agent1"))[0] == 2
    assert run_export(tmp_path, from_date=date(2026, 10, 2))[0] == 2
    assert run_export(tmp_path, to_date=date(2026, 10, 1))[0] == 3


def test_export_skips_damaged_lines(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 3)
    edit_lines(only_file(tmp_path), lambda ls: [*ls[:2], b"junk", *ls[2:]])
    assert run_export(tmp_path)[0] == 4


def test_tail_returns_the_last_n_oldest_first(tmp_path: Path) -> None:
    make(tmp_path)
    assert [r["seq"] for r in tail(tmp_path, 3)] == [2, 3, 4]
    assert [r["seq"] for r in tail(tmp_path, 50)] == [0, 1, 2, 3, 4]
    assert tail(tmp_path, 0) == []


def test_tail_filters_across_files(tmp_path: Path) -> None:
    make(tmp_path)
    denies = tail(tmp_path, 20, RecordFilter(kind="decision", outcome="deny"))
    assert [r["seq"] for r in denies] == [2]
    assert [r["seq"] for r in tail(tmp_path, 1, RecordFilter(principal="agent1"))] == [4]


def test_tail_reads_long_files_backwards(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        for i in range(400):
            writer.append(AuditKind.SYSTEM, details={"i": i, "pad": "p" * 300})
    assert [r["details"]["i"] for r in tail(tmp_path, 3)] == [397, 398, 399]


def test_tail_of_missing_dir_is_empty(tmp_path: Path) -> None:
    assert tail(tmp_path / "none", 5) == []


def test_compact_tolerates_odd_shapes() -> None:
    row = compact({"seq": 1, "command": "x", "decision": {"reasons": ["bad", {"code": None}]}})
    assert row["op"] is None
    assert row["codes"] == ""
    assert compact({"decision": {"policy_hash": "sha256:1"}})["policy_hash"] == "sha256:1"
