"""Ask your trace (docs/tools/TRACE_TRIAGE.md §7): the tool specs, every tool on the built-in
brown-out sample with values worked out by hand from `sample.py`, argument checks, size caps,
hostile arguments and traces, and the golden call sequence.

Hand-worked numbers (sample.py): BatteryMonitor (20 ms, first frame 0.01 s) is 12.6 V before
12.0 s, sags 0.52 V per 20 ms to 10.26 V at 12.09 s, is 10.0 V to 12.23 s, 6.4 V from 12.25 s
to 12.39 s (8 frames), 10.5 V to 12.99 s and 12.6 V after: 1000 frames, 12462.7 V in total.
EngineStatus (10 ms) stops after 12.29 s and resumes at 12.80 s with AliveCounter 0 (it was
13 = 1229 % 16); EngineState is CRANK (1) from 12.00 s to 12.29 s (30 frames), else OFF.
BrakeStatus.Pressure (20 ms) is 255 from 12.40 s to 13.08 s (35 frames).
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import benchwarden.analysis as analysis
from benchwarden.analysis import AskSession, analyze_failure, load_dbc, sample_inputs
from benchwarden.analysis.ask import (
    MAX_RESULT_BYTES,
    TOOL_SPECS,
    ToolResult,
    dumps,
    suggested_questions,
    tool_specs,
)

ROOT = Path(__file__).parents[3]
SAMPLE = ROOT / "tests" / "fixtures" / "analysis" / "sample"
NAMES = [
    "overview",
    "find_signals",
    "signal_stats",
    "signal_series",
    "when",
    "message_timing",
    "node_activity",
    "events",
    "compare_signal",
    "show_plot",
]


@pytest.fixture(scope="module")
def session() -> AskSession:
    _, s = AskSession.analyze(**sample_inputs().as_kwargs())  # type: ignore[arg-type]  # str|int kwargs
    return s


def model(s: AskSession, name: str, args: Any = None) -> dict[str, Any]:
    result = s.call(name, args)
    assert len(dumps(result.for_model).encode("utf-8")) <= MAX_RESULT_BYTES
    assert not result.is_error, result.for_model
    return result.for_model


def error(s: AskSession, name: object, args: Any = None) -> dict[str, Any]:
    result = s.call(name, args)
    assert result.is_error and result.for_ui is None, result.for_model
    assert set(result.for_model) == {"error", "hint"} and result.for_model["hint"]
    return result.for_model


# ------------------------------------------------------------------ the specs
def test_the_ten_tools_of_the_spec_in_the_anthropic_format() -> None:
    assert [t["name"] for t in TOOL_SPECS] == NAMES
    for tool in TOOL_SPECS:
        assert list(tool) == ["name", "description", "input_schema"]
        schema = tool["input_schema"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema["required"]) <= set(schema["properties"])
        assert 200 < len(tool["description"]) < 1024, tool["name"]
        if tool["name"] != "find_signals":  # the only tool without times
            assert "seconds on the failing trace's time axis" in tool["description"]
    props = {t["name"]: t["input_schema"]["properties"] for t in TOOL_SPECS}
    required = {t["name"]: t["input_schema"]["required"] for t in TOOL_SPECS}
    assert props["overview"] == {}
    assert list(props["find_signals"]) == ["query", "limit"]
    assert props["find_signals"]["limit"]["maximum"] == 20
    assert list(props["signal_stats"]) == ["message", "signal", "from_s", "to_s"]
    assert required["signal_stats"] == ["message", "signal"]
    assert list(props["signal_series"]) == ["message", "signal", "from_s", "to_s", "max_points"]
    assert required["signal_series"] == ["message", "signal", "from_s", "to_s"]
    assert props["signal_series"]["max_points"]["maximum"] == 60
    assert list(props["when"]) == ["message", "signal", "op", "value", "from_s", "to_s", "limit"]
    assert props["when"]["op"]["enum"] == ["<", "<=", ">", ">=", "==", "!=", "changes"]
    assert props["when"]["limit"]["maximum"] == 20
    assert list(props["message_timing"]) == ["message", "from_s", "to_s"]
    assert list(props["node_activity"]) == ["node", "from_s", "to_s"]
    assert list(props["events"]) == ["from_s", "to_s", "kinds"]
    assert list(props["compare_signal"]) == ["message", "signal", "from_s", "to_s"]
    assert list(props["show_plot"]) == ["series", "from_s", "to_s", "title"]
    assert props["show_plot"]["series"]["maxItems"] == 4
    assert required["show_plot"] == ["series", "from_s", "to_s", "title"]
    assert "find_signals first" in json.dumps(TOOL_SPECS[2])
    assert "whenever a plot helps" in TOOL_SPECS[-1]["description"]


def test_ask_tools_json_is_the_tool_specs() -> None:
    """schemas/analysis/ask_tools.json is written by scripts/gen_docs.py (and checked there)."""
    path = ROOT / "schemas" / "analysis" / "ask_tools.json"
    text = json.dumps(tool_specs(), indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("BW_UPDATE_GOLDEN"):
        path.write_text(text, encoding="utf-8")
    assert path.read_text(encoding="utf-8") == text
    assert json.loads(text) == list(TOOL_SPECS)
    copy = tool_specs()
    copy[0]["name"] = "changed"
    assert TOOL_SPECS[0]["name"] == "overview"


# ------------------------------------------------------------------ the tools on the sample
def test_overview(session: AskSession) -> None:
    out = model(session, "overview")
    assert out["trace"] == {
        "format": "asc",
        "frames": 4352,
        "start_s": 0.0,
        "end_s": 19.99,
        "channels": ["1"],
        "truncated": False,
    }
    assert out["dbc"] == {"messages": 5, "signals": 8}
    assert out["reference"]["frames"] == 4401
    # file names often carry project names: they never reach the model (TRACE_TRIAGE.md §7.1)
    text = json.dumps(out)
    for file_name in ("failing_run.asc", "powertrain.dbc", "passing_run.asc", ".asc", ".dbc"):
        assert file_name not in text
    assert {"node": "EngineECU", "messages": ["EngineStatus", "EngineBoot"]} in out["nodes"]
    assert out["messages"][0] == {
        "name": "EngineStatus",
        "id": "0x100",
        "frames": 1950,
        "cycle_ms": 10.0,
        "sender": "EngineECU",
    }
    assert out["messages"][-1]["name"] == "EngineBoot" and out["messages"][-1]["cycle_ms"] is None
    assert out["failure"]["time_s"] == 12.6 and out["failure"]["source"] == "test_log"
    assert out["verdict"]["confidence"] == "high"
    assert [c["kind"] for c in out["causes"]][:3] == ["ecu_reset", "signal_out_of_range",
                                                      "supply_dip"]  # fmt: skip
    assert out["causes"][0]["message"] == {"name": "EngineStatus", "id": "0x100"}
    assert out["test_steps"] == {"total": 3, "failed": ["check_engine_running"]}


def test_find_signals(session: AskSession) -> None:
    out = model(session, "find_signals", {"query": "battery voltage"})
    assert out["matches"] == [
        {
            "message": "BatteryMonitor",
            "id": "0x1A0",
            "sender": "PowerMgmt",
            "signal": "BattVoltage",
            "unit": "V",
            "dbc_range": [0, 20],
            "cycle_ms": 20.0,
            "in_trace": True,
        }
    ]
    assert model(session, "find_signals", {"query": "supply"})["matches"][0]["signal"] == (
        "BattVoltage"
    )
    run = model(session, "find_signals", {"query": "RUN"})["matches"]
    assert [m["signal"] for m in run] == ["EngineState"]
    assert run[0]["labels"] == {"0": "OFF", "1": "CRANK", "2": "RUN"}
    counters = model(session, "find_signals", {"query": "alivecounter"})["matches"]
    assert [(m["message"], m["signal"]) for m in counters] == [
        ("EngineStatus", "AliveCounter"),
        ("BrakeStatus", "AliveCounter"),
    ]
    ecu = model(session, "find_signals", {"query": "EngineECU", "limit": 2})
    assert [m["signal"] for m in ecu["matches"]] == ["AliveCounter", "EngineState"]
    assert ecu["omitted"] == {"matches": 2}  # Checksum and EngineBoot.SwVersion
    close = model(session, "find_signals", {"query": "BatVoltag"})
    assert close["matches"][0]["signal"] == "BattVoltage" and "closest" in close["note"]


def test_signal_stats(session: AskSession) -> None:
    out = model(session, "signal_stats", {"message": "BatteryMonitor", "signal": "BattVoltage"})
    assert out["message"] == {"name": "BatteryMonitor", "id": "0x1A0"}
    assert (out["unit"], out["dbc_range"], out["window"]) == ("V", [0, 20], [0.0, 19.99])
    assert out["n"] == 1000
    assert out["min"] == {"value": 6.4, "t_s": 12.25}
    assert out["max"] == {"value": 12.6, "t_s": 0.01}
    assert out["mean"] == 12.4627  # 12462.7 V / 1000 frames
    assert out["first"] == {"value": 12.6, "t_s": 0.01} and out["last"]["t_s"] == 19.99
    assert out["changes"] == 9  # five sag steps, 10.0, 6.4, 10.5, 12.6
    assert out["out_of_range_frames"] == 0 and out["out_of_range"] == []
    assert "labelled" not in out


def test_signal_stats_labelled_values_and_lookups(session: AskSession) -> None:
    out = model(session, "signal_stats", {"message": "0x100", "signal": "enginestate"})
    assert out["signal"] == "EngineState" and out["n"] == 1950
    assert out["mean"] == round(30 / 1950, 6) and out["changes"] == 2
    # each frame holds one 10 ms cycle; the last frame (19.99 s) ends the window
    assert out["labelled"] == [
        {"value": 0.0, "label": "OFF", "frames": 1920, "seconds": 19.19},
        {"value": 1.0, "label": "CRANK", "frames": 30, "seconds": 0.3},
    ]
    assert model(session, "signal_stats", {"message": 256, "signal": "EngineState"})["n"] == 1950
    by_dec = model(session, "signal_stats", {"message": "256", "signal": "EngineState"})
    assert by_dec["n"] == 1950
    lower = model(session, "signal_stats", {"message": "enginestatus", "signal": "EngineState"})
    assert lower["message"]["name"] == "EngineStatus"


def test_signal_stats_out_of_range(session: AskSession) -> None:
    args = {"message": "BrakeStatus", "signal": "Pressure", "from_s": 12, "to_s": 14}
    out = model(session, "signal_stats", args)
    assert out["n"] == 101 and out["window"] == [12.0, 14.0]
    # 20 x 40 + 35 x 255 + 20 x 40 + (40 + 38 + ... + 2) + 6 x 0 = 10945 bar
    assert out["mean"] == round(10945 / 101, 6)
    assert out["min"] == {"value": 0.0, "t_s": 13.9} and out["max"] == {"value": 255.0, "t_s": 12.4}
    assert out["changes"] == 22
    assert out["out_of_range_frames"] == 35
    assert out["out_of_range"] == [{"from_s": 12.4, "to_s": 13.1, "frames": 35, "worst": 255.0}]
    assert out["labelled"] == [{"value": 255.0, "label": "Invalid", "frames": 35, "seconds": 0.7}]


def test_signal_series(session: AskSession) -> None:
    args = {"message": "BatteryMonitor", "signal": "BattVoltage", "from_s": 11.5, "to_s": 13.5}
    out = model(session, "signal_series", {**args, "max_points": 20})
    assert out["n"] == 100 and out["thinned"] is True
    points = out["points"]
    assert len(points) <= 20 and [12.25, 6.4] in points
    assert points == sorted(points) and max(p[1] for p in points) == 12.6
    full = model(session, "signal_series", args)  # default: 60 points
    assert len(full["points"]) <= 60
    few = model(session, "signal_series", {**args, "from_s": 12.2, "to_s": 12.3})
    assert few["points"] == [[12.21, 10.0], [12.23, 10.0], [12.25, 6.4], [12.27, 6.4], [12.29, 6.4]]
    assert few["thinned"] is False


def test_when(session: AskSession) -> None:
    low = model(session, "when", {"message": "BatteryMonitor", "signal": "BattVoltage",
                                  "op": "<", "value": 9})  # fmt: skip
    assert low["condition"] == "BattVoltage < 9 V"
    assert (low["count"], low["frames_matching"]) == (1, 8)
    assert low["spans"] == [{"from_s": 12.25, "to_s": 12.41, "frames": 8}]
    crank = model(session, "when", {"message": "EngineStatus", "signal": "EngineState",
                                    "op": "==", "value": "crank"})  # fmt: skip
    assert crank["condition"] == "EngineState == 1 (CRANK)"
    # the run ends with the reset: to_s is its last frame, then the message was silent
    assert crank["spans"] == [{"from_s": 12.0, "to_s": 12.29, "frames": 30, "silent_until_s": 12.8}]
    invalid = model(session, "when", {"message": "BrakeStatus", "signal": "Pressure",
                                      "op": ">=", "value": "Invalid"})  # fmt: skip
    assert invalid["spans"] == [{"from_s": 12.4, "to_s": 13.1, "frames": 35}]
    never = model(session, "when", {"message": "EngineStatus", "signal": "EngineState",
                                    "op": "==", "value": 2})  # fmt: skip
    assert never["count"] == 0 and never["spans"] == []


def test_when_changes_shows_the_counter_restart(session: AskSession) -> None:
    args = {"message": "EngineStatus", "signal": "AliveCounter", "op": "changes",
            "from_s": 12.25, "to_s": 12.85}  # fmt: skip
    out = model(session, "when", args)
    # 9 -> 10 ... 12 -> 13 (12.26 to 12.29), 13 -> 0 at 12.80, then 0 -> 1 ... 4 -> 5
    assert out["count"] == 10 and out["frames"] == 11
    assert {"t_s": 12.8, "from": 13.0, "to": 0.0} in out["changes"]
    cut = model(session, "when", {**args, "limit": 4})
    assert len(cut["changes"]) == 4 and cut["omitted"] == {"changes": 6}
    zero = model(session, "when", {"message": "EngineStatus", "signal": "AliveCounter",
                                   "op": "==", "value": 0, "from_s": 12.5, "to_s": 13})  # fmt: skip
    assert zero["spans"] == [  # 16 frames a lap
        {"from_s": 12.8, "to_s": 12.81, "frames": 1},
        {"from_s": 12.96, "to_s": 12.97, "frames": 1},
    ]


def test_message_timing(session: AskSession) -> None:
    out = model(session, "message_timing", {"message": "EngineStatus"})
    assert out["message"] == {"name": "EngineStatus", "id": "0x100"}
    assert (out["sender"], out["frames"], out["first_s"], out["last_s"]) == (
        "EngineECU", 1950, 0.0, 19.99)  # fmt: skip
    assert (out["cycle_ms"], out["cycle_source"], out["observed_ms"]) == (10.0, "dbc", 10.0)
    assert out["max_gap_ms"] == 510.0 and out["gaps_total"] == 1
    assert out["gaps"] == [{"from_s": 12.29, "to_s": 12.8, "gap_ms": 510.0, "missing": 50}]
    inside = model(session, "message_timing", {"message": "EngineStatus", "from_s": 12.4,
                                               "to_s": 12.6})  # fmt: skip
    assert inside["frames"] == 0 and inside["gaps"] == out["gaps"]  # the gap spans the window
    battery = model(session, "message_timing", {"message": "0x1A0", "from_s": 12, "to_s": 13})
    assert (battery["frames"], battery["first_s"], battery["last_s"]) == (50, 12.01, 12.99)
    assert battery["gaps"] == []
    boot = model(session, "message_timing", {"message": "EngineBoot"})
    assert boot["frames"] == 2 and boot["cycle_ms"] is None and boot["gaps"] == []
    assert "no gaps" in boot["note"]


def test_node_activity(session: AskSession) -> None:
    out = model(session, "node_activity", {"node": "EngineECU"})
    assert out["silences"] == [{"from_s": 12.29, "to_s": 12.8, "ms": 510.0}]
    status, boot = out["messages"]
    assert status["message"]["name"] == "EngineStatus" and status["frames"] == 1950
    assert status["silences"] == out["silences"]
    assert (boot["frames"], boot["first_s"], boot["last_s"]) == (2, 0.0, 12.8)
    brake = model(session, "node_activity", {"node": "brakectrl", "from_s": 10.29,
                                             "to_s": 12.29})  # fmt: skip
    assert brake["node"] == "BrakeCtrl" and brake["silences"] == []
    assert brake["messages"] == [
        {
            "message": {"name": "BrakeStatus", "id": "0x200"},
            "frames": 100,  # 10.30 to 12.28 s every 20 ms
            "first_s": 10.3,
            "last_s": 12.28,
            "cycle_ms": 20.0,
            "silences": [],
        }
    ]
    assert "EngineECU" in error(session, "node_activity", {"node": "EngineECUs"})["hint"]


def test_events(session: AskSession) -> None:
    out = model(session, "events", {"from_s": 12, "to_s": 13})
    assert out["count"] == 6 and [e["id"] for e in out["events"]] == [
        "e2", "e3", "e4", "e5", "e6", "e7"]  # fmt: skip
    reset = out["events"][1]
    assert reset == {
        "id": "e3",
        "t_s": 12.29,
        "until_s": 12.8,
        "kind": "ecu_reset",
        "severity": "fail",
        "label": "EngineECU reset",
        "message": {"name": "EngineStatus", "id": "0x100"},
        "signal": "AliveCounter",
    }
    steps = model(session, "events", {"kinds": ["test_step"]})
    assert steps["events"][0]["label"] == "power_on passed" and steps["count"] == 3
    late = model(session, "events", {"from_s": 13.2})
    assert late["count"] == 0 and late["events"] == []


def test_compare_signal(session: AskSession) -> None:
    out = model(session, "compare_signal", {"message": "BatteryMonitor", "signal": "BattVoltage",
                                            "from_s": 11, "to_s": 14})  # fmt: skip
    assert out["failing"]["min"] == {"value": 6.4, "t_s": 12.25}
    assert out["reference"]["min"] == {"value": 8.6, "t_s": 12.25}
    assert out["reference"]["max"] == {"value": 14.0, "t_s": 13.01}
    assert out["failing"]["n"] == out["reference"]["n"] == 150
    state = model(session, "compare_signal", {"message": "EngineStatus", "signal": "EngineState"})
    assert state["reference"]["labelled"][-1] == {
        "value": 2.0, "label": "RUN", "frames": 730, "seconds": 7.29}  # fmt: skip
    assert state["reference"]["window"] == [0.0, 19.99] and state["reference"]["n"] == 2000


def test_compare_signal_needs_a_reference() -> None:
    inputs = sample_inputs()
    s = AskSession.open(inputs.trace, "asc", dbc=inputs.dbc)
    out = error(s, "compare_signal", {"message": "EngineStatus", "signal": "EngineState"})
    assert "No passing reference trace" in out["error"]


def test_show_plot(session: AskSession) -> None:
    series = [{"message": "BatteryMonitor", "signal": "BattVoltage"},
              {"message": "EngineStatus", "signal": "EngineState"}]  # fmt: skip
    result = session.call("show_plot", {"series": series, "from_s": 11, "to_s": 14,
                                        "title": "Supply and engine state"})  # fmt: skip
    out = result.for_model
    assert out["shown"] is True and out["title"] == "Supply and engine state"
    assert [(x["signal"], x["n"]) for x in out["series"]] == [("BattVoltage", 150),
                                                             ("EngineState", 251)]  # fmt: skip
    assert out["series"][0]["min"] == {"value": 6.4, "t_s": 12.25}
    assert result.for_ui is not None
    ui = result.for_ui
    assert ui["title"] == "Supply and engine state" and ui["window"] == [11.0, 14.0]
    battery, state = ui["series"]
    report = json.loads((SAMPLE / "failure_report.json").read_text(encoding="utf-8"))
    assert set(battery) == set(report["signals"][0])  # the report's signals[] shape
    assert battery["message"] == {"id": 416, "extended": False, "channel": "1",
                                  "name": "BatteryMonitor"}  # fmt: skip
    assert (battery["dbc_min"], battery["dbc_max"], battery["unit"]) == (0, 20, "V")
    assert len(battery["points"]) == 150 and [12.25, 6.4] in battery["points"]
    assert battery["marks"] == [
        {"from_s": 12.25, "to_s": 12.41, "kind": "supply_dip", "label": "Supply fell to 6.4 V"}
    ]
    assert [m["kind"] for m in state["marks"]] == ["ecu_reset", "differs_from_reference"]
    assert state["marks"][0]["from_s"] == 12.29 and state["marks"][0]["to_s"] == 12.8
    # the passing run over the same window, on its own axis: for the page only
    ghost = battery["reference_points"]
    assert len(ghost) == 150 and ghost[0][0] >= 11.0 and ghost[-1][0] <= 14.0
    assert min(v for _, v in ghost) == 8.6 and [12.25, 8.6] in ghost
    assert max(v for _, v in state["reference_points"]) == 2  # the passing run reaches RUN
    assert "reference_points" not in json.dumps(out) and "reference_points" not in dumps(out)


def test_show_plot_marks_match_the_report_for_message_level_causes() -> None:
    """The canvas refetches plots with show_plot: its marks and points follow the report's."""
    report, s = AskSession.analyze(**sample_inputs("busoff").as_kwargs())  # type: ignore[arg-type]  # str|int kwargs
    [plot] = report.to_dict()["signals"]
    lo, hi = plot["window"]
    args = {"series": [{"message": "WheelSpeed", "signal": "WheelSpeedFL"}], "from_s": lo,
            "to_s": hi, "title": "t"}  # fmt: skip
    ui = s.call("show_plot", args).for_ui
    assert ui is not None
    [series] = ui["series"]
    assert [(m["kind"], m["from_s"], m["to_s"]) for m in series["marks"]] == [
        (m["kind"], m["from_s"], m["to_s"]) for m in plot["marks"]
    ]
    assert series["points"][-1] == [7.98, 30.0]
    report, s = AskSession.analyze(**sample_inputs("flash").as_kwargs())  # type: ignore[arg-type]  # str|int kwargs
    args = {"series": [{"message": "BmsLimits", "signal": "MaxChargeCurrent"}], "from_s": 0,
            "to_s": 2.5, "title": "t"}  # fmt: skip
    result = s.call("show_plot", args)
    assert result.for_ui is not None
    [series] = result.for_ui["series"]
    assert series["points"] == [] and series["reference_points"][0] == [0.52, 32.0]
    assert [m["kind"] for m in series["marks"]] == ["differs_from_reference"]


