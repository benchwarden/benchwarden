"""RT-ENG-9: the Timeline and the trace metadata (T-ENG-timeline, T-ENG-meta)."""

from __future__ import annotations

from pathlib import Path

from benchwarden.engine import (
    DbcSet,
    Frame,
    TimelineOptions,
    build_timeline,
    load_dbc_file,
    timeline_of_file,
)

from .conftest import gen

MS = 1_000_000


def _dbcs() -> DbcSet:
    return DbcSet([load_dbc_file(gen.BUS_DBC)])


def test_meta(bus_files: dict[str, Path], bus_dbcs: DbcSet, bus_frames: list[Frame]) -> None:
    """T-ENG-meta."""
    tl = timeline_of_file(bus_files["asc"], bus_dbcs)
    m = tl.meta
    assert (m.file, m.format, m.frames, m.error_frames, m.truncated) == (
        "bus.asc",
        "asc",
        len(bus_frames),
        0,
        False,
    )
    assert m.channels == ("1", "2")
    assert m.first_ts_ns == 0 and m.last_ts_ns == max(f.timestamp_ns for f in bus_frames)
    assert m.frames_per_id["1:0x100"] == 200 and m.frames_per_id["2:0x200"] == 21
    assert len(m.sha256) == 64 and m.bytes == bus_files["asc"].stat().st_size
    d = m.to_dict()
    assert d["ids"] == len(m.frames_per_id) and d["unknown_ids"] == 1
    assert "frames_per_id" not in m.to_dict(full=False)


def test_events() -> None:
    """T-ENG-timeline: error frames, gaps, first and last frames, state changes."""
    frames = gen.scenario(
        gen.Faults(dropout=(0x100, 1.0, 1.1), error_burst=("1", 1.5, 3, 1.0), state_fault_at=1.8)
    )
    tl = build_timeline(frames, _dbcs())
    kinds = {e.kind for e in tl.events}
    assert kinds == {"error_frame", "gap", "first_frame", "last_frame", "state_change"}
    assert [e.timestamp_ns for e in tl.events if e.kind == "error_frame"] == [
        1500 * MS,
        1501 * MS,
        1502 * MS,
    ]
    gaps = [e for e in tl.events if e.kind == "gap" and e.subject.startswith("EngineData")]
    assert len(gaps) == 1
    assert gaps[0].details["period_source"] == "dbc" and gaps[0].details["expected_ns"] == 10 * MS
    assert gaps[0].details["gap_ns"] > 100 * MS
    states = [(e.subject, e.details["label"]) for e in tl.events if e.kind == "state_change"]
    assert ("EngineData.EngineState", "Crank") in states and (
        "EngineData.EngineState",
        "Run",
    ) in states
    assert ("EngineData.EngineState", "Fault") in states
    assert ("BodyStatus.DoorState", "Open") in states
    first = next(e for e in tl.events if e.kind == "state_change")
    assert first.details["initial"] is True
    assert tl.events == tuple(sorted(tl.events, key=lambda e: e.order()))
    assert tl.error_frames["1"].tolist() == [1500 * MS, 1501 * MS, 1502 * MS]
    assert tl.meta.error_frames == 3
    assert all(isinstance(e.to_dict()["details"], dict) for e in tl.events)


def test_events_are_bounded() -> None:
    tl = build_timeline(gen.scenario(), _dbcs(), options=TimelineOptions(max_events=5))
    assert len(tl.events) == 5 and tl.events_omitted > 0


def test_max_frames_truncates() -> None:
    tl = build_timeline(gen.scenario(), _dbcs(), options=TimelineOptions(max_frames=10))
    assert tl.meta.frames == 10 and tl.meta.truncated


def test_out_of_order_frames_are_sorted() -> None:
    frames = [
        Frame(30 * MS, "1", 0x100, dlc=8, data=bytes([3] + [0] * 7)),
        Frame(10 * MS, "1", 0x100, dlc=8, data=bytes([1] + [0] * 7)),
        Frame(20 * MS, "1", 0x100, dlc=8, data=bytes([2] + [0] * 7)),
        Frame(5 * MS, "1", 0, is_error_frame=True),
        Frame(2 * MS, "1", 0, is_error_frame=True),
        Frame(1 * MS, "1", 0x7FF, dlc=1, data=b"\x00", is_remote=False),
        Frame(0, "1", 0x7FF, dlc=1, is_remote=True),
    ]
    tl = build_timeline(frames, _dbcs())
    rows = tl.keys[("1", 0x100, False)]
    assert rows.ns.tolist() == [10 * MS, 20 * MS, 30 * MS]
    assert bytes(rows.payload or b"")[::8] == b"\x01\x02\x03"
    assert tl.error_frames["1"].tolist() == [2 * MS, 5 * MS]
    assert tl.keys[("1", 0x7FF, False)].remote == 1
    assert tl.meta.first_ts_ns == 0 and tl.meta.last_ts_ns == 30 * MS


