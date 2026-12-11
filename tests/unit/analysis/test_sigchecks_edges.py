"""Edge cases of the signal checks of failure triage (docs/tools/TRACE_TRIAGE.md §4, the rules
in `failure.py`'s module docstring): the same id on two channels, a Motorola signal out of
range, float signals, the two conditions of a stuck run (the signal changed before it or in
the reference; the rest of the message changed or the reference varied), a supply dip that
keeps falling, one that never recovers, and the cap of 50 dips per signal."""

from __future__ import annotations

import json
import struct
from collections.abc import Callable
from typing import Any

from benchwarden.analysis import Frame, Limits, analyze_failure, to_asc

DBC = """VERSION ""
NS_ :
BS_:
BU_: EngineECU PowerMgmt BrakeCtrl X
BO_ 256 Engine: 8 EngineECU
 SG_ Alive : 0|4@1+ (1,0) [0|15] "" X
 SG_ Rpm : 8|16@1+ (1,0) [0|8000] "rpm" X
BO_ 416 Power: 2 PowerMgmt
 SG_ KL30 : 0|16@1+ (0.001,0) [0|30] "V" X
BO_ 512 Brake: 2 BrakeCtrl
 SG_ Pressure : 0|8@1+ (1,0) [0|250] "bar" X
 SG_ Status : 8|8@1+ (1,0) [0|255] "" X
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 416 20;
BA_ "GenMsgCycleTime" BO_ 512 20;
VAL_ 512 Pressure 250 "Signal not available" ;
"""

# The same Brake message with big-endian (Motorola) signals: byte 0 and byte 1 as before.
MOTOROLA_DBC = DBC.replace("Pressure : 0|8@1+", "Pressure : 7|8@0+").replace(
    "Status : 8|8@1+", "Status : 15|8@0+"
)

# A 32-bit IEEE float signal (SIG_VALTYPE_ 1).
FLOAT_DBC = """VERSION ""
NS_ :
BS_:
BU_: SensorECU X
BO_ 640 Sensor: 4 SensorECU
 SG_ Flow : 0|32@1+ (1,0) [0|100] "l" X
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 640 20;
SIG_VALTYPE_ 640 Flow : 1;
"""

Payload = Callable[[int], bytes | None]  # time in ms -> payload, None: no frame


def frames(
    can_id: int, period_ms: int, offset_ms: int, end_ms: int, fn: Payload, channel: str = "1"
) -> list[Frame]:
    out = []
    for t in range(offset_ms, end_ms, period_ms):
        data = fn(t)
        if data is not None:
            out.append(Frame(t / 1000, can_id, data, channel=channel))
    return out


def asc(*groups: list[Frame]) -> bytes:
    items = sorted((f for g in groups for f in g), key=lambda f: (f.ts, f.can_id))
    return to_asc(items)


