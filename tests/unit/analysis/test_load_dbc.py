"""Trace loading and DBC helpers (ADR-0020; RPT-4, DRV-13): our own ASC/BLF/CSV readers and
DBC parser, checked against python-can's writers and the corpus."""

from __future__ import annotations

import io
import struct
import zlib
from pathlib import Path
from typing import Any

import can
import pytest

from benchwarden.analysis import (
    AnalysisCancelled,
    DbcError,
    Frame,
    Limits,
    TraceFormatError,
    decode_frames,
    frame_from_dict,
    load_dbc,
    read_asc,
    read_blf,
    read_csv,
    read_trace,
    to_asc,
)
from benchwarden.analysis.asc import asc_date
from benchwarden.analysis.dbc import decode_message

CORPUS = Path(__file__).parents[2] / "fixtures" / "analysis"
DBC = (CORPUS / "ecu.dbc").read_text(encoding="utf-8")
HEADER = "date x\nbase hex  timestamps absolute\nBegin Triggerblock x\n"


def frames(n: int = 3) -> list[Frame]:
    return [Frame(ts=i * 0.01, can_id=0x100, data=bytes([i, 2, 3])) for i in range(n)] + [
        Frame(ts=0.5, can_id=0x18FF0001, extended=True, data=b"\x01"),
        Frame(ts=0.6, can_id=0, is_error=True),
    ]


class _Keep(io.BytesIO):
    """A BytesIO whose content survives python-can's writer closing it."""

    value = b""

    def close(self) -> None:
        self.value = self.getvalue()
        super().close()


def blf_of(messages: list[can.Message]) -> bytes:
    buf = _Keep()
    writer = can.BLFWriter(buf)
    for m in messages:
        writer.on_message_received(m)
    writer.stop()
    return buf.value


def asc_of(messages: list[can.Message]) -> str:
    text = io.StringIO()
    writer = can.ASCWriter(text)
    for m in messages:
        writer.on_message_received(m)
    out = text.getvalue()
    writer.stop()
    return out


# ------------------------------------------------------------------ formats
def test_asc_round_trip_is_identical() -> None:
    """Parse -> serialize -> parse gives the same frames."""
    first = list(read_asc((CORPUS / "bus.asc").read_bytes()))
    again = list(read_asc(to_asc(first)))
    assert [f.to_dict() for f in again] == [f.to_dict() for f in first]
    assert len(first) == 228 and sum(f.is_error for f in first) == 2
    assert {f.channel for f in first} == {"1"}  # the file's own channel numbering


def test_the_three_formats_agree() -> None:
    asc = [f.to_dict() for f in read_trace((CORPUS / "bus.asc").read_text(), "asc")]
    blf = [f.to_dict() for f in read_trace((CORPUS / "bus.blf").read_bytes(), "blf")]
    csv = [f.to_dict() for f in read_trace((CORPUS / "bus.csv").read_bytes(), "csv")]
    assert blf == asc and csv == asc


def test_our_readers_agree_with_python_can() -> None:
    """python-can reads the corpus the same way (channels are 0-based there)."""
    ours = list(read_asc((CORPUS / "bus.asc").read_text()))
    with can.ASCReader(io.StringIO((CORPUS / "bus.asc").read_text())) as reader:
        theirs = list(reader)
    assert len(ours) == len(theirs)
    for a, b in zip(ours, theirs, strict=True):
        assert (a.ts, a.data, a.is_error) == (b.timestamp, bytes(b.data), b.is_error_frame)
        if not a.is_error:  # python-can marks error frames extended, with id 0
            assert (a.can_id, a.extended) == (b.arbitration_id, b.is_extended_id)
        assert a.channel == str(b.channel + 1)


def test_inputs_are_text_bytes_or_file_like_never_paths(tmp_path: Path) -> None:
    text = (CORPUS / "bus.asc").read_text()
    assert len(list(read_asc(io.StringIO(text)))) == 228
    assert len(list(read_blf(io.BytesIO((CORPUS / "bus.blf").read_bytes())))) == 228
    (tmp_path / "x.asc").write_text(text)
    with pytest.raises(TraceFormatError, match="No CAN frames found"):
        list(read_asc(str(tmp_path / "x.asc")))  # a path is just text, and not a trace
    with pytest.raises(TraceFormatError, match="binary"):
        read_trace("text", "blf")
    with pytest.raises(TraceFormatError, match="Unknown trace format"):
        read_trace(b"", "mf4")  # type: ignore[arg-type]


