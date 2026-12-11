"""Edge cases of the event detection of failure triage (docs/tools/TRACE_TRIAGE.md §4, the
rules in `failure.py`'s module docstring): the gap rule of `timing.py` applied to missing
frames, silences whose counter cannot be read (payload rows dropped, a short frame, a message
without frames around the silence, a multiplexed counter), the no-DBC counter guess with too
few frames or no counting field, boot messages that are too frequent or before the silence,
nodes without a cyclic message, one silence seen from two messages, separate silences without
a DBC, and cancelling between the analysis steps."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from benchwarden.analysis import AnalysisCancelled, Frame, Limits, analyze_failure, to_asc

DBC = """VERSION ""
NS_ :
BS_:
BU_: EngineECU PowerMgmt BrakeCtrl Diag X
BO_ 256 Engine: 8 EngineECU
 SG_ Alive : 0|4@1+ (1,0) [0|15] "" X
 SG_ Rpm : 8|16@1+ (1,0) [0|8000] "rpm" X
BO_ 257 EngineAux: 2 EngineECU
 SG_ Temp : 0|8@1+ (1,-40) [-40|150] "degC" X
BO_ 1536 EngineBoot: 1 EngineECU
 SG_ Version : 0|8@1+ (1,0) [0|0] "" X
BO_ 1537 EngineVersion: 1 EngineECU
 SG_ Build : 0|8@1+ (1,0) [0|0] "" X
BO_ 416 Power: 2 PowerMgmt
 SG_ KL30 : 0|16@1+ (0.001,0) [0|30] "V" X
BO_ 512 Brake: 2 BrakeCtrl
 SG_ Pressure : 0|8@1+ (1,0) [0|250] "bar" X
 SG_ Status : 8|8@1+ (1,0) [0|255] "" X