def test_show_plot_reference_points_are_null_without_the_reference_or_the_message() -> None:
    inputs = sample_inputs()
    args = {"series": [{"message": "BrakeStatus", "signal": "Pressure"},
                       {"message": "BatteryMonitor", "signal": "BattVoltage"}],
            "from_s": 11, "to_s": 14, "title": "t"}  # fmt: skip
    alone = AskSession.open(inputs.trace, "asc", dbc=inputs.dbc, report={})
    ui = alone.call("show_plot", args).for_ui
    assert ui is not None and [s["reference_points"] for s in ui["series"]] == [None, None]
    no_brake = "\n".join(x for x in inputs.reference.splitlines() if " 200 " not in x) + "\n"
    s = AskSession.open(inputs.trace, "asc", dbc=inputs.dbc, reference=no_brake, report={})
    result = s.call("show_plot", args)
    assert result.for_ui is not None
    brake, battery = result.for_ui["series"]
    assert brake["reference_points"] is None and len(battery["reference_points"]) == 150
    assert "reference_points" not in dumps(result.for_model)


def test_open_without_a_report_runs_the_analysis_itself() -> None:
    inputs = sample_inputs()
    kwargs = dict(inputs.as_kwargs())
    for name in ("test_log", "test_log_fmt", "test_log_name"):
        del kwargs[name]
    s = AskSession.open(
        inputs.trace, "asc", dbc=inputs.dbc, reference=inputs.reference, bitrate=500_000,
        trace_name=inputs.trace_name, dbc_name=inputs.dbc_name,
        reference_name=inputs.reference_name,
    )  # fmt: skip
    assert s.report() == analyze_failure(**kwargs).to_dict()  # type: ignore[arg-type]  # str|int kwargs
    assert model(s, "events", {"kinds": ["ecu_reset"]})["events"][0]["t_s"] == 12.29
    report = analyze_failure(inputs.trace, "asc", dbc=inputs.dbc)
    given = AskSession.open(inputs.trace, "asc", dbc=inputs.dbc, report=report.to_dict())
    assert given.report() == report.to_dict()


