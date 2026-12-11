"""Golden files for `benchwarden.analysis` (ADR-0020).

Each case in `tests/fixtures/analysis/cases.json` names a trace, its format, an optional DBC and
an optional bitrate; `<name>.summary.json` and `<name>.triage.json` hold the expected
`to_dict()` output as canonical JSON (sorted keys, 2-space indent, trailing newline). The web
repo runs the same cases under Pyodide and compares byte for byte. Regenerate after an intended
change with `BW_UPDATE_GOLDEN=1 uv run pytest tests/unit/analysis` and review the diff.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from benchwarden.analysis import (
    SCHEMA_VERSION,
    analyze_trace,
    load_dbc,
    read_trace,
    summarize_trace,
    triage_trace,
)

ROOT = Path(__file__).parents[3]
CORPUS = ROOT / "tests" / "fixtures" / "analysis"
SCHEMAS = ROOT / "schemas" / "analysis"
CASES: list[dict[str, Any]] = json.loads((CORPUS / "cases.json").read_text(encoding="utf-8"))


def validator(name: str) -> jsonschema.Draft202012Validator:
    schema = json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def canonical(data: Any) -> str:
    return json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def run(case: dict[str, Any]) -> tuple[str, str]:
    source = (CORPUS / case["trace"]).read_bytes()
    dbc = load_dbc((CORPUS / case["dbc"]).read_text(encoding="utf-8")) if case["dbc"] else None
    summary = summarize_trace(read_trace(source, case["format"]), dbc).to_dict()
    triage = triage_trace(read_trace(source, case["format"]), dbc, bitrate=case["bitrate"])
    return canonical(summary), canonical(triage.to_dict())


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_golden(case: dict[str, Any]) -> None:
    summary, triage = run(case)
    for suffix, text in (("summary", summary), ("triage", triage)):
        path = CORPUS / f"{case['name']}.{suffix}.json"
        if os.environ.get("BW_UPDATE_GOLDEN"):
            path.write_text(text, encoding="utf-8")
        assert text == path.read_text(encoding="utf-8"), path.name


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_goldens_match_the_json_schemas(case: dict[str, Any]) -> None:
    for suffix in ("summary", "triage"):
        data = json.loads((CORPUS / f"{case['name']}.{suffix}.json").read_text(encoding="utf-8"))
        validator(suffix).validate(data)
        assert data["schema_version"] == SCHEMA_VERSION


def test_analyze_trace_gives_both_results_from_one_pass() -> None:
    case = CASES[0]
    source = (CORPUS / case["trace"]).read_bytes()
    dbc = load_dbc((CORPUS / case["dbc"]).read_text(encoding="utf-8"))
    summary, triage = analyze_trace(
        read_trace(source, case["format"]), dbc, bitrate=case["bitrate"]
    )
    assert (canonical(summary.to_dict()), canonical(triage.to_dict())) == run(case)


def test_the_formats_give_the_same_results() -> None:
    """The ASC, BLF and CSV copies of `bus` analyse identically."""
    by_name = {c["name"]: run(c) for c in CASES}
    assert by_name["bus_dbc"] == by_name["bus_blf"] == by_name["bus_csv"]
    assert by_name["bus_nodbc"] != by_name["bus_dbc"]


def test_the_corpus_shows_every_finding_kind() -> None:
    triage = json.loads((CORPUS / "bus_dbc.triage.json").read_text(encoding="utf-8"))
    kinds = {f["kind"] for f in triage["findings"]}
    assert kinds == {
        "error_frames",
        "missing",
        "late",
        "absent",
        "dlc_mismatch",
        "unknown_id",
        "counter_break",
        "checksum_stuck",
    }
    heuristic = {f["kind"] for f in triage["findings"] if f["heuristic"]}
    assert heuristic == {"counter_break", "checksum_stuck"}