BO_ 1792 DiagResponse: 8 Diag
 SG_ Code : 0|8@1+ (1,0) [0|255] "" X
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 257 100;
BA_ "GenMsgCycleTime" BO_ 416 20;
BA_ "GenMsgCycleTime" BO_ 512 20;
VAL_ 512 Pressure 250 "Signal not available" ;
"""

# A node whose only counter is multiplexed: it cannot be decoded per column.
MUX_DBC = """VERSION ""
NS_ :
BS_:
BU_: MuxECU X
BO_ 768 Mux: 8 MuxECU
 SG_ Page M : 0|8@1+ (1,0) [0|255] "" X
 SG_ AliveCounter m1 : 8|4@1+ (1,0) [0|15] "" X
 SG_ Level : 16|8@1+ (1,0) [0|100] "" X
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 768 10;
"""

Payload = Callable[[int], bytes | None]  # time in ms -> payload, None: no frame
Gap = tuple[int, int]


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


def in_gap(t: int, gaps: tuple[Gap, ...]) -> bool:
    return any(a <= t < b for a, b in gaps)


def engine(*gaps: Gap, restart: bool = True, end: int = 3000) -> list[Frame]:
    """0x100 every 10 ms with a 4-bit counter in byte 0; `restart` makes the counter start
    again at 0 after each gap."""

    def fn(t: int) -> bytes | None:
        if in_gap(t, gaps):
            return None
        k = t // 10
        if restart:
            passed = [b for _, b in gaps if t >= b]
            if passed:
                k -= max(passed) // 10
        return bytes((k % 16, 0x20, 0x03, 0, 0, 0, 0, 0))

    return frames(0x100, 10, 0, end, fn)


def aux(*gaps: Gap, offset: int = 50, end: int = 3000) -> list[Frame]:
    """0x101 every 100 ms (a constant payload)."""
    return frames(0x101, 100, offset, end, lambda t: None if in_gap(t, gaps) else bytes((130, 0)))


def report(trace: bytes, **kwargs: Any) -> dict[str, Any]:
    out = analyze_failure(trace, "asc", **kwargs).to_dict()
    json.dumps(out, allow_nan=False)  # what JavaScript's JSON.parse accepts
    return out


def kinds(rep: dict[str, Any]) -> list[str]:
    return [c["kind"] for c in rep["causes"]]


def spans(rep: dict[str, Any], kind: str) -> list[tuple[float, float | None]]:
    return [(c["at_s"], c["until_s"]) for c in rep["causes"] if c["kind"] == kind]


# ------------------------------------------------------------------ missing frames (timing.py)
def test_missing_frames_follow_the_gap_rule_of_timing() -> None:
    """A gap followed by a short gap spans both (the schedule caught up): 26 + 4 ms at a 10 ms
    cycle is 1 frame missing; 16 + 4 ms is only a late frame; the last gap of the trace has no
    next gap and is judged alone (26 ms: 2 frames missing)."""
    times = [t for t in range(0, 3000, 10) if t not in (1000, 1010, 2000, 2990)]
    times += [1016, 2006, 3006]
    times.sort()
    trace = asc(
        [
            Frame(t / 1000, 0x100, bytes((i % 16, 0x20, 0x03, 0, 0, 0, 0, 0)), channel="1")
            for i, t in enumerate(times)
        ]
    )
    rep = report(trace, dbc=DBC, failure_time_s=2.5)
    assert kinds(rep) == ["message_missing", "message_missing"]
    assert spans(rep, "message_missing") == [(2.98, 3.006), (0.99, 1.016)]
    by_start = {c["at_s"]: c for c in rep["causes"]}
    assert by_start[0.99]["title"] == "Engine missing for 26 ms"
    assert {"label": "Missing", "value": "1 frame"} in by_start[0.99]["evidence"]
    assert {"label": "Missing", "value": "2 frames"} in by_start[2.98]["evidence"]
    assert all(c["at_s"] != 1.99 for c in rep["causes"])  # the late frame at 2.006 s


# ------------------------------------------------------------------ counters that can't be read
def test_a_silence_with_dropped_payload_rows_has_no_counter_evidence() -> None:
    """Past `max_payload_bytes` the rows are dropped: with a DBC the silence stays a
    node_silent; without a DBC a silence without a restart guess is only a gap."""
    trace = asc(engine((1500, 1800)), aux((1500, 1800)))
    small = Limits(max_payload_bytes=1)
    with_dbc = report(trace, dbc=DBC, failure_time_s=2.0, limits=small)
    assert kinds(with_dbc)[0] == "node_silent"
    assert spans(with_dbc, "node_silent") == [(1.49, 1.8)]
    assert "ecu_reset" not in kinds(with_dbc)
    without = report(trace, failure_time_s=2.0, limits=small)
    assert set(kinds(without)) == {"message_missing"}
    assert sorted(spans(without, "message_missing")) == [(1.45, 1.85), (1.49, 1.8)]


def test_a_short_frame_before_the_silence_hides_the_counter() -> None:
    """The frame at 1.49 s has 1 byte, shorter than the 8-byte DBC message: the counter can't
    be read from it, so the restart at 1.8 s is not seen and the silence is a node_silent."""
    full = engine((1500, 1800))
    short = [Frame(f.ts, f.can_id, f.data[:1], channel="1") if f.ts == 1.49 else f for f in full]
    rep = report(asc(short, aux((1500, 1800))), dbc=DBC, failure_time_s=2.0)
    assert spans(rep, "node_silent") == [(1.49, 1.8)]
    assert "ecu_reset" not in kinds(rep)
    assert rep["causes"][0]["title"] == "EngineECU went silent for 310 ms"


def test_a_message_without_frames_around_the_silence_cannot_show_a_restart() -> None:
    """EngineAux only starts sending at 1.85 s, after the silence: it has no frame before the
    silence to compare, and Engine's counter did not restart, so this is a node_silent."""
    trace = asc(engine((1500, 1800), restart=False), aux((0, 1800)))
    rep = report(trace, dbc=DBC, failure_time_s=2.0)
    assert spans(rep, "node_silent") == [(1.49, 1.8)]
    assert "ecu_reset" not in kinds(rep)
    assert {"label": "Messages", "value": "Engine and EngineAux"} in rep["causes"][0]["evidence"]


def test_a_multiplexed_counter_is_not_read() -> None:
    """A counter under a multiplexer switch is not decoded per column: the restart at 1.8 s
    is not evidence (events), and the signal checks skip that signal (sigchecks)."""

    def fn(t: int) -> bytes | None:
        if 1500 <= t < 1800:
            return None
        k = t // 10 - (180 if t >= 1800 else 0)
        return bytes((1, k % 16, 50, 0, 0, 0, 0, 0))

    rep = report(asc(frames(0x300, 10, 0, 3000, fn)), dbc=MUX_DBC, failure_time_s=2.0)
    assert spans(rep, "node_silent") == [(1.49, 1.8)]
    assert "ecu_reset" not in kinds(rep)
    assert rep["causes"][0]["node"] == "MuxECU"