def test_streams_are_bounded_single_use_and_report_progress() -> None:
    seen: list[int] = []
    stream = read_asc(
        (CORPUS / "bus.asc").read_bytes(),
        max_frames=10,
        limits=Limits(progress_every=4),
        progress=seen.append,
    )
    assert len(list(stream)) == 10 and stream.truncated and stream.frames_read == 10
    assert seen == [4, 8, 10]
    with pytest.raises(TraceFormatError, match="already read"):
        list(stream)
    whole = read_csv((CORPUS / "bus.csv").read_text(), limits=Limits(max_frames=500))
    assert len(list(whole)) == 228 and not whole.truncated


def test_progress_can_cancel() -> None:
    stream = read_asc(
        (CORPUS / "bus.asc").read_bytes(),
        limits=Limits(progress_every=50),
        progress=lambda n: n < 100,
    )
    with pytest.raises(AnalysisCancelled, match="cancelled after 100 frames"):
        list(stream)


def test_input_size_limit() -> None:
    data = (CORPUS / "bus.asc").read_bytes()
    small = Limits(max_input_bytes=1000)
    for source in (data, data.decode(), io.BytesIO(data)):
        with pytest.raises(TraceFormatError, match="larger than the 1000 byte limit"):
            read_asc(source, limits=small)  # type: ignore[arg-type]  # all three kinds
    with pytest.raises(TraceFormatError, match="limit"):
        read_blf(b"x" * 2000, limits=small)
    with pytest.raises(Exception, match="positive integer"):
        Limits(max_frames=0)


# ------------------------------------------------------------------ ASC details
def test_asc_variants_python_can_writes() -> None:
    messages = [
        can.Message(timestamp=5.0, arbitration_id=0x123, is_extended_id=False, data=b"\x01"),
        can.Message(
            timestamp=5.1, arbitration_id=0x12, is_extended_id=True, is_remote_frame=True, dlc=4
        ),
        can.Message(
            timestamp=5.2,
            arbitration_id=0x7FF,
            is_extended_id=False,
            is_fd=True,
            bitrate_switch=True,
            data=bytes(range(12)),
        ),
        can.Message(timestamp=5.3, is_error_frame=True, channel=1),
    ]
    got = list(read_asc(asc_of(messages)))
    assert [round(f.ts, 6) for f in got] == [0.0, 0.1, 0.2, 0.3]
    assert got[0].data == b"\x01" and not got[0].extended
    assert got[1].is_remote and got[1].extended and got[1].length == 4 and got[1].data == b""
    assert got[2].fd and got[2].data == bytes(range(12)) and got[2].length == 12
    assert got[3].is_error and got[3].channel == "2"


def test_asc_dec_base_relative_timestamps_and_extra_fields() -> None:
    text = (
        "date Mon Jan 1 00:00:00.000 2024\n"
        "base dec  timestamps relative\n"
        "// a comment\n"
        "Begin Triggerblock Mon Jan 1 00:00:00.000 2024\n"
        "   0.500000 Start of measurement\n"
        "   0.100000 2  256             Tx   d 2 1 255  Length = 1000 BitCount = 64\n"
        "   0.200000 2  Statistic: D 1 R 0\n"
        "   0.050000 2  ErrorFrame ECC: 10100010\n"
        "   0.010000 CANFD   3 Rx 100x  Name 1 0 9 12 0 1 2 3 4 5 6 7 8 9 10 11 0 0\n"
        "End TriggerBlock\n"
    )
    got = list(read_asc(text))
    assert [round(f.ts, 6) for f in got] == [0.6, 0.85, 0.86]  # each relative to the previous
    assert (got[0].can_id, got[0].data, got[0].channel) == (256, b"\x01\xff", "2")
    assert got[1].is_error
    assert got[2].fd and got[2].extended and got[2].can_id == 100
    assert got[2].data == bytes(range(12))


def test_asc_empty_frames_and_bad_ids() -> None:
    got = list(read_asc(HEADER + " 0.1 1 100 Rx d 0\n"))
    assert got[0].data == b"" and got[0].length == 0
    with pytest.raises(TraceFormatError, match="'XYZ' is not a CAN id"):
        list(read_asc(HEADER + " 0.1 1 XYZ Rx d 0\n"))


