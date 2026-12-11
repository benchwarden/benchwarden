"""The revision report (spec §7): the latest counting job of a revision plus its findings and
decisions, the "Before you sign" checklist and the signature block. Rendered as HTML (autoescaped,
untrusted text stays text), as JSON with the same content, as CSV (formula injection neutralised)
and as draft tickets. Signatures are read from `signed/<n>/signature.json` (board/signoff.py)."""

from __future__ import annotations

import csv
import io
import json
import re
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from markupsafe import escape

from benchwarden.board import guards, jobs, signoff, wiring
from benchwarden.board.analyse import analyse, failure_brief
from benchwarden.board.bench import parse_describe
from benchwarden.board.fake import FakeModel, snb_plan, snb_test_basis
from benchwarden.board.findings import Finding, derive
from benchwarden.board.models import RequirementResult, Verdict
from benchwarden.board.planyaml import to_plan, to_yaml
from benchwarden.board.report import (
    CONTEXT_FILE,
    HYPOTHESIS_LABEL,
    ReportData,
    ReportError,
    neutralise,
    render_html,
    render_revision_html,
    results_csv,
    revision_report_data,
    revision_report_json,
    save_context,
    ticket_markdown,
)
from benchwarden.board.revisions import Revision, find_revision
from benchwarden.board.run import EXAMPLE_BOARD
from benchwarden.board.signoff import Decision, Signature

from .conftest import snb_describe
from .runsim import nominal, simulate

REV_C_JOB = "job_00000000000c"
REASON = 'Known: the rev C regulator <script>alert("x")</script> draws more.'


def _results(revision: str, **values: float) -> list[RequirementResult]:
    bench = parse_describe(snb_describe())
    basis = snb_test_basis(revision)
    guards.check_testability(basis, bench)
    spec = snb_plan(basis, bench, 0.25)
    report, ev = simulate(spec, nominal() | values)
    results = analyse(basis, spec, report, ev)
    by_id = {h.requirement_id: h for h in FakeModel().hypotheses(failure_brief(results)).hypotheses}
    for r in results:
        r.hypothesis = by_id.get(r.requirement.id)
    return results


def _context(revision: str, results: list[RequirementResult], run_id: str) -> ReportData:
    bench = parse_describe(snb_describe())
    basis = snb_test_basis(revision)
    guards.check_testability(basis, bench)
    spec = snb_plan(basis, bench, 0.25)
    report, _ = simulate(spec, nominal())
    return ReportData(
        generated_at="2026-11-27 10:05:00 UTC",
        model_label="FAKE MODEL",
        fake=True,
        basis=basis,
        documents=[{"name": "revisions/rev-c/docs/requirements.md", "sha256": "a" * 64}],
        bench_name=bench.name,
        bench_file="bench/bench.yaml",
        policy_file="bench/policy.yaml",
        results=results,
        wiring=wiring.checklist(spec, basis, bench),
        plan_name=spec.name,
        plan_yaml=to_yaml(to_plan(spec, board=basis.board, revision=basis.revision)),
        plan_hash="sha256:" + "b" * 64,
        run_id=run_id,
        run_status="completed",
        approval={"id": "apr_12345678", "how": "approved in the console"},
        safety=report["safety"],
        guard={"vmax": "16.5 V", "vsrc": "policy", "result": "passed first time"},
        evidence_source="state.db",
        audit=report["audit"],
        duration_s=42.0,
    )


