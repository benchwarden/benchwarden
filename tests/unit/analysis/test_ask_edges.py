"""Ask your trace, the edges (docs/tools/TRACE_TRIAGE.md §7): a result that cannot be cut to
8 KiB, tool names that are not strings, a node with two cyclic messages (a silence covered by
the other message, overlapping silences, messages that never come back), a second channel, a
hostile DBC scale that overflows floats, multiplexed and undecodable signals, frames shorter
than the DBC message, traces too large to keep their payloads, the signal cache's eviction,
windows without frames, signals without a range, and the suggested questions of thin reports.

The synthetic trace of `_node_inputs()` runs 10 s: Alpha (0x100) and Beta (0x101) are sent
every 10 ms by Ecu, Alpha is silent from 5.0 s to 6.0 s while Beta keeps sending, both stop
from 7.0 s to 8.0 s and for good after 9.0 s, and the first ten Beta frames are 4 bytes short.
Gamma (0x200, 20 ms, Other) is on channel 2 to 10.0 s: its first byte cycles 0, 1, 2, 3 under
a scale of 10^308 and an offset of -10^308, both written as integers, so the values are exact
integers: raw 3 gives 2 x 10^308, beyond any float, and raw 2 gives 10^308, a float, whose
labelled value `float(2) * 10^308 - 10^308` is computed in floats and is infinite. Delta
(0x201) is 16 bytes in the DBC and 8 in the trace, and Empty (0x300) has no signal.
"""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

import benchwarden.analysis.ask as ask_module
from benchwarden.analysis import AskSession, Limits, load_dbc, sample_inputs
from benchwarden.analysis.ask import MAX_RESULT_BYTES, dumps, suggested_questions

GENERIC = [
    "Which messages are on the bus, and how often are they sent?",
    "Are there gaps or silences in any message?",
    "Which ECUs went silent during the trace?",
]
_ASC_HEAD = ["date Sat Oct 10 09:00:00.000 2026", "base hex  timestamps absolute",
             "Begin Triggerblock Sat Oct 10 09:00:00.000 2026"]  # fmt: skip
_HUGE = "1" + "0" * 308  # 10^308 as an integer literal: the scale and the offset of Huge
_NODE_DBC = f"""VERSION ""
NS_ :
BS_:
BU_: Ecu Other
BO_ 256 Alpha: 8 Ecu
 SG_ Level : 0|8@1+ (1,0) [0|100] "V" Other
 SG_ Mode M : 8|8@1+ (1,0) [0|0] "" Other
 SG_ Muxed m0 : 16|8@1+ (1,0) [0|0] "" Other
BO_ 257 Beta: 8 Ecu
 SG_ Count : 0|8@1+ (1,0) [0|255] "" Other
BO_ 512 Gamma: 8 Other
 SG_ Huge : 0|8@1+ ({_HUGE},-{_HUGE}) [0|0] "" Ecu
 SG_ Parity : 8|8@1+ (1,0) [0|1] "" Ecu
BO_ 513 Delta: 16 Other
 SG_ Tail : 64|8@1+ (1,0) [0|0] "" Ecu
BO_ 768 Empty: 8 Other
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 257 10;
BA_ "GenMsgCycleTime" BO_ 512 20;
VAL_ 512 Huge 0 "Zero" 2 "Two" ;
"""


def _asc(frames: list[tuple[int, int, str, int, bytes]]) -> str:
    """An ASC trace of (time in µs, order, channel, id, payload) frames, in time order."""
    rows = list(_ASC_HEAD)
    for t_us, _, channel, can_id, data in sorted(frames):
        data_hex = " ".join(f"{b:02X}" for b in data)
        rows.append(f"{t_us / 1e6:.6f} {channel}  {can_id:X} Rx   d {len(data)} {data_hex}")
    rows.append("End TriggerBlock")
    return "\n".join(rows) + "\n"


