"""The built-in samples (docs/tools/TRACE_TRIAGE.md §6): deterministic inputs made in the
package, so the browser's sample gallery needs no download. These tests check the scenarios
themselves, frame by frame, with the package's own readers and decoder."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchwarden.analysis import AnalysisError, load_dbc, read_trace
from benchwarden.analysis.sample import SAMPLES, sample_inputs, sample_trace, samples_json


def _series(text: str, can_id: int, signal: str) -> list[tuple[float, float]]:
    dbc = load_dbc(sample_inputs().dbc)
    out = []
    for f in read_trace(text, "asc"):
        if f.can_id == can_id:
            values = dbc.decode(f)
            assert values is not None
            out.append((f.ts, values[signal]))
    return out


def test_the_sample_is_deterministic_and_has_four_inputs() -> None:
    a, b = sample_inputs(), sample_inputs()
    assert a == b
    assert (a.trace_name, a.reference_name, a.dbc_name, a.test_log_name) == (
        "failing_run.asc",
        "passing_run.asc",
        "powertrain.dbc",
        "junit.xml",
    )
    assert a.fmt == "asc" and a.test_log_fmt == "junit" and a.bitrate == 500_000
    assert a.trace.startswith("date Sat Oct 10 09:00:00.000 2026\n")
    kwargs = a.as_kwargs()
    assert kwargs["trace"] == a.trace and kwargs["test_log_fmt"] == "junit"


def test_the_dbc_defines_the_five_messages_of_the_scenario() -> None:
    dbc = load_dbc(sample_inputs().dbc)
    got = [(m.frame_id, m.name, m.sender, m.cycle_time_ms) for m in dbc.messages]
    assert got == [
        (0x100, "EngineStatus", "EngineECU", 10.0),
        (0x1A0, "BatteryMonitor", "PowerMgmt", 20.0),
        (0x200, "BrakeStatus", "BrakeCtrl", 20.0),
        (0x3A0, "DoorStatus", "BodyCtrl", 50.0),
        (0x6A0, "EngineBoot", "EngineECU", None),
    ]
    pressure = dbc.message(0x200, False).signals[0]  # type: ignore[union-attr]  # known id
    assert (pressure.name, pressure.minimum, pressure.maximum) == ("Pressure", 0, 200)
    assert pressure.choice_labels == ((255, "Invalid"),)


def test_the_failing_run_browns_out_and_resets_the_engine_ecu() -> None:
    s = sample_inputs()
    volts = dict(_series(s.trace, 0x1A0, "BattVoltage"))
    assert volts[12.23] == 10.0 and volts[12.25] == 6.4 and volts[12.39] == 6.4
    assert min(volts.values()) == 6.4
    engine = _series(s.trace, 0x100, "AliveCounter")
    times = [t for t, _ in engine]
    gap_start = max(t for t in times if t < 12.5)
    assert gap_start == 12.29 and min(t for t in times if t > 12.5) == 12.8
    assert dict(engine)[12.8] == 0 and dict(engine)[12.29] == 13
    boots = [f.ts for f in read_trace(s.trace, "asc") if f.can_id == 0x6A0]
    assert boots == [0.0, 12.8]
    pressure = _series(s.trace, 0x200, "Pressure")
    invalid = [t for t, v in pressure if v == 255]
    assert invalid[0] == 12.4 and invalid[-1] == 13.08 and len(invalid) == 35
    assert '<testcase classname="EngineStart" name="check_engine_running"' in s.test_log


def test_the_passing_run_only_dips_to_8_6_volts_and_reaches_run() -> None:
    s = sample_inputs()
    assert min(v for _, v in _series(s.reference, 0x1A0, "BattVoltage")) == 8.6
    states = _series(s.reference, 0x100, "EngineState")
    assert len(states) == 2000 and min(t for t, v in states if v == 2) == 12.7
    assert [f.ts for f in read_trace(s.reference, "asc") if f.can_id == 0x6A0] == [0.0]


def test_a_long_sample_trace_for_performance_runs() -> None:
    text = sample_trace(failing=True, duration_s=60.0)
    assert sum(1 for _ in read_trace(text, "asc")) == 6000 + 3000 + 3000 + 1200 + 2 - 50


# ------------------------------------------------------------------ the catalogue
def test_the_catalogue_lists_three_samples_with_their_files() -> None:
    assert [s.id for s in SAMPLES] == ["brownout", "busoff", "flash"]
    for s in SAMPLES:
        inputs = sample_inputs(s.id)
        assert s.files == (
            inputs.trace_name,
            inputs.reference_name,
            inputs.dbc_name,
            inputs.test_log_name,
        )
        assert s.title and len(s.title) <= 60 and s.story.endswith(".")
        assert len(s.story) <= 200 and "\n" not in s.story
    assert sample_inputs() == sample_inputs("brownout")
    assert sample_inputs("busoff") == sample_inputs("busoff")
    assert sample_inputs("flash").dbc_name == "bms.dbc"


def test_an_unknown_sample_is_refused_with_the_list() -> None:
    with pytest.raises(AnalysisError, match="no sample named 'nope'") as raised:
        sample_inputs("nope")
    assert raised.value.hint == "The samples are: brownout, busoff, flash."


def test_samples_json_is_the_catalogue() -> None:
    """schemas/analysis/samples.json is written by scripts/gen_docs.py (and checked there)."""
    path = Path(__file__).parents[3] / "schemas" / "analysis" / "samples.json"
    assert json.loads(path.read_text(encoding="utf-8")) == [
        {"id": s.id, "title": s.title, "story": s.story} for s in SAMPLES
    ]
    assert samples_json() == path.read_text(encoding="utf-8")


# ------------------------------------------------------------------ busoff
def _decoded(case: str, text: str, can_id: int, signal: str) -> list[tuple[float, float]]:
    dbc = load_dbc(sample_inputs(case).dbc)
    out = []
    for f in read_trace(text, "asc"):
        if f.can_id == can_id and not f.is_error:
            values = dbc.decode(f)
            assert values is not None
            out.append((f.ts, values[signal]))
    return out


def test_busoff_an_error_burst_then_chassis_ctrl_stays_silent() -> None:
    s = sample_inputs("busoff")
    assert s.dbc_name == "chassis.dbc"
    assert s.trace.startswith("date Sun Oct 11 14:00:00.000 2026\n")
    errors = [f.ts for f in read_trace(s.trace, "asc") if f.is_error]
    assert len(errors) == 32 and errors[0] == 8.0 and errors[-1] == 8.124
    speed = _decoded("busoff", s.trace, 0x0C8, "WheelSpeedFL")
    assert speed[-1] == (7.98, 30.0) and max(v for _, v in speed) == 30.0
    assert _decoded("busoff", s.trace, 0x0D0, "EscState")[-1][0] == 7.95
    others = [f.ts for f in read_trace(s.trace, "asc") if f.can_id == 0x100]
    assert others[-1] == 14.99  # the rest of the bus carries on
    assert not [f for f in read_trace(s.reference, "asc") if f.is_error]
    assert _decoded("busoff", s.reference, 0x0C8, "WheelSpeedFL")[-1] == (14.98, 30.0)
    assert 'name="check_wheel_speed"' in s.test_log and "<failure" in s.test_log


# ------------------------------------------------------------------ flash
def test_flash_the_new_firmware_never_sends_bms_limits() -> None:
    s = sample_inputs("flash")
    fail, ref = list(read_trace(s.trace, "asc")), list(read_trace(s.reference, "asc"))
    assert not [f for f in fail if f.can_id == 0x2F1]
    limits = [f.ts for f in ref if f.can_id == 0x2F1]
    assert limits[0] == 0.52 and len(limits) == 95
    assert _decoded("flash", s.trace, 0x6F0, "SwMajor") == [(0.0, 2.0)]
    assert _decoded("flash", s.reference, 0x6F0, "SwMinor") == [(0.0, 4.0)]
    current = _decoded("flash", s.reference, 0x310, "ChargeCurrent")
    assert max(v for _, v in current) == 16.0
    assert {v for _, v in _decoded("flash", s.trace, 0x310, "ChargeCurrent")} == {0.0}
    states = _decoded("flash", s.trace, 0x2F0, "BmsState")
    assert min(t for t, v in states if v == 2) == 0.52
    assert 'name="flash_bms_firmware"' in s.test_log and 'name="check_bms_limits"' in s.test_log