def write_job(
    board: Path,
    stamp: str,
    job_id: str,
    revision: str,
    results: list[RequirementResult],
    *,
    context: bool = True,
    doc_revision: str | None = None,
) -> Path:
    """A finished job folder the way the console's pipeline leaves it."""
    out = board / "runs" / stamp
    out.mkdir(parents=True)
    record = {
        "id": job_id,
        "board_id": board.name,
        "status": "finished",
        "revision": revision,
        "model": "FAKE MODEL",
        "fake": True,
        "started_at": f"2026-11-27T{stamp[-6:-4]}:{stamp[-4:-2]}:{stamp[-2:]}+00:00",
    }
    (out / "job.json").write_text(json.dumps(record), encoding="utf-8")
    rows = [r.model_dump(mode="json") for r in results]
    (out / "results.json").write_text(json.dumps(rows), encoding="utf-8")
    doc_rev = doc_revision or revision.removeprefix("rev-").upper()
    data = _context(doc_rev, results, f"run_{job_id[-4:]}")
    (out / "test-basis.json").write_text(data.basis.model_dump_json(), encoding="utf-8")
    (out / "plan.yaml").write_text(data.plan_yaml, encoding="utf-8")
    if context:
        save_context(data, out)
    return out


@pytest.fixture
def board(tmp_path: Path) -> Path:
    """SN-B with a rev-b job (idle 36.3 mA, PASS) and a rev-c job (idle 42.8 mA, FAIL)."""
    target = tmp_path / "boards" / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    write_job(target, "20261127-090000", "job_00000000000b", "rev-b", _results("B", i_idle=0.0363))
    write_job(
        target,
        "20261127-100000",
        REV_C_JOB,
        "rev-c",
        _results("C", i_idle=0.0428, i_active=0.0889),
    )
    return target


def _findings(board: Path, label: str) -> list[Finding]:
    by_rev = jobs.finished_jobs(board)
    earlier = jobs.counting_jobs(by_rev.get("rev-b", [])) if label == "rev-c" else []
    return derive(jobs.counting_jobs(by_rev.get(label, [])), list(reversed(earlier)))


def _decision(finding: Finding, reason: str = REASON) -> Decision:
    return Decision(
        finding_id=finding.id,
        verdict=finding.verdict,
        measured=finding.measured,
        decision="accept_known",
        reason=reason,
        by="Ada Lovelace",
        token_id="tok_0000000a",  # noqa: S106 - a token id, not a secret
        at="2026-12-01T09:30:00+00:00",
    )


def _data(
    board: Path,
    label: str = "rev-c",
    *,
    decided: bool = True,
    signatures: list[Signature] | None = None,
) -> ReportData:
    rev = find_revision(board, label)
    found = _findings(board, label)
    fail = next(f for f in found if f.kind == "fail") if label == "rev-c" else None
    decisions = [_decision(fail)] if decided and fail else []
    return revision_report_data(board, rev, found, decisions, signatures or [])


def _section(html: str, section: str) -> str:
    return html.split(f'id="{section}"', 1)[1].split("</section>", 1)[0]


def _rows(html: str) -> dict[str, str]:
    return dict(re.findall(r'data-requirement="([^"]+)" data-verdict="([^"]+)"', html))


# ------------------------------------------------------------------ the brief's tests
def test_html_has_the_requirement_the_decision_and_draft(board: Path) -> None:
    html = render_revision_html(_data(board))
    assert "REQ-PWR-04" in html
    assert "Draft" in _section(html, "h-signoff")
    assert "Findings and decisions" in html
    # the reason is untrusted text: escaped, never markup
    assert "<script>" not in html
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in html
    assert "Accepted by Ada Lovelace on 2026-12-01 because Known: the rev C regulator" in html


def test_json_has_the_same_requirement_rows_and_verdicts_as_the_html(board: Path) -> None:
    data = _data(board)
    html, doc = render_revision_html(data), revision_report_json(data)
    from_json = {r["requirement_id"]: r["verdict"] for r in doc["requirements"]}
    assert _rows(html) == from_json
    assert from_json["REQ-PWR-04"] == "FAIL" and from_json["REQ-CLK-01"] == "NOT TESTED"
    assert len(from_json) == 12
    json.dumps(doc)  # plain data


