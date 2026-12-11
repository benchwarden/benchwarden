"""Step 6: the validation report, as one self-contained HTML file and as Markdown.

The HTML inlines BenchWarden's design tokens, components and shared report layout, is light only,
prints on A4, and shows every verdict as glyph + word + colour (DESIGN.md §5). Values are mono
with units. Model-written text is labelled "AI hypothesis"; the verdicts are deterministic.

The revision report (spec §7) is the report of a revision's latest counting job (board/jobs.py)
rendered on request, plus "Findings and decisions", a "Before you sign" checklist and the
sign-off block. It extends the per-job template, so both share one layout, and it comes as
HTML, as JSON with the same content (for the console, whose CSP can't embed the HTML) and as
CSV. The copy a *validated* sign-off freezes (`frozen=True`) shows that signature without its
own hash, which is in signature.json and the audit log. The pipeline also keeps what a job
folder otherwise lacks (bench, wiring, plan approval, safety statistics) in `report-data.json`
(`save_context`), so the revision report of a stored job is complete. A job without a readable
file says so and makes no safety claim. Every text from the board documents, the device, the
model or a user (decision reasons) is escaped.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jinja2
import yaml
from markupsafe import Markup

from benchwarden.board import jobs
from benchwarden.board.analyse import condition_text, fmt_limit
from benchwarden.board.documents import Document
from benchwarden.board.findings import Finding
from benchwarden.board.models import CriterionResult, RequirementResult, TestBasis, Verdict
from benchwarden.board.revisions import Revision
from benchwarden.board.signoff import (
    BLOCKING_KINDS,
    Decision,
    Signature,
    copy_intact,
    draft_signatures,
    with_decisions,
)
from benchwarden.board.wiring import WiringItem
from benchwarden.disclaimer import DISCLAIMER

_PKG = Path(__file__).resolve().parents[1]
DESIGN = _PKG / "design"  # tokens.css, components.css, assets/mark.svg (ADR-0023)
CORE_REPORT_CSS = _PKG / "core" / "reports" / "templates" / "report.css"  # the run report's layout
TEMPLATES = Path(__file__).parent / "templates"

GLYPHS = {
    "allow": '<path d="M3.5 8.5l3 3 6-7"/>',
    "fail": '<path d="M4.5 4.5l7 7M11.5 4.5l-7 7"/>',
    "deny": '<circle cx="8" cy="8" r="5.5"/><path d="M4.2 11.8l7.6-7.6"/>',
    "pending": '<circle cx="8" cy="8" r="5.5"/><path d="M8 5v3.2l2 1.3"/>',
    "warn": '<path d="M8 2.5l6 10.5H2z"/><path d="M8 6.5v3"/><path d="M8 11.3v.2"/>',
    "unknown": '<circle cx="8" cy="8" r="5.5" stroke-dasharray="2 2"/>'
    '<path d="M6.6 6.4a1.5 1.5 0 1 1 2.1 1.4c-.5.2-.7.6-.7 1.1"/><path d="M8 10.9v.2"/>',
}
VERDICT_BADGE = {
    "PASS": ("allow", "allow"),
    "FAIL": ("deny", "fail"),
    "NOT TESTED": ("unknown", "unknown"),
}
MD_GLYPH = {"PASS": "✓", "FAIL": "✕", "NOT TESTED": "?"}
KIND_BADGE = {  # finding kind: badge style, glyph, word
    "fail": ("deny", "fail", "FAIL"),
    "near_limit": ("warn", "warn", "NEAR LIMIT"),
    "flaky": ("warn", "warn", "FLAKY"),
    "not_tested": ("unknown", "unknown", "NOT TESTED"),
}
BLOCKING = BLOCKING_KINDS  # kinds that need a decision before a sign-off
HYPOTHESIS_LABEL = "Agent hypothesis, not verified"
CONTEXT_FILE = "report-data.json"
CSV_COLUMNS = (
    "requirement_id",
    "criterion_id",
    "limits",
    "measured",
    "verdict",
    "job_id",
    "audit_seqs",
)
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


class ReportError(Exception):
    """The report can't be built: no counting job, no test basis, no such requirement."""


@dataclass
class Ticket:
    requirement_id: str
    title: str
    body: str