def test_analyze_returns_the_same_report_as_analyze_failure() -> None:
    kwargs = sample_inputs().as_kwargs()
    report, _ = AskSession.analyze(**kwargs)  # type: ignore[arg-type]  # str|int kwargs
    expected = (SAMPLE / "failure_report.json").read_text(encoding="utf-8")
    assert json.dumps(report.to_dict(), sort_keys=True, indent=2, ensure_ascii=False) + "\n" == (
        expected
    )


def test_a_report_dict_of_any_shape_never_breaks_the_tools() -> None:
    inputs = sample_inputs()
    odd = {
        "failure": {1, 2},
        "verdict": "high",
        "causes": [{"title": object(), "rank": 1, "message": {"id": "x"}}, 7],
        "timeline": [
            {"t_s": "12", "kind": "ecu_reset"},
            {"t_s": 12.1, "kind": "ecu_reset", "message": {"id": "x"}},
            {"t_s": 12.3, "kind": "ecu_reset", "label": b"bytes",
             "message": {"id": 256, "extended": False}},
        ],
        "notes": "not a list",
    }  # fmt: skip
    s = AskSession.open(inputs.trace, "asc", dbc=inputs.dbc, report=odd)
    out = model(s, "overview")
    assert out["failure"] is None and out["causes"][0]["title"] is None
    events = model(s, "events", {})
    assert events["count"] == 2 and events["events"][1]["label"] is None
    plot = s.call("show_plot", {"series": [{"message": "EngineStatus", "signal": "EngineState"}],
                                "from_s": 12, "to_s": 13, "title": "t"})  # fmt: skip
    assert plot.for_ui is not None and plot.for_ui["series"][0]["marks"][0]["from_s"] == 12.3
    assert len(suggested_questions(odd)) == 3