def test_csv_neutralises_a_formula_in_measured(board: Path) -> None:
    data = _data(board)
    crit = data.results[0].criteria[0]
    data.results[0].criteria[0] = crit.model_copy(update={"measured": "=1+1"})
    rows = list(csv.reader(io.StringIO(results_csv(data))))
    assert rows[0] == [
        "requirement_id",
        "criterion_id",
        "limits",
        "measured",
        "verdict",
        "job_id",
        "audit_seqs",
    ]
    assert rows[1][3] == "'=1+1"
    assert rows[1][5] == REV_C_JOB


def test_ticket_has_the_requirement_quote_and_audit_seq(board: Path) -> None:
    data = _data(board)
    req = next(r for r in data.results if r.requirement.id == "REQ-PWR-04")
    text = ticket_markdown(data, "REQ-PWR-04")
    assert text.startswith("# [SN-B")
    assert req.requirement.source_quote in text
    assert req.audit_seqs and f"#{req.audit_seqs[0]}" in text
    assert REV_C_JOB in text


# ------------------------------------------------------------------ report content
def test_it_comes_from_the_latest_counting_job(board: Path) -> None:
    data = _data(board)
    assert data.revision is not None
    assert data.job_id == REV_C_JOB
    assert data.revision.label == "rev-c"
    assert data.context_stored is True
    assert data.run_id == "run_000c"
    assert data.counts == {"PASS": 10, "FAIL": 1, "NOT TESTED": 1, "total": 12}
    # a later job that tested nothing does not replace it (Ruling 16)
    nothing = _results("C", i_idle=0.0428)
    for r in nothing:
        r.criteria = [c.model_copy(update={"verdict": Verdict.NOT_TESTED}) for c in r.criteria]
        r.verdict = Verdict.NOT_TESTED
    write_job(board, "20261127-120000", "job_0000000000f2", "rev-c", nothing)
    assert _data(board).job_id == REV_C_JOB


def test_no_counting_job_is_a_report_error(tmp_path: Path) -> None:
    target = tmp_path / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    rev = find_revision(target, "rev-c")
    with pytest.raises(ReportError, match="no job"):
        revision_report_data(target, rev, [], [], [])


def test_findings_show_kind_value_limits_evidence_and_decision(board: Path) -> None:
    data = _data(board)
    html = render_revision_html(data)
    doc = revision_report_json(data)
    found = {f["id"]: f for f in doc["findings"]}
    fail = found["REQ-PWR-04a:fail"]
    assert fail["kind"] == "fail" and fail["verdict"] == "FAIL"
    assert fail["job_id"] == REV_C_JOB and fail["audit_seqs"]
    assert fail["decision"]["reason"] == REASON
    assert fail["decision_text"].startswith("Accepted by Ada Lovelace on 2026-12-01 because")
    assert found["REQ-CLK-01a:not_tested"]["decision"] is None
    assert found["REQ-CLK-01a:not_tested"]["decision_text"] == "Open: no decision yet."
    section = html.split('id="h-findings"', 1)[1].split("</section>", 1)[0]
    assert "FAIL" in section and "NOT TESTED" in section
    assert fail["measured"] in section and fail["limits"] in section
    assert f"{REV_C_JOB} · " in section and f"#{fail['audit_seqs'][0]}" in section
    assert "Open: no decision yet." in section


def test_before_you_sign_lists_undecided_fail_and_not_tested(board: Path) -> None:
    undecided = _data(board, decided=False)
    doc = revision_report_json(undecided)
    assert doc["checklist"]["open"] == ["REQ-PWR-04a:fail", "REQ-CLK-01a:not_tested"]
    html = render_revision_html(undecided)
    section = html.split('id="h-before"', 1)[1].split("</section>", 1)[0]
    assert "REQ-PWR-04a" in section and "REQ-CLK-01a" in section

    decided = revision_report_json(_data(board))
    assert decided["checklist"]["open"] == ["REQ-CLK-01a:not_tested"]
    assert decided["checklist"]["counts"] == {
        "fail": 0,
        "near_limit": 1,
        "flaky": 0,
        "not_tested": 1,
    }


