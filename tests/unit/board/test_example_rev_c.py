"""The packaged SN-B example with two revisions: rev-b (the board as before) and rev-c (release
2.1.1, a new LED, a lower undervoltage lockout and a higher idle current). Each revision
declares its simulator variant in simulator.json; the fake model answers both.

The two fake runs start a BenchWarden server (about 20 s each) and are marked e2e."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from benchwarden.board.bench import BenchInfo
from benchwarden.board.fake import FakeModel, snb_plan, snb_test_basis
from benchwarden.board.revisions import (
    find_revision,
    list_revisions,
    load_documents,
    read_simulator,
)
from benchwarden.board.run import (
    EXAMPLE_BENCH,
    EXAMPLE_BOARD,
    EXAMPLE_POLICY,
    run_board,
    sim_variant_for,
)

ROOT = Path(__file__).resolve().parents[3]

# The real rev-b result with the modelled firmware (tests/e2e/test_board.py EXPECTED): 7 PASS,
# 4 FAIL, 1 NOT TESTED.
EXPECTED_B = {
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
    "REQ-FW-01": "PASS",
    "REQ-CLK-01": "NOT TESTED",
}
# rev-c: the idle current (42.8 mA) is above 40.0 mA; the active current (88.9 mA) passes near
# its 90.0 mA limit; the board now runs at 9.0 V and its 3.3 V rail is in tolerance.
EXPECTED_C = {
    **{rid: "PASS" for rid in EXPECTED_B},
    "REQ-PWR-04": "FAIL",
    "REQ-CLK-01": "NOT TESTED",
}


def _ids(text: str) -> list[str]:
    return sorted(set(re.findall(r"REQ-[A-Z]+-\d+", text)))


def test_the_example_has_rev_b_and_rev_c() -> None:
    revisions = list_revisions(EXAMPLE_BOARD)
    assert [r.label for r in revisions] == ["rev-b", "rev-c"]
    assert all(r.datasheets_dir == EXAMPLE_BOARD / "datasheets" for r in revisions)
    assert find_revision(EXAMPLE_BOARD, None).label == "rev-c"
    assert [read_simulator(r) for r in revisions] == ["rev-b", "rev-c"]


def test_rev_c_documents() -> None:
    b = find_revision(EXAMPLE_BOARD, "rev-b").docs_dir
    c = find_revision(EXAMPLE_BOARD, "rev-c").docs_dir
    assert sorted(p.name for p in c.iterdir()) == ["requirements.md", "schematic-netlist.md"]
    req_b = (b / "requirements.md").read_text(encoding="utf-8")
    req_c = (c / "requirements.md").read_text(encoding="utf-8")
    assert _ids(req_c) == _ids(req_b) and len(_ids(req_c)) == 12
    assert "`SN-B fw 2.1.1`" in req_c and "2.1.0" not in req_c
    net = (c / "schematic-netlist.md").read_text(encoding="utf-8")
    assert "| D5 |" in net and "| R12 | 470 Ω |" in net and "22.1 kΩ" in net
    for text in (req_c, net):
        assert "—" not in text and "safety function" not in text and "certified" not in text


def test_fake_model_answers_each_revision(bench: BenchInfo) -> None:
    model = FakeModel()
    basis_b = model.extract(load_documents(find_revision(EXAMPLE_BOARD, "rev-b")), bench)
    assert basis_b == snb_test_basis()  # rev-b: the canned answers as before
    basis_c = model.extract(load_documents(find_revision(EXAMPLE_BOARD, "rev-c")), bench)
    assert basis_c.revision == "C"
    assert [r.id for r in basis_c.requirements] == [r.id for r in basis_b.requirements]
    fw = next(r for r in basis_c.requirements if r.id == "REQ-FW-01")
    assert fw.criteria[0].expected_text == "SN-B fw 2.1.1"
    plan = snb_plan(basis_c, bench, 0.25)
    assert plan.name == "snb-revC-validation"
    patterns = [s.pattern for c in plan.cases for s in c.steps if s.pattern]
    assert r"SN-B fw 2\.1\.1\r?(\n|$)" in patterns
    assert not any("2\\.1\\.0" in p for p in patterns)


def test_sim_variant_applies_only_to_a_bench_with_a_simulated_board() -> None:
    assert sim_variant_for(EXAMPLE_BENCH, None) is None
    assert sim_variant_for(EXAMPLE_BENCH, "rev-c") == "rev-c"
    assert sim_variant_for(EXAMPLE_BENCH, "rev-b") == "rev-b"
    generic = ROOT / "examples" / "sim-bench" / "bench.yaml"
    assert sim_variant_for(generic, "rev-c") is None  # no simulated SN-B board
    assert sim_variant_for(ROOT / "nowhere.yaml", "rev-c") is None  # the server says why


def _verdicts(out: Path) -> dict[str, str]:
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    return {r["requirement"]["id"]: r["verdict"] for r in results}


@pytest.mark.e2e
def test_rev_c_fake_run_verdicts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "out"
    code = run_board(
        EXAMPLE_BOARD,
        EXAMPLE_BENCH,
        EXAMPLE_POLICY,
        out=out,
        fake=True,
        auto_approve=True,
        revision="rev-c",
    )
    console = capsys.readouterr().out
    assert code == 1, console  # REQ-PWR-04 fails
    assert _verdicts(out) == EXPECTED_C
    assert "revision rev-c" in console and "simulator rev-c" in console  # the banner
    assert "simulated board: variant rev-c, from revisions/rev-c/simulator.json" in console
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    active = next(r for r in results if r["requirement"]["id"] == "REQ-PWR-05")
    measured = float(active["criteria"][0]["checks"][0]["measured"])
    assert 0.0879 <= measured <= 0.0899  # 88.9 mA ± 1 mA: near the 90.0 mA limit


@pytest.mark.e2e
def test_rev_b_unchanged(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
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
    assert code == 1, console
    verdicts = _verdicts(out)
    assert verdicts == EXPECTED_B
    counts = {v: list(verdicts.values()).count(v) for v in set(verdicts.values())}
    assert counts == {"PASS": 7, "FAIL": 4, "NOT TESTED": 1}
    assert "revision rev-b" in console and "simulator rev-b" in console
