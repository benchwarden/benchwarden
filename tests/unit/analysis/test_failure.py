"""Failure triage, "why did my test fail?" (docs/tools/TRACE_TRIAGE.md §4): each cause kind on
small synthetic traces with hand-computed times, the failure-time precedence, ranking, the
verdict and the bug report, bounds, progress and cancellation."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from benchwarden.analysis import (
    AnalysisCancelled,
    AnalysisError,
    Frame,
    Limits,
    analyze_failure,
    sample_inputs,
    to_asc,
)
from benchwarden.analysis.dbc import SignalInfo
from benchwarden.analysis.signals import downsample, supply_factor

DBC = """VERSION ""
NS_ :
BS_:
BU_: EngineECU EngineAux PowerMgmt BrakeCtrl X
BO_ 256 Engine: 8 EngineECU
 SG_ Alive : 0|4@1+ (1,0) [0|15] "" X
 SG_ Rpm : 8|16@1+ (1,0) [0|8000] "rpm" X
BO_ 257 EngineAux: 2 EngineECU
 SG_ Temp : 0|8@1+ (1,-40) [-40|150] "degC" X
BO_ 1536 EngineBoot: 1 EngineECU
 SG_ Version : 0|8@1+ (1,0) [0|0] "" X
BO_ 416 Power: 2 PowerMgmt
 SG_ KL30 : 0|16@1+ (0.001,0) [0|30] "V" X