def test_a_decision_that_no_longer_applies_leaves_the_finding_open(board: Path) -> None:
    rev = find_revision(board, "rev-c")
    found = _findings(board, "rev-c")
    fail = next(f for f in found if f.kind == "fail")
    stale = replace(_decision(fail), measured="41.0 mA")
    data = revision_report_data(board, rev, found, [stale], [])
    assert "REQ-PWR-04a:fail" in revision_report_json(data)["checklist"]["open"]


def test_hypotheses_keep_the_agent_label_and_fake_model(board: Path) -> None:
    data = _data(board)
    html = render_revision_html(data)
    assert HYPOTHESIS_LABEL == "Agent hypothesis, not verified"
    assert f"{HYPOTHESIS_LABEL} · FAKE MODEL" in html
    assert "FAKE MODEL" in html.split('id="h-summary"', 1)[0]  # the notice in the header
    doc = revision_report_json(data)
    pwr04 = next(r for r in doc["requirements"] if r["requirement_id"] == "REQ-PWR-04")
    assert pwr04["hypothesis"]["label"] == f"{HYPOTHESIS_LABEL} · FAKE MODEL"
    assert pwr04["hypothesis"]["text"]
    fail = next(f for f in doc["findings"] if f["id"] == "REQ-PWR-04a:fail")
    assert fail["hypothesis_label"] == f"{HYPOTHESIS_LABEL} · FAKE MODEL"


def test_device_and_model_text_is_escaped(board: Path) -> None:
    data = _data(board)
    req = data.results[0]
    req.requirement = req.requirement.model_copy(update={"title": "<img src=x onerror=alert(1)>"})
    crit = req.criteria[0]
    req.criteria[0] = crit.model_copy(update={"measured": "<b>3.3 V</b>"})
    html = render_revision_html(data)
    assert "<img src=x" not in html and "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "<b>3.3 V</b>" not in html


def test_counts_and_safety_are_in_both_forms(board: Path) -> None:
    data = _data(board)
    doc = revision_report_json(data)
    assert doc["counts"] == {"PASS": 10, "FAIL": 1, "NOT TESTED": 1, "total": 12}
    assert doc["revision"] == "rev-c" and doc["doc_revision"] == "C"
    assert doc["job_id"] == REV_C_JOB and doc["fake"] is True
    assert doc["safety"]["statement"] == data.safety_statement
    assert str(escape(data.safety_statement)) in render_revision_html(data)


def test_a_job_without_stored_report_data_still_renders(tmp_path: Path) -> None:
    target = tmp_path / "sn-b"
    shutil.copytree(EXAMPLE_BOARD, target, ignore=shutil.ignore_patterns("bench"))
    out = write_job(
        target, "20261127-100000", REV_C_JOB, "rev-c", _results("C", i_idle=0.0428), context=False
    )
    assert not (out / CONTEXT_FILE).exists()
    data = _data(target, decided=False)
    assert data.revision is not None and data.context_stored is False
    assert data.fake is True and data.model_label == "FAKE MODEL"
    html = render_revision_html(data)
    assert "BenchWarden has no readable report data for this job." in html
    assert "before BenchWarden" not in html  # a damaged file is not an old job
    assert "gave no safety statistics" not in html  # no false claim about the run
    assert revision_report_json(data)["safety"]["statement"] is None
    assert "REQ-PWR-04" in html


def test_a_damaged_report_data_file_counts_as_missing(board: Path) -> None:
    (board / "runs" / "20261127-100000" / CONTEXT_FILE).write_text("{", encoding="utf-8")
    data = _data(board)
    assert data.context_stored is False
    render_revision_html(data)