@dataclass
class RevisionPart:
    """What the revision report adds to a job's report data."""

    label: str
    job_started_at: str
    findings: list[Finding]  # each with the decision that applies to it, or None
    signatures: list[Signature]  # the ones that sign this job's report: [] is a draft
    frozen: bool = False  # the copy a validated sign-off writes to signed/<n>/
    other_copies: list[int] = field(default_factory=list)  # signed copies of other jobs
    # the signed copy still has its recorded hashes (signoff.copy_intact); None: not signed or
    # the frozen copy itself
    copy_intact: bool | None = None

    @property
    def open_blocking(self) -> list[Finding]:
        """The fail and not-tested findings without a decision: the "Before you sign" list."""
        return [f for f in self.findings if f.kind in BLOCKING and f.decision is None]

    @property
    def open_counts(self) -> dict[str, int]:
        """Findings without a decision, per kind."""
        return {
            k: sum(f.kind == k and f.decision is None for f in self.findings) for k in KIND_BADGE
        }

    @property
    def status(self) -> str:
        roles = {s.role for s in self.signatures}
        return "released" if "released" in roles else "validated" if roles else "draft"

    @property
    def sign_lines(self) -> list[str]:
        return [sign_line(s) for s in self.signatures]

    @property
    def copy(self) -> int | None:
        """The n of signed/<n>/ once signed, else None."""
        return self.signatures[0].number if self.signatures else None

    @property
    def released_at(self) -> str | None:
        """When the report was released (UTC ISO 8601), else None."""
        return next((s.at for s in self.signatures if s.role == "released"), None)


@dataclass
class ReportData:
    generated_at: str
    model_label: str
    fake: bool
    basis: TestBasis
    documents: list[dict[str, str]]
    bench_name: str
    bench_file: str
    policy_file: str
    results: list[RequirementResult]
    wiring: list[WiringItem]
    plan_name: str
    plan_yaml: str
    plan_hash: str | None
    run_id: str | None
    run_status: str | None
    approval: dict[str, Any]
    safety: dict[str, Any]
    guard: dict[str, Any]
    evidence_source: str
    audit: dict[str, Any] = field(default_factory=dict)
    duration_s: float | None = None
    usage: dict[str, int] = field(default_factory=dict)
    job_id: str | None = None  # the console's job, when the data was read from its folder
    # False: read from a job folder without report-data.json (bench, wiring, plan approval and
    # safety statistics are unknown, not absent)
    context_stored: bool = True
    revision: RevisionPart | None = None  # set for the revision report only

    @property
    def counts(self) -> dict[str, int]:
        out = {v.value: 0 for v in Verdict}
        for r in self.results:
            out[r.verdict.value] += 1
        out["total"] = len(self.results)
        return out

    @property
    def failures(self) -> list[RequirementResult]:
        return [r for r in self.results if r.verdict is Verdict.FAIL]

    @property
    def untested(self) -> list[RequirementResult]:
        return [r for r in self.results if r.verdict is Verdict.NOT_TESTED]

    @property
    def safety_statement(self) -> str:
        violations = self.safety.get("limit_violations_reaching_hardware")
        requested = self.safety.get("commands_requested")
        denied = self.safety.get("commands_denied")
        if violations is None:
            return (
                "BenchWarden's run report gave no safety statistics for this run, so this report "
                "makes no claim about limit violations."
            )
        head = (
            f"All {requested} bench commands of this run went through BenchWarden's policy "
            f"engine; {denied} were denied."
        )
        if violations == 0:
            return head + " 0 limit violations reached hardware (from BenchWarden's run_report)."
        return head + f" {violations} limit violations reached hardware: inspect the audit log."

    @property
    def tickets(self) -> list[Ticket]:
        label = hypothesis_label(self) if self.revision is not None else None
        return [ticket(self, r, label=label) for r in self.failures]


# ------------------------------------------------------------------ helpers
def glyph(name: str) -> Markup:
    return Markup(  # noqa: S704 - constant SVG
        '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">'
        f"{GLYPHS[name]}</svg>"
    )


def verdict_badge(verdict: Any, small: bool = True) -> Markup:
    word = verdict.value if isinstance(verdict, Verdict) else str(verdict)
    style, g = VERDICT_BADGE.get(word, ("unknown", "unknown"))
    cls = f"bw-badge bw-badge--{style}" + (" bw-badge--sm" if small else "")
    return Markup('<span class="{}">{}{}</span>').format(cls, glyph(g), word)