def test_asc_classic_dlc_above_8_means_8_bytes() -> None:
    got = list(read_asc(HEADER + " 0.1 1 100 Rx d F 01 02 03 04 05 06 07 08\n"))
    assert got[0].length == 8 and got[0].data == bytes(range(1, 9))


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (" 0.1 1  100 Rx d 8 zz\n", "line 4: the frame has 1 data byte"),
        (" 0.1 1  100 Rx d 2 zz 01\n", "not a number"),
        (" 0.1 1  800 Rx d 1 01\n", "0x800 is out of range for a standard id"),
        (" 0.1 1  20000000x Rx d 1 01\n", "out of range for an extended id"),
        (" 0.1 1  100 Rx d 1G 01\n", "DLC '1G' is not a number"),
        (" 0.1 1  100 Rx d 10 01\n", "DLC 16 is out of range"),
        (" 0.1 1  100 Rx\n", "no type"),
        (" 0.1 1  100 Rx d\n", "no DLC"),
        (" 0.1 1  100 Rx r 99\n", "DLC 153 is above 15"),
        (" 0.1 CANFD 1 Rx\n", "no channel, direction and id"),
        (" 0.1 CANFD 1 Rx 100 1 0 9\n", "lacks BRS"),
        (" 0.1 CANFD 1 Rx 100 1 0 9 13 00\n", "not a CAN FD length"),
        (" 0.1 CANFD 1 Rx 100 1 0 20 12 00\n", "DLC 32 is out of range"),
        (" 0.1 CANFD 1 Rx 100 1 0 9 12 00 01\n", "2 data byte"),
        (" 99999999999.0 1  100 Rx d 1 01\n", "timestamp is above"),
        (" 0.1 1  100 Rx d 1 1FF\n", "out of range"),
    ],
)
def test_malformed_asc_lines(line: str, message: str) -> None:
    with pytest.raises(TraceFormatError, match=message):
        list(read_asc(HEADER + line))


def test_asc_remote_and_fd_without_data() -> None:
    got = list(
        read_asc(
            HEADER + " 0.1 1  100 Rx r\n 0.2 CANFD 1 Rx 101 1 0 9 0\n 0.3 CANFD 1 Rx ErrorFrame\n"
        )
    )
    assert got[0].is_remote and got[0].length == 0
    assert got[1].is_remote and got[1].fd and got[1].length == 12
    assert got[2].is_error and got[2].fd


def test_asc_line_length_limit() -> None:
    with pytest.raises(TraceFormatError, match="longer than 100 bytes"):
        list(
            read_asc(
                HEADER + " 0.1 1 100 Rx d 1 01" + " " * 200 + "\n",
                limits=Limits(max_line_bytes=100),
            )
        )


def test_a_header_only_asc_is_an_empty_trace_but_garbage_is_not() -> None:
    assert list(read_asc(to_asc([]))) == []
    with pytest.raises(TraceFormatError, match="No CAN frames found") as info:
        list(read_asc(HEADER + "this is not a frame\n"))
    assert "1 line(s) were not CAN frames" in str(info.value)
    with pytest.raises(TraceFormatError, match="No CAN frames found"):
        list(read_asc(bytes(range(256)) * 4))


def test_asc_date_is_utc_and_pure() -> None:
    assert asc_date(0.0) == "Thu Jan 01 00:00:00.000 1970"
    assert asc_date(1_700_000_000.25) == "Tue Nov 14 22:13:20.250 2023"
    assert asc_date(951_782_400.0) == "Tue Feb 29 00:00:00.000 2000"  # leap day
    assert asc_date(12.0) == "Thu Jan 01 00:00:00.000 1970"  # not a Unix time


def test_to_asc_writes_every_frame_kind() -> None:
    items = [
        Frame(1000.0, 0x100, b"\x01\x02", channel="2"),
        Frame(1000.1, 0x1ABCDEF, b"", extended=True, dlc=3, is_remote=True),
        Frame(1000.2, 0x10, bytes(16), fd=True),
        Frame(1000.3, 0, is_error=True),
        Frame(1000.4, 0x11, b"", fd=True, dlc=8, is_remote=True),
    ]
    back = list(read_asc(to_asc(items)))
    assert [(f.can_id, f.data, f.extended, f.fd, f.is_error, f.is_remote) for f in back] == [
        (f.can_id, f.data, f.extended, f.fd, f.is_error, f.is_remote) for f in items
    ]
    assert back[0].channel == "2" and back[1].length == 3 and back[4].length == 8
    with can.ASCReader(io.StringIO(to_asc(items).decode())) as reader:
        assert len(list(reader)) == 5  # python-can reads what we write


# ------------------------------------------------------------------ BLF details
def test_blf_object_types_python_can_writes() -> None:
    data = blf_of(
        [
            can.Message(timestamp=10.0, arbitration_id=0x10, is_extended_id=False, data=b"\x01"),
            can.Message(
                timestamp=10.5,
                arbitration_id=0x11,
                is_extended_id=False,
                is_fd=True,
                data=bytes(12),
            ),
            can.Message(timestamp=10.6, arbitration_id=0x12, is_remote_frame=True, dlc=2),
            can.Message(timestamp=11.0, is_error_frame=True, channel=2),
        ]
    )
    got = list(read_blf(data))
    assert [round(f.ts, 6) for f in got] == [0.0, 0.5, 0.6, 1.0]  # relative to the file start
    assert got[1].fd and got[1].length == 12
    assert got[2].is_remote and got[2].extended and got[2].length == 2
    assert got[3].is_error and got[3].channel == "3"