def test_open_reports_progress_and_can_be_cancelled() -> None:
    inputs = sample_inputs()
    seen: list[int] = []
    AskSession.open(inputs.trace, "asc", dbc=inputs.dbc, reference=inputs.reference,
                    report={}, progress=seen.append)  # fmt: skip
    assert seen[-1] == 4352 + 4401
    with pytest.raises(analysis.AnalysisCancelled):
        AskSession.open(inputs.trace, "asc", progress=lambda n: False)
    with pytest.raises(analysis.AnalysisError, match="FailureReport"):
        AskSession.open(inputs.trace, "asc", report=[])  # type: ignore[arg-type]  # the point


# ------------------------------------------------------------------ suggested questions
def test_suggested_questions_from_the_sample() -> None:
    report = json.loads((SAMPLE / "failure_report.json").read_text(encoding="utf-8"))
    dbc = load_dbc(sample_inputs().dbc)
    assert suggested_questions(report, dbc=dbc) == [
        "What did BrakeCtrl send in the 2 s before EngineECU reset?",
        "Plot BattVoltage and EngineState from 11.2 s to 13.6 s",
        "Which messages stopped when EngineECU reset?",
    ]
    assert suggested_questions(report)[0] == (
        "What did BrakeStatus send in the 2 s before EngineECU reset?"
    )