def css() -> Markup:
    parts = [
        (DESIGN / "tokens.css").read_text(encoding="utf-8"),
        (DESIGN / "components.css").read_text(encoding="utf-8"),
        CORE_REPORT_CSS.read_text(encoding="utf-8"),
        (TEMPLATES / "report.css").read_text(encoding="utf-8"),
    ]
    return Markup("\n".join(parts))  # noqa: S704 - packaged files, never report data


def mark() -> Markup:
    svg = (DESIGN / "assets" / "mark.svg").read_text(encoding="utf-8").strip()
    return Markup(svg.replace('role="img" aria-label="BenchWarden"', 'aria-hidden="true"'))  # noqa: S704


def evidence_text(r: RequirementResult, run_id: str | None) -> str:
    if not r.evidence_steps:
        return "—"
    seqs = ", ".join(f"#{s}" for s in r.audit_seqs) if r.audit_seqs else "—"
    return f"{run_id or '—'} · {', '.join(r.evidence_steps)} · audit {seqs}"


def ticket(data: ReportData, r: RequirementResult, *, label: str | None = None) -> Ticket:
    """The draft ticket of a requirement. `label` names the hypothesis (the revision report
    and the ticket download use spec §8's label); None keeps the per-job report's wording."""
    board = f"{data.basis.board} rev {data.basis.revision}"
    bad = next((c for c in r.criteria if c.verdict is Verdict.FAIL), None)
    what = (
        f"{bad.criterion.point} {bad.measured} (limit {bad.limits})" if bad else r.requirement.title
    )
    title = f"[{board}] {r.requirement.id}: {what}"
    lines = [
        f"**Requirement** {r.requirement.id} ({r.requirement.source_doc}): "
        f"“{r.requirement.source_quote}”",
        "",
        "**Steps to reproduce**",
    ]
    for c in r.criteria:
        lines.append(
            f"- {c.criterion.id}: {c.criterion.description} ({condition_text(c.criterion)})"
        )
    lines += ["", "**Expected / actual**"]
    for c in r.criteria:
        lines.append(
            f"- {c.criterion.id}: expected {c.limits}; measured {c.measured} ({c.verdict.value})"
        )
    lines += [
        "",
        f"**Evidence** run {data.run_id or '—'}, steps {', '.join(r.evidence_steps) or '—'}, audit "
        f"{', '.join('#' + str(s) for s in r.audit_seqs) or '—'} (BenchWarden audit log).",
    ]
    if r.hypothesis:
        head = f"**{label}**" if label else f"**AI hypothesis ({data.model_label}, not verified)**"
        lines += [
            "",
            f"{head} {r.hypothesis.text}",
            "",
            f"**Suggested next check** {r.hypothesis.next_check}",
        ]
    return Ticket(r.requirement.id, title, "\n".join(lines))


def _env(autoescape: bool) -> jinja2.Environment:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES),
        autoescape=autoescape,  # noqa: S701 - False only for the Markdown report
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=jinja2.StrictUndefined,
    )
    env.globals.update(
        disclaimer=DISCLAIMER,
        glyph=glyph,
        verdict_badge=verdict_badge,
        css=css,
        mark=mark,
        evidence=evidence_text,
        condition=condition_text,
        fmt_limit=fmt_limit,
        md_glyph=MD_GLYPH,
        kind_badge=kind_badge,
        decision_text=decision_text,
        finding_evidence=finding_evidence,
        hypothesis_label=hypothesis_label,
    )
    env.filters["events"] = lambda v: (
        ", ".join(f"{k} × {n}" for k, n in v.items()) if isinstance(v, dict) and v else "none"
    )
    env.filters["cell"] = lambda v: (
        str("" if v is None else v).replace("|", "\\|").replace("\n", " ")
    )
    return env


def render_html(data: ReportData) -> str:
    return _env(True).get_template("report.html.j2").render(d=data)


def render_markdown(data: ReportData) -> str:
    return _env(False).get_template("report.md.j2").render(d=data)


