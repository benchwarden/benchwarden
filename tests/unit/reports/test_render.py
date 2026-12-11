"""Run reports (RPT-1, RPT-2, RPT-4): golden files and the safety statistics.

The report is built from fabricated store rows and audit records with fixed timestamps, so
the renderings are byte-for-byte stable. Regenerate after an intended change with
`BW_UPDATE_GOLDEN=1 uv run pytest tests/unit/reports` and review the diff.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from benchwarden.core.reports import render
from benchwarden.core.store import ArtifactRow, CaseRow, PlanRow, RunRow, StepRow

GOLDEN = Path(__file__).parents[2] / "fixtures" / "reports"
T0 = datetime(2026, 10, 2, 22, 0, tzinfo=UTC)
RUN = "run_0000c0de"
SIG = "a" * 40


def at(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


def ts(s: float) -> str:
    return at(s).isoformat().replace("+00:00", "Z")


def case(idx: int, name: str, status: str, **kw: Any) -> CaseRow:
    return CaseRow(
        RUN, idx, name, status, started_at=at(idx * 10), finished_at=at(idx * 10 + 8), **kw
    )


def fixture_report() -> dict[str, Any]:
    run = RunRow(
        id=RUN,
        plan_hash="sha256:" + "1" * 64,
        status="completed",
        unattended=True,
        started_by="claude-agent",
        created_at=at(-60),
        approval_id="apr_0000beef",
        deadline_at=at(7200),
        started_at=at(0),
        finished_at=at(52.5),
        counters={"warnings": ["deadline is close to the estimate"]},
        audit_seq_first=100,
        audit_seq_last=110,
    )
    plan = PlanRow(
        run.plan_hash,
        "startup-regression",
        "",
        {"description": "Power-up", "dut": {"firmware": "4.2.1", "serial": "SN|42"}},
        at(-60),
    )
    trace = f"runs/{RUN}/artifacts/startup_9.0_3/attempt-1/can0.asc"
    cases = [
        CaseRow(RUN, 0, "setup", "passed", data={"phase": "setup"}),
        case(1, "startup[voltage=9.0]#1", "passed", attempts=1),
        case(
            2,
            "startup[voltage=9.0]#3",
            "flaky",
            attempts=2,
            data={
                "artifacts": [trace],
                "attempt_failures": [
                    {
                        "attempt": 1,
                        "step_id": "heartbeat",
                        "code": "can.expect",
                        "message": "no frame",
                    }
                ],
            },
        ),
        case(
            3,
            "startup[voltage=14.0]#1",
            "failed",
            attempts=2,
            classification="assertion",
            signature=SIG,
            data={
                "failure": {
                    "step_id": "idle_ok",
                    "code": "assert:lt",
                    "observed": 0.61,
                    "message": "<b>idle.current</b> = 0.61 is not < 0.5",
                },
                "artifacts": [],
            },
        ),
        case(4, "startup[voltage=14.0]#2", "skipped"),
        CaseRow(RUN, 5, "teardown", "passed", data={"phase": "teardown"}),
    ]
    steps = [
        StepRow(RUN, 3, 2, 5, "idle_ok", "failed", op="assert", data={"ref": "lt 0.5"}),
    ]
    artifacts = [
        ArtifactRow(trace, 2048, "b" * 64, "text/plain", at(20), RUN),
    ]
    records: list[dict[str, Any]] = [
        {"seq": 100, "ts": ts(0), "kind": "run", "event": "started", "run_id": RUN},
        {
            "seq": 101,
            "ts": ts(1),
            "kind": "decision",
            "run_id": RUN,
            "command": {"op": "run.start", "device": "bench"},
            "decision": {"outcome": "allow"},
        },
        {
            "seq": 102,
            "ts": ts(2),
            "kind": "decision",
            "run_id": RUN,
            "command": {"op": "psu.set", "device": "psu1"},
            "decision": {"outcome": "allow"},
        },
        {
            "seq": 103,
            "ts": ts(2.1),
            "kind": "result",
            "run_id": RUN,
            "result": {"decision_seq": 102},
        },
        {
            "seq": 104,
            "ts": ts(30),
            "kind": "decision",
            "run_id": RUN,
            "command": {"op": "psu.set", "device": "psu1"},
            "decision": {"outcome": "deny", "reasons": [{"code": "LIMIT_EXCEEDED"}]},
        },
        {
            "seq": 105,
            "ts": ts(31),
            "kind": "approval",
            "event": "approved",
            "approval_id": "apr_0000beef",
        },
        {
            "seq": 106,
            "ts": ts(31.5),
            "kind": "approval",
            "event": "used",
            "approval_id": "apr_0000beef",
        },
        {
            "seq": 107,
            "ts": ts(52),
            "kind": "safe_state",
            "event": "triggered",
            "details": {"trigger": "run_end"},
        },
        {
            "seq": 108,
            "ts": ts(52.4),
            "kind": "safe_state",
            "event": "completed",
            "details": {"safety_state": "NORMAL"},
        },
        {
            "seq": 110,
            "ts": ts(52.5),
            "kind": "run",
            "event": "finished",
            "run_id": RUN,
            "hash": "c" * 64,
        },
    ]
    summary = {
        "duration_s": 8.0,
        "frames": 61,
        "per_id": [
            {"id": 0x100, "count": 61, "rate_hz": 10.0, "min_gap_ms": 99.0, "max_gap_ms": 450.0}
        ],
        "error_frames": 0,
        "gaps": [{"id": 0x100, "at": 3.2, "gap_ms": 450.0}],
        "truncated": False,
    }
    return render.build_report(
        run=run,
        plan=plan,
        cases=cases,
        steps=steps,
        artifacts=artifacts,
        records=records,
        bench={"name": "sim-bench"},
        hashes={
            "bench": "sha256:" + "2" * 64,
            "policy": "sha256:" + "3" * 64,
            "plan": run.plan_hash,
        },
        trace_summaries={trace: summary, f"{trace}.broken.asc": {"error": "unreadable"}},
        plan_approval={"approval_id": "apr_0000beef", "status": "used", "decided_by": "lab-admin"},
    )


@pytest.mark.parametrize(
    ("name", "fn"),
    [
        ("report.json", render.render_json),
        ("report.md", render.render_markdown),
        ("report.html", render.render_html),
    ],
)
def test_golden_reports(name: str, fn: Any) -> None:
    text = fn(fixture_report())
    path = GOLDEN / name
    if os.environ.get("BW_UPDATE_GOLDEN"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8")


def test_report_contents() -> None:
    """RPT-2: every required block is present."""
    r = fixture_report()
    assert r["run"]["duration_s"] == 52.5 and r["dut"]["firmware"] == "4.2.1"
    assert r["counts"] == {
        "cases_total": 4,
        "passed": 1,
        "failed": 1,
        "flaky": 1,
        "error": 0,
        "skipped": 1,
        "aborted": 0,
    }
    assert r["phases"] == {"setup": "passed", "teardown": "passed"}
    group = r["failure_groups"][0]
    assert group["signature"] == SIG and group["first_failing_step"]["expected"] == "lt 0.5"
    safety = r["safety"]
    assert safety["commands_requested"] == 2  # run.start is not a bench command
    assert safety["commands_denied"] == 1 and safety["denied_by_code"] == {"LIMIT_EXCEEDED": 1}
    assert safety["approvals"] == 1  # the plan approval, approved and used once
    assert safety["limit_violations_reaching_hardware"] == 0
    assert safety["safe_states"] == {"run_end": 1}
    assert r["audit"] == {"seq_first": 100, "seq_last": 110, "chain_head": "c" * 64}
    assert [e["event"] for e in r["timeline"]][:2] == ["run started", "denied psu.set psu1"]
    out = render.summary(r)
    assert out["report_paths"][0] == f"runs/{RUN}/report.json" and out["artifact_count"] == 1


def test_device_text_is_escaped() -> None:
    r = fixture_report()
    html = render.render_html(r)
    assert "<b>idle.current</b>" not in html and "&lt;b&gt;idle.current" in html
    md = render.render_markdown(r)
    assert "| DUT serial | SN\\|42 |" in md
    assert "not a safety function" in md and "not a safety function" in html


def test_an_executed_command_without_an_allow_is_a_violation() -> None:
    """`limit_violations_reaching_hardware` counts results without a prior allow and monitor
    safe-states; both must be 0 in a sound run."""
    records = [
        {"seq": 1, "kind": "result", "run_id": RUN, "result": {"decision_seq": 99}},
        {
            "seq": 2,
            "kind": "safe_state",
            "event": "triggered",
            "details": {"trigger": "monitor_violation"},
        },
        {"seq": 3, "kind": "result", "run_id": "run_other", "result": {"decision_seq": 1}},
    ]
    stats = render.safety_statistics(records, RUN)
    assert stats["limit_violations_reaching_hardware"] == 2
    assert stats["approvals"] == 0


def test_the_json_is_canonical() -> None:
    text = render.render_json(fixture_report())
    assert json.loads(text) == json.loads(render.render_json(json.loads(text)))
    assert text.endswith("\n") and list(json.loads(text)) == sorted(json.loads(text))


def test_every_status_has_a_badge() -> None:
    """ADR-0023: each run and case status maps to a design-system state (glyph + word)."""
    from benchwarden.core.reports.badges import CASE_BADGES, RUN_BADGES
    from benchwarden.core.runs.model import CaseStatus, RunStatus

    assert set(RUN_BADGES) == {s.value for s in RunStatus}
    assert set(CASE_BADGES) == {s.value for s in CaseStatus}
    for badge in [*RUN_BADGES.values(), *CASE_BADGES.values()]:
        assert badge.word and (badge.glyph or badge.style == "running")


def test_html_report_is_self_contained() -> None:
    """Light only, no external requests: tokens inlined, no links, scripts or remote fonts."""
    html = render.render_html(fixture_report()).replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert '<html lang="en" data-theme="light">' in html and "--bw-deny:" in html
    for needle in ("<script", "<link", "http://", "https://", "@import"):
        assert needle not in html, needle


def test_html_report_formats_values() -> None:
    html = render.render_html(fixture_report())
    assert "2026-10-02 22:00:00 UTC" in html  # 24 h with zone (DESIGN.md §6)
    assert '<code title="sha256:' + "1" * 64 + '">sha256:11111111…</code>' in html
    assert "2\u2009048 B" in html  # thin-space thousands
    assert 'bw-badge--deny bw-badge--sm"' in html and "FAILED</span>" in html