def _node_inputs() -> tuple[str, str]:
    """The trace and the DBC of the module docstring."""
    frames: list[tuple[int, int, str, int, bytes]] = []
    for k in range(901):
        t = k * 10_000
        if not (500 < k < 600 or 700 < k < 800):
            frames.append((t, 0, "1", 0x100, bytes((k % 100, 0, 0, 0, 0, 0, 0, 0))))
        if not 700 < k < 800:
            data = bytes((k % 256, 0, 0, 0, 0, 0, 0, 0))
            frames.append((t, 1, "1", 0x101, data[:4] if k < 10 else data))
    for k in range(501):
        frames.append((k * 20_000, 2, "2", 0x200, bytes((k % 4, k % 2, 0, 0, 0, 0, 0, 0))))
    for k in range(5):  # Delta is 16 bytes in the DBC, 8 in the trace
        frames.append((k * 100_000, 3, "1", 0x201, bytes(8)))
    return _asc(frames), _NODE_DBC


def _long_node_dbc(nodes: int, name_chars: int) -> str:
    """`nodes` nodes with names of `name_chars` characters, 11 messages each (one more than
    overview lists per node, so every node has an `omitted` entry named after it)."""
    lines = ['VERSION ""', "NS_ :", "BS_:", "BU_:"]
    for n in range(nodes):
        node = f"N{n}_" + "x" * (name_chars - len(f"N{n}_"))
        for j in range(11):
            lines.append(f"BO_ {0x400 + 11 * n + j} M{n}_{j}: 8 {node}")
    return "\n".join(lines) + "\n"


@pytest.fixture(scope="module")
def session() -> AskSession:
    _, s = AskSession.analyze(**sample_inputs().as_kwargs())  # type: ignore[arg-type]  # str|int kwargs
    return s


@pytest.fixture(scope="module")
def node_session() -> AskSession:
    trace, dbc = _node_inputs()
    return AskSession.open(trace, "asc", dbc=dbc, report={})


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


# ------------------------------------------------------------------ results and names
def test_a_result_that_no_cut_brings_under_8_kib_is_an_error() -> None:
    """overview's `omitted` names each node whose messages were cut: with node names of 1500
    characters it alone passes 8 KiB, and `omitted` is never cut."""
    trace = _asc([(k * 10_000, 0, "1", 0x400, bytes(8)) for k in range(5)])
    s = AskSession.open(trace, "asc", dbc=_long_node_dbc(10, 1500), report={})
    out = error(s, "overview")
    assert out["error"] == "The result is too large to send."
    assert out["hint"] == "Narrow the window or ask for fewer items."
    small = AskSession.open(trace, "asc", dbc=_long_node_dbc(2, 40), report={})
    assert model(small, "overview")["omitted"] == {
        "nodes.N0_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx.messages": 1,
        "nodes.N1_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx.messages": 1,
    }


def test_tool_names_that_are_not_strings_are_described(session: AskSession) -> None:
    assert error(session, None)["error"] == 'There is no tool named "null".'
    assert error(session, {})["error"] == 'There is no tool named "an object".'
    assert error(session, [])["error"] == 'There is no tool named "a list".'
    assert error(session, b"overview")["error"] == 'There is no tool named "bytes".'
    assert error(session, 2.5)["error"] == 'There is no tool named "a number".'


# ------------------------------------------------------------------ the synthetic node
def test_a_node_with_two_cyclic_messages_shares_its_silences(node_session: AskSession) -> None:
    """A silence of one message during which the other sends is not the node's; the same
    silence of both is kept once; a message that never comes back ends with to_s null."""
    out = model(node_session, "node_activity", {"node": "ecu"})
    assert out["node"] == "Ecu" and out["window"] == [0.0, 10.0]
    assert out["silences"] == [
        {"from_s": 7.0, "to_s": 8.0, "ms": 1000.0},
        {"from_s": 9.0, "to_s": None, "ms": 1000.0},
    ]
    alpha, beta = out["messages"]
    assert alpha["message"] == {"name": "Alpha", "id": "0x100", "channel": "1"}
    assert (alpha["frames"], alpha["first_s"], alpha["last_s"]) == (703, 0.0, 9.0)
    assert alpha["silences"] == [
        {"from_s": 5.0, "to_s": 6.0, "ms": 1000.0},
        {"from_s": 7.0, "to_s": 8.0, "ms": 1000.0},
        {"from_s": 9.0, "to_s": None, "ms": 1000.0},
    ]
    assert beta["frames"] == 802 and beta["silences"] == alpha["silences"][1:]
    timing = model(node_session, "message_timing", {"message": "Alpha"})
    assert (timing["cycle_ms"], timing["cycle_source"], timing["observed_ms"]) == (10.0, "dbc",
                                                                                  10.0)  # fmt: skip
    assert timing["max_gap_ms"] == 1000.0 and timing["gaps_total"] == 3
    assert timing["gaps"] == [
        {"from_s": 5.0, "to_s": 6.0, "gap_ms": 1000.0, "missing": 99},
        {"from_s": 7.0, "to_s": 8.0, "gap_ms": 1000.0, "missing": 99},
        {"from_s": 9.0, "to_s": None, "gap_ms": 1000.0, "missing": 99},
    ]
    late = model(node_session, "message_timing", {"message": "Beta", "from_s": 9.5})
    assert late["frames"] == 0 and late["gaps"] == [
        {"from_s": 9.0, "to_s": None, "gap_ms": 1000.0, "missing": 99}
    ]