@pytest.mark.parametrize(
    "change",
    [
        {"model_label": 3},
        {"safety": []},
        {"run_id": 5},
        {"duration_s": "42 s"},
        {"documents": [{"name": 1}]},
        {"wiring": "psu1"},
        {"wiring": [3]},
        {"wiring": [{"instrument": "psu1.ch1"}]},
        {"wiring": [{"instrument": "a", "connect_to": "b", "used_by": "REQ-PWR-04"}]},
        {"audit": {"seq_first": 3}},
        {"audit": {"seq_first": 3, "seq_last": "9"}},
        {"audit": {"seq_first": True, "seq_last": 9}},
        {"audit": {"seq_last": 9}},
    ],
)
def test_report_data_in_another_form_counts_as_missing(board: Path, change: dict[str, Any]) -> None:
    path = board / "runs" / "20261127-100000" / CONTEXT_FILE
    path.write_text(json.dumps({**json.loads(path.read_text("utf-8")), **change}), "utf-8")
    assert _data(board).context_stored is False
    render_revision_html(_data(board))  # a tampered file is never a template error
    path.write_text("[]", "utf-8")
    assert _data(board).context_stored is False


@pytest.mark.parametrize("plan", [None, "name: [unclosed", "- a list"])
def test_without_report_data_the_plan_name_comes_from_the_plan(
    board: Path, plan: str | None
) -> None:
    out = board / "runs" / "20261127-100000"
    (out / CONTEXT_FILE).unlink()
    if plan is None:
        (out / "plan.yaml").unlink()
    else:
        (out / "plan.yaml").write_text(plan, "utf-8")
    data = _data(board)
    assert data.plan_name == "—" and data.approval == {"id": None, "how": None}
    render_revision_html(data)


def test_a_job_without_a_test_basis_is_a_report_error(board: Path) -> None:
    (board / "runs" / "20261127-100000" / "test-basis.json").unlink()
    with pytest.raises(ReportError, match="test basis"):
        _data(board)


def test_save_context_keeps_what_the_job_folder_lacks(board: Path) -> None:
    saved = json.loads((board / "runs" / "20261127-100000" / CONTEXT_FILE).read_text("utf-8"))
    assert "results" not in saved and "basis" not in saved
    assert saved["run_id"] == "run_000c" and saved["safety"]
    assert saved["wiring"] and saved["bench_name"] == "sensor-node-bench"


def test_tickets_and_disclaimer_use_the_agent_label(board: Path) -> None:
    """Spec §8: the revision report says "Agent hypothesis, not verified" everywhere."""
    html = render_revision_html(_data(board))
    tickets = _section(html, "h-tickets")
    assert "**Agent hypothesis, not verified · FAKE MODEL**" in tickets
    assert "AI hypothesis" not in html
    disclaimer = html.split('class="disclaimer"', 1)[1].split("</p>", 1)[0]
    assert "The agent hypotheses in this report are not verified" in disclaimer
    assert "not a safety function" in disclaimer  # the product disclaimer stays
    text = ticket_markdown(_data(board), "REQ-PWR-04")
    assert "**Agent hypothesis, not verified · FAKE MODEL**" in text and "AI hypothesis" not in text


def test_the_checklist_has_its_css(board: Path) -> None:
    html = render_revision_html(_data(board))
    style = html.split("<style>", 1)[1].split("</style>", 1)[0]
    assert re.search(r"\.checklist \{[^}]*padding-left", style)
    assert re.search(r"\.checklist li \{", style)
    assert 'class="checklist"' in _section(html, "h-before")


def test_the_per_job_report_is_unchanged_by_the_revision_part(board: Path) -> None:
    data = _data(board)
    html = render_html(replace(data, revision=None))
    assert "Findings and decisions" not in html and "Before you sign" not in html
    assert "AI hypothesis · FAKE MODEL · not verified" in html


# ------------------------------------------------------------------ CSV
@pytest.mark.parametrize("start", ["=", "+", "-", "@", "\t", "\r"])
def test_every_formula_start_is_neutralised(start: str) -> None:
    assert neutralise(f"{start}cmd") == f"'{start}cmd"