BO_ 512 Brake: 2 BrakeCtrl
 SG_ Pressure : 0|8@1+ (1,0) [0|250] "bar" X
 SG_ Status : 8|8@1+ (1,0) [0|255] "" X
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 257 100;
BA_ "GenMsgCycleTime" BO_ 416 20;
BA_ "GenMsgCycleTime" BO_ 512 20;
VAL_ 512 Pressure 250 "Signal not available" ;
"""

Payload = Callable[[int], bytes | None]  # time in ms -> payload, None: no frame


def frames(can_id: int, period_ms: int, offset_ms: int, end_ms: int, fn: Payload) -> list[Frame]:
    out = []
    for t in range(offset_ms, end_ms, period_ms):
        data = fn(t)
        if data is not None:
            out.append(Frame(t / 1000, can_id, data, channel="1"))
    return out


def asc(*groups: list[Frame]) -> bytes:
    items = sorted((f for g in groups for f in g), key=lambda f: (f.ts, f.can_id))
    return to_asc(items)


def engine(gap: tuple[int, int] | None, *, restart: bool = True, end: int = 3000) -> list[Frame]:
    def fn(t: int) -> bytes | None:
        if gap is not None and gap[0] <= t < gap[1]:
            return None
        k = t // 10
        if gap is not None and t >= gap[1] and restart:
            k -= gap[1] // 10
        return bytes((k % 16, 0x20, 0x03, 0, 0, 0, 0, 0))

    return frames(0x100, 10, 0, end, fn)


def aux(gap: tuple[int, int] | None, end: int = 3000) -> list[Frame]:
    def fn(t: int) -> bytes | None:
        return None if gap is not None and gap[0] <= t < gap[1] else bytes((130, 0))

    return frames(0x101, 100, 50, end, fn)


def power(volts: Callable[[int], float], end: int = 3000) -> list[Frame]:
    return frames(0x1A0, 20, 5, end, lambda t: round(volts(t) * 1000).to_bytes(2, "little"))


def report(trace: bytes, **kwargs: Any) -> dict[str, Any]:
    out = analyze_failure(trace, "asc", **kwargs).to_dict()
    json.dumps(out, allow_nan=False)  # what JavaScript's JSON.parse accepts
    return out


def kinds(rep: dict[str, Any]) -> list[str]:
    return [c["kind"] for c in rep["causes"]]


# ------------------------------------------------------------------ the sample (§6)
def test_the_sample_ranks_the_reset_first_and_the_invalid_brake_pressure_second() -> None:
    rep = analyze_failure(**sample_inputs().as_kwargs()).to_dict()  # type: ignore[arg-type]
    assert rep["schema_version"] == 1 and rep["kind"] == "failure_report"
    assert rep["failure"] == {
        "time_s": 12.6,
        "source": "test_log",
        "step": "check_engine_running",
        "message": "EngineState != RUN",
    }
    top, second, third = rep["causes"][:3]
    assert (top["kind"], top["node"], top["at_s"], top["until_s"]) == (
        "ecu_reset",
        "EngineECU",
        12.29,
        12.8,
    )
    assert top["title"] == "EngineECU reset 40 ms after the supply fell to 6.4 V"
    assert top["relation_to_failure"] == "310 ms before the failure"
    assert top["message"] == {"id": 256, "extended": False, "channel": "1", "name": "EngineStatus"}
    assert top["signal"] == "AliveCounter"
    assert (second["kind"], second["signal"], second["at_s"], second["until_s"]) == (
        "signal_out_of_range",
        "Pressure",
        12.4,
        13.1,
    )
    assert second["title"] == "BrakeStatus.Pressure invalid (255)"
    assert (third["kind"], third["at_s"], third["signal"]) == ("supply_dip", 12.25, "BattVoltage")
    assert rep["verdict"]["cause_kind"] == "ecu_reset"
    assert rep["verdict"]["confidence"] == "high"
    assert rep["verdict"]["headline"] == (
        "EngineECU reset 40 ms after the supply fell to 6.4 V, 310 ms before "
        "check_engine_running failed."
    )
    assert rep["bug_report"]["title"] == (
        "EngineECU resets during crank_engine at 6.4 V supply "
        "(check_engine_running failed at 12.60 s)"
    )
    assert [s["name"] for s in rep["steps"]] == ["power_on", "crank_engine", "check_engine_running"]
    assert rep["inputs"]["trace"]["name"] == "failing_run.asc"
    assert rep["comparison"]["reference_name"] == "passing_run.asc"


# ------------------------------------------------------------------ resets and silences
def test_a_node_that_goes_silent_and_restarts_its_counter_has_reset() -> None:
    trace = asc(engine((1500, 1800)), aux((1500, 1800)), power(lambda t: 12.0))
    rep = report(trace, dbc=DBC, failure_time_s=2.0)
    top = rep["causes"][0]
    assert (top["kind"], top["node"], top["at_s"], top["until_s"]) == (
        "ecu_reset",
        "EngineECU",
        1.49,
        1.8,
    )
    assert top["relation_to_failure"] == "510 ms before the failure"
    assert {"label": "Counter", "value": "Engine.Alive restarted at 0 (was 5)"} in top["evidence"]
    assert top["heuristic"] is False
    assert rep["failure"]["source"] == "user"
    assert "message_missing" not in kinds(rep)  # the gaps are part of the reset
    assert rep["verdict"]["confidence"] == "high"


def test_a_boot_message_alone_is_restart_evidence() -> None:
    boot = [Frame(0.0, 0x600, b"\x07", channel="1"), Frame(1.8, 0x600, b"\x07", channel="1")]
    trace = asc(engine((1500, 1800), restart=False), aux((1500, 1800)), boot)
    top = report(trace, dbc=DBC, failure_time_s=2.0)["causes"][0]
    assert top["kind"] == "ecu_reset"
    assert {"label": "Boot message", "value": "EngineBoot at 1.80 s"} in top["evidence"]


def test_a_silence_without_a_restart_is_node_silent() -> None:
    trace = asc(engine((1500, 1800), restart=False), aux((1500, 1800)))
    top = report(trace, dbc=DBC, failure_time_s=2.0)["causes"][0]
    assert (top["kind"], top["at_s"], top["until_s"]) == ("node_silent", 1.49, 1.8)
    assert top["title"] == "EngineECU went silent for 310 ms"


def test_message_level_causes_plot_a_telling_signal_of_their_message() -> None:
    """A silence or gap has no signal of its own: the plot shows the message's best signal
    (a unit and a DBC range, not a counter or checksum), with the event marked."""
    silent = report(asc(engine((1500, 1800), restart=False), aux((1500, 1800))), dbc=DBC,
                    failure_time_s=2.0)  # fmt: skip
    [plot] = [p for p in silent["signals"] if p["message"]["name"] == "Engine"]
    assert (plot["signal"], plot["unit"]) == ("Rpm", "rpm")  # not the Alive counter
    assert {"from_s": 1.49, "to_s": 1.8, "kind": "node_silent", "label": "silent"} in plot["marks"]
    gap = report(asc(engine((1500, 1800), restart=True), aux(None)), dbc=DBC, failure_time_s=2.0)
    [plot] = [p for p in gap["signals"] if p["message"]["name"] == "Engine"]
    assert plot["signal"] == "Rpm" and plot["reference_points"] is None
    assert [m["kind"] for m in plot["marks"]] == ["message_missing"]
    assert (plot["marks"][0]["from_s"], plot["marks"][0]["to_s"]) == (1.49, 1.8)


def test_a_node_silent_to_the_end_is_the_inferred_failure() -> None:
    trace = asc(engine(None, end=2000), aux(None, end=2000), power(lambda t: 12.0))
    rep = report(trace, dbc=DBC)
    top = rep["causes"][0]
    assert (top["kind"], top["at_s"], top["until_s"]) == ("node_silent", 1.99, None)
    assert top["title"] == "EngineECU went silent until the end of the trace"
    assert rep["failure"]["source"] == "inferred" and rep["failure"]["time_s"] == 1.99
    assert rep["verdict"]["confidence"] == "medium"


def test_a_slower_message_still_sending_means_the_node_is_alive() -> None:
    trace = asc(engine((1500, 1800), restart=True), aux(None))
    rep = report(trace, dbc=DBC, failure_time_s=2.0)
    assert "ecu_reset" not in kinds(rep) and "node_silent" not in kinds(rep)
    missing = next(c for c in rep["causes"] if c["kind"] == "message_missing")
    assert (missing["at_s"], missing["until_s"], missing["message"]["name"]) == (
        1.49,
        1.8,
        "Engine",
    )


def test_without_a_dbc_a_reset_is_a_heuristic_guess() -> None:
    trace = asc(engine((1500, 1800)), aux((1500, 1800)))
    rep = report(trace, failure_time_s=2.0)
    top = rep["causes"][0]
    assert (top["kind"], top["node"], top["heuristic"], top["at_s"]) == (
        "ecu_reset",
        None,
        True,
        1.49,
    )
    assert top["title"] == "The ECU sending 0x100 and 0x101 reset (a guess: no DBC)"
    assert {
        "label": "Counter",
        "value": "0x100 byte 0 (low 4 bits) restarted at 0 (was 5)",
    } in top["evidence"]
    assert rep["verdict"]["confidence"] == "medium"


# ------------------------------------------------------------------ signals
def test_supply_names() -> None:
    def sig(name: str, unit: str) -> SignalInfo:
        return SignalInfo(name=name, length=16, is_signed=False, unit=unit)

    assert supply_factor(sig("KL30", "V")) == 1.0
    assert supply_factor(sig("BattVoltage", "V")) == 1.0
    assert supply_factor(sig("Batt_U", "V")) == 1.0
    assert supply_factor(sig("VBat", "")) == 1.0
    assert supply_factor(sig("UBatt_Raw", "mV")) == 0.001
    assert supply_factor(sig("BatteryTemp", "degC")) is None
    assert supply_factor(sig("Batt_U", "")) is None  # batt alone needs volts
    assert supply_factor(sig("Voltmeter", "V")) is None  # whole words
    assert supply_factor(sig("SupplyMode", "")) is None


def test_supply_dips_below_9_volts_or_by_more_than_2_volts() -> None:
    def volts(t: int) -> float:
        if 1000 <= t < 1200:
            return 11.0  # a 2.5 V step, above 9 V
        if 2000 <= t < 2100:
            return 8.5
        return 13.5

    rep = report(asc(engine(None), power(volts)), dbc=DBC, failure_time_s=2.5)
    dips = [c for c in rep["causes"] if c["kind"] == "supply_dip"]
    assert [(d["at_s"], d["until_s"], d["title"]) for d in dips] == [
        (2.005, 2.105, "Supply fell to 8.5 V"),
        (1.005, 1.205, "Supply fell to 11 V"),
    ]
    assert {"label": "Lowest", "value": "8.5 V at 2.005 s"} in dips[0]["evidence"]
    assert rep["failure"]["source"] == "user"


def test_a_supply_that_is_not_12_volts_is_not_judged() -> None:
    rep = report(asc(power(lambda t: 5.0 if t < 1000 else 3.0)), dbc=DBC, failure_time_s=1.5)
    assert "supply_dip" not in kinds(rep)


def brake(fn: Callable[[int], int]) -> list[Frame]:
    return frames(0x200, 20, 0, 3000, lambda t: bytes((fn(t), (t // 20) % 256)))


def test_out_of_range_and_stuck_at_a_labelled_value() -> None:
    def pressure(t: int) -> int:
        if 1000 <= t < 1100:
            return 255  # out of [0, 250], no label
        if 2000 <= t < 2500:
            return 250  # in range, labelled "Signal not available"
        return 10 + (t // 20) % 5

    rep = report(asc(brake(pressure)), dbc=DBC, failure_time_s=2.6)
    by_kind = {c["kind"]: c for c in rep["causes"]}
    stuck = by_kind["signal_stuck"]
    assert (stuck["at_s"], stuck["until_s"], stuck["title"]) == (
        2.0,
        2.5,
        "Brake.Pressure stuck at 250 bar (Signal not available)",
    )
    oor = by_kind["signal_out_of_range"]
    assert (oor["at_s"], oor["until_s"], oor["title"]) == (
        1.0,
        1.1,
        "Brake.Pressure out of range (255 bar; DBC range 0 to 250 bar)",
    )
    assert {"label": "Duration", "value": "100 ms, 5 frames"} in oor["evidence"]
    plot = next(s for s in rep["signals"] if s["signal"] == "Pressure")
    assert (plot["dbc_min"], plot["dbc_max"], plot["unit"]) == (0, 250, "bar")
    assert {"from_s": 2.0, "to_s": 2.5, "kind": "signal_stuck", "label": "stuck at 250 bar"} in (
        plot["marks"]
    )


def test_stuck_at_a_dbc_limit_the_passing_run_never_reached() -> None:
    def normal(t: int) -> int:
        return 10 + (t // 20) % 5

    def failing(t: int) -> int:
        return 0 if 2000 <= t < 2500 else normal(t)

    rep = report(asc(brake(failing)), dbc=DBC, reference=asc(brake(normal)), failure_time_s=2.6)
    stuck = next(c for c in rep["causes"] if c["kind"] == "signal_stuck")
    assert (stuck["at_s"], stuck["until_s"], stuck["title"]) == (
        2.0,
        2.5,
        "Brake.Pressure stuck at 0 bar",
    )
    assert {"label": "Passing run", "value": "10 to 14 bar"} in stuck["evidence"]
    alone = report(asc(brake(failing)), dbc=DBC, failure_time_s=2.6)
    assert "signal_stuck" not in kinds(alone)  # 0 bar alone is a normal value


def test_error_frames_clustered_within_100_ms_are_a_burst() -> None:
    errors = [Frame(t, 0, is_error=True, channel="1") for t in (1.0, 1.02, 1.05, 1.09, 1.1, 2.5)]
    rep = report(asc(engine(None), errors), dbc=DBC, failure_time_s=1.2)
    bursts = [c for c in rep["causes"] if c["kind"] == "error_burst"]
    assert [(b["at_s"], b["until_s"], b["title"]) for b in bursts] == [
        (1.0, 1.1, "5 error frames in 100 ms")
    ]


# ------------------------------------------------------------------ failure time
JUNIT = (
    "<testsuite><testcase name='step_a' trace_time_s='1.0'/>"
    "<testcase name='check' trace_time_s='2.0'><failure message='nope'/></testcase></testsuite>"
)


def test_failure_time_precedence() -> None:
    trace = asc(engine((1500, 1800)), aux((1500, 1800)))
    user = report(trace, dbc=DBC, test_log=JUNIT, failure_time_s=2.5)["failure"]
    assert user == {"time_s": 2.5, "source": "user", "step": "check", "message": "nope"}
    log = report(trace, dbc=DBC, test_log=JUNIT)["failure"]
    assert log == {"time_s": 2.0, "source": "test_log", "step": "check", "message": "nope"}
    untimed = "<testsuite><testcase name='check'><failure message='nope'/></testcase></testsuite>"
    inferred = report(trace, dbc=DBC, test_log=untimed)["failure"]
    assert inferred == {"time_s": 1.49, "source": "inferred", "step": "check", "message": "nope"}
    quiet = asc(power(lambda t: 12.0))
    none = report(quiet, dbc=DBC)
    assert none["failure"] == {"time_s": None, "source": "none", "step": None, "message": None}
    assert none["verdict"]["confidence"] == "low" and none["verdict"]["cause_kind"] is None
    assert none["verdict"]["headline"].startswith("No clear cause")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 1e11])
def test_a_failure_time_must_be_a_finite_number(bad: float) -> None:
    with pytest.raises(AnalysisError, match="failure time"):
        analyze_failure(asc(power(lambda t: 12.0)), "asc", failure_time_s=bad)


# ------------------------------------------------------------------ bounds, progress, output
def test_downsampling_keeps_every_bucket_min_and_max() -> None:
    stamps = [i * 0.001 for i in range(10_000)]
    values = [0.0] * 10_000
    values[4321] = 9.0  # a one-sample spike
    values[7000] = -3.0
    points = downsample(stamps, values, 600)
    assert len(points) <= 600 and (stamps[4321], 9.0) in points and (7.0, -3.0) in points
    assert [p[0] for p in points] == sorted(p[0] for p in points)
    assert downsample(stamps[:5], values[:5], 600) == list(zip(stamps[:5], values[:5], strict=True))


def test_output_limits() -> None:
    errors = [Frame(i * 0.3 + j * 0.01, 0, is_error=True) for i in range(40) for j in range(3)]
    lim = Limits(max_causes=2, max_timeline_events=5, max_signals=1, max_signal_points=10)
    rep = report(asc(power(lambda t: 12.0, end=13000), errors), dbc=DBC, limits=lim)
    assert len(rep["causes"]) == 2 and rep["omitted"]["causes"] == 38
    assert len(rep["timeline"]) == 5 and rep["omitted"]["timeline_events"] == 35


def test_progress_covers_both_traces_and_can_cancel() -> None:
    s = sample_inputs()
    seen: list[int] = []
    analyze_failure(
        s.trace, "asc", reference=s.reference, limits=Limits(progress_every=1000),
        progress=lambda n: seen.append(n),
    )  # fmt: skip
    assert seen == sorted(seen) and seen[-1] == 4352 + 4401
    with pytest.raises(AnalysisCancelled):
        analyze_failure(
            s.trace, "asc", reference=s.reference, limits=Limits(progress_every=1000),
            progress=lambda n: n < 5000,
        )  # fmt: skip


def _reference_series(signal: str, window: list[float]) -> list[tuple[float, float]]:
    """The sample's passing run of `signal`, decoded frame by frame, inside `window`."""
    from benchwarden.analysis import load_dbc, read_trace

    s = sample_inputs()
    dbc = load_dbc(s.dbc)
    out = []
    for f in read_trace(s.reference, "asc"):
        values = dbc.decode(f)
        if values and signal in values and window[0] <= f.ts <= window[1]:
            out.append((f.ts, float(values[signal])))
    return out


