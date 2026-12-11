"""Run reports (ARCHITECTURE §10.5, RPT-1, RPT-2, RPT-4).

`build_report(...)` assembles the canonical JSON report of a run from the store and the audit
log; `render_markdown` and `render_html` are Jinja2 renderings of that JSON (HTML is
autoescaped: device text never becomes markup). Contents (RPT-2):

- header: bench, plan (name, hash), DUT metadata, start, end, duration, status, error;
- counts and the per-case table (status, classification, attempts, signature, duration);
- failure groups by signature with evidence (first failing step, observed value, artifacts);
- artifacts with sha256; a CAN trace summary per case trace (RPT-4);
- the timeline of safety events in the run's audit range (safe-state passes, denials, latches);
- safety statistics: commands requested / allowed / denied by code, approvals, safe-states, and
  `limit_violations_reaching_hardware` (must be 0: monitor violations during the run plus any
  executed command without an allow record before it);
- bench, policy and plan hashes; the audit seq range and the chain head hash.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jinja2
from markupsafe import Markup

from benchwarden.core.reports.badges import badge_html, glyph_svg, status_badge
from benchwarden.core.store import ArtifactRow, CaseRow, PlanRow, RunRow, StepRow
from benchwarden.disclaimer import DISCLAIMER

TEMPLATES = Path(__file__).parent / "templates"
DESIGN = Path(__file__).resolve().parents[2] / "design"
REPORT_VERSION = 1
_ENV_MD = jinja2.Environment(
    loader=jinja2.FileSystemLoader(TEMPLATES),
    autoescape=False,  # noqa: S701 - Markdown, not HTML
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
    undefined=jinja2.StrictUndefined,
)
_ENV_HTML = jinja2.Environment(
    loader=jinja2.FileSystemLoader(TEMPLATES),
    autoescape=True,
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
    undefined=jinja2.StrictUndefined,
)


def _cell(value: Any) -> str:
    """A Markdown table cell: device text must not end the cell or the row."""
    return str("" if value is None else value).replace("|", "\\|").replace("\n", " ")


_ENV_MD.filters["cell"] = _cell


# ------------------------------------------------------------------ HTML presentation (ADR-0023)
def _when(value: Any) -> str:
    """`2026-10-02 22:00:52 UTC` from an ISO timestamp (DESIGN.md §6); `—` when absent."""
    if not value:
        return "—"
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if moment.utcoffset() is None:
        return str(value)
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _short(value: Any) -> Markup:
    """A hash as `sha256:3fa2b1c0…` (algorithm kept, 8 digits); the full value in the title."""
    if not value:
        return Markup('<span class="empty">—</span>')
    text = str(value)
    algo, sep, digest = text.partition(":")
    head = f"{algo}:" if sep else ""
    shown = head + (digest if sep else text)[:8] + "…"
    return Markup('<code title="{}">{}</code>').format(text, shown)


def _num(value: Any) -> str:
    """Thousands with a thin space (`1 284`) so EN and DE read the same (DESIGN.md §6)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return "—" if value is None else str(value)
    return f"{value:,}".replace(",", "\u2009")


def _css() -> Markup:
    """The packaged design tokens, components and report layout, inlined: the report is one
    self-contained file that makes no requests (fonts fall back to the system stacks)."""
    parts = [
        (DESIGN / "tokens.css").read_text(encoding="utf-8"),
        (DESIGN / "components.css").read_text(encoding="utf-8"),
        (TEMPLATES / "report.css").read_text(encoding="utf-8"),
    ]
    return Markup("\n".join(parts))  # noqa: S704 - packaged files, never report data


def _mark() -> Markup:
    """The mark, decorative here: the wordmark next to it names the product."""
    svg = (DESIGN / "assets" / "mark.svg").read_text(encoding="utf-8").strip()
    svg = svg.replace('role="img" aria-label="BenchWarden"', 'aria-hidden="true"')
    return Markup(svg)  # noqa: S704 - a packaged file


_ENV_HTML.filters.update(when=_when, short=_short, num=_num, status=status_badge)
_ENV_HTML.globals.update(
    glyph=glyph_svg, badge=badge_html, css=_css, mark=_mark, disclaimer=DISCLAIMER
)
_ENV_MD.globals.update(disclaimer=DISCLAIMER)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def _duration(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds(), 3)