def _blf(objects: bytes, *, compress: bool = True) -> bytes:
    header = bytearray(blf_of([]))[:144]
    payload = zlib.compress(objects) if compress else objects
    body = struct.pack("<H6xL4x", 2 if compress else 0, len(objects)) + payload
    size = 16 + len(body)
    return bytes(header) + struct.pack("<4sHHLL", b"LOBJ", 16, 1, size, 10) + body + bytes(size % 4)


def _container(method: int, payload: bytes) -> bytes:
    header = bytearray(blf_of([]))[:144]
    body = struct.pack("<H6xL4x", method, 0) + payload
    size = 16 + len(body)
    return bytes(header) + struct.pack("<4sHHLL", b"LOBJ", 16, 1, size, 10) + body + bytes(size % 4)


def _obj(kind: int, body: bytes, *, version: int = 1, stamp: int = 1000, flags: int = 2) -> bytes:
    head = struct.pack("<LHHQ", flags, 0, 0, stamp) if version == 1 else bytes(24)
    size = 16 + len(head) + len(body)
    return struct.pack("<4sHHLL", b"LOBJ", 16 + len(head), version, size, kind) + head + body


def test_blf_fd64_and_unknown_objects() -> None:
    fd64 = struct.pack("<BBBBLLLLLLLHBBL", 1, 9, 12, 0, 0x123, 0, 0x1000, 0, 0, 0, 0, 0, 0, 0, 0)
    objects = (
        _obj(101, fd64 + bytes(range(12)), stamp=5_000_000)
        + _obj(96, bytes(40))  # a GLOBAL_MARKER: skipped
        + _obj(1, struct.pack("<HBBL8s", 1, 0, 1, 0x100, b"\x07" + bytes(7)), version=7)  # skipped
        + _obj(1, struct.pack("<HBBL8s", 1, 0, 1, 0x100, b"\x07" + bytes(7)), stamp=7, flags=1)
    )
    got = list(read_blf(_blf(objects)))
    assert len(got) == 2
    assert got[0].fd and got[0].data == bytes(range(12)) and got[0].ts == 0.005
    assert got[1].data == b"\x07" and got[1].ts == 7e-5  # 10 µs units
    assert list(read_blf(_blf(b"", compress=False))) == []


@pytest.mark.parametrize(
    ("objects", "message"),
    [
        (struct.pack("<4sHHLL", b"LOBJ", 32, 1, 0, 1) + bytes(40), "claims 0 bytes"),
        (struct.pack("<4sHHLL", b"LOBJ", 32, 7, 0, 86) + bytes(64), "claims 0 bytes"),
        (b"XXXX" + bytes(60), "no LOBJ signature"),
        (_obj(1, b"\x00\x01"), "too small for a CAN message"),
        (_obj(100, bytes(10)), "too small for a CAN FD message"),
        (_obj(101, bytes(10)), "too small for a CAN FD message"),
        (_obj(73, bytes(10)), "too small for an error frame"),
        (struct.pack("<4sHHLL", b"LOBJ", 32, 1, 20, 1) + bytes(4), "too small for its header"),
        (_obj(1, struct.pack("<HBBL8s", 1, 0, 20, 0x100, bytes(8))), "DLC 20"),
        (_obj(1, struct.pack("<HBBL8s", 1, 0, 1, 0x900, bytes(8))), "standard id 0x900"),
        (_obj(100, struct.pack("<HBBLLBBB5x64s", 1, 0, 9, 1, 0, 0, 1, 13, bytes(64))), "13 data"),
        (_obj(1, struct.pack("<HBBL8s", 1, 0, 1, 1, bytes(8)), stamp=2**63, flags=1), "timestamp"),
    ],
)
def test_hostile_blf_objects(objects: bytes, message: str) -> None:
    with pytest.raises(TraceFormatError, match=message):
        list(read_blf(_blf(objects, compress=False)))