def test_signals_carry_the_passing_run_over_the_same_window() -> None:
    rep = analyze_failure(**sample_inputs().as_kwargs()).to_dict()  # type: ignore[arg-type]
    volts = next(p for p in rep["signals"] if p["signal"] == "BattVoltage")
    expected = _reference_series("BattVoltage", volts["window"])
    assert volts["reference_points"] == [[t, v] for t, v in expected]
    assert min(v for _, v in volts["reference_points"]) == 8.6
    assert min(v for _, v in volts["points"]) == 6.4
    for plot in rep["signals"]:
        assert plot["reference_points"], plot["signal"]  # every plotted signal is in the reference
    small = analyze_failure(
        **sample_inputs().as_kwargs(),  # type: ignore[arg-type]  # str|int kwargs
        limits=Limits(max_signal_points=10),
    ).to_dict()
    ghost = next(p for p in small["signals"] if p["signal"] == "BattVoltage")["reference_points"]
    assert len(ghost) <= 10 and min(v for _, v in ghost) == 8.6  # min/max-preserving
    assert max(v for _, v in ghost) == 14.0


def test_reference_points_are_null_without_a_reference_or_the_message_there() -> None:
    s = sample_inputs()
    alone = analyze_failure(s.trace, "asc", dbc=s.dbc, test_log=s.test_log).to_dict()
    assert alone["signals"] and all(p["reference_points"] is None for p in alone["signals"])
    no_brake = "\n".join(x for x in s.reference.splitlines() if " 200 " not in x) + "\n"
    rep = analyze_failure(
        s.trace, "asc", dbc=s.dbc, reference=no_brake, test_log=s.test_log
    ).to_dict()
    ghosts = {p["signal"]: p["reference_points"] for p in rep["signals"]}
    assert ghosts["Pressure"] is None and ghosts["BattVoltage"]