def write(data: ReportData, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    html, md = out_dir / "report.html", out_dir / "report.md"
    html.write_text(render_html(data), encoding="utf-8")
    md.write_text(render_markdown(data), encoding="utf-8")
    return html, md


# ------------------------------------------------------------------ stored job data
_CONTEXT_TEXT = (
    "generated_at",
    "model_label",
    "bench_name",
    "bench_file",
    "policy_file",
    "plan_name",
    "evidence_source",
)
_CONTEXT_DICT = ("approval", "safety", "guard", "audit", "usage")


def save_context(
    data: ReportData, out_dir: Path, *, docs: Sequence[Document] | None = None
) -> Path:
    """Keep what the job folder otherwise lacks, so the report can be rendered again later:
    everything but the test basis, the results and the plan YAML (test-basis.json,
    results.json and plan.yaml hold those). With `docs` (the documents the job read), each
    document entry also keeps its kind and its length in characters, which a stored job's
    state shows (services/boards.py); the report reads only the name and the hash."""
    keep = asdict(data)
    for name in ("basis", "results", "plan_yaml", "job_id", "context_stored", "revision"):
        keep.pop(name)
    if docs is not None:
        keep["documents"] = [
            {"name": d.name, "sha256": d.sha256, "kind": d.kind, "chars": len(d.text)} for d in docs
        ]
    path = out_dir / CONTEXT_FILE
    path.write_text(json.dumps(keep, indent=2, default=str), encoding="utf-8")
    return path


def _wiring(raw: object) -> list[WiringItem]:
    if not isinstance(raw, list):
        raise ValueError("wiring")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("wiring")
        used = item.get("used_by", [])
        if not isinstance(used, list):
            raise ValueError("wiring")
        out.append(
            WiringItem(
                str(item["instrument"]),
                str(item["connect_to"]),
                str(item.get("note", "")),
                [str(u) for u in used],
            )
        )
    return out


def _context(out_dir: Path) -> dict[str, Any] | None:
    """The job's report-data.json as ReportData fields; None when it is missing or not in the
    expected form (the report then says so)."""
    try:
        raw = json.loads((out_dir / CONTEXT_FILE).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        out: dict[str, Any] = {}
        for name in _CONTEXT_TEXT:
            if not isinstance(raw.get(name), str):
                return None
            out[name] = raw[name]
        for name in _CONTEXT_DICT:
            if not isinstance(raw.get(name, {}), dict):
                return None
            out[name] = dict(raw.get(name) or {})
        seqs = [out["audit"].get(k) for k in ("seq_first", "seq_last")]
        if seqs != [None, None] and not all(type(v) is int for v in seqs):
            return None  # the template shows both or neither
        for name in ("plan_hash", "run_id", "run_status"):
            value = raw.get(name)
            if value is not None and not isinstance(value, str):
                return None
            out[name] = value
        duration = raw.get("duration_s")
        if duration is not None and not isinstance(duration, int | float):
            return None
        documents = raw.get("documents", [])
        if not isinstance(documents, list) or not all(
            isinstance(d, dict)
            and isinstance(d.get("name"), str)
            and isinstance(d.get("sha256"), str)
            for d in documents
        ):
            return None
        out.update(
            fake=bool(raw.get("fake")),
            duration_s=duration,
            documents=[{"name": d["name"], "sha256": d["sha256"]} for d in documents],
            wiring=_wiring(raw.get("wiring", [])),
        )
        return out
    except (OSError, ValueError, KeyError):
        return None


def _plan_name(plan_yaml: str) -> str:
    try:
        plan = yaml.safe_load(plan_yaml)
    except yaml.YAMLError:
        return "—"
    name = plan.get("name") if isinstance(plan, dict) else None
    return name if isinstance(name, str) else "—"


def job_report_data(record: jobs.JobRecord, results: list[RequirementResult]) -> ReportData:
    """The report data of a stored console job: its results, its test basis, its plan and its
    report-data.json; without that file, what job.json says (the model) and empty context.
    Raises ReportError when the job folder has no readable test basis."""
    meta, out_dir = record
    try:
        basis = TestBasis.model_validate_json(
            (out_dir / "test-basis.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        raise ReportError(f"The job {meta.get('id')} has no readable test basis.") from None
    try:
        plan_yaml = (out_dir / "plan.yaml").read_text(encoding="utf-8")
    except OSError:
        plan_yaml = ""
    context = _context(out_dir)
    stored = context is not None
    if context is None:
        model = meta.get("model")
        context = {
            "generated_at": "",
            "model_label": model if isinstance(model, str) else "unknown model",
            "fake": meta.get("fake") is True,
            "documents": [],
            "bench_name": "—",
            "bench_file": "",
            "policy_file": "",
            "wiring": [],
            "plan_name": _plan_name(plan_yaml),
            "plan_hash": None,
            "run_id": None,
            "run_status": None,
            "approval": {},
            "safety": {},
            "guard": {},
            "evidence_source": "",
            "audit": {},
            "duration_s": None,
            "usage": {},
        }
    context["approval"] = {"id": None, "how": None, **context["approval"]}
    return ReportData(
        basis=basis,
        results=results,
        plan_yaml=plan_yaml,
        job_id=str(meta["id"]),
        context_stored=stored,
        **context,
    )


def revision_report_data(
    board_dir: Path,
    rev: Revision,
    findings: list[Finding],
    decisions: list[Decision],
    signatures: list[Signature],
    *,
    now: datetime | None = None,
    frozen: bool = False,
) -> ReportData:
    """The report of revision `rev`: its latest counting job (board/jobs.py) with the findings,
    each with the decision that applies to it, and the signatures of its current draft
    (signoff.draft_signatures: those of the latest signed copy made on this job; a later job
    starts a new draft). `now` is the generation time; `frozen` renders the copy a validated
    sign-off keeps. Raises ReportError when the revision has no counting job or its folder has
    no test basis."""
    latest = jobs.latest_counting(jobs.finished_jobs(board_dir).get(rev.label, []))
    if latest is None:
        raise ReportError(f"Revision {rev.label} has no job that tested anything.")
    job, record = latest
    data = job_report_data(record, job.results)
    mine = draft_signatures(signatures, job.job_id)
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    data.generated_at = stamp.strftime("%Y-%m-%d %H:%M:%S UTC")
    data.revision = RevisionPart(
        label=rev.label,
        job_started_at=job.started_at,
        findings=with_decisions(findings, decisions),
        signatures=mine,
        frozen=frozen,
        copy_intact=None if frozen else copy_intact(rev, mine),
        other_copies=sorted({s.number for s in signatures} - {s.number for s in mine}),
    )
    return data


def _part(data: ReportData) -> RevisionPart:
    if data.revision is None:
        raise ReportError("This is not a revision report.")
    return data.revision


# ------------------------------------------------------------------ revision report text
def kind_badge(kind: str) -> Markup:
    style, g, word = KIND_BADGE.get(kind, ("unknown", "unknown", kind.upper()))
    return Markup('<span class="bw-badge bw-badge--{} bw-badge--sm">{}{}</span>').format(
        style, glyph(g), word
    )


def decision_text(f: Finding) -> str:
    d = f.decision
    if d is None:
        return "Open: no decision yet."
    return f"Accepted by {d.by or d.token_id} on {d.at[:10]} because {d.reason}"


def sign_line(s: Signature) -> str:
    return f"{s.role.capitalize()} by {s.by} on {s.at[:10]}"


def finding_evidence(f: Finding) -> str:
    parts = [f.job_id]
    if f.evidence_steps:
        parts.append("steps " + ", ".join(f.evidence_steps))
    if f.audit_seqs:
        parts.append("audit " + ", ".join(f"#{s}" for s in f.audit_seqs))
    return " · ".join(parts)


def hypothesis_label(data: ReportData) -> str:
    """The label of the validator's hypotheses: never verified, and FAKE MODEL (the model
    label of the canned model) where canned text was used."""
    return f"{HYPOTHESIS_LABEL} · {data.model_label}"


def render_revision_html(data: ReportData) -> str:
    _part(data)
    return _env(True).get_template("revision_report.html.j2").render(d=data)


def _audit_seqs(c: CriterionResult) -> list[int]:
    # a min and a max check of one measurement share its audit seq: listed once
    return list(dict.fromkeys(ch.audit_seq for ch in c.checks if ch.audit_seq is not None))


def revision_report_json(data: ReportData) -> dict[str, Any]:
    """The revision report as plain data, with the content of the HTML: the counts, the
    requirement rows and verdicts, the findings with their decisions, the checklist, the
    sign-off block and the safety statement."""
    part = _part(data)
    label = hypothesis_label(data)
    requirements = [
        {
            "requirement_id": r.requirement.id,
            "title": r.requirement.title,
            "verdict": r.verdict.value,
            "reason": r.reason,
            "source_doc": r.requirement.source_doc,
            "quote": r.requirement.source_quote,
            "evidence_steps": list(r.evidence_steps),
            "audit_seqs": list(r.audit_seqs),
            "criteria": [
                {
                    "criterion_id": c.criterion.id,
                    "description": c.criterion.description,
                    "limits": c.limits,
                    "measured": c.measured,
                    "verdict": c.verdict.value,
                    "reason": c.reason,
                    "audit_seqs": _audit_seqs(c),
                }
                for c in r.criteria
            ],
            "hypothesis": (
                {"label": label, "text": r.hypothesis.text, "next_check": r.hypothesis.next_check}
                if r.hypothesis
                else None
            ),
        }
        for r in data.results
    ]
    findings = [
        {
            **asdict(f),
            "kind_label": KIND_BADGE[f.kind][2],
            "evidence": finding_evidence(f),
            "decision_text": decision_text(f),
            "hypothesis_label": label if f.hypothesis else None,
        }
        for f in part.findings
    ]
    safety = {
        k: data.safety.get(k)
        for k in (
            "limit_violations_reaching_hardware",
            "commands_requested",
            "commands_allowed",
            "commands_denied",
        )
    }
    return {
        "board": data.basis.board,
        "revision": part.label,
        "doc_revision": data.basis.revision,
        "job_id": data.job_id,
        "job_started_at": part.job_started_at,
        "generated_at": data.generated_at,
        "model": data.model_label,
        "fake": data.fake,
        "run_id": data.run_id,
        "run_status": data.run_status,
        "context_stored": data.context_stored,
        "documents": [dict(d) for d in data.documents],
        "counts": data.counts,
        "requirements": requirements,
        "findings": findings,
        "checklist": {
            "open": [f.id for f in part.open_blocking],
            "counts": part.open_counts,
        },
        "sign_off": {
            "status": part.status,
            "lines": part.sign_lines,
            "signatures": [asdict(s) for s in part.signatures],
            "copy": part.copy,
            "copy_intact": part.copy_intact,
            "released_at": part.released_at,
            "other_copies": list(part.other_copies),
        },
        "safety": {
            "statement": data.safety_statement if data.context_stored else None,
            **safety,
        },
        "hypothesis_label": HYPOTHESIS_LABEL,
    }


# ------------------------------------------------------------------ CSV and tickets
def neutralise(cell: str) -> str:
    """A cell a spreadsheet won't run as a formula: one that starts with = + - @, a tab or a
    CR gets a leading apostrophe."""
    return "'" + cell if cell.startswith(FORMULA_START) else cell


def _audit_cell(seqs: Iterable[int]) -> str:
    return " ".join(str(s) for s in dict.fromkeys(seqs))


def results_csv(data: ReportData) -> str:
    """One row per criterion: requirement_id, criterion_id, limits, measured, verdict, job_id,
    audit_seqs (space-separated). Every cell is neutralised against formula injection."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for r in data.results:
        for c in r.criteria:
            row = (
                r.requirement.id,
                c.criterion.id,
                c.limits,
                c.measured,
                c.verdict.value,
                data.job_id or "",
                _audit_cell(_audit_seqs(c)),
            )
            writer.writerow([neutralise(cell) for cell in row])
    return out.getvalue()


def ticket_markdown(data: ReportData, requirement_id: str) -> str:
    """The draft ticket of one requirement (`ticket`) as a Markdown file. Raises ReportError
    when the results have no such requirement."""
    found = next((r for r in data.results if r.requirement.id == requirement_id), None)
    if found is None:
        raise ReportError(f"The job has no requirement {requirement_id!r}.")
    t = ticket(data, found, label=hypothesis_label(data))
    where = f"job {data.job_id}" if data.job_id else "a board validation"
    return (
        f"# {t.title}\n\n{t.body}\n\n"
        f"Draft ticket from BenchWarden, {where}. Check it before you file it.\n"
    )


__all__ = [
    "CONTEXT_FILE",
    "CSV_COLUMNS",
    "HYPOTHESIS_LABEL",
    "ReportData",
    "ReportError",
    "RevisionPart",
    "Ticket",
    "job_report_data",
    "neutralise",
    "render_html",
    "render_markdown",
    "render_revision_html",
    "results_csv",
    "revision_report_data",
    "revision_report_json",
    "save_context",
    "ticket",
    "ticket_markdown",
    "write",
]