def test_a_second_channel_is_named_and_a_hostile_scale_keeps_finite_values(
    node_session: AskSession,
) -> None:
    """Gamma is on channel 2 (the trace has two). Under the integer scale 10^308 and offset
    -10^308 raw 3 is beyond any float and is left out; raw 2 is 10^308 exactly, but its
    labelled value (computed in floats) is infinite and becomes null."""
    out = model(node_session, "signal_stats", {"message": "Gamma", "signal": "Huge"})
    assert out["message"] == {"name": "Gamma", "id": "0x200", "channel": "2"}
    assert out["dbc_range"] is None and out["n"] == 376  # 501 frames, 125 with raw 3
    assert out["min"] == {"value": -1e308, "t_s": 0.0}
    assert out["max"] == {"value": 1e308, "t_s": 0.04}
    assert out["mean"] == -1e308 / 376 and out["changes"] == 375
    assert "out_of_range" not in out
    assert out["labelled"] == [  # a frame holds its value for at most one cycle (20 ms)
        {"value": -1e308, "label": "Zero", "frames": 126, "seconds": 2.5},
        {"value": None, "label": "Two", "frames": 125, "seconds": 2.5},
    ]
    text = dumps(out)
    assert "Infinity" not in text and "NaN" not in text
    parity = model(node_session, "signal_series", {"message": "0x200", "signal": "Parity",
                                                   "from_s": 0, "to_s": 0.1})  # fmt: skip
    assert parity["points"] == [[0.0, 0.0], [0.02, 1.0], [0.04, 0.0], [0.06, 1.0], [0.08, 0.0],
                                [0.1, 1.0]]  # fmt: skip


def test_a_mean_of_values_near_the_float_range_stays_finite() -> None:
    """400 Gamma frames all at raw 2 (10^308 exactly): the exact running sum of the values
    leaves the float range, but their mean is 10^308 and is reported, not an exception."""
    frames = [(k * 20_000, 0, "2", 0x200, bytes((2, 0, 0, 0, 0, 0, 0, 0))) for k in range(400)]
    s = AskSession.open(_asc(frames), "asc", dbc=_NODE_DBC, report={})
    out = model(s, "signal_stats", {"message": "Gamma", "signal": "Huge"})
    assert out["n"] == 400 and out["changes"] == 0
    assert math.isfinite(out["mean"]) and math.isclose(out["mean"], 1e308, rel_tol=1e-12)


def test_multiplexed_undecodable_and_short_frames(node_session: AskSession) -> None:
    muxed = error(node_session, "signal_stats", {"message": "Alpha", "signal": "Muxed"})
    assert muxed["error"] == "Alpha.Muxed is multiplexed and is not decoded."
    tail = error(node_session, "signal_stats", {"message": "Delta", "signal": "Tail"})
    assert tail["error"] == "Delta.Tail can't be decoded from these frames."
    assert tail["hint"] == "Its frames are shorter than the DBC message."
    mode = model(node_session, "signal_stats", {"message": "Alpha", "signal": "Mode"})
    assert mode["n"] == 703 and mode["max"]["value"] == 0.0
    # the first ten Beta frames are 4 bytes: Count is decoded from the 8-byte frames only
    count = model(node_session, "signal_stats", {"message": "Beta", "signal": "Count"})
    assert count["n"] == 792 and count["first"] == {"value": 10.0, "t_s": 0.1}
    plot = node_session.call("show_plot", {"series": [{"message": "Beta", "signal": "Count"}],
                                           "from_s": 0, "to_s": 0.2, "title": "t"})  # fmt: skip
    assert plot.for_ui is not None
    assert plot.for_ui["series"][0]["points"][:2] == [[0.1, 10.0], [0.11, 11.0]]


