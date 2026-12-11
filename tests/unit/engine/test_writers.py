"""RT-ENG-8: the writers (T-ENG-write-asc, -write-blf, -write-csv, -roundtrip)."""

from __future__ import annotations

import io
from pathlib import Path

import can
import pytest

from benchwarden.engine import (
    DbcSet,
    Frame,
    csv_lines,
    decoded_csv_lines,
    load_dbc_file,
    read_frames,
    to_asc_bytes,
    write_asc,
    write_blf,
    write_lines,
)
from benchwarden.engine.writers import BlfWriter, seconds_text

from .conftest import gen

MS = 1_000_000
EDGE = [
    Frame(0, "1", 0x123, dlc=3, data=b"\x01\x02\x03", direction="rx"),
    Frame(1 * MS, "1", 0x1ABCDE, is_extended=True, dlc=8, data=bytes(range(8)), direction="tx"),
    Frame(2 * MS, "2", 0x55, dlc=4, is_remote=True, direction="rx"),
    Frame(3 * MS, "1", 0x300, is_fd=True, dlc=12, data=bytes(range(12)), direction="rx"),
    Frame(4 * MS, "1", 0x301, is_fd=True, dlc=16, is_remote=True, direction="tx"),
    Frame(5 * MS, "2", 0, is_error_frame=True),
    Frame(6 * MS + 1, "1", 0x124, dlc=0, data=b"", direction="rx"),
    Frame(7 * MS, None, 0x125, dlc=1, data=b"\xff", direction=None),
]


def _norm(frames: list[Frame]) -> list[Frame]:
    """No channel means CAN 1 in ASC and BLF; no direction means received (error frames have
    none)."""
    return [
        f._replace(
            channel=f.channel or "1", direction=None if f.is_error_frame else f.direction or "rx"
        )
        for f in frames
    ]


def test_asc_round_trip() -> None:
    out = to_asc_bytes(EDGE, comment="window 0 to 1 s\nsecond line")
    assert b"// window 0 to 1 s\n// second line\n" in out
    assert list(read_frames(io.BytesIO(out), "asc")) == _norm(EDGE)
    buf = io.BytesIO()
    write_asc(EDGE, buf)
    assert buf.getvalue() == to_asc_bytes(EDGE)


def test_blf_round_trip_and_determinism() -> None:
    a, b = io.BytesIO(), io.BytesIO()
    write_blf(EDGE, a)
    write_blf(EDGE, b)
    assert a.getvalue() == b.getvalue()
    assert list(read_frames(io.BytesIO(a.getvalue()), "blf")) == _norm(EDGE)


def test_csv_round_trip() -> None:
    buf = io.BytesIO()
    write_lines(csv_lines(EDGE), buf)
    got = list(read_frames(io.BytesIO(buf.getvalue()), "csv"))
    assert got == EDGE


def test_python_can_reads_our_files(tmp_path: Path, bus_frames: list[Frame]) -> None:
    """T-ENG-write-asc, T-ENG-write-blf: an independent reader agrees."""
    blf = tmp_path / "ours.blf"
    asc = tmp_path / "ours.asc"
    with blf.open("wb") as fh:
        write_blf(bus_frames, fh)
    asc.write_bytes(to_asc_bytes(bus_frames))
    for path in (blf, asc):
        reader = can.LogReader(str(path))
        msgs = list(reader)
        reader.stop()
        start = getattr(reader, "start_timestamp", 0.0) or 0.0
        assert len(msgs) == len(bus_frames)
        for m, f in zip(msgs, bus_frames, strict=True):
            assert round((m.timestamp - start) * 1e6) == f.timestamp_ns // 1000, path.suffix
            assert m.arbitration_id == f.arbitration_id and m.is_extended_id == f.is_extended
            assert bytes(m.data) == (b"" if f.is_remote else f.data)
            assert m.is_rx == (f.direction != "tx")
            assert m.is_fd == f.is_fd and m.is_remote_frame == f.is_remote
            assert int(m.channel) + 1 == int(f.channel or 1)  # python-can counts from 0