def test_suggested_questions_fall_back_without_causes() -> None:
    passing = json.loads((SAMPLE / "failure_report.passing.json").read_text(encoding="utf-8"))
    questions = suggested_questions(passing)
    assert len(questions) == 3 and len(set(questions)) == 3
    assert suggested_questions({}) == [
        "Which messages are on the bus, and how often are they sent?",
        "Are there gaps or silences in any message?",
        "Which ECUs went silent during the trace?",
    ]
    manual = {"failure": {"time_s": 12.6}, "comparison": {"x": 1}}
    assert suggested_questions(manual)[:2] == [
        "What happened in the 2 s before the failure at 12.60 s?",
        "What is different from the passing run?",
    ]


# ------------------------------------------------------------------ bad arguments
BAD: list[tuple[str, Any, str]] = [
    ("signal_stats", {"message": "EngineStatus"}, 'needs the argument "signal"'),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "x": 1},
     'has no argument "x"'),
    ("signal_stats", {"message": True, "signal": "EngineState"},
     "must be a string or an integer, not a boolean"),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "from_s": "12"},
     "from_s must be a number, not a string"),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "from_s": math.nan},
     "from_s must be a finite number"),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "to_s": math.inf},
     "to_s must be a finite number"),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "from_s": 1e300},
     "within"),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "from_s": 5,
                      "to_s": 2}, "from_s (5) must be before to_s (2)"),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "from_s": 3,
                      "to_s": 3}, "must be before"),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "from_s": 30,
                      "to_s": 40}, "outside the trace"),
    ("signal_stats", {"message": "EngineStatus", "signal": "EngineState", "to_s": -5},
     "outside the trace"),
    ("signal_stats", {"message": "Engine", "signal": "x"}, 'no message named "Engine"'),
    ("signal_stats", {"message": "0x7FF", "signal": "x"}, "no message 0x7FF"),
    ("signal_stats", {"message": "0x20000000", "signal": "x"}, "is not a CAN id"),
    ("signal_stats", {"message": -1, "signal": "x"}, "is not a CAN id"),
    ("signal_stats", {"message": "EngineStatus", "signal": "Voltage"},
     'EngineStatus has no signal named "Voltage"'),
    ("signal_stats", {"message": "A" * 1_000_000, "signal": "x"}, "longer than 200"),
    ("signal_stats", {"message": "EngineStatus", "signal": "  "}, "must not be empty"),
    ("find_signals", {"query": ""}, "must not be empty"),
    ("find_signals", {"query": "q" * 101}, "longer than 100"),
    ("find_signals", {"query": "x", "limit": 21}, "limit must be at most 20"),
    ("find_signals", {"query": "x", "limit": 0}, "limit must be at least 1"),
    ("find_signals", {"query": "x", "limit": 2.5}, "limit must be an integer"),
    ("signal_series", {"message": "EngineStatus", "signal": "EngineState", "from_s": 1},
     'needs the argument "to_s"'),
    ("signal_series", {"message": "EngineStatus", "signal": "EngineState", "from_s": 1,
                       "to_s": 2, "max_points": 61}, "max_points must be at most 60"),
    ("when", {"message": "EngineStatus", "signal": "EngineState", "op": "~"},
     "op must be one of"),
    ("when", {"message": "EngineStatus", "signal": "EngineState", "op": "<"},
     'op "<" needs a value'),
    ("when", {"message": "EngineStatus", "signal": "EngineState", "op": "==", "value": "IDLE"},
     'no value labelled "IDLE"'),
    ("events", {"kinds": ["boom"]}, "kinds[0] must be one of"),
    ("events", {"kinds": ["ecu_reset", "ecu_reset"]}, "lists an item twice"),
    ("events", {"kinds": []}, "needs at least 1 item"),
    ("show_plot", {"series": [{"message": "EngineStatus", "signal": "EngineState"}] * 5,
                   "from_s": 1, "to_s": 2, "title": "t"}, "has more than 4 items"),
    ("show_plot", {"series": [{"message": "EngineStatus"}], "from_s": 1, "to_s": 2,
                   "title": "t"}, 'series[0] needs the argument "signal"'),
    ("show_plot", {"series": [{"message": "EngineStatus", "signal": "Nope"}], "from_s": 1,
                   "to_s": 2, "title": "t"}, "series[0]: EngineStatus has no signal"),
    ("show_plot", {"series": [], "from_s": 1, "to_s": 2, "title": "t"}, "needs at least 1"),
    ("node_activity", {"node": "Nobody"}, 'node named "Nobody"'),
    ("overview", {"verbose": True}, 'has no argument "verbose"'),
    ("overview", [1, 2], "must be an object, not a list"),
    ("overview", "{not json", "not valid JSON"),
    ("when", '{"message": "EngineStatus", "signal": "EngineState", "op": "<", "value": NaN}',
     "not valid JSON"),
    ("overview", "[" * 100_000, "too long"),
    ("bogus", {}, 'no tool named "bogus"'),
]  # fmt: skip