def test_hostile_blf_files() -> None:
    with pytest.raises(TraceFormatError, match="not a BLF trace"):
        list(read_blf(b"not a blf file at all"))
    good = (CORPUS / "bus.blf").read_bytes()
    with pytest.raises(TraceFormatError, match="file header claims"):
        list(read_blf(good[:4] + struct.pack("<L", 10**6) + good[8:]))
    with pytest.raises(TraceFormatError, match="stray byte"):
        list(read_blf(good + b"\x01\x02"))
    assert len(list(read_blf(good + bytes(3)))) == 228  # zero padding is fine
    cut = good[: len(good) - 20]
    with pytest.raises(TraceFormatError, match="claims"):
        list(read_blf(cut))
    with pytest.raises(TraceFormatError, match="not valid zlib"):
        list(read_blf(_container(2, b"not zlib data")))
    assert list(read_blf(_container(9, b"whatever"))) == []  # unknown compression: skipped
    big = _obj(1, struct.pack("<HBBL8s", 1, 0, 1, 1, bytes(8)) + bytes(100))
    with pytest.raises(TraceFormatError, match="above the 64 limit"):
        list(read_blf(_blf(big), limits=Limits(max_blf_object_bytes=64)))


def test_blf_header_versions_padding_and_top_level_objects() -> None:
    v2 = (
        struct.pack("<4sHHLL", b"LOBJ", 40, 2, 16 + 24 + 16, 1)
        + struct.pack("<LBxHQ8x", 2, 0, 0, 3_000_000)
        + struct.pack("<HBBL8s", 2, 0, 1, 0x80000123, b"\x09" + bytes(7))
    )
    padded = _obj(1, struct.pack("<HBBL8s", 1, 0, 1, 1, bytes(8))) + bytes(4)
    fd_remote = _obj(100, struct.pack("<HBBLLBBB5x64s", 1, 0x80, 9, 2, 0, 0, 1, 0, bytes(64)))
    fd64_remote = _obj(
        101, struct.pack("<BBBBLLLLLLLHBBL", 1, 9, 0, 0, 3, 0, 0x1010, 0, 0, 0, 0, 0, 0, 0, 0)
    )
    got = list(read_blf(_blf(v2 + padded + fd_remote + fd64_remote)))
    assert got[0].ts == 0.003 and got[0].extended and got[0].can_id == 0x123
    assert got[0].channel == "2" and got[1].can_id == 1
    assert got[2].is_remote and got[2].fd and got[2].length == 12
    assert got[3].is_remote and got[3].fd and got[3].can_id == 3
    top = _blf(b"", compress=False) + _obj(1, struct.pack("<HBBL8s", 1, 0, 1, 1, bytes(8)))
    assert list(read_blf(top)) == []  # a CAN object outside a container is skipped
    header = bytes(bytearray(blf_of([]))[:144])
    with pytest.raises(TraceFormatError, match="top-level object 1 has no LOBJ"):
        list(read_blf(header + b"XXXX" + bytes(28)))
    with pytest.raises(TraceFormatError, match="container 1 is too small"):
        list(read_blf(header + struct.pack("<4sHHLL", b"LOBJ", 16, 1, 20, 10) + bytes(4)))
    with pytest.raises(TraceFormatError, match="DLC 20"):
        list(
            read_blf(
                _blf(_obj(100, struct.pack("<HBBLLBBB5x64s", 1, 0, 20, 2, 0, 0, 1, 0, bytes(64))))
            )
        )


def test_blf_signature_search_waits_for_more_data() -> None:
    obj = _obj(1, struct.pack("<HBBL8s", 1, 0, 1, 0x100, b"\x05" + bytes(7)))
    header = bytes(bytearray(blf_of([]))[:144])
    out = header
    for part in (obj + bytes(4), bytes(8), obj):  # padding, then the next object later
        body = struct.pack("<H6xL4x", 0, len(part)) + part
        size = 16 + len(body)
        out += struct.pack("<4sHHLL", b"LOBJ", 16, 1, size, 10) + body + bytes(size % 4)
    with pytest.raises(TraceFormatError, match="no LOBJ signature"):
        list(read_blf(out))  # 12 zero bytes between objects: more than the padding allows


def test_blf_objects_may_span_containers() -> None:
    obj = _obj(1, struct.pack("<HBBL8s", 1, 0, 2, 0x100, b"\x01\x02" + bytes(6)))
    header = bytearray(blf_of([]))[:144]
    parts = [obj[:10], obj[10:30], obj[30:]]
    out = bytes(header)
    for part in parts:
        body = struct.pack("<H6xL4x", 0, len(part)) + part
        size = 16 + len(body)
        out += struct.pack("<4sHHLL", b"LOBJ", 16, 1, size, 10) + body + bytes(size % 4)
    got = list(read_blf(out))
    assert len(got) == 1 and got[0].data == b"\x01\x02"


