"""Edge cases of the failure triage (docs/tools/TRACE_TRIAGE.md §4) that the main tests leave
out: file-like sources, a BLF header without a usable date, a CSV on its own axis, cycle
changes and capped comparison lists, a silence to the end after a supply dip, the telling
signal (none, from the passing run, undecodable), the plot cap, a failure time that is not a
number, the notes, and a trace prepared without its triage."""

from __future__ import annotations

import io
import json
import struct
from collections.abc import Callable
from typing import Any

import can
import pytest

from benchwarden.analysis import AnalysisError, Frame, Limits, analyze_failure, to_asc
from benchwarden.analysis.failure import analyze_prepared, prepare
from benchwarden.analysis.report import Source

DBC = """VERSION ""
NS_ :
BS_:
BU_: EngineECU PowerMgmt BrakeCtrl GearECU BeatECU WideECU X
BO_ 256 Engine: 8 EngineECU
 SG_ Alive : 0|4@1+ (1,0) [0|15] "" X
 SG_ Rpm : 8|16@1+ (1,0) [0|8000] "rpm" X
BO_ 257 EngineAux: 2 EngineECU
 SG_ Temp : 0|8@1+ (1,-40) [-40|150] "degC" X
BO_ 416 Power: 2 PowerMgmt
 SG_ KL30 : 0|16@1+ (0.001,0) [0|30] "V" X
BO_ 512 Brake: 2 BrakeCtrl
 SG_ Pressure : 0|8@1+ (1,0) [0|250] "bar" X
 SG_ Status : 8|8@1+ (1,0) [0|255] "" X
BO_ 800 Gear: 4 GearECU
 SG_ Load : 0|8@1+ (1,0) [0|100] "pct" X
 SG_ Torque : 8|16@1+ (1,0) [0|1000] "Nm" X
BO_ 768 Beat: 1 BeatECU
 SG_ AliveCounter : 0|8@1+ (1,0) [0|255] "" X
BO_ 770 Wide: 16 WideECU
 SG_ Level : 64|8@1+ (1,0) [0|100] "pct" X
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 257 100;
BA_ "GenMsgCycleTime" BO_ 416 20;
BA_ "GenMsgCycleTime" BO_ 512 20;
BA_ "GenMsgCycleTime" BO_ 800 20;
BA_ "GenMsgCycleTime" BO_ 768 10;
BA_ "GenMsgCycleTime" BO_ 770 10;
VAL_ 512 Pressure 250 "Signal not available" ;
"""

MUX = (
    "BO_ 771 Mux: 8 X\n"
    ' SG_ Sel M : 0|8@1+ (1,0) [0|1] "" X\n'
    ' SG_ Val m0 : 8|8@1+ (1,0) [0|100] "" X\n'
)
MUX_DBC = DBC.replace("BA_DEF_ BO_", MUX + "BA_DEF_ BO_")

START = 1_791_622_800.0  # 2026-10-10 09:00:00 UTC, the date of the log below
ISO_LOG = "2026-10-10T09:00:02.000 FAIL check: nope\n"

Payload = Callable[[int], bytes | None]  # time in ms -> payload, None: no frame


def frames(can_id: int, period_ms: int, offset_ms: int, end_ms: int, fn: Payload) -> list[Frame]:
    out = []
    for t in range(offset_ms, end_ms, period_ms):
        data = fn(t)
        if data is not None:
            out.append(Frame(t / 1000, can_id, data, channel="1"))
    return out


def ordered(*groups: list[Frame]) -> list[Frame]:
    return sorted((f for g in groups for f in g), key=lambda f: (f.ts, f.can_id))


def asc(*groups: list[Frame]) -> bytes:
    return to_asc(ordered(*groups))


def engine(
    gap: tuple[int, int] | None, *, restart: bool = True, end: int = 3000, period: int = 10
) -> list[Frame]:
    def fn(t: int) -> bytes | None:
        if gap is not None and gap[0] <= t < gap[1]:
            return None
        k = t // 10
        if gap is not None and t >= gap[1] and restart:
            k -= gap[1] // 10
        return bytes((k % 16, 0x20, 0x03, 0, 0, 0, 0, 0))

    return frames(0x100, period, 0, end, fn)


