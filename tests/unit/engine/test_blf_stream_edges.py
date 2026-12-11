"""The streaming BLF reader's checks (analysis.blf.blf_frames_stream): every malformed file
ends with TraceFormatError, never a hang or an unbounded read (ADR-0024, ADR-0033 D1)."""

from __future__ import annotations

import io
import struct
import zlib

import pytest

from benchwarden.analysis.blf import blf_frames_stream
from benchwarden.analysis.errors import TraceFormatError
from benchwarden.analysis.limits import Limits

OBJ = struct.Struct("<4sHHLL")
HEADER = struct.Struct("<4sLBBBBBBBBQQLL8H8H")


def header(size: int = 144) -> bytes:
    return HEADER.pack(b"LOGG", size, *([0] * 8), 0, 0, 0, 0, *([0] * 16)).ljust(size, b"\x00")


def can_obj(ts_ns: int, can_id: int, data: bytes) -> bytes:
    body = struct.pack("<LHHQ", 2, 0, 0, ts_ns) + struct.pack(
        "<HBBL8s", 1, 0, len(data), can_id, data.ljust(8, b"\x00")
    )
    size = OBJ.size + len(body)
    return OBJ.pack(b"LOBJ", 32, 1, size, 1) + body + bytes(size % 4)


def container(payload: bytes, method: int = 2) -> bytes:
    packed = zlib.compress(payload) if method == 2 else payload
    size = OBJ.size + 16 + len(packed)
    return (
        OBJ.pack(b"LOBJ", 16, 1, size, 10)
        + struct.pack("<H6xL4x", method, len(payload))
        + packed
        + bytes(size % 4)
    )


def read(data: bytes, limits: Limits | None = None) -> list[object]:
    return list(blf_frames_stream(io.BytesIO(data), limits or Limits()))


def test_a_good_file_stored_and_compressed() -> None:
    a, b = can_obj(0, 0x10, b"\x01"), can_obj(1000, 0x11, b"\x02")
    assert len(read(header() + container(a, 0) + container(b))) == 2


def test_an_object_split_across_containers() -> None:
    obj = can_obj(5, 0x12, b"\x03")
    first = bytes(4) + obj[:12]  # padding, then too little of the object to read its header
    assert len(read(header() + container(first, 0) + container(obj[12:], 0))) == 1


def test_other_objects_are_skipped_and_padding_kept() -> None:
    other = OBJ.pack(b"LOBJ", 16, 1, 22, 65) + bytes(6)  # an unknown type, 22 bytes + 2 padding
    data = header() + other + bytes(2) + container(can_obj(0, 0x10, b"\x01"))
    assert len(read(data)) == 1


def test_unknown_compression_is_skipped() -> None:
    assert read(header() + container(can_obj(0, 1, b""), method=7)) == []


@pytest.mark.parametrize(
    ("data", "match"),
    [
        (b"LOGG" + bytes(10), "no LOGG header"),
        (b"XXXX" + bytes(200), "no LOGG header"),
        (header(144)[:4] + struct.pack("<L", 10) + header(144)[8:], "claims 10 bytes"),
        (header(144)[:4] + struct.pack("<L", 4000) + header(144)[8:], "claims 4000 bytes"),
        (header() + b"\x01\x02", "stray byte"),
        (header() + b"ABCD" + bytes(12), "no LOBJ signature"),
        (header() + OBJ.pack(b"LOBJ", 16, 1, 8, 10), "less than its own header"),
        (header() + OBJ.pack(b"LOBJ", 16, 1, 1000, 10) + bytes(10), "but 26 are left"),
        (header() + OBJ.pack(b"LOBJ", 16, 1, 20, 10) + bytes(4), "too small for its header"),
        (header() + OBJ.pack(b"LOBJ", 16, 1, 40, 65) + bytes(4), "but 20 are left"),
    ],
)
def test_malformed(data: bytes, match: str) -> None:
    with pytest.raises(TraceFormatError, match=match):
        read(data)


def test_a_container_above_the_limit() -> None:
    data = header() + OBJ.pack(b"LOBJ", 16, 1, 2_000_000, 10)
    with pytest.raises(TraceFormatError, match="above the"):
        read(data, Limits(max_blf_container_bytes=1_000_000))


def test_all_containers_together_are_bounded() -> None:
    payload = can_obj(0, 1, b"\x01") * 100
    data = header() + container(payload) * 3
    with pytest.raises(TraceFormatError, match="inflate to more than"):
        read(data, Limits(max_blf_inflated_bytes=len(payload) * 2))