def test_plain_cells_are_left_alone() -> None:
    assert neutralise("3.31 V") == "3.31 V"
    assert neutralise("") == ""


def test_csv_neutralises_every_cell_and_joins_audit_seqs(board: Path) -> None:
    data = _data(board)
    req = data.results[1]
    req.requirement = req.requirement.model_copy(update={"id": "@SUM(A1)"})
    crit = req.criteria[0]
    req.criteria[0] = crit.model_copy(
        update={
            "criterion": crit.criterion.model_copy(update={"id": "+X"}),
            "limits": "-1 V",
            "measured": 'a "quoted", value\nnext',
        }
    )
    rows = list(csv.reader(io.StringIO(results_csv(data))))
    row = next(r for r in rows if r[1] == "'+X")
    assert row[0] == "'@SUM(A1)" and row[2] == "'-1 V"
    assert row[3] == 'a "quoted", value\nnext'  # the csv module quotes it
    assert row[4] in ("PASS", "FAIL", "NOT TESTED")
    multi = [r for r in rows[1:] if " " in r[6]]
    assert all(re.fullmatch(r"\d+( \d+)*", r[6]) for r in multi)
    total = sum(len(r.criteria) for r in data.results)
    assert len(rows) == total + 1


def test_csv_audit_seqs_are_space_separated() -> None:
    from benchwarden.board.report import _audit_cell

    assert _audit_cell([12, 13, 12]) == "12 13"
    assert _audit_cell([]) == ""


# ------------------------------------------------------------------ tickets
def test_ticket_for_an_unknown_requirement_is_a_report_error(board: Path) -> None:
    with pytest.raises(ReportError, match="REQ-NOPE"):
        ticket_markdown(_data(board), "REQ-NOPE")


def test_ticket_for_a_passed_requirement_still_drafts(board: Path) -> None:
    text = ticket_markdown(_data(board), "REQ-PWR-02")
    assert "REQ-PWR-02" in text and "**Expected / actual**" in text


# ------------------------------------------------------------------ signatures
def _signed(rev: Revision, n: int, entries: list[dict[str, Any]], job_id: str = REV_C_JOB) -> Path:
    folder = rev.docs_dir.parent / "signed" / str(n)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / signoff.SIGNATURE_FILE
    path.write_text(json.dumps({"job_id": job_id, "signatures": entries}), encoding="utf-8")
    return path


VALIDATED = {
    "role": "validated",
    "by": "Ada Lovelace",
    "token_id": "tok_0000000a",
    "at": "2026-12-01T10:00:00+00:00",
    "sha256": "1" * 64,
}
RELEASED = {
    "role": "released",
    "by": "Grace Hopper",
    "token_id": "tok_0000000b",
    "at": "2026-12-02T08:15:00+00:00",
    "sha256": "1" * 64,
}


def test_no_signed_folder_means_no_signatures(board: Path) -> None:
    assert signoff.load_signatures(find_revision(board, "rev-c")) == []


def test_signatures_are_read_from_the_signed_folders(board: Path) -> None:
    rev = find_revision(board, "rev-c")
    _signed(rev, 1, [VALIDATED, RELEASED], job_id="job_000000000001")
    _signed(rev, 2, [VALIDATED])
    (rev.docs_dir.parent / "signed" / "3").mkdir()  # interrupted: no signature.json yet
    (rev.docs_dir.parent / "signed" / ".tmp-4").mkdir()  # not a number: ignored
    got = signoff.load_signatures(rev)
    assert [(s.number, s.role, s.by, s.job_id) for s in got] == [
        (1, "validated", "Ada Lovelace", "job_000000000001"),
        (1, "released", "Grace Hopper", "job_000000000001"),
        (2, "validated", "Ada Lovelace", REV_C_JOB),
    ]
    assert got[0] == Signature(
        role="validated",
        by="Ada Lovelace",
        token_id="tok_0000000a",  # noqa: S106 - a token id, not a secret
        at="2026-12-01T10:00:00+00:00",
        sha256="1" * 64,
        number=1,
        job_id="job_000000000001",
    )


