"""Report rendering: golden files (times normalised, inlined CSS left out of the HTML golden),
plus the properties the design system asks for. Regenerate with UPDATE_GOLDEN=1."""

from __future__ import annotations

import os
import re
from pathlib import Path

from benchwarden.board import wiring
from benchwarden.board.analyse import analyse, failure_brief
from benchwarden.board.bench import BenchInfo
from benchwarden.board.fake import FakeModel
from benchwarden.board.models import PlanSpec, TestBasis
from benchwarden.board.planyaml import to_plan, to_yaml
from benchwarden.board.report import ReportData, render_html, render_markdown

from .runsim import nominal, simulate

GOLDEN = Path(__file__).parent / "golden"


def make_data(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> ReportData:
    report, ev = simulate(spec, nominal() | {"v3v3": 3.17, "v5v0_9v": 0.012})
    results = analyse(basis, spec, report, ev)
    hyps = FakeModel().hypotheses(failure_brief(results))
    by_id = {h.requirement_id: h for h in hyps.hypotheses}
    for r in results:
        r.hypothesis = by_id.get(r.requirement.id)
    return ReportData(
        generated_at="2026-11-09 08:00:00 UTC",
        model_label="FAKE MODEL",
        fake=True,
        basis=basis,
        documents=[{"name": "docs/requirements.md", "sha256": "a" * 64}],
        bench_name=bench.name,
        bench_file="examples/sensor-node-bench/bench.yaml",
        policy_file="examples/sensor-node-bench/policy.yaml",
        results=results,
        wiring=wiring.checklist(spec, basis, bench),
        plan_name=spec.name,
        plan_yaml=to_yaml(to_plan(spec, board=basis.board, revision=basis.revision)),
        plan_hash="sha256:" + "b" * 64,
        run_id="run_test0001",
        run_status="completed",
        approval={"id": "apr_12345678", "how": "demo: auto-approved through the admin API"},
        safety=report["safety"],
        guard={
            "vmax": "16.5 V",
            "vsrc": "policy",
            "imax": "0.25 A",
            "isrc": "requirements",
            "result": "passed first time",
            "plan_validate": "valid",
        },
        evidence_source="state.db",
        audit=report["audit"],
        duration_s=42.0,
    )


def _check_golden(name: str, text: str) -> None:
    path = GOLDEN / name
    if os.environ.get("UPDATE_GOLDEN") or not path.exists():
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8"), f"{name} changed; UPDATE_GOLDEN=1 to accept"


def _strip_css(html: str) -> str:
    return re.sub(
        r"<style>.*?</style>", "<style>/* inlined design system */</style>", html, flags=re.S
    )


def test_markdown_golden(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    _check_golden("report.md", render_markdown(make_data(spec, basis, bench)))


def test_html_golden(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    _check_golden("report.html", _strip_css(render_html(make_data(spec, basis, bench))))


def test_html_is_self_contained_and_follows_the_design_system(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    html = render_html(make_data(spec, basis, bench))
    assert "--bw-allow" in html and "--bw-deny" in html  # tokens inlined
    assert not re.search(r"""(src|href)=["']https?://""", html)  # no external requests
    assert "<script" not in html
    assert 'data-theme="light"' in html and "@page { size: A4" in html
    # every verdict is glyph + word + colour
    assert re.search(r'bw-badge--deny[^"]*"><svg[^>]*>.*?</svg>FAIL', html)
    assert re.search(r'bw-badge--allow[^"]*"><svg[^>]*>.*?</svg>PASS', html)
    assert re.search(r'bw-badge--unknown[^"]*"><svg[^>]*>.*?</svg>NOT TESTED', html)
    assert "AI hypothesis" in html and "FAKE MODEL" in html
    assert "0 limit violations reached hardware" in html
    assert "<details>" in html  # the plan is collapsed


def test_markdown_has_tickets_and_safety_statement(
    spec: PlanSpec, basis: TestBasis, bench: BenchInfo
) -> None:
    md = render_markdown(make_data(spec, basis, bench))
    assert "### [SN-B Sensor Node rev B] REQ-PWR-03: TP_3V3 3.170 V" in md
    assert "### [SN-B Sensor Node rev B] REQ-PWR-06:" in md
    assert "**AI hypothesis (FAKE MODEL, not verified)**" in md
    assert "All 120 bench commands of this run went through BenchWarden's policy" in md
    assert "| REQ-CLK-01 MCU clock frequency | The bench has no frequency counter" in md


def test_device_text_is_escaped(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> None:
    data = make_data(spec, basis, bench)
    data.results[0].requirement.title = "<script>alert(1)</script>"
    html = render_html(data)
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