@pytest.mark.parametrize(("name", "args", "message"), BAD, ids=[f"{b[0]}-{i}" for i, b in
                                                                enumerate(BAD)])  # fmt: skip
def test_bad_arguments_return_an_error_and_a_hint(
    session: AskSession, name: str, args: Any, message: str
) -> None:
    out = error(session, name, args)
    assert message in out["error"], out


def test_close_matches_in_hints(session: AskSession) -> None:
    out = error(session, "signal_stats", {"message": "EngineStats", "signal": "x"})
    assert out["hint"] == "Close matches: EngineStatus, EngineBoot."
    elsewhere = error(session, "signal_stats", {"message": "EngineStatus", "signal": "battvoltage"})
    assert elsewhere["hint"] == "It is in BatteryMonitor.BattVoltage."
    typo = error(session, "signal_stats", {"message": "EngineStatus", "signal": "EngineStat"})
    assert typo["hint"].startswith("Close matches: EngineState")
    assert error(session, 7, {})["hint"].startswith("The tools are: overview, find_signals")


def test_json_arguments_and_call_json(session: AskSession) -> None:
    args = json.dumps({"message": "EngineStatus", "signal": "EngineState", "from_s": 12,
                       "to_s": 12.5})  # fmt: skip
    assert model(session, "signal_stats", args)["n"] == 30  # 12.00 to 12.29 s
    text = session.call_json("show_plot", json.dumps({
        "series": [{"message": "EngineStatus", "signal": "EngineState"}],
        "from_s": 12, "to_s": 12.5, "title": "t"}))  # fmt: skip
    parsed = json.loads(text)
    assert parsed["for_model"]["shown"] is True and len(parsed["for_ui"]["series"]) == 1