@pytest.mark.parametrize(
    "content",
    [
        "{",
        "[]",
        '{"job_id": "job_000000000001"}',
        json.dumps({"job_id": 3, "signatures": [VALIDATED]}),
        json.dumps({"job_id": REV_C_JOB, "signatures": [{**VALIDATED, "role": "approved"}]}),
        json.dumps({"job_id": REV_C_JOB, "signatures": [{**VALIDATED, "by": ""}]}),
        json.dumps({"job_id": REV_C_JOB, "signatures": [{**VALIDATED, "sha256": "xyz"}]}),
        json.dumps({"job_id": REV_C_JOB, "signatures": ["validated"]}),
    ],
)
def test_a_damaged_signature_file_is_an_error(board: Path, content: str) -> None:
    rev = find_revision(board, "rev-c")
    path = _signed(rev, 1, [])
    path.write_text(content, encoding="utf-8")
    with pytest.raises(signoff.SignatureError, match=r"signature\.json"):
        signoff.load_signatures(rev)
    assert issubclass(signoff.SignatureError, signoff.DecisionError)


def test_the_signature_block_shows_who_signed_and_when(board: Path) -> None:
    rev = find_revision(board, "rev-c")
    _signed(rev, 1, [VALIDATED, RELEASED])
    data = _data(board, signatures=signoff.load_signatures(rev))
    html = render_revision_html(data)
    block = html.split('id="h-signoff"', 1)[1].split("</section>", 1)[0]
    assert "Validated by Ada Lovelace on 2026-12-01" in block
    assert "Released by Grace Hopper on 2026-12-02" in block
    assert "Draft" not in block
    assert "tamper-evident" in block
    doc = revision_report_json(data)
    assert doc["sign_off"]["status"] == "released"
    assert doc["sign_off"]["lines"] == [
        "Validated by Ada Lovelace on 2026-12-01",
        "Released by Grace Hopper on 2026-12-02",
    ]


def test_validated_only_is_not_released(board: Path) -> None:
    rev = find_revision(board, "rev-c")
    _signed(rev, 1, [VALIDATED])
    doc = revision_report_json(_data(board, signatures=signoff.load_signatures(rev)))
    assert doc["sign_off"]["status"] == "validated"


def test_signatures_of_an_earlier_job_leave_a_new_draft(board: Path) -> None:
    rev = find_revision(board, "rev-c")
    _signed(rev, 1, [VALIDATED, RELEASED], job_id="job_000000000001")
    data = _data(board, signatures=signoff.load_signatures(rev))
    block = render_revision_html(data).split('id="h-signoff"', 1)[1].split("</section>", 1)[0]
    assert "Draft" in block and "Validated by" not in block
    assert "signed/1/" in block  # the earlier job's signed copy stays as it was
    assert revision_report_json(data)["sign_off"] == {
        "status": "draft",
        "lines": [],
        "signatures": [],
        "copy": None,
        "copy_intact": None,
        "released_at": None,
        "other_copies": [1],
    }


def test_unsigned_json_is_a_draft(board: Path) -> None:
    doc = revision_report_json(_data(board))
    assert doc["sign_off"]["status"] == "draft"
    assert doc["sign_off"]["signatures"] == []


def test_copy_rules(board: Path) -> None:
    rev = find_revision(board, "rev-c")
    _signed(rev, 1, [VALIDATED])
    for signatures in ([], signoff.load_signatures(rev)):
        data = _data(board, decided=False, signatures=signatures)
        html = render_revision_html(data)
        for section in ("h-findings", "h-before", "h-signoff"):
            text = html.split(f'id="{section}"', 1)[1].split("</section>", 1)[0]
            text = text.replace(">\u2014<", "><")  # a measured value that is not there: data
            for word in ("safety function", "certified", "\u2014", "electronic signature", "!"):
                assert word not in text, (section, word)
