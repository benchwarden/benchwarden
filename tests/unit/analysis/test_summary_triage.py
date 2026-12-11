"""summarize_trace (RPT-4) and triage_trace (ADR-0020) on hand-built frames, with the expected
values computed by hand in the comments."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from benchwarden.analysis import (
    Dbc,
    Frame,
    Limits,
    TraceFormatError,
    analyze_trace,
    load_dbc,
    read_csv,
    summarize_trace,
    triage_trace,
)
from benchwarden.analysis.collect import frame_bits
from benchwarden.analysis.triage import is_checksum_name, is_counter_name, stuck_run

CORPUS = Path(__file__).parents[2] / "fixtures" / "analysis"
DBC = load_dbc((CORPUS / "ecu.dbc").read_text(encoding="utf-8"))  # 0x100: 10 ms, 4-bit counter


def cyclic(
    can_id: int, period: float, n: int, *, skip: set[int] | None = None, channel: str | None = None
) -> list[Frame]:
    return [
        Frame(ts=round(i * period, 6), can_id=can_id, data=bytes(8), channel=channel)
        for i in range(n)
        if i not in (skip or ())
    ]


def kinds(result: Any) -> dict[str, Any]:
    return {f.kind: f for f in result.findings}


def strict_json(data: Any) -> str:
    return json.dumps(data, allow_nan=False)  # what JavaScript's JSON.parse accepts


# ------------------------------------------------------------------ summary
def test_summary_per_id_gaps_and_errors() -> None:
    frames = [*cyclic(0x100, 0.1, 10), Frame(3.0, 0x100, bytes(8)), Frame(0.05, 0x7E8, b"\x06")]
    frames.append(Frame(0.2, 0, is_error=True))
    s = summarize_trace(frames).to_dict()
    assert s["schema_version"] == 1
    assert s["frames"] == 13 and s["error_frames"] == 1 and not s["truncated"]
    by_id = {x["id"]: x for x in s["per_id"]}
    assert by_id[0x100]["count"] == 11 and by_id[0x100]["min_gap_ms"] == 100.0
    assert by_id[0x7E8]["rate_hz"] is None and by_id[0x100]["name"] is None
    assert by_id[0x100]["extended"] is False and by_id[0x100]["channel"] is None
    # 0.9 -> 3.0 is 21 cycles of 100 ms: 20 frames missing, the last gap of the id
    assert s["gaps"] == [
        {
            "id": 0x100,
            "extended": False,
            "channel": None,
            "at": 3.0,
            "gap_ms": 2100.0,
            "cycle_ms": 100.0,
            "missing_frames": 20,
        }
    ]
    assert s["omitted"] == {"ids": 0, "id_frames": 0, "gaps": 0}
    named = summarize_trace(cyclic(0x100, 0.01, 3), DBC).to_dict()
    assert named["per_id"][0]["name"] == "Heartbeat"
    strict_json(s)


def test_summary_of_nothing_and_truncation() -> None:
    assert summarize_trace([]).to_dict()["duration_s"] == 0.0
    stream = read_csv((CORPUS / "bus.csv").read_text(), max_frames=5)
    assert summarize_trace(stream).truncated


def test_summary_gaps_are_the_triage_missing_gaps() -> None:
    """The summary and triage never contradict each other (one rule, `timing.py`)."""
    frames = [
        *cyclic(0x100, 0.01, 100, skip={20, 40, 41, 60}),
        *[Frame(t, 0x200, bytes(8)) for t in (0.0, 0.1, 0.2, 0.36, 0.4, 0.5)],  # one late
    ]
    summary, triage = analyze_trace(frames)
    missing = [f for f in triage.findings if f.kind == "missing"]
    assert [g.at for g in summary.gaps] == [t for f in missing for t in f.timestamps]
    assert sum(g.missing_frames for g in summary.gaps) == sum(
        f.details["missing_frames"] for f in missing
    )
    assert kinds(triage)["late"].can_id == 0x200  # late frames are not summary gaps


# ------------------------------------------------------------------ missing and late
@pytest.mark.parametrize("dbc", [None, DBC], ids=["observed", "dbc"])
def test_one_dropped_frame_is_always_one_missing_frame(dbc: Dbc | None) -> None:
    """A dropped frame on an exact 10 ms grid is a gap of 2.0 cycles, give or take float error
    (0.03 - 0.01 = 0.019999999999999997): never `late`, always 1 missing frame."""
    for drop in range(1, 19):
        k = kinds(triage_trace(cyclic(0x100, 0.01, 20, skip={drop}), dbc))
        assert "late" not in k, drop
        assert k["missing"].details["missing_frames"] == 1, drop


def test_jitter_does_not_change_the_count() -> None:
    def trace(times: list[float]) -> dict[str, Any]:
        return kinds(triage_trace([Frame(t, 0x100, bytes(8)) for t in times]))  # 10 ms median

    # dropped frame at 0.05, the next one 0.3 ms early: gap 19.7 ms = 1.97 cycles -> 1 missing
    k = trace([0.0, 0.01, 0.02, 0.03, 0.04, 0.0597, 0.07, 0.08])
    assert set(k) == {"missing"} and k["missing"].details["missing_frames"] == 1
    # delayed by 6 ms, the next one on time: gaps 16 + 4 ms = 2 cycles -> late, nothing lost
    k = trace([0.0, 0.01, 0.02, 0.036, 0.04, 0.05])
    assert set(k) == {"late"} and k["late"].to_dict()["details"]["worst_gap_ms"] == 16.0
    # dropped and the following frame late by 6 ms: gaps 26 + 4 ms = 3 cycles -> 1 missing
    k = trace([0.0, 0.01, 0.036, 0.04, 0.05])
    assert set(k) == {"missing"} and k["missing"].details["missing_frames"] == 1


@pytest.mark.parametrize(("gap_ms", "missing"), [(15, 1), (19, 1), (25, 2), (35, 3), (45, 4)])
def test_a_last_gap_is_judged_alone(gap_ms: int, missing: int) -> None:
    """No next gap to compare: floor(gap / cycle + 0.5) - 1 missing (25 ms: 2.5 -> 2)."""
    frames = [Frame(0.0, 0x100, bytes(8)), Frame(0.01, 0x100, bytes(8))]
    frames.append(Frame(0.01 + gap_ms / 1000, 0x100, bytes(8)))
    k = kinds(triage_trace(frames, DBC))
    assert k["missing"].details["missing_frames"] == missing


def test_observed_cycles_without_a_dbc() -> None:
    frames = cyclic(0x100, 0.010, 100, skip={40, 41, 42}) + cyclic(0x200, 1.0, 2)
    t = triage_trace(frames)
    k = kinds(t)
    missing = k["missing"]
    assert missing.count == 1 and missing.details["missing_frames"] == 3
    assert missing.details["cycle_source"] == "observed"
    assert missing.timestamps == (0.43,) and missing.frame_indices == (40,)
    assert {f.can_id for f in t.findings} == {0x100}  # 2 frames of 0x200: not checked
    assert t.bus_load == () and not t.dbc_used
    assert any("No DBC" in n for n in t.notes) and any("No bitrate" in n for n in t.notes)


def test_tiny_cycles_are_not_checked() -> None:
    """A median gap of 0 (duplicate timestamps) or a few µs gives no cycle to check against."""
    frames = [Frame(0.0, 1, b""), Frame(0.0, 1, b""), Frame(0.0, 1, b""), Frame(5.0, 1, b"")]
    assert triage_trace(frames).findings == ()


# ------------------------------------------------------------------ channels
def test_the_same_id_on_two_channels_is_two_ids() -> None:
    """A gateway copies 0x100 from channel 1 to 2, 1 ms later; both are healthy."""
    frames = []
    for i in range(200):
        for channel, offset in (("1", 0.0), ("2", 0.001)):
            payload = bytes([0x10 | (i & 0xF), i & 0xFF, 0, 0, 0, 0, 0])
            crc = (sum(payload) * 167 + 13) & 0xFF
            frames.append(Frame(round(i * 0.01 + offset, 6), 0x100, payload + bytes([crc]),
                                channel=channel))  # fmt: skip
    summary, triage = analyze_trace(frames, DBC, bitrate=500_000)
    assert {f.kind for f in triage.findings} == {"absent"}  # 0x200 and 0x300 never sent
    rates = [(p.channel, round(p.rate_hz or 0, 3)) for p in summary.per_id]
    assert rates == [("1", 100.0), ("2", 100.0)]  # not 200 Hz, and no bogus counter breaks
    loads = {b.channel: b for b in triage.bus_load}
    assert set(loads) == {"1", "2"}
    # 100 frames/s of 111..135 bits on each bus: 2.22 / 2.70 %, not added together
    assert (loads["1"].min_pct, loads["1"].max_pct) == pytest.approx((2.22, 2.70))
    assert loads["2"].estimate_pct == pytest.approx(2.46)


def test_findings_name_the_channel_when_there_are_several() -> None:
    frames = [
        *cyclic(0x100, 0.01, 10, channel="1"),
        *cyclic(0x100, 0.01, 10, skip={5}, channel="2"),
    ]
    frames.append(Frame(0.05, 0, is_error=True, channel="2"))
    t = triage_trace(frames)
    k = kinds(t)
    assert k["missing"].channel == "2" and "on channel 2" in k["missing"].message
    assert k["error_frames"].channel == "2" and "on channel 2" in k["error_frames"].message


def test_bitrate_per_channel() -> None:
    frames = [*cyclic(0x100, 0.001, 1000, channel="1"), *cyclic(0x100, 0.001, 1000, channel="2")]
    t = triage_trace(frames, bitrate={"1": 500_000})
    assert [b.channel for b in t.bus_load] == ["1"]
    assert any("No bitrate for channel(s) 2" in n for n in t.notes)


# ------------------------------------------------------------------ bus load
def test_bus_load_hand_computed() -> None:
    assert frame_bits(Frame(0, 1, bytes(8))) == (111, 135)
    assert frame_bits(Frame(0, 1, bytes(8), extended=True)) == (131, 160)
    assert frame_bits(Frame(0, 1, b"", dlc=8, is_remote=True)) == (47, 55)  # no data bits
    # 1000 standard 8-byte frames per second for 2 s at 500 kbit/s:
    # 1000 * 111 / 500000 = 22.2 %, 1000 * 135 / 500000 = 27.0 %, mean 24.6 %
    load = triage_trace(cyclic(0x123, 0.001, 2000), bitrate=500_000).bus_load[0]
    assert (load.min_pct, load.max_pct, load.estimate_pct) == pytest.approx((22.2, 27.0, 24.6))
    assert load.peak_pct == pytest.approx(24.6) and load.frames == 2000
    # 3 frames 1 ms apart are 3 frames in 3 ms (span + one interval), not in 2 ms
    short = triage_trace(cyclic(0x123, 0.001, 3), bitrate=500_000).bus_load[0]
    assert short.estimate_pct == pytest.approx(24.6)


def test_busiest_second_with_negative_timestamps() -> None:
    """Windows are whole seconds from the first frame, so -0.5 s does not shift them."""
    uniform = [Frame(round(-0.5 + i / 1000, 6), 0x123, bytes(8)) for i in range(3000)]
    load = triage_trace(uniform, bitrate=500_000).bus_load[0]
    assert load.peak_pct == pytest.approx(24.6) and load.estimate_pct == pytest.approx(24.6)
    burst = uniform + [Frame(round(1.5 + i / 10000, 6), 0x124, bytes(8)) for i in range(1000)]
    busy = triage_trace(burst, bitrate=500_000).bus_load[0]
    # the window [1.5, 2.5) carries 1000 + 1000 frames: 2 * 24.6 % = 49.2 %
    assert busy.peak_pct == pytest.approx(49.2, abs=0.05)


def test_skipped_dbc_messages_and_simultaneous_frames_are_noted() -> None:
    dbc = load_dbc("BO_ 1 A: 8 X\nBO_ 2 Long: 100 X\n")
    same_time = [Frame(1.0, 1, bytes(8)), Frame(1.0, 1, bytes(8))]
    t = triage_trace(same_time, dbc, bitrate=500_000)
    assert any("longer than 64 bytes were not used (Long)" in n for n in t.notes)
    assert t.bus_load == () and any("Too few frames" in n for n in t.notes)


def test_bus_load_notes() -> None:
    fd = [Frame(i * 0.01, 1, bytes(16), fd=True) for i in range(10)]
    t = triage_trace(fd, bitrate=500_000)
    assert t.bus_load[0].fd_frames == 10 and any("CAN FD" in n for n in t.notes)
    one = triage_trace([Frame(0, 1, b"")], bitrate=500_000)
    assert one.bus_load == () and any("Too few frames" in n for n in one.notes)
    errs = triage_trace([*cyclic(1, 0.01, 5), Frame(0.02, 0, is_error=True)], bitrate=500_000)
    assert any("Error frames are not included" in n for n in errs.notes)


# ------------------------------------------------------------------ heuristics
@pytest.mark.parametrize(
    "name", ["AliveCounter", "EngSpd_Cnt", "MotorSeqNo", "Msg_CTR", "RollingCounter_2", "SQC"]
)
def test_counter_names(name: str) -> None:
    assert is_counter_name(name)


@pytest.mark.parametrize(
    "name",
    ["Throttle_Pcnt", "SequenceMode", "AliveTime", "Brake_Pressure_Seq_Valid", "Discnt", "Count"],
)
def test_not_counter_names(name: str) -> None:
    assert not is_counter_name(name)


@pytest.mark.parametrize("name", ["Checksum", "E2E_CRC8", "ChkSum", "Msg_CRC", "CheckSum"])
def test_checksum_names(name: str) -> None:
    assert is_checksum_name(name)


@pytest.mark.parametrize("name", ["ChkEngineLamp", "CrcValid", "Check", "_"])
def test_not_checksum_names(name: str) -> None:
    assert not is_checksum_name(name)


def hb(i: int, counter: int, *, data: bytes | None = None, ts: float | None = None) -> Frame:
    payload = data or bytes([counter | 0x10, i & 0xFF, 0, 0, 0, 0, 0, (counter * 7) & 0xFF])
    return Frame(ts=i * 0.01 if ts is None else ts, can_id=0x100, data=payload)


def test_counter_wraps_at_the_signal_range() -> None:
    frames = [hb(i, i % 16) for i in range(40)]  # 0..15, 0..15, ... : wraps are fine
    k = kinds(triage_trace(frames, DBC))
    assert "counter_break" not in k and "checksum_stuck" not in k
    repeated = [*frames[:5], hb(5, 4), *[hb(i, i % 16) for i in range(6, 10)]]
    brk = kinds(triage_trace(repeated, DBC))["counter_break"]
    assert brk.count == 2 and brk.heuristic and brk.signal == "AliveCounter"


def test_a_healthy_checksum_is_not_stuck_by_chance() -> None:
    """100k frames with random payloads and a working 8-bit checksum: the old rule (one
    unchanged value) fired about 400 times (1/256); a run of 4 has odds of 2^-32 per frame."""
    rng = random.Random(7)  # noqa: S311 - test data, not cryptography
    frames = []
    for i in range(100_000):
        payload = bytes([0x10 | (i & 0xF)]) + rng.randbytes(6)
        frames.append(Frame(i * 0.01, 0x100, payload + bytes([(sum(payload) * 167 + 13) & 0xFF])))
    assert [f for f in triage_trace(frames, DBC).findings if f.kind != "absent"] == []


def test_a_stuck_checksum_needs_a_run() -> None:
    assert [stuck_run(b) for b in (4, 8, 16, 32, 64)] == [8, 4, 2, 1, 1]

    def frames(stuck: int) -> list[Frame]:
        out = []
        for i in range(30):
            checksum = 5 if 10 <= i < 10 + stuck else i
            out.append(hb(i, i % 16, data=bytes([0x10 | (i % 16), i, 0, 0, 0, 0, 0, checksum])))
        return out

    assert "checksum_stuck" not in kinds(triage_trace(frames(3), DBC))
    stuck = kinds(triage_trace(frames(5), DBC))["checksum_stuck"]
    # frames 10..14 carry 5; the run of unchanged values starts at frame 11
    assert stuck.count == 1 and stuck.heuristic and stuck.timestamps == (0.11,)
    assert stuck.details == {"bits": 8, "min_run": 4, "longest_run": 4, "stuck_frames": 4}
    same = [hb(i, 0, data=bytes([0x10, 0, 0, 0, 0, 0, 0, 5])) for i in range(10)]
    assert "checksum_stuck" not in kinds(triage_trace(same, DBC))  # identical frames: right


def test_unknown_ids_dlc_extended_remote_and_absent() -> None:
    frames = [
        *[hb(i, i % 16) for i in range(10)],
        Frame(0.05, 0x200, b"\x01\x02"),
        Frame(0.055, 0x200, b"", dlc=8, is_remote=True),  # a request: no DLC check
        Frame(0.06, 0x100, bytes(8), extended=True),  # same number, other id type: unknown
        Frame(0.07, 0x18FF0001, b"\x01\x02", extended=True),
    ]
    t = triage_trace(frames, DBC, bitrate=500_000)
    k = kinds(t)
    assert k["dlc_mismatch"].details == {"expected": 8, "observed": [2]}
    assert k["dlc_mismatch"].count == 1
    assert k["unknown_id"].extended is True and k["unknown_id"].details == {}
    absent = [f for f in t.findings if f.kind == "absent"]
    assert [f.can_id for f in absent] == [0x300]  # Status (0x200) appeared, if only wrongly
    assert t.dbc_used and t.bus_load


def test_undecodable_frames_are_skipped_by_the_heuristics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frames = [hb(i, i % 16) for i in range(4)]

    def heuristic(t: Any) -> list[str]:
        return [f.kind for f in t.findings if f.heuristic]

    monkeypatch.setattr(Dbc, "decode", lambda self, frame, raw=False: None)
    assert heuristic(triage_trace(frames, DBC)) == []
    monkeypatch.setattr(
        Dbc, "decode", lambda self, frame, raw=False: {"AliveCounter": 1.5, "Checksum": 0.5}
    )
    assert heuristic(triage_trace(frames, DBC)) == []  # not integers: not checked
    monkeypatch.undo()
    assert triage_trace([], DBC).findings == ()  # no frames: nothing is absent either


# ------------------------------------------------------------------ limits
def test_ids_and_findings_are_bounded() -> None:
    frames = [Frame(i * 0.001, i, b"") for i in range(50)]
    lim = Limits(max_ids=10, max_findings=3, max_refs=2)
    s, t = analyze_trace(frames, DBC, limits=lim)
    assert len(s.per_id) == 10 and s.to_dict()["omitted"] == {"ids": 40, "id_frames": 40, "gaps": 0}
    unknown = [f for f in t.findings if f.kind == "unknown_id"]
    assert len(unknown) == 3 and t.to_dict()["omitted"]["findings"] == {"unknown_id": 7}
    assert any("40 id(s) beyond the first 10" in n for n in t.notes)
    assert any("7 more unknown_id" in n for n in t.notes)
    errors = triage_trace([Frame(i * 0.001, 0, is_error=True) for i in range(10)], limits=lim)
    assert errors.findings[0].count == 10 and len(errors.findings[0].frame_indices) == 2


def test_gaps_are_bounded() -> None:
    frames = cyclic(0x100, 0.01, 100, skip=set(range(2, 98, 3)))
    s = summarize_trace(frames, DBC, limits=Limits(max_gaps=5))
    assert len(s.gaps) == 5 and s.omitted_gaps == 27


def test_too_many_channels() -> None:
    frames = [Frame(i * 0.001, 1, b"", channel=str(i)) for i in range(1100)]
    with pytest.raises(TraceFormatError, match="more than 1024 channels"):
        summarize_trace(frames)


# ------------------------------------------------------------------ validation
@pytest.mark.parametrize(
    ("row", "message"),
    [
        ("nan,0x100,01", "not a finite number"),
        ("inf,0x100,01", "not a finite number"),
        ("1e11,0x100,01", "not a finite number"),
        ("0.1,-0x5,01", "not 1 to 8 hex digits"),
        ("0.1,0x7FFFFFFFFFFF,01", "not 1 to 8 hex digits"),
        ("0.1,0x1_0,01", "not 1 to 8 hex digits"),
        ("0.1,0x800,01", "out of range for a standard id"),
        ("0.1,0x20000000,01", "out of range"),
        ("0.1,0x100,00 01 02 03 04 05 06 07 08", "at most 8 data bytes"),
        ("0.1,0x100,01,,2", "DLC 2 does not match"),
    ],
)
def test_bad_frames_are_refused(row: str, message: str) -> None:
    with pytest.raises(TraceFormatError, match=message):
        list(read_csv("timestamp,id,data_hex,extended,dlc\n" + row + "\n"))


def test_outputs_are_strict_json() -> None:
    frames = [Frame(1e-300 * i, 1, b"") for i in range(4)] + [
        Frame(1e9, 2, b""),
        Frame(-1e9, 2, b""),
    ]
    s, t = analyze_trace(frames, bitrate=500_000)
    strict_json(s.to_dict())
    strict_json(t.to_dict())
    assert s.per_id[0].rate_hz is None  # a span below 1 ns gives no rate