# ------------------------------------------------------------------ the counter guess (no DBC)
def test_without_a_dbc_a_silence_needs_a_counting_field_to_be_a_reset() -> None:
    """No byte or nibble restarts near 0 after the gap (the counter carries on, the other
    bytes are constant): without a DBC such a gap is only message_missing, never a silence."""
    trace = asc(engine((1500, 1800), restart=False), aux((1500, 1800)))
    rep = report(trace, failure_time_s=2.0)
    assert set(kinds(rep)) == {"message_missing"}
    assert sorted(spans(rep, "message_missing")) == [(1.45, 1.85), (1.49, 1.8)]
    assert all(c["heuristic"] is False for c in rep["causes"])


def test_without_a_dbc_a_counter_guess_needs_at_least_8_frames_before_the_silence() -> None:
    """Engine sends 6 frames (0 to 50 ms), is silent until 400 ms and restarts its counter at
    0: too few frames to trust the guess, so no reset is reported."""
    trace = asc(engine((60, 400)), aux((60, 400)))
    rep = report(trace, failure_time_s=0.5)
    assert "ecu_reset" not in kinds(rep) and "node_silent" not in kinds(rep)
    assert (0.05, 0.4) in spans(rep, "message_missing")


def test_without_a_dbc_separate_silences_are_separate_resets() -> None:
    """Two silences that do not overlap (1.0 to 1.3 s and 2.0 to 2.3 s) are two ECU events,
    each with its own counter restart."""
    trace = asc(engine((1000, 1300), (2000, 2300)), aux((1000, 1300), (2000, 2300)))
    rep = report(trace, failure_time_s=2.5)
    assert sorted(spans(rep, "ecu_reset")) == [(0.99, 1.3), (1.99, 2.3)]
    resets = [c for c in rep["causes"] if c["kind"] == "ecu_reset"]
    assert all(c["heuristic"] and c["node"] is None for c in resets)
    assert {c["title"] for c in resets} == {
        "The ECU sending 0x100 and 0x101 reset (a guess: no DBC)"
    }


# ------------------------------------------------------------------ boot messages and nodes
def test_boot_evidence_needs_a_sparse_message_inside_the_window() -> None:
    """EngineBoot sent 6 times in a burst at 0 s is too frequent to be a start-up message and
    EngineVersion (once, at 0 s) is before the silence: neither is evidence of a reset."""
    boot = [Frame(0.0, 0x600, b"\x07", channel="1") for _ in range(6)]
    version = [Frame(0.0, 0x601, b"\x01", channel="1")]
    trace = asc(engine((1500, 1800), restart=False), aux((1500, 1800)), boot, version)
    rep = report(trace, dbc=DBC, failure_time_s=2.0)
    assert spans(rep, "node_silent") == [(1.49, 1.8)]
    assert "ecu_reset" not in kinds(rep)
    assert not any(e["label"] == "Boot message" for e in rep["causes"][0]["evidence"])


def test_a_node_without_a_cyclic_message_is_not_judged() -> None:
    """DiagResponse has no DBC cycle time and only 2 frames: its node Diag has nothing to be
    silent with, so 2 s between its frames is not a silence."""
    diag = [Frame(t, 0x700, bytes(8), channel="1") for t in (0.5, 2.5)]
    rep = report(asc(engine(), diag), dbc=DBC)
    assert kinds(rep) == []
    assert rep["failure"]["source"] == "none"


def test_the_same_silence_seen_from_two_messages_is_one_event() -> None:
    """Engine (10 ms) and EngineAux (100 ms) both send their last frame at 1.4 s and their
    next at 1.8 s: the slower message's view of the same silence is dropped."""
    trace = asc(engine((1410, 1800)), aux((1410, 1800), offset=0))
    rep = report(trace, dbc=DBC, failure_time_s=2.0)
    assert spans(rep, "ecu_reset") == [(1.4, 1.8)]
    assert "node_silent" not in kinds(rep)
    assert {"label": "Counter", "value": "Engine.Alive restarted at 0 (was 12)"} in (
        rep["causes"][0]["evidence"]
    )


# ------------------------------------------------------------------ cancelling between steps
def test_cancelling_between_the_analysis_steps_names_the_frames_read() -> None:
    """The reader reports once at its end (returning True there); the next call comes from
    the analysis itself, after reading, and returning False cancels it."""
    calls: list[int] = []

    def progress(n: int) -> bool:
        calls.append(n)
        return len(calls) < 2

    trace = asc(engine(), aux())
    with pytest.raises(AnalysisCancelled, match="cancelled after 330 frames"):
        analyze_failure(trace, "asc", dbc=DBC, progress=progress)
    assert calls == [330, 330]