def test_on_stage_names_the_real_steps_in_order() -> None:
    from benchwarden.analysis import AskSession

    kwargs: dict[str, Any] = dict(sample_inputs().as_kwargs())
    stages: list[str] = []
    rep = analyze_failure(**kwargs, on_stage=stages.append)
    assert stages == ["reading", "events", "decoding", "comparing", "ranking"]
    assert rep.to_dict() == analyze_failure(**kwargs).to_dict()
    bare: list[str] = []
    analyze_failure(kwargs["trace"], "asc", on_stage=bare.append)  # no DBC, no reference
    assert bare == ["reading", "events", "ranking"]
    seen: list[str] = []
    report, _ = AskSession.analyze(**kwargs, on_stage=seen.append)
    assert seen == stages and report.to_dict() == rep.to_dict()

    def stop(name: str) -> None:
        if name == "comparing":
            raise AnalysisCancelled("Stopped.", hint="Start it again.")

    with pytest.raises(AnalysisCancelled):
        analyze_failure(**kwargs, on_stage=stop)


def test_the_report_is_deterministic() -> None:
    kwargs = sample_inputs().as_kwargs()
    a = json.dumps(analyze_failure(**kwargs).to_dict(), sort_keys=True)  # type: ignore[arg-type]
    b = json.dumps(analyze_failure(**kwargs).to_dict(), sort_keys=True)  # type: ignore[arg-type]
    assert a == b