def test_a_message_without_signals_is_found_and_nothing_matched_says_so(
    node_session: AskSession, session: AskSession
) -> None:
    out = model(node_session, "find_signals", {"query": "empty"})
    assert out["matches"] == [
        {
            "message": "Empty",
            "id": "0x300",
            "sender": "Other",
            "signal": None,
            "cycle_ms": None,
            "in_trace": False,
        }
    ]
    assert "note" not in out
    nothing = model(session, "find_signals", {"query": "qzxwvk"})
    assert nothing["matches"] == []
    assert nothing["note"] == "Nothing matched. overview lists the nodes and messages."


# ------------------------------------------------------------------ payloads and the cache
def test_traces_too_large_to_keep_their_payloads() -> None:
    """Beyond Limits.max_payload_bytes the rows are dropped: the failing trace's signals are
    an error; a dropped reference only loses its ghost line in show_plot."""
    inputs = sample_inputs()
    dropped = AskSession.open(inputs.trace, "asc", dbc=inputs.dbc, report={},
                              limits=Limits(max_payload_bytes=100))  # fmt: skip
    out = error(dropped, "signal_stats", {"message": "BatteryMonitor", "signal": "BattVoltage"})
    assert out["error"] == "trace is too large to keep its signal values."
    assert out["hint"] == "Ask about message timing instead, or load a shorter trace."
    assert model(dropped, "message_timing", {"message": "BatteryMonitor"})["frames"] == 1000
    short = "\n".join([*inputs.trace.splitlines()[:300], "End TriggerBlock"]) + "\n"
    s = AskSession.open(short, "asc", dbc=inputs.dbc, reference=inputs.trace, report={},
                        limits=Limits(max_payload_bytes=5000))  # fmt: skip
    args = {"series": [{"message": "BatteryMonitor", "signal": "BattVoltage"}], "from_s": 0,
            "to_s": 1, "title": "t"}  # fmt: skip
    result = s.call("show_plot", args)
    assert not result.is_error and result.for_ui is not None
    [series] = result.for_ui["series"]
    assert len(series["points"]) == 50 and series["reference_points"] is None
    assert result.for_model["series"][0]["n"] == 50
    compare = error(s, "compare_signal", {"message": "BatteryMonitor", "signal": "BattVoltage"})
    assert compare["error"] == "reference is too large to keep its signal values."


def test_the_signal_cache_evicts_the_oldest_series(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_module, "CACHE_POINTS", 100)
    inputs = sample_inputs()
    s = AskSession.open(inputs.trace, "asc", dbc=inputs.dbc, report={})
    battery = {"message": "BatteryMonitor", "signal": "BattVoltage"}
    state = {"message": "EngineStatus", "signal": "EngineState"}
    first = model(s, "signal_stats", battery)
    assert len(s._cache) == 1
    second = model(s, "signal_stats", state)
    assert len(s._cache) == 1 and s._cached == 1950 * 3  # BattVoltage was dropped
    assert model(s, "signal_stats", battery) == first
    assert model(s, "signal_stats", state) == second