def test_without_a_dbc_ids_work_and_names_explain() -> None:
    inputs = sample_inputs()
    s = AskSession.open(inputs.trace, "asc")
    timing = model(s, "message_timing", {"message": "0x100"})
    assert timing["message"] == {"name": None, "id": "0x100"} and timing["cycle_source"] == (
        "observed"
    )
    assert timing["gaps"] == [{"from_s": 12.29, "to_s": 12.8, "gap_ms": 510.0, "missing": 50}]
    assert "No DBC" in error(s, "find_signals", {"query": "x"})["error"]
    assert "No DBC" in error(s, "message_timing", {"message": "EngineStatus"})["error"]
    assert "No DBC" in error(s, "node_activity", {"node": "EngineECU"})["error"]
    undefined = error(s, "signal_stats", {"message": "0x100", "signal": "x"})
    assert "does not define 0x100" in undefined["error"]
    overview = model(s, "overview")
    assert overview["dbc"] is None and overview["ids_not_in_dbc"] == 5


# ------------------------------------------------------------------ size caps
def _wide_inputs(frames: int) -> tuple[str, str]:
    """A DBC of 300 messages from 10 nodes, 8 long-named byte signals each with 40 long
    labels and a range of 0 to 10, and a trace of `frames` frames over all of them whose bytes
    flip between 0 and 255 (every frame out of range, every frame a change)."""
    lines = ['VERSION ""', "NS_ :", "BS_:", "BU_: " + " ".join(f"Node{n}" for n in range(10))]
    vals = []
    for m in range(300):
        name = f"Message{m:03d}_" + "M" * 120
        lines.append(f"BO_ {0x100 + m} {name}: 8 Node{m % 10}")
        for j in range(8):
            lines.append(f' SG_ Sig{j}_{"S" * 120} : {8 * j}|8@1+ (1,0) [0|10] "unit" Node0')
            labels = " ".join(f'{v} "{"L" * 60}{v}"' for v in range(40))
            vals.append(f"VAL_ {0x100 + m} Sig{j}_{'S' * 120} {labels} ;")
    dbc = "\n".join(lines + vals) + "\n"
    rows = ["date Sat Oct 10 09:00:00.000 2026", "base hex  timestamps absolute",
            "Begin Triggerblock Sat Oct 10 09:00:00.000 2026"]  # fmt: skip
    full, empty = " ".join(["FF"] * 8), " ".join(["00"] * 8)
    for i in range(frames):
        data = full if (i // 300) % 2 else empty
        rows.append(f"{i * 0.0001:.6f} 1  {0x100 + i % 300:X} Rx   d 8 {data}")
    rows.append("End TriggerBlock")
    return "\n".join(rows) + "\n", dbc


def _all_calls(name0: str, sig0: str) -> list[tuple[str, dict[str, Any]]]:
    big = {"message": name0, "signal": sig0}
    return [
        ("overview", {}),
        ("find_signals", {"query": "message sig node unit", "limit": 20}),
        ("signal_stats", big),
        ("signal_series", {**big, "from_s": 0, "to_s": 1e6, "max_points": 60}),
        ("when", {**big, "op": ">", "value": 5, "limit": 20}),
        ("when", {**big, "op": "changes", "limit": 20}),
        ("message_timing", {"message": name0}),
        ("node_activity", {"node": "Node0"}),
        ("events", {}),
        ("compare_signal", big),
        ("show_plot", {"series": [big, {**big, "signal": sig0.replace("Sig0", "Sig1")},
                                  {**big, "signal": sig0.replace("Sig0", "Sig2")},
                                  {**big, "signal": sig0.replace("Sig0", "Sig3")}],
                       "from_s": -1, "to_s": 1e6, "title": "T" * 120}),
    ]  # fmt: skip


def _check_sizes(s: AskSession, name0: str, sig0: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name, args in _all_calls(name0, sig0):
        result: ToolResult = s.call(name, args)
        size = len(dumps(result.for_model).encode("utf-8"))
        assert size <= MAX_RESULT_BYTES, (name, size)
        assert not result.is_error, (name, result.for_model)
        if result.for_ui is not None:
            assert all(len(x["points"]) <= 2000 for x in result.for_ui["series"])
            json.dumps(result.for_ui, allow_nan=False)
        out[name] = result.for_model
    return out


def test_results_stay_under_8_kib_on_a_wide_dbc() -> None:
    trace, dbc = _wide_inputs(30_000)
    _, s = AskSession.analyze(trace, "asc", dbc=dbc, reference=trace)
    name0, sig0 = "Message000_" + "M" * 120, "Sig0_" + "S" * 120
    out = _check_sizes(s, name0, sig0)
    assert out["signal_stats"]["out_of_range_frames"] == 50  # every other block of 300 frames
    assert out["signal_stats"]["omitted"]["out_of_range"] == 40  # 50 runs, 10 listed
    assert out["when"]["count"] == 99 and len(out["when"]["changes"]) == 20
    assert out["find_signals"]["omitted"]["matches"] > 2000
    overview = out["overview"]  # 20 listed, then cut further to fit 8 KiB
    assert len(overview["messages"]) + overview["omitted"]["messages"] == 300
    assert out["message_timing"]["frames"] == 100


@pytest.mark.slow
def test_a_million_frames_stay_bounded() -> None:
    """1M frames over 300 wide messages (no reference, so compare_signal answers an error):
    every result stays under 8 KiB and every call answers within 2 s (tests/perf has the
    timing budgets of open and of a cold 1M-frame signal)."""
    import time

    trace, dbc = _wide_inputs(1_000_000)
    s = AskSession.open(trace, "asc", dbc=dbc, report={})
    del trace
    name0, sig0 = "Message000_" + "M" * 120, "Sig0_" + "S" * 120
    for name, args in _all_calls(name0, sig0):
        start = time.perf_counter()
        result = s.call(name, args)
        assert time.perf_counter() - start <= 2.0, name
        assert len(dumps(result.for_model).encode("utf-8")) <= MAX_RESULT_BYTES, name
        assert not result.is_error or name == "compare_signal", result.for_model
    stats = model(s, "signal_stats", {"message": name0, "signal": sig0})
    assert stats["n"] == 3334 and stats["out_of_range_frames"] == 1667


# ------------------------------------------------------------------ hostile traces
def _hostile() -> ModuleType:
    path = ROOT / "tests" / "fixtures" / "analysis" / "hostile.py"
    spec = importlib.util.spec_from_file_location("bw_hostile_ask", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


hostile = _hostile()
ASK_CASES = hostile.ask_cases()


@pytest.mark.parametrize("case", ASK_CASES, ids=[c.name for c in ASK_CASES])
def test_hostile_traces_answer_every_tool(case: object) -> None:
    assert hostile.run_ask_case(case, analysis, budget_factor=3.0) is None


# ------------------------------------------------------------------ the golden call sequence
def test_golden_call_sequence(session: AskSession) -> None:
    """tests/fixtures/analysis/sample/ask_calls.json: [name, args] calls on the sample session
    (`AskSession.analyze(**sample_inputs().as_kwargs())`); ask_results.json: each call with
    `for_model` and `for_ui`, canonical JSON. The browser check compares the same files.
    Regenerate with BW_UPDATE_GOLDEN=1 and review the diff."""
    calls = json.loads((SAMPLE / "ask_calls.json").read_text(encoding="utf-8"))
    results = [
        {"name": name, "args": args, **session.call(name, args).to_dict()} for name, args in calls
    ]
    text = json.dumps(results, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
    path = SAMPLE / "ask_results.json"
    if os.environ.get("BW_UPDATE_GOLDEN"):
        path.write_text(text + "\n", encoding="utf-8")
    assert text + "\n" == path.read_text(encoding="utf-8")
    assert {c[0] for c in calls} == set(NAMES)