def aux(gap: tuple[int, int] | None, end: int = 3000) -> list[Frame]:
    def fn(t: int) -> bytes | None:
        return None if gap is not None and gap[0] <= t < gap[1] else bytes((130, 0))

    return frames(0x101, 100, 50, end, fn)


def power(volts: Callable[[int], float], end: int = 3000) -> list[Frame]:
    return frames(0x1A0, 20, 5, end, lambda t: round(volts(t) * 1000).to_bytes(2, "little"))


def brake(fn: Callable[[int], int]) -> list[Frame]:
    return frames(0x200, 20, 0, 3000, lambda t: bytes((fn(t), (t // 20) % 256)))


def gear(
    torque: Callable[[int], int], gap: tuple[int, int] | None = None, end: int = 3000
) -> list[Frame]:
    def fn(t: int) -> bytes | None:
        if gap is not None and gap[0] <= t < gap[1]:
            return None
        return bytes((50,)) + torque(t).to_bytes(2, "little") + b"\0"

    return frames(0x320, 20, 0, end, fn)


def report(trace: Source, **kwargs: Any) -> dict[str, Any]:
    out = analyze_failure(trace, "asc", **kwargs).to_dict()
    json.dumps(out, allow_nan=False)  # what JavaScript's JSON.parse accepts
    return out


def kinds(rep: dict[str, Any]) -> list[str]:
    return [c["kind"] for c in rep["causes"]]


class _Keep(io.BytesIO):
    """A BytesIO whose content survives python-can's writer closing it."""

    value = b""

    def close(self) -> None:
        self.value = self.getvalue()
        super().close()


def blf(start: float) -> bytes:
    """A BLF of a reset at 1.5 s whose header python-can dates from `start` (Unix seconds)."""
    buf = _Keep()
    writer = can.BLFWriter(buf)
    for f in ordered(engine((1500, 1800)), aux((1500, 1800))):
        writer.on_message_received(
            can.Message(
                timestamp=start + f.ts, arbitration_id=f.can_id, is_extended_id=False, data=f.data
            )
        )
    writer.stop()
    return buf.value


# ------------------------------------------------------------------ reading
def test_file_like_sources_read_like_their_contents() -> None:
    trace = asc(engine((1500, 1800)), aux((1500, 1800)), power(lambda t: 12.0))
    ref = asc(engine(None), aux(None), power(lambda t: 12.0))
    expected = report(trace, dbc=DBC, reference=ref, failure_time_s=2.0)
    binary = report(io.BytesIO(trace), dbc=DBC, reference=io.BytesIO(ref), failure_time_s=2.0)
    text = report(
        io.StringIO(trace.decode()), dbc=DBC, reference=io.StringIO(ref.decode()),
        failure_time_s=2.0,
    )  # fmt: skip
    assert binary == expected == text
    assert expected["causes"][0]["kind"] == "ecu_reset"
    assert expected["comparison"]["reference_name"] == "reference"


def test_a_blf_header_without_a_usable_date_places_no_dated_log() -> None:
    unplaced = (
        "The test log has dates, but the trace has no start date, so its steps are not placed "
        "on the trace's time axis."
    )
    dated = analyze_failure(blf(START), "blf", dbc=DBC, test_log=ISO_LOG).to_dict()
    assert dated["failure"]["source"] == "test_log" and dated["failure"]["time_s"] == 2.0
    assert unplaced not in dated["notes"]
    # python-can dates the header from the first frame: a 1970 date is before 1990
    epoch = analyze_failure(blf(1.0), "blf", dbc=DBC, test_log=ISO_LOG).to_dict()
    assert epoch["failure"]["source"] == "inferred" and epoch["failure"]["step"] == "check"
    assert unplaced in epoch["notes"]
    # the same file with an impossible time of day (hour 24) in its header
    raw = bytearray(blf(START))
    fields = list(struct.unpack_from("<8H", raw, 40))
    assert fields[0] == 2026
    fields[4] = 24
    struct.pack_into("<8H", raw, 40, *fields)
    odd = analyze_failure(bytes(raw), "blf", dbc=DBC, test_log=ISO_LOG).to_dict()
    assert odd["failure"]["source"] == "inferred" and unplaced in odd["notes"]
    assert odd["causes"][0]["at_s"] == dated["causes"][0]["at_s"] == 1.49


def test_a_csv_of_seconds_from_the_start_keeps_its_axis() -> None:
    rows = ["timestamp,id,data_hex,channel"]
    for f in ordered(engine((1500, 1800)), aux((1500, 1800))):
        rows.append(f"{f.ts:.6f},0x{f.can_id:X},{f.data.hex()},1")
    out = analyze_failure(
        "\n".join(rows) + "\n", "csv", dbc=DBC, test_log=ISO_LOG, failure_time_s=2.0
    ).to_dict()
    assert (out["causes"][0]["kind"], out["causes"][0]["at_s"]) == ("ecu_reset", 1.49)
    assert out["causes"][0]["relation_to_failure"] == "510 ms before the failure"
    assert out["failure"]["source"] == "user"  # the dated log has no trace date to align to
    assert out["inputs"]["trace"]["duration_s"] == 2.99


# ------------------------------------------------------------------ comparison
def test_a_cycle_time_that_changed_against_the_passing_run_is_reported() -> None:
    slow = asc(engine(None, period=20), power(lambda t: 12.0))
    fast = asc(engine(None), power(lambda t: 12.0))
    rep = report(slow, dbc=DBC, reference=fast, failure_time_s=2.0)
    [change] = rep["comparison"]["cycle_changes"]
    assert (change["message"]["name"], change["failing_ms"], change["reference_ms"]) == (
        "Engine",
        20.0,
        10.0,
    )
    assert (
        "- Engine cycle: 20 ms here, 10 ms in the passing run."
        in (rep["bug_report"]["body_markdown"])
    )


def test_comparison_lists_are_capped_and_tiny_reference_messages_are_not_causes() -> None:
    boot = [Frame(0.0, 0x600, b"\x07", channel="1"), Frame(0.1, 0x600, b"\x07", channel="1")]
    ref = asc(engine(None), aux(None), power(lambda t: 12.0), brake(lambda t: 10), boot)
    rep = report(
        asc(engine(None)), dbc=DBC, reference=ref, failure_time_s=2.0,
        limits=Limits(max_findings=1),
    )  # fmt: skip
    comparison = rep["comparison"]
    assert [m["message"]["name"] for m in comparison["missing_ids"]] == ["EngineAux"]
    assert rep["omitted"]["comparison_missing_ids"] == 3  # Power, Brake and 0x600 are cut
    never = [c for c in rep["causes"] if c["kind"] == "differs_from_reference"]
    assert {c["message"]["name"] for c in never} == {"EngineAux", "Power", "Brake"}
    assert comparison["signal_range_changes"] == []  # Engine is the same in both runs
    plots = {p["message"]["name"]: p for p in rep["signals"]}
    assert set(plots) == {"EngineAux", "Power", "Brake"}
    for plot in plots.values():  # a message only the passing run sent: the reference alone
        assert plot["points"] == [] and plot["reference_points"]


# ------------------------------------------------------------------ linking and plots
def test_a_silence_to_the_end_after_a_supply_dip_names_the_dip() -> None:
    def volts(t: int) -> float:
        return 6.0 if 1800 <= t < 1900 else 12.0

    trace = asc(engine(None, end=2000), aux(None, end=2000), power(volts))
    rep = report(trace, dbc=DBC)
    top = rep["causes"][0]
    assert (top["kind"], top["title"]) == (
        "node_silent",
        "EngineECU went silent until the end of the trace",
    )
    assert "The supply fell to 6 V 185 ms before (Power.KL30)." in top["detail"]
    assert {"label": "Supply", "value": "6 V at 1.805 s, 185 ms before"} in top["evidence"]
    assert rep["bug_report"]["title"] == "EngineECU goes silent at 6 V supply"


def test_a_message_of_only_counters_has_no_telling_signal_to_plot() -> None:
    beat = frames(0x300, 10, 0, 2000, lambda t: bytes(((t // 10) % 256,)))
    rep = report(asc(beat, power(lambda t: 12.0)), dbc=DBC, failure_time_s=2.2)
    top = rep["causes"][0]
    assert (top["kind"], top["node"], top["message"]["name"]) == ("node_silent", "BeatECU", "Beat")
    assert rep["signals"] == []


def test_the_telling_signal_is_one_that_varies_in_the_passing_run() -> None:
    failing = asc(gear(lambda t: 100, gap=(1500, 1800)), power(lambda t: 12.0))
    alone = report(failing, dbc=DBC, failure_time_s=2.0)
    assert kinds(alone) == ["node_silent"]
    [plot] = alone["signals"]
    assert plot["signal"] == "Load"  # nothing varies: the first in DBC order
    passing = asc(gear(lambda t: 100 + (t // 20) % 7), power(lambda t: 12.0))
    with_ref = report(failing, dbc=DBC, reference=passing, failure_time_s=2.0)
    [plot] = with_ref["signals"]
    assert plot["signal"] == "Torque"
    assert {v for _, v in plot["points"]} == {100.0}
    assert {v for _, v in plot["reference_points"]} == {100.0 + k for k in range(7)}


def test_a_signal_the_frames_cannot_hold_is_not_plotted() -> None:
    """The DBC says Wide is 16 bytes and Level sits in byte 8; the bus carries 8-byte frames."""
    wide = frames(0x302, 10, 0, 2000, lambda t: bytes(8))
    trace = asc(wide, power(lambda t: 12.0))
    passing = asc(frames(0x302, 10, 0, 3000, lambda t: bytes(8)), power(lambda t: 12.0))
    rep = report(trace, dbc=DBC, reference=passing, failure_time_s=2.2)
    top = rep["causes"][0]
    assert (top["kind"], top["node"], top["message"]["name"]) == ("node_silent", "WideECU", "Wide")
    assert rep["signals"] == [] and rep["omitted"]["signals"] == 0


def test_plots_beyond_max_signals_are_counted_in_omitted() -> None:
    def pressure(t: int) -> int:
        return 255 if 1000 <= t < 1100 else 10

    def volts(t: int) -> float:
        return 6.0 if 1200 <= t < 1300 else 12.0

    trace = asc(brake(pressure), power(volts))
    full = report(trace, dbc=DBC, failure_time_s=1.5)
    assert [p["signal"] for p in full["signals"]] == ["Pressure", "KL30"]
    assert full["omitted"]["signals"] == 0
    capped = report(trace, dbc=DBC, failure_time_s=1.5, limits=Limits(max_signals=1))
    assert [p["signal"] for p in capped["signals"]] == ["Pressure"]
    assert capped["omitted"]["signals"] == 1


# ------------------------------------------------------------------ inputs and notes
@pytest.mark.parametrize("bad", ["soon", [1.0]])
def test_a_failure_time_that_is_not_a_number_is_refused(bad: object) -> None:
    with pytest.raises(AnalysisError, match="failure time"):
        analyze_failure(
            asc(power(lambda t: 12.0)),
            "asc",
            failure_time_s=bad,  # type: ignore[arg-type]
        )


def test_notes_say_what_was_skipped_or_cut() -> None:
    trace = asc(engine(None), power(lambda t: 12.0))
    dropped = report(trace, dbc=DBC, limits=Limits(max_payload_bytes=1), trace_name="run.asc")
    assert (
        "run.asc is too large for the signal checks (Limits.max_payload_bytes): they were skipped."
        in dropped["notes"]
    )
    cut = report(trace, dbc=DBC, reference=trace, limits=Limits(max_frames=10),
                 trace_name="run.asc", reference_name="good.asc")  # fmt: skip
    assert "Only the first 10 frames of run.asc were read." in cut["notes"]
    assert "Only the first 10 frames of good.asc were read." in cut["notes"]
    assert cut["inputs"]["trace"]["truncated"] is True and cut["inputs"]["trace"]["frames"] == 10
    mux = report(trace, dbc=MUX_DBC)
    assert "Multiplexed signals (m<n>) are not checked; plain signals are." in mux["notes"]
    assert "No passing reference trace: nothing is compared with a good run." in mux["notes"]


def test_a_trace_prepared_without_its_triage_is_refused() -> None:
    trace = asc(engine((1500, 1800)), aux((1500, 1800)))
    bare = prepare(trace, "asc", dbc=DBC, failure_time_s=2.0, with_triage=False)
    assert bare.fail.triage is None
    with pytest.raises(AnalysisError, match="without its triage"):
        analyze_prepared(bare)
    full = analyze_prepared(prepare(trace, "asc", dbc=DBC, failure_time_s=2.0)).to_dict()
    assert full == report(trace, dbc=DBC, failure_time_s=2.0)
