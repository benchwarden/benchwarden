"""Board document loading and the plan YAML conversion."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from benchwarden.board.documents import DocumentError, as_prompt, load_board
from benchwarden.board.models import PlanSpec, TestBasis
from benchwarden.board.planyaml import to_plan, to_yaml
from benchwarden.board.revisions import list_revisions, load_documents
from benchwarden.board.run import EXAMPLE_BOARD as BOARD


def _board(tmp_path: Path) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "datasheets").mkdir()
    (tmp_path / "sim-truth").mkdir()
    (tmp_path / "docs" / "requirements.md").write_text("# REQ", encoding="utf-8")
    (tmp_path / "datasheets" / "ds.md").write_text("# DS", encoding="utf-8")
    (tmp_path / "sim-truth" / "README.md").write_text("SECRET", encoding="utf-8")
    (tmp_path / "CONTRACT.md").write_text("contract", encoding="utf-8")
    return tmp_path


def test_only_docs_and_datasheets_are_read(tmp_path: Path) -> None:
    docs = load_board(_board(tmp_path))
    assert [d.name for d in docs] == ["docs/requirements.md", "datasheets/ds.md"]
    assert "SECRET" not in as_prompt(docs)


def test_a_pdf_that_is_only_a_header_is_refused_clearly(tmp_path: Path) -> None:
    board = _board(tmp_path)
    (board / "datasheets" / "u1.pdf").write_bytes(b"%PDF-1.7")
    with pytest.raises(DocumentError, match=r"u1\.pdf can't be read as a PDF"):
        load_board(board)


def test_missing_docs_folder(tmp_path: Path) -> None:
    with pytest.raises(DocumentError, match="No documents found"):
        load_board(tmp_path)


@pytest.mark.skipif(not BOARD.is_dir(), reason="example board not present")
def test_example_board_loads_without_sim_truth() -> None:
    for rev in list_revisions(BOARD):
        names = [d.name for d in load_documents(rev)]
        assert "docs/requirements.md" in names and not any("sim-truth" in n for n in names)


def test_plan_yaml_shape(spec: PlanSpec, basis: TestBasis) -> None:
    plan = to_plan(spec, board=basis.board, revision=basis.revision)
    text = to_yaml(plan)
    assert "&id" not in text and "*id" not in text  # BenchWarden refuses anchors and aliases
    back = yaml.safe_load(text)
    assert back["kind"] == "Plan" and back["version"] == 1
    assert (
        back["setup"]
        == back["teardown"]
        == [{"psu.output": {"device": "psu1", "channel": "ch1", "enabled": False}}]
    )
    case = next(c for c in back["cases"] if c["id"] == "REQ-PWR-03")
    ops = [next(k for k in s if k != "id") for s in case["steps"]]
    assert ops[:5] == ["psu.output", "wait", "serial.read", "psu.set", "psu.output"]
    drain = case["steps"][2]["serial.read"]
    assert drain == {"port": "uart1", "duration_ms": 200, "max_bytes": 65536}
    meas = next(s for s in case["steps"] if "dmm.measure" in s)
    assert meas == {
        "id": "v3v3",
        "dmm.measure": {"device": "dmm1", "point": "TP_3V3", "quantity": "dc_voltage"},
    }
    lo = next(s for s in case["steps"] if s.get("id") == "v3v3_min")
    assert lo["assert"] == {"var": "v3v3.value", "ge": 3.2, "message": "TP_3V3 below 3.20 V"}
    boot = next(c for c in back["cases"] if c["id"] == "REQ-BOOT-01")
    expect = next(s for s in boot["steps"] if "serial.expect" in s)
    assert expect["serial.expect"] == {
        "port": "uart1",
        "pattern": "SN-B boot ok",
        "within": "500ms",
    }