# ------------------------------------------------------------------ CSV details
def test_unreadable_csv() -> None:
    with pytest.raises(TraceFormatError, match="lacks timestamp"):
        list(read_csv("ts,id,data\n"))
    with pytest.raises(TraceFormatError, match="CSV line 2 can't be read"):
        list(read_csv("timestamp,id,data_hex\nx,0x100,01\n"))
    with pytest.raises(TraceFormatError, match="line 2: extended must be 0/1"):
        list(read_csv("timestamp,id,data_hex,extended\n0.1,100,01,maybe\n"))
    with pytest.raises(TraceFormatError, match="more than 64 columns"):
        list(read_csv("timestamp,id,data_hex\n" + "1," * 100 + "\n"))


def test_csv_details() -> None:
    text = "timestamp,id,data_hex\n0.1,100,01 02\n\n0.2,0x7FF,\n"
    got = list(read_csv(text.encode()))
    assert [(f.can_id, f.data, f.length) for f in got] == [(0x100, b"\x01\x02", 2), (0x7FF, b"", 0)]
    flags = list(read_csv("timestamp,id,data_hex,extended,dlc,error\n0,1,,true,0,1\n"))
    assert flags[0].is_error and not flags[0].extended  # an error frame carries no id
    more = list(
        read_csv(
            "timestamp,id,data_hex,fd,remote,dlc,channel\n"
            "0,1,00 01 02 03 04 05 06 07 08 09 0A 0B,1,0,,can2\n"
            "0.1,2,,0,1,4,\n"
        )
    )
    assert more[0].fd and more[0].length == 12 and more[0].channel == "can2"
    assert more[1].is_remote and more[1].length == 4 and more[1].channel is None


def test_csv_fd_and_remote_rules() -> None:
    with pytest.raises(TraceFormatError, match="not a CAN FD length"):
        list(read_csv("timestamp,id,data_hex,fd\n0,1," + "00" * 13 + ",1\n"))
    with pytest.raises(TraceFormatError, match="a remote frame carries no data"):
        list(read_csv("timestamp,id,data_hex,remote\n0,1,01,1\n"))


def test_csv_header_only_is_empty() -> None:
    assert list(read_csv("timestamp,id,data_hex\n")) == []


# ------------------------------------------------------------------ captures
def test_capture_frames_from_can_read() -> None:
    f = frame_from_dict({"ts": 1.5, "id": 0x100, "data_hex": "01 02", "extended": False})
    assert (f.ts, f.can_id, f.data) == (1.5, 0x100, b"\x01\x02")
    back = list(read_asc(to_asc(frames())))
    assert back[-1].is_error and back[-2].extended
    assert Frame(0.0, 1, b"\x01\x02", dlc=8).length == 8
    assert frames()[0].to_dict()["data_hex"] == "00 02 03"
    with pytest.raises(TraceFormatError, match="can't be read"):
        frame_from_dict({"id": 1})
    with pytest.raises(TraceFormatError, match="out of range"):
        frame_from_dict({"ts": 0, "id": 0x800})


# ------------------------------------------------------------------ DBC
def test_dbc_messages_and_decode() -> None:
    dbc = load_dbc(DBC.encode())
    hb = dbc.message(0x100, False)
    assert hb is not None and hb.name == "Heartbeat" and hb.cycle_time_ms == 10.0
    assert dbc.message(0x100, True) is None  # the id type matters
    ext = dbc.message(0x18FF0001, True)
    assert ext is not None and ext.cycle_time_ms is None
    data = bytes([0x13, 100, 0, 0, 0, 0, 0, 0x99])
    scaled = dbc.decode(Frame(0.0, 0x100, data))
    assert scaled == {"AliveCounter": 3, "State": 1, "Uptime": 1.0, "Checksum": 0x99}
    raw = dbc.decode(Frame(0.0, 0x100, data), raw=True)
    assert raw is not None and raw["Uptime"] == 100
    assert dbc.decode(Frame(0.0, 0x100, b"\x01")) is None  # too short
    assert dbc.decode(Frame(0.0, 0x123, data)) is None