def failure_groups(
    cases: Sequence[CaseRow], steps: Sequence[StepRow], limit: int | None = None
) -> list[dict[str, Any]]:
    """Failing cases grouped by signature, largest group first."""
    by_sig: dict[str, list[CaseRow]] = defaultdict(list)
    for case in cases:
        if case.signature and case.status in ("failed", "error"):
            by_sig[case.signature].append(case)
    groups: list[dict[str, Any]] = []
    for sig, members in by_sig.items():
        first = members[0]
        failure = dict(first.data.get("failure") or {})
        step = _failing_step(first, steps, failure.get("step_id"))
        groups.append(
            {
                "signature": sig,
                "count": len(members),
                "classification": first.classification,
                "cases": [m.name for m in members],
                "first_failing_step": {
                    "id": failure.get("step_id"),
                    "op": step.op if step else None,
                    "error_code": failure.get("code"),
                    "expected": (step.data.get("ref") if step else None),
                    "observed": failure.get("observed"),
                    "message": failure.get("message"),
                },
                "artifacts": list(first.data.get("artifacts", [])),
            }
        )
    groups.sort(key=lambda g: (-g["count"], g["signature"]))
    return groups[:limit] if limit else groups


def _failing_step(case: CaseRow, steps: Sequence[StepRow], step_id: Any) -> StepRow | None:
    mine = [s for s in steps if s.case_idx == case.idx and s.step_id == step_id]
    return mine[-1] if mine else None


def safety_statistics(
    records: Iterable[Mapping[str, Any]], run_id: str, *, plan_approval_id: str | None = None
) -> dict[str, Any]:
    """Counts from the audit records of the run's range. `approvals` counts distinct approvals
    approved or used in the range, plus the run's plan approval."""
    requested = allowed = 0
    denied: Counter[str] = Counter()
    approvals: set[str] = {plan_approval_id} if plan_approval_id else set()
    safe_states: Counter[str] = Counter()
    allowed_seqs: set[int] = set()
    unauthorized = 0
    monitor = 0
    for rec in records:
        kind = rec.get("kind")
        if kind == "decision" and rec.get("run_id") == run_id:
            command = rec.get("command") or {}
            if command.get("op") == "run.start":
                continue
            requested += 1
            decision = rec.get("decision") or {}
            if decision.get("outcome") == "allow":
                allowed += 1
                allowed_seqs.add(int(rec["seq"]))
            else:
                for reason in decision.get("reasons") or []:
                    denied[str(reason.get("code"))] += 1
        elif kind == "result" and rec.get("run_id") == run_id:
            seq = (rec.get("result") or {}).get("decision_seq")
            if seq not in allowed_seqs:
                unauthorized += 1
        elif kind == "approval" and rec.get("event") in ("approved", "used"):
            approvals.add(str(rec.get("approval_id")))
        elif kind == "safe_state" and rec.get("event") == "triggered":
            trigger = str((rec.get("details") or {}).get("trigger"))
            safe_states[trigger] += 1
            monitor += trigger == "monitor_violation"
    return {
        "commands_requested": requested,
        "commands_allowed": allowed,
        "commands_denied": sum(denied.values()),
        "denied_by_code": dict(sorted(denied.items())),
        "approvals": len(approvals),
        "safe_states": dict(sorted(safe_states.items())),
        "limit_violations_reaching_hardware": unauthorized + monitor,
    }


def safety_timeline(records: Iterable[Mapping[str, Any]], run_id: str) -> list[dict[str, Any]]:
    out = []
    for rec in records:
        kind = rec.get("kind")
        details = rec.get("details") or {}
        if kind == "safe_state" and rec.get("event") in ("triggered", "completed", "failed"):
            what = details.get("trigger") or details.get("safety_state")
            out.append({"ts": rec.get("ts"), "event": f"safe_state {rec['event']}", "detail": what})
        elif kind == "decision" and rec.get("run_id") == run_id:
            decision = rec.get("decision") or {}
            if decision.get("outcome") != "allow":
                codes = ",".join(str(r.get("code")) for r in decision.get("reasons") or [])
                cmd = rec.get("command") or {}
                out.append(
                    {
                        "ts": rec.get("ts"),
                        "event": f"denied {cmd.get('op')} {cmd.get('device')}",
                        "detail": codes,
                    }
                )
        elif kind == "run" and rec.get("run_id") == run_id:
            out.append({"ts": rec.get("ts"), "event": f"run {rec.get('event')}", "detail": ""})
    return out


