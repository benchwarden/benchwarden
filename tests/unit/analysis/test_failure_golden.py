"""Golden failure reports of the built-in samples (docs/tools/TRACE_TRIAGE.md §6).

`tests/fixtures/analysis/sample/cases.json` lists variants of `sample_inputs(id).as_kwargs()`:
`sample` (the sample id, default "brownout"), `trace` ("trace", or "reference" to analyse the
passing run as the failing one), `drop` (keyword arguments removed) and `set` (keyword
arguments added). `<name>.json` is the expected
`to_dict()` as canonical JSON; the browser check (scripts/pyodide_check.mjs) compares the same
files. Regenerate after an intended change with `BW_UPDATE_GOLDEN=1` and review the diff.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from benchwarden.analysis import analyze_failure, sample_inputs

ROOT = Path(__file__).parents[3]
SAMPLE = ROOT / "tests" / "fixtures" / "analysis" / "sample"
SCHEMAS = ROOT / "schemas" / "analysis"
CASES: list[dict[str, Any]] = json.loads((SAMPLE / "cases.json").read_text(encoding="utf-8"))


def validator(name: str) -> jsonschema.Draft202012Validator:
    schema = json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def kwargs_of(case: dict[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = dict(sample_inputs(case.get("sample", "brownout")).as_kwargs())
    kwargs["trace"] = kwargs[case["trace"]]
    for name in case["drop"]:
        del kwargs[name]
    kwargs.update(case["set"])
    return kwargs


def canonical(data: Any) -> str:
    return json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_golden_failure_report(case: dict[str, Any]) -> None:
    text = canonical(analyze_failure(**kwargs_of(case)).to_dict())
    path = SAMPLE / f"{case['name']}.json"
    if os.environ.get("BW_UPDATE_GOLDEN"):
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8"), path.name


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_goldens_match_the_json_schemas(case: dict[str, Any]) -> None:
    data = json.loads((SAMPLE / f"{case['name']}.json").read_text(encoding="utf-8"))
    validator("failure_report").validate(data)
    validator("triage").validate(data["triage"])
    validator("summary").validate(data["summary"])
    refs = {e["id"] for e in data["timeline"]}
    for cause in data["causes"]:
        assert set(cause["timeline_refs"]) <= refs and 2 <= len(cause["evidence"]) <= 4


def load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((SAMPLE / f"{name}.json").read_text(encoding="utf-8"))
    return data


def test_what_the_goldens_say() -> None:
    """The expectations of TRACE_TRIAGE.md §6, on the golden files themselves."""
    full = load("failure_report")
    top, second = full["causes"][:2]
    assert (top["kind"], top["node"], top["relation_to_failure"]) == (
        "ecu_reset",
        "EngineECU",
        "310 ms before the failure",
    )
    assert "40 ms after the supply fell to 6.4 V" in top["title"]
    assert second["title"] == "BrakeStatus.Pressure invalid (255)"
    assert full["verdict"]["confidence"] == "high"
    no_dbc = load("failure_report.no_dbc")
    assert (no_dbc["causes"][0]["kind"], no_dbc["causes"][0]["heuristic"]) == ("ecu_reset", True)
    assert no_dbc["verdict"]["confidence"] == "medium" and no_dbc["signals"] == []
    assert all(len(p["reference_points"]) > 2 for p in full["signals"])
    no_ref = load("failure_report.no_reference")
    assert no_ref["comparison"] is None and no_ref["causes"][0]["kind"] == "ecu_reset"
    assert no_ref["signals"] and all(p["reference_points"] is None for p in no_ref["signals"])
    no_log = load("failure_report.no_test_log")
    assert no_log["failure"]["source"] == "inferred" and no_log["failure"]["time_s"] == 12.29
    assert no_log["verdict"]["confidence"] == "medium" and no_log["steps"] == []
    manual = load("failure_report.manual_time")
    assert manual["failure"] == {"time_s": 12.6, "source": "user", "step": None, "message": None}
    assert manual["verdict"]["confidence"] == "high"
    passing = load("failure_report.passing")
    assert passing["verdict"]["confidence"] == "low" and passing["verdict"]["cause_kind"] is None
    assert passing["verdict"]["headline"].startswith("No clear cause")
    assert "ecu_reset" not in {c["kind"] for c in passing["causes"]}


def test_what_the_busoff_golden_says() -> None:
    """TRACE_TRIAGE.md §6: ChassisCtrl goes silent for good, next to a 32-frame error burst."""
    rep = load("failure_report.busoff")
    top, second = rep["causes"][:2]
    assert (top["kind"], top["node"], top["at_s"], top["until_s"]) == (
        "node_silent",
        "ChassisCtrl",
        7.98,
        None,
    )
    assert top["relation_to_failure"] == "620 ms before the failure"
    assert (second["kind"], second["title"]) == ("error_burst", "32 error frames in 124 ms")
    assert (second["at_s"], second["until_s"]) == (8.0, 8.124)
    assert len(rep["causes"]) == 2 and rep["verdict"]["confidence"] == "high"
    assert rep["verdict"]["headline"] == (
        "ChassisCtrl went silent until the end of the trace, 620 ms before check_wheel_speed "
        "failed."
    )
    assert rep["failure"]["time_s"] == 8.6 and rep["failure"]["source"] == "test_log"
    assert [f["kind"] for f in rep["triage"]["findings"]] == ["error_frames"]
    # a message-level cause plots the message's most telling signal: the wheel speed stops
    [plot] = rep["signals"]
    assert (plot["message"]["name"], plot["signal"], plot["unit"]) == (
        "WheelSpeed",
        "WheelSpeedFL",
        "km/h",
    )
    hi = plot["window"][1]
    assert plot["points"][-1] == [7.98, 30.0] and hi > 8.6
    assert plot["reference_points"][-1][0] > 8.6  # the passing run carries on
    assert plot["marks"] == [
        {"from_s": 7.98, "to_s": hi, "kind": "node_silent", "label": "silent"},
        {"from_s": 8.0, "to_s": 8.124, "kind": "error_burst", "label": "errors"},
    ]


def test_what_the_flash_golden_says() -> None:
    """TRACE_TRIAGE.md §6: the new firmware never sends BmsLimits; the old one did."""
    rep = load("failure_report.flash")
    top = rep["causes"][0]
    assert (top["kind"], top["title"], top["at_s"]) == (
        "differs_from_reference",
        "BmsLimits was never sent",
        0.52,
    )
    assert rep["verdict"]["confidence"] == "medium"
    assert rep["verdict"]["headline"] == (
        "BmsLimits was never sent, 1.48 s before check_bms_limits failed."
    )
    comparison = rep["comparison"]
    assert [m["message"]["name"] for m in comparison["missing_ids"]] == ["BmsLimits"]
    changed = {(c["message"]["name"], c["signal"]) for c in comparison["signal_range_changes"]}
    assert ("ChargerStatus", "ChargeCurrent") in changed and ("BmsBoot", "SwMajor") in changed
    # the missing message from the passing run only, and a signal that changed against it
    limits, charger = rep["signals"]
    assert (limits["message"]["name"], limits["signal"], limits["points"]) == (
        "BmsLimits",
        "MaxChargeCurrent",
        [],
    )
    assert limits["reference_points"][0] == [0.52, 32.0]
    assert limits["marks"] == [
        {"from_s": 0.52, "to_s": 0.52, "kind": "differs_from_reference", "label": "never sent"}
    ]
    assert (charger["message"]["name"], charger["signal"]) == ("ChargerStatus", "ChargeCurrent")
    assert {v for _, v in charger["points"]} == {0.0}
    assert max(v for _, v in charger["reference_points"]) == 16.0
    steps = [(s["name"], s["status"]) for s in rep["steps"]]
    assert steps[0] == ("flash_bms_firmware", "passed") and ("check_bms_limits", "failed") in steps