def test_decode_frames_keeps_what_it_cannot_decode() -> None:
    dbc = load_dbc(DBC)
    items: list[dict[str, Any]] = [
        {"ts": 0.0, "id": 0x200, "data_hex": "05 E8 03 00 00 00 00 00"},
        {"ts": 0.1, "id": 0x7E8, "data_hex": "01"},
        {"ts": 0.2, "id": 0x200, "data_hex": "zz"},
        {"ts": 0.3, "data_hex": "01"},
    ]
    out = decode_frames(items, dbc)
    assert out[0]["decoded"] == {"message": "Status", "signals": {"Mode": 5, "Voltage": 1.0}}
    assert out[1:] == items[1:]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("BO_ broken", "line 1: the BO_ line is not"),
        ("BO_ 1 M: 8 A\n SG_ x 0|8@1+", "line 2: the SG_ line is not"),
        (' SG_ S : 0|8@1+ (1,0) [0|0] "" A', "comes before any BO_"),
        ("WHAT_ is this", "'WHAT_' is not a DBC keyword"),
        ("BO_ 1 M: 8 A\n?", "unexpected character"),
        ('CM_ "never closed', "no closing ';'"),
        ('VERSION ""\nNS_ :\n\tCM_\n\tBA_\n\nBS_:\nBU_: A', "defines no messages"),
        ("BO_ 2048 M: 8 A", "out of range for a standard id"),
        ('BO_ 1 M: 8 A\n SG_ S : 0|0@1+ (1,0) [0|0] "" A', "length of 0 bits"),
        ('BO_ 1 M: 8 A\n SG_ S : 0|65@1+ (1,0) [0|0] "" A', "65 bits"),
        ('BO_ 1 M: 8 A\n SG_ S : 0|4000000000@1+ (1,0) [0|1] "" A', "SG_ line is not"),
        ('BO_ 1 M: 64 A\n SG_ S : 0|600@1+ (1,0) [0|0] "" A', "outside the 512 bits"),
        ('BO_ 1 M: 2 A\n SG_ S : 8|16@1+ (1,0) [0|0] "" A', "does not fit"),
        ('BO_ 1 M: 2 A\n SG_ S : 0|8@1+ (1e999,0) [0|0] "" A', "not finite"),
        (
            'BO_ 1 M: 8 A\n SG_ S : 0|16@1+ (1,0) [0|0] "" A\nSIG_VALTYPE_ 1 S : 1;',
            "float of 16 bits",
        ),
    ],
)
def test_dbc_errors_name_the_line(text: str, message: str) -> None:
    with pytest.raises(DbcError, match=message) as info:
        load_dbc(text)
    assert info.value.hint


def test_dbc_limits() -> None:
    two = 'BO_ 1 A: 8 X\n SG_ S : 0|8@1+ (1,0) [0|0] "" X\nBO_ 2 B: 8 X\n'
    with pytest.raises(DbcError, match="more than 1 messages"):
        load_dbc(two, limits=Limits(max_dbc_messages=1))
    with pytest.raises(DbcError, match="more than 1 signals"):
        load_dbc(two + ' SG_ T : 0|8@1+ (1,0) [0|0] "" X\n', limits=Limits(max_dbc_signals=1))
    with pytest.raises(DbcError, match="larger than the 10 byte limit"):
        load_dbc(two.encode(), limits=Limits(max_dbc_bytes=10))
    with pytest.raises(DbcError, match="longer than 20 characters"):
        load_dbc(two + 'CM_ "' + "x" * 50 + '";\n', limits=Limits(max_dbc_line_bytes=20))


def test_dbc_skips_what_it_does_not_need() -> None:
    text = (
        '﻿VERSION "1"\n\nNS_ :\n\tNS_DESC_\n\tCM_\n\tBA_DEF_\n\tSG_MUL_VAL_\n\nBS_:\n\nBU_: A B\n'
        'VAL_TABLE_ T 1 "one" 0 "zero" ;\n'
        "BO_ 3221225472 VECTOR__INDEPENDENT_SIG_MSG: 0 Vector__XXX\n"
        ' SG_ Lonely : 0|8@1+ (1,0) [0|0] "" Vector__XXX\n'
        "BO_ 100 Long: 1785 A\n"
        ' SG_ Big : 0|8@1+ (1,0) [0|0] "" B\n'
        "BO_ 101 Ok: 8 A\n"
        ' SG_ S : 0|8@1+ (1,0) [0|0] "" B\n'
        'CM_ BO_ 101 "a comment;\nBO_ 999 Fake: 8 A\n with a \\" quote";\n'
        "BO_TX_BU_ 101 : A,B;\n"
        'BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;\n'
        'BA_DEF_DEF_ "GenMsgCycleTime" 100;\n'
        'BA_ "GenMsgCycleTime" BO_ 101 0;\n'
        'EV_ Env: 0 [0|1] "" 0 1 DUMMY_NODE_VECTOR0 Vector__XXX;\n'
        'VAL_ Env 0 "off" ;\n'
    )
    dbc = load_dbc(text)
    assert [m.name for m in dbc.messages] == ["Ok"]  # no Fake from inside the comment
    assert dbc.skipped == ("Long",)
    ok = dbc.message(101, False)
    assert ok is not None and ok.cycle_time_ms is None  # an explicit 0 wins over the default