# ------------------------------------------------------------------ time axes and edge cases
START = 1_791_622_800.0  # 2026-10-10 09:00:00 UTC, the dates of the logs below
ISO_LOG = "2026-10-10T09:00:02.000 FAIL check: nope\n"


def ordered(*groups: list[Frame]) -> list[Frame]:
    return sorted((f for g in groups for f in g), key=lambda f: (f.ts, f.can_id))


def test_a_csv_of_unix_times_is_shifted_to_zero_and_aligns_iso_logs() -> None:
    rows = ["timestamp,id,data_hex,channel"]
    for f in ordered(engine((1500, 1800)), aux((1500, 1800))):
        rows.append(f"{START + f.ts:.6f},0x{f.can_id:X},{f.data.hex()},1")
    out = analyze_failure("\n".join(rows) + "\n", "csv", dbc=DBC, test_log=ISO_LOG).to_dict()
    assert out["failure"] == {"time_s": 2.0, "source": "test_log", "step": "check",
                              "message": "nope"}  # fmt: skip
    assert (out["causes"][0]["kind"], out["causes"][0]["at_s"]) == ("ecu_reset", 1.49)
    assert out["inputs"]["trace"]["duration_s"] == 2.99


def test_a_blf_start_time_aligns_iso_logs() -> None:
    import can

    from tests.unit.analysis.test_load_dbc import blf_of

    messages = [
        can.Message(
            timestamp=START + f.ts, arbitration_id=f.can_id, is_extended_id=False, data=f.data
        )
        for f in ordered(engine((1500, 1800)), aux((1500, 1800)))
    ]
    out = analyze_failure(blf_of(messages), "blf", dbc=DBC, test_log=ISO_LOG).to_dict()
    assert out["failure"]["time_s"] == 2.0 and out["failure"]["source"] == "test_log"
    assert out["causes"][0]["at_s"] == 1.49