def test_remote_frames_are_kept_apart() -> None:
    frames = [
        Frame(0, "2", 0x200, dlc=2, data=b"\x01\x50"),
        Frame(MS, "2", 0x200, dlc=2, is_remote=True),
        Frame(2 * MS, "2", 0x200, dlc=2, data=b"\x00\x50"),
    ]
    tl = build_timeline(frames, _dbcs())
    rows = tl.keys[("2", 0x200, False)]
    assert rows.remote == 1 and list(rows.lengths or []) == [2, 2]
    assert rows.remote_ns.tolist() == [MS] and tl.meta.frames_per_id["2:0x200"] == 3
    info = tl.infos[("2", 0x200, False)]
    door = tl.signal(("2", 0x200, False), info.signals[0])
    assert door is not None and list(door.values) == [1, 0]  # the remote frame is not decoded


def test_a_long_frame_widens_the_rows() -> None:
    frames = [
        Frame(0, "1", 0x100, dlc=8, data=bytes([1] + [0] * 7)),
        Frame(MS, "1", 0x100, is_fd=True, dlc=12, data=bytes([2] + [0] * 11)),
        Frame(2 * MS, "1", 0x100, dlc=8, data=bytes([3] + [0] * 7)),
    ]
    tl = build_timeline(frames, _dbcs())
    rows = tl.keys[("1", 0x100, False)]
    assert rows.width == 64 and len(rows.payload or b"") == 3 * 64
    rows.widen()  # already wide: nothing changes
    assert rows.width == 64
    speed = tl.signal(("1", 0x100, False), tl.infos[("1", 0x100, False)].signals[0])
    assert speed is not None and [v * 100 for v in speed.values] == [1, 2, 3]


def test_periods() -> None:
    frames = [Frame(i * 7 * MS, "1", 0x7FF, dlc=1, data=b"\x00") for i in range(5)]
    frames += [
        Frame(0, "1", 0x7FE, dlc=1, data=b"\x00"),
        Frame(MS, "1", 0x7FE, dlc=1, data=b"\x00"),
    ]
    frames += [Frame(0, "1", 0x7FD, dlc=1, data=b"\x00")] * 3
    tl = build_timeline(frames, _dbcs())
    assert tl.period_ns(("1", 0x7FF, False)) == (7 * MS, "observed")
    assert tl.period_ns(("1", 0x7FE, False)) is None  # fewer than 3 frames
    assert tl.period_ns(("1", 0x7FD, False)) is None  # a zero median
    tl2 = build_timeline(gen.scenario(), _dbcs())
    assert tl2.period_ns(("1", 0x100, False)) == (10 * MS, "dbc")
    info = tl2.infos[("1", 0x100, False)]
    assert tl2.keys_of(info) == [("1", 0x100, False)]
    assert tl2.decoder(("1", 0x7E0, False)) is None
    assert tl2.decoder(("1", 0x100, False)) is tl2.decoder(("1", 0x100, False))
    assert tl2.last_ns() == tl2.meta.last_ts_ns


def test_a_known_id_without_decodable_frames() -> None:
    frames = [Frame(0, "1", 0x100, dlc=2, data=b"\x01\x02")]  # shorter than the DBC's 8 bytes
    tl = build_timeline(frames, _dbcs())
    assert tl.signal(("1", 0x100, False), tl.infos[("1", 0x100, False)].signals[0]) is None


def test_a_key_with_only_remote_frames() -> None:
    frames = [
        Frame(2 * MS, "1", 0x200, dlc=2, is_remote=True),
        Frame(MS, "1", 0x200, dlc=2, is_remote=True),
    ]
    tl = build_timeline(frames, _dbcs())
    rows = tl.keys[("1", 0x200, False)]
    assert len(rows.ns) == 0 and rows.remote_ns.tolist() == [MS, 2 * MS]
    assert not [e for e in tl.events if e.kind in ("first_frame", "last_frame")]
    from benchwarden.engine.checks import CheckConfig, check_cycle_time

    missing = [
        f.subject.id for f in check_cycle_time(tl, CheckConfig()) if f.rule == "cycle_time.missing"
    ]
    assert 0x200 in missing