def test_cycle_time_default_and_absurd_values() -> None:
    base = 'BO_ 1 A: 8 X\nBO_ 2 B: 8 X\nBO_ 3 C: 8 X\nBA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;\n'
    dbc = load_dbc(
        base + 'BA_DEF_DEF_ "GenMsgCycleTime" 20;\nBA_ "GenMsgCycleTime" BO_ 2 0.001;\n'
        'BA_ "GenMsgCycleTime" BO_ 3 1e400;\n'
    )
    cycles = [m.cycle_time_ms for m in dbc.messages]
    assert cycles == [20.0, None, None]  # default; too small; not finite
    no_def = load_dbc('BO_ 1 A: 8 X\nBA_ "GenMsgCycleTime" BO_ 1 10;\n')
    assert no_def.messages[0].cycle_time_ms is None  # cantools needs the BA_DEF_ too


def test_dbc_byte_order_sign_float_and_multiplexing() -> None:
    text = (
        "BO_ 10 M: 8 A\n"
        ' SG_ Be : 7|12@0- (0.5,-1) [0|0] "V" A\n'
        ' SG_ F : 32|32@1- (1,0) [0|0] "" A\n'
        "BO_ 11 X: 8 A\n"
        ' SG_ Sw M : 0|8@1+ (1,0) [0|0] "" A\n'
        ' SG_ A m1 : 8|8@1+ (1,0) [0|0] "" A\n'
        ' SG_ B m2 : 8|8@1+ (2,0) [0|0] "" A\n'
        "SIG_VALTYPE_ 10 F : 1;\n"
    )
    dbc = load_dbc(text)
    data = bytes([0xFF, 0xF0, 0, 0]) + struct.pack("<f", 1.5)
    assert dbc.decode(Frame(0, 10, data)) == {"Be": -1.5, "F": 1.5}  # 0xFFF = -1 * 0.5 - 1
    assert dbc.decode(Frame(0, 11, bytes([1, 7]) + bytes(6))) == {"Sw": 1, "A": 7}
    assert dbc.decode(Frame(0, 11, bytes([2, 7]) + bytes(6))) == {"Sw": 2, "B": 14}
    assert dbc.decode(Frame(0, 11, bytes([3, 7]) + bytes(6))) is None  # unknown mux value
    info = dbc.message(11, False)
    assert info is not None and decode_message(info, b"\x01") is None  # too short


def test_a_switch_without_dependants_decodes() -> None:
    dbc = load_dbc(
        'BO_ 1 M: 2 A\n SG_ Sw M : 0|8@1+ (1,0) [0|0] "" A\n SG_ R : 8|8@1+ (1,0) [0|0] "" A\n'
    )
    assert dbc.decode(Frame(0, 1, b"\x05\x06")) == {"Sw": 5, "R": 6}


def test_bytes_like_inputs_from_javascript() -> None:
    """Pyodide hands a JavaScript Uint8Array over as a memoryview."""
    blf = memoryview((CORPUS / "bus.blf").read_bytes())
    assert len(list(read_trace(blf, "blf"))) == 228
    assert len(list(read_trace(bytearray((CORPUS / "bus.asc").read_bytes()), "asc"))) == 228
    assert load_dbc(memoryview(DBC.encode())).message(0x100, False) is not None
    with pytest.raises(DbcError, match="larger than the 10 byte limit"):
        load_dbc(DBC, limits=Limits(max_dbc_bytes=10))


def test_dbc_keeps_the_sender_and_the_value_labels() -> None:
    """Failure triage groups messages by their transmitter (`BO_ ... <sender>`) and words
    findings with the `VAL_` labels ("Pressure invalid (255)")."""
    text = (
        "BO_ 512 BrakeStatus: 3 BrakeCtrl\n"
        ' SG_ Pressure : 0|8@1+ (1,0) [0|200] "bar" Tester\n'
        "BO_ 513 Orphan: 1 Vector__XXX\n"
        ' SG_ S : 0|8@1+ (1,0) [0|0] "" Tester\n'
        "BO_ 514 NoSender: 1\n"
        'VAL_ 512 Pressure 255 "Invalid" 254 "Sensor \\"fault\\"" 0 "Released" ;\n'
        'VAL_ 513 S 1 "' + "x" * 200 + '" ;\n'
    )
    dbc = load_dbc(text)
    brake, orphan, no_sender = dbc.messages
    assert (brake.sender, orphan.sender, no_sender.sender) == ("BrakeCtrl", None, None)
    pressure = brake.signals[0]
    assert pressure.choice_labels == ((0, "Released"), (254, 'Sensor "fault"'), (255, "Invalid"))
    assert pressure.choice_values == frozenset((0, 254, 255))
    assert orphan.signals[0].choice_labels == ((1, "x" * 64),)  # labels are cut to 64 characters