def engine(rpm: int, channel: str = "1") -> list[Frame]:
    def fn(t: int) -> bytes:
        return bytes(((t // 10) % 16, *rpm.to_bytes(2, "little"), 0, 0, 0, 0, 0))

    return frames(0x100, 10, 0, 3000, fn, channel)


def power(volts: Callable[[int], float], end: int = 3000) -> list[Frame]:
    return frames(0x1A0, 20, 5, end, lambda t: round(volts(t) * 1000).to_bytes(2, "little"))


def brake(pressure: Callable[[int], int], status: Callable[[int], int]) -> list[Frame]:
    return frames(0x200, 20, 0, 3000, lambda t: bytes((pressure(t), status(t))))


def normal(t: int) -> int:
    return 10 + (t // 20) % 5


def report(trace: bytes, **kwargs: Any) -> dict[str, Any]:
    out = analyze_failure(trace, "asc", **kwargs).to_dict()
    json.dumps(out, allow_nan=False)  # what JavaScript's JSON.parse accepts
    return out


def kinds(rep: dict[str, Any]) -> list[str]:
    return [c["kind"] for c in rep["causes"]]


def by_kind(rep: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [c for c in rep["causes"] if c["kind"] == kind]


# ------------------------------------------------------------------ channels and encodings
def test_the_first_channel_carrying_an_id_gives_its_signal_statistics() -> None:
    """Engine is on channels 1 and 2 in both runs. The statistics of a signal come from the
    first channel (1): channel 2's different Rpm range changes nothing in the comparison."""
    failing = asc(engine(3000), engine(7000, channel="2"))
    reference = asc(engine(3000), engine(3000, channel="2"))
    rep = report(failing, dbc=DBC, reference=reference, failure_time_s=2.0)
    assert rep["comparison"]["signal_range_changes"] == []
    assert rep["comparison"]["missing_ids"] == [] and rep["comparison"]["new_ids"] == []
    assert kinds(rep) == []
    swapped = report(
        asc(engine(7000), engine(3000, channel="2")), dbc=DBC, reference=reference,
        failure_time_s=2.0,
    )  # fmt: skip
    [change] = swapped["comparison"]["signal_range_changes"]
    assert (change["signal"], change["message"]["channel"]) == ("Rpm", "1")


def test_a_motorola_signal_out_of_range_sees_the_rest_of_its_message_change() -> None:
    """With big-endian signals the other bits are masked on the big-endian rows: Status (a
    counter) keeps changing while Pressure reads 255, out of [0, 250]."""

    def pressure(t: int) -> int:
        return 255 if 1000 <= t < 1100 else normal(t)

    rep = report(asc(brake(pressure, lambda t: (t // 20) % 256)), dbc=MOTOROLA_DBC,
                 failure_time_s=1.2)  # fmt: skip
    [oor] = by_kind(rep, "signal_out_of_range")
    assert (oor["at_s"], oor["until_s"]) == (1.0, 1.1)
    assert oor["title"] == "Brake.Pressure out of range (255 bar; DBC range 0 to 250 bar)"
    assert "The rest of Brake kept changing meanwhile." in oor["detail"]
    constant = report(asc(brake(pressure, lambda t: 0)), dbc=MOTOROLA_DBC, failure_time_s=1.2)
    [still] = by_kind(constant, "signal_out_of_range")
    assert "kept changing" not in still["detail"]


def test_a_float_signal_is_decoded_but_never_judged_stuck() -> None:
    """Flow is an IEEE float held at 0.0 (its DBC minimum) for 25 frames after varying: an
    integer signal could be stuck there; a float is not judged. It is still decoded (its
    range in the comparison)."""

    def flow(t: int) -> bytes:
        value = 0.0 if 2000 <= t < 2500 else 50.0 + (t // 20) % 10
        return struct.pack("<f", value)

    sensor = frames(0x280, 20, 0, 3000, flow)
    steady = frames(0x280, 20, 0, 3000, lambda t: struct.pack("<f", 50.0 + (t // 20) % 10))
    rep = report(asc(sensor), dbc=FLOAT_DBC, reference=asc(steady), failure_time_s=2.6)
    assert "signal_stuck" not in kinds(rep) and "signal_out_of_range" not in kinds(rep)
    [change] = rep["comparison"]["signal_range_changes"]
    assert (change["signal"], change["failing"], change["reference"]) == (
        "Flow",
        [0.0, 59.0],
        [50.0, 59.0],
    )


# ------------------------------------------------------------------ stuck runs
def test_a_stuck_run_needs_the_signal_to_have_changed_before_it_or_in_the_reference() -> None:
    """Pressure reads 250 ("Signal not available") from the start (25 frames) with a constant
    Status byte. Alone that is not "stuck" (it never changed before); with a reference whose
    Pressure varied it is, and nothing else in the message changed meanwhile."""

    def pressure(t: int) -> int:
        return 250 if t < 500 else normal(t)

    failing = asc(brake(pressure, lambda t: 0))
    alone = report(failing, dbc=DBC, failure_time_s=0.6)
    assert "signal_stuck" not in kinds(alone)
    rep = report(failing, dbc=DBC, reference=asc(brake(normal, lambda t: 0)), failure_time_s=0.6)
    [stuck] = by_kind(rep, "signal_stuck")
    assert (stuck["at_s"], stuck["until_s"]) == (0.0, 0.5)
    assert stuck["title"] == "Brake.Pressure stuck at 250 bar (Signal not available)"
    assert "kept changing" not in stuck["detail"]
    assert {"label": "Passing run", "value": "10 to 14 bar"} in stuck["evidence"]
    assert not any(e["label"] == "Other signals" for e in stuck["evidence"])


def test_a_stuck_run_needs_the_rest_of_the_message_or_the_reference_to_vary() -> None:
    """Pressure varied, then reads 250 for 25 frames while Status stays 0: without a reference
    nothing shows the message was still alive, so it is not reported as stuck."""

    def pressure(t: int) -> int:
        return 250 if 2000 <= t < 2500 else normal(t)

    rep = report(asc(brake(pressure, lambda t: 0)), dbc=DBC, failure_time_s=2.6)
    assert "signal_stuck" not in kinds(rep)
    alive = report(asc(brake(pressure, lambda t: (t // 20) % 256)), dbc=DBC, failure_time_s=2.6)
    [stuck] = by_kind(alive, "signal_stuck")
    assert (stuck["at_s"], stuck["until_s"]) == (2.0, 2.5)
    assert {"label": "Other signals", "value": "the rest of Brake kept changing"} in (
        stuck["evidence"]
    )


# ------------------------------------------------------------------ supply dips
def test_a_dip_that_keeps_falling_reports_its_lowest_value() -> None:
    def volts(t: int) -> float:
        if 1000 <= t < 1100:
            return 8.5
        if 1100 <= t < 1200:
            return 7.0
        return 13.5

    rep = report(asc(power(volts)), dbc=DBC, failure_time_s=1.3)
    [dip] = by_kind(rep, "supply_dip")
    assert (dip["at_s"], dip["until_s"], dip["title"]) == (1.0, 1.2, "Supply fell to 7 V")
    assert {"label": "Lowest", "value": "7 V at 1.10 s"} in dip["evidence"]
    assert {"label": "Before", "value": "13.5 V"} in dip["evidence"]
    assert {"label": "Below 9 V", "value": "200 ms, 10 frames"} in dip["evidence"]


def test_a_dip_that_never_recovers_lasts_to_the_end_of_the_trace() -> None:
    rep = report(asc(power(lambda t: 13.5 if t < 2500 else 8.0)), dbc=DBC, failure_time_s=2.6)
    [dip] = by_kind(rep, "supply_dip")
    assert (dip["at_s"], dip["until_s"], dip["title"]) == (2.5, 2.98, "Supply fell to 8 V")
    assert "It had not recovered at the end of the trace." in dip["detail"]
    assert {"label": "Below 9 V", "value": "480 ms, 25 frames"} in dip["evidence"]


def test_at_most_50_dips_are_kept_per_signal() -> None:
    """Every third frame of a 4 s supply dips to 8.5 V: 66 dips, of which the 50 lowest
    (here: the first 50, all equal) are kept."""
    trace = asc(power(lambda t: 8.5 if (t // 20) % 3 == 2 else 13.5, end=4000))
    rep = report(trace, dbc=DBC, failure_time_s=3.9, limits=Limits(max_causes=100))
    dips = by_kind(rep, "supply_dip")
    assert len(dips) == 50 and kinds(rep).count("supply_dip") == 50
    assert all(d["title"] == "Supply fell to 8.5 V" for d in dips)
    assert min(d["at_s"] for d in dips) == 0.04 and max(d["at_s"] for d in dips) == 2.98