def test_round_trip_through_every_format(bus_frames: list[Frame]) -> None:
    """T-ENG-roundtrip: BLF → ASC → CSV → BLF keeps every frame."""
    blf = io.BytesIO()
    write_blf(bus_frames, blf)
    a = list(read_frames(io.BytesIO(blf.getvalue()), "blf"))
    b = list(read_frames(io.BytesIO(to_asc_bytes(a)), "asc"))
    buf = io.BytesIO()
    write_lines(csv_lines(b), buf)
    c = list(read_frames(io.BytesIO(buf.getvalue()), "csv"))
    blf2 = io.BytesIO()
    write_blf(c, blf2)
    assert list(read_frames(io.BytesIO(blf2.getvalue()), "blf")) == bus_frames
    assert blf2.getvalue() == blf.getvalue()


def test_many_frames_span_containers() -> None:
    frames = [
        Frame(i * 1000, "1", i % 0x7FF, dlc=8, data=bytes([i & 0xFF] * 8)) for i in range(20_000)
    ]
    buf = io.BytesIO()
    w = BlfWriter(buf, level=1)
    for f in frames:
        w.write(f)
    w.close()
    assert buf.getvalue().count(b"LOBJ") > 2
    assert len(list(read_frames(io.BytesIO(buf.getvalue()), "blf"))) == 20_000


def test_empty_blf() -> None:
    buf = io.BytesIO()
    write_blf([], buf)
    assert list(read_frames(io.BytesIO(buf.getvalue()), "blf")) == []


def test_a_late_start_time_in_the_header() -> None:
    buf = io.BytesIO()
    write_blf([Frame(90_000 * 10**9, "1", 1, dlc=1, data=b"\x01")], buf)  # past the first day
    assert len(list(read_frames(io.BytesIO(buf.getvalue()), "blf"))) == 1


def test_seconds_text() -> None:
    assert seconds_text(0) == "0.000000"
    assert seconds_text(1_500_000_000) == "1.500000"
    assert seconds_text(1_000_000_001) == "1.000000001"
    assert seconds_text(-2_000_000) == "-0.002000"
    assert seconds_text(1_234_567_891, digits=3) == "1.234"


def test_decoded_csv() -> None:
    dbcs = DbcSet([load_dbc_file(gen.BUS_DBC), load_dbc_file(gen.J1939_DBC)])
    frames = gen.scenario(duration_s=0.3)
    frames.append(Frame(300 * MS, "=cmd", 0x100, dlc=2, data=b"\x01\x02"))  # too short: skipped
    frames.append(Frame(301 * MS, "=cmd", 0x200, dlc=2, data=b"\x01\x50"))
    frames.append(Frame(302 * MS, "1", 0, is_error_frame=True))
    lines = list(decoded_csv_lines(frames, dbcs))
    assert lines[0] == "timestamp,channel,id,message,signal,value,unit,label"
    assert any(",EngineData,EngineState,2,,Run" in line for line in lines)
    assert any(",PropB_Status,ExampleTemp,25.0,degC," in line for line in lines)
    assert any(
        line.startswith("0.301000000,'=cmd,0x200,BodyStatus,DoorState,1,,Open") for line in lines
    )
    assert not any(",0x7E0," in line for line in lines)  # unknown ids are skipped


def test_csv_cells_are_quoted() -> None:
    frames = [Frame(0, 'a,"b"', 0x1, dlc=1, data=b"\x01")]
    line = list(csv_lines(frames))[1]
    assert '"a,""b"""' in line


def test_unknown_fd_length_falls_back_to_dlc_15() -> None:
    f = Frame(0, "1", 0x1, is_fd=True, dlc=13, data=bytes(13))  # not a CAN FD length
    assert b" f 13 " in to_asc_bytes([f])
    with pytest.raises(Exception):  # noqa: B017  (our reader refuses the invalid length)
        list(read_frames(io.BytesIO(to_asc_bytes([f])), "asc"))