def test_empty_and_odd_traces_give_a_report() -> None:
    empty = analyze_failure(to_asc([]), "asc", dbc=DBC, reference=to_asc([])).to_dict()
    assert empty["causes"] == [] and empty["verdict"]["confidence"] == "low"
    assert empty["inputs"]["trace"]["frames"] == 0 and empty["signals"] == []
    errors = [Frame(1.0 + i * 0.01, 0, is_error=True) for i in range(20)]
    only = report(to_asc(errors), dbc=DBC)
    assert kinds(only) == ["error_burst"] and only["failure"]["source"] == "inferred"
    zero_scale = DBC.replace("(0.001,0) [0|30]", "(0,0) [0|30]")
    varied = asc(engine(None), power(lambda t: 11.0 + t % 100 / 100))
    report(asc(engine(None), power(lambda t: 12.0)), dbc=zero_scale, reference=varied)


def test_inputs_may_be_memoryviews_and_a_loaded_dbc() -> None:
    from benchwarden.analysis import load_dbc

    s = sample_inputs()
    view = analyze_failure(
        memoryview(s.trace.encode()), "asc", dbc=load_dbc(s.dbc),
        reference=memoryview(s.reference.encode()), test_log=memoryview(s.test_log.encode()),
    ).to_dict()  # fmt: skip
    assert view["causes"][0]["kind"] == "ecu_reset" and view["failure"]["source"] == "test_log"