# ------------------------------------------------------------------ windows and values
def test_windows_without_frames_signals_without_a_range_and_numeric_strings(
    session: AskSession,
) -> None:
    empty = model(session, "signal_stats", {"message": "EngineStatus", "signal": "EngineState",
                                            "from_s": 12.4, "to_s": 12.6})  # fmt: skip
    assert empty["n"] == 0 and "min" not in empty and empty["window"] == [12.4, 12.6]
    boot = model(session, "signal_stats", {"message": "EngineBoot", "signal": "SwVersion"})
    assert boot["dbc_range"] is None and boot["n"] == 2
    assert "out_of_range" not in boot and "out_of_range_frames" not in boot
    assert boot["first"]["value"] == boot["last"]["value"] == 0x00030201
    low = model(session, "when", {"message": "BatteryMonitor", "signal": "BattVoltage",
                                  "op": "<", "value": " 9 "})  # fmt: skip
    assert low["condition"] == "BattVoltage < 9 V" and low["count"] == 1
    # the condition holds at the last frame: the span ends there
    high = model(session, "when", {"message": "BatteryMonitor", "signal": "BattVoltage",
                                   "op": ">=", "value": 12.6})  # fmt: skip
    assert high["spans"] == [
        {"from_s": 0.01, "to_s": 12.01, "frames": 600},
        {"from_s": 13.01, "to_s": 19.99, "frames": 350},
    ]


def test_show_plot_draws_a_repeated_series_once(session: AskSession) -> None:
    series = [{"message": "BatteryMonitor", "signal": "BattVoltage"},
              {"message": "0x1A0", "signal": "battvoltage"},
              {"message": "EngineStatus", "signal": "EngineState"}]  # fmt: skip
    result = session.call("show_plot", {"series": series, "from_s": 12, "to_s": 13, "title": "t"})
    assert not result.is_error and result.for_ui is not None
    assert [x["signal"] for x in result.for_model["series"]] == ["BattVoltage", "EngineState"]
    assert [x["signal"] for x in result.for_ui["series"]] == ["BattVoltage", "EngineState"]


def test_extended_ids_in_report_messages_are_marked() -> None:
    inputs = sample_inputs()
    report = {
        "causes": [{"kind": "message_missing", "rank": 1,
                    "message": {"id": 0x18FF0000, "extended": True, "name": "Ext"}}],
        "timeline": [{"t_s": 1.0, "kind": "message_missing",
                      "message": {"id": 0x18FF0000, "extended": True, "name": "Ext"}}],
    }  # fmt: skip
    s = AskSession.open(inputs.trace, "asc", dbc=inputs.dbc, report=report)
    expected = {"name": "Ext", "id": "0x18FF0000", "extended": True}
    assert model(s, "overview")["causes"][0]["message"] == expected
    assert model(s, "events")["events"][0]["message"] == expected
    assert "extended" not in json.dumps(model(s, "events", {"from_s": 2}))


# ------------------------------------------------------------------ suggested questions
def test_the_session_suggests_questions_with_the_dbc_senders(session: AskSession) -> None:
    questions = session.suggested_questions()
    assert questions == suggested_questions(session.report(), dbc=load_dbc(sample_inputs().dbc))
    assert questions[0] == "What did BrakeCtrl send in the 2 s before EngineECU reset?"


def test_suggested_questions_of_thin_reports() -> None:
    reset_alone = {
        "causes": [
            {"kind": "ecu_reset", "node": "EngineECU", "message": "EngineStatus"},
            {"kind": "signal_out_of_range", "node": None, "message": None},
        ]
    }
    assert suggested_questions(reset_alone) == [
        "What happened in the 2 s before EngineECU reset?",
        "Which messages stopped when EngineECU reset?",
        GENERIC[0],
    ]
    missing = {"causes": [{"kind": "message_missing", "message": {"id": 512, "name": "Brake"}}]}
    assert suggested_questions(missing) == ["When did Brake stop, and for how long?", *GENERIC[:2]]
    brake = {"id": 512, "name": "BrakeStatus"}
    twice = {
        "causes": [
            {"kind": "signal_out_of_range", "signal": "Pressure", "message": brake,
             "at_s": None},
            {"kind": "signal_stuck", "signal": "Pressure", "message": brake},
        ]
    }  # fmt: skip
    assert suggested_questions(twice) == [
        "Plot Pressure over the whole trace",
        "When was BrakeStatus.Pressure outside its normal values?",
        GENERIC[0],
    ]
    timed = {"causes": [{"kind": "signal_stuck", "signal": "Pressure", "message": brake,
                         "at_s": 12.4, "until_s": 13.1}]}  # fmt: skip
    assert suggested_questions(timed)[0] == "Plot Pressure from 11.4 s to 13.6 s"