def build_report(
    *,
    run: RunRow,
    plan: PlanRow,
    cases: Sequence[CaseRow],
    steps: Sequence[StepRow],
    artifacts: Sequence[ArtifactRow],
    records: Sequence[Mapping[str, Any]],
    bench: Mapping[str, Any],
    hashes: Mapping[str, Any],
    trace_summaries: Mapping[str, Any] | None = None,
    plan_approval: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The canonical report of one run (JSON-compatible, deterministic for equal inputs)."""
    body = [c for c in cases if c.data.get("phase") is None]
    counts = Counter(c.status for c in body)
    head = records[-1] if records else None
    return {
        "report_version": REPORT_VERSION,
        "run": {
            "run_id": run.id,
            "status": run.status,
            "error_code": run.error_code,
            "unattended": run.unattended,
            "started_by": run.started_by,
            "created_at": _iso(run.created_at),
            "started_at": _iso(run.started_at),
            "finished_at": _iso(run.finished_at),
            "duration_s": _duration(run.started_at, run.finished_at),
            "deadline_at": _iso(run.deadline_at),
            "approval_id": run.approval_id,
        },
        "bench": dict(bench),
        "plan": {
            "name": plan.name,
            "hash": plan.hash,
            "description": plan.expanded.get("description", ""),
        },
        "dut": dict(plan.expanded.get("dut", {})),
        "counts": {
            "cases_total": len(body),
            **{
                k: counts.get(k, 0)
                for k in ("passed", "failed", "flaky", "error", "skipped", "aborted")
            },
        },
        "phases": {
            c.data.get("phase") or c.name: c.status
            for c in cases
            if c.data.get("phase") in ("setup", "teardown")
        },
        "cases": [
            {
                "idx": c.idx,
                "name": c.name,
                "status": c.status,
                "classification": c.classification,
                "attempts": c.attempts,
                "signature": c.signature,
                "duration_s": _duration(c.started_at, c.finished_at),
                "failure": c.data.get("failure"),
                "attempt_failures": list(c.data.get("attempt_failures", [])),
                "artifacts": list(c.data.get("artifacts", [])),
            }
            for c in body
        ],
        "failure_groups": failure_groups(body, steps),
        "artifacts": [
            {"path": a.path, "size": a.size, "sha256": a.sha256, "media_type": a.media_type}
            for a in artifacts
        ],
        "can_traces": dict(trace_summaries or {}),
        "safety": {
            **safety_statistics(records, run.id, plan_approval_id=run.approval_id),
            "plan_approval": dict(plan_approval) if plan_approval else None,
        },
        "timeline": safety_timeline(records, run.id),
        "hashes": dict(hashes),
        "audit": {
            "seq_first": run.audit_seq_first,
            "seq_last": run.audit_seq_last,
            "chain_head": head.get("hash") if head else None,
        },
        "warnings": list(run.counters.get("warnings", [])),
    }


def render_json(report: Mapping[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def render_markdown(report: Mapping[str, Any]) -> str:
    return _ENV_MD.get_template("report.md.j2").render(r=report)


def render_html(report: Mapping[str, Any]) -> str:
    return _ENV_HTML.get_template("report.html.j2").render(r=report)


def summary(report: Mapping[str, Any], *, groups: int = 10) -> dict[str, Any]:
    """The `run_report format=summary` data (MCP_INTERFACE §2.5)."""
    return {
        "run_id": report["run"]["run_id"],
        "status": report["run"]["status"],
        "counts": report["counts"],
        "duration_s": report["run"]["duration_s"],
        "failure_groups": report["failure_groups"][:groups],
        "safety": report["safety"],
        "artifact_count": len(report["artifacts"]),
        "report_paths": [
            f"runs/{report['run']['run_id']}/report.{ext}" for ext in ("json", "md", "html")
        ],
    }
