"""Signal columns at the edges (docs/tools/TRACE_TRIAGE.md §3, ADR-0020): short and remote
frames are left out of every column, CAN FD rows take the list path, Motorola signals share one
cached big-endian conversion, float signals drop non-finite values, signed values wrap, and a key
without payload rows or a multiplexed signal gives no column. Every physical value is checked
against `decode_message` frame by frame."""

from __future__ import annotations

import math
import struct
from array import array

from benchwarden.analysis import Frame, load_dbc
from benchwarden.analysis.collect import KeyData, collect
from benchwarden.analysis.dbc import MessageInfo, Number, SignalInfo, decode_message
from benchwarden.analysis.signals import Decoder, decodable

CLASSIC = (
    "BO_ 256 M: 8 A\n"
    ' SG_ U : 0|16@1+ (0.1,0) [0|0] "bar" A\n'
    ' SG_ S : 16|16@1- (1,-5) [0|0] "" A\n'
    ' SG_ Be : 39|12@0- (0.5,-1) [0|0] "V" A\n'
    ' SG_ Bu : 55|8@0+ (1,0) [0|0] "" A\n'
    "BO_ 257 X: 2 A\n"
    ' SG_ Sw M : 0|8@1+ (1,0) [0|0] "" A\n'
    ' SG_ A m1 : 8|8@1+ (1,0) [0|0] "" A\n'
)
FD = (
    "BO_ 512 F: 24 A\n"
    ' SG_ F32 : 64|32@1- (1,0) [0|0] "" A\n'
    ' SG_ F64 : 128|64@1- (2,1) [0|0] "" A\n'
    ' SG_ Be : 7|12@0- (0.5,-1) [0|0] "V" A\n'
    "SIG_VALTYPE_ 512 F32 : 1;\n"
    "SIG_VALTYPE_ 512 F64 : 2;\n"
)


def rows(frames: list[Frame], can_id: int) -> KeyData:
    """The payload rows of `can_id` as the shared trace pass keeps them, in time order."""
    out = collect(frames, max_ids=10, max_refs=5, keep_payloads=True, max_payload_bytes=1 << 20)
    key = out.keys[(None, can_id, False)]
    key.sort()
    return key


def info_of(text: str, can_id: int) -> MessageInfo:
    info = load_dbc(text).message(can_id, False)
    assert info is not None
    return info


def sig(info: MessageInfo, name: str) -> SignalInfo:
    return next(s for s in info.signals if s.name == name)


def decoded(info: MessageInfo, data: bytes, name: str) -> Number:
    """The physical value `decode_message` gives for one frame (the ground truth)."""
    values = decode_message(info, data)
    assert values is not None
    value: Number = values[name]
    return value


def test_short_and_remote_frames_are_left_out_of_every_column() -> None:
    info = info_of(CLASSIC, 0x100)
    full = [
        bytes([0x10, 0x27, 0xFE, 0xFF, 0xFF, 0xF0, 0x80, 0x00]),
        bytes([0x00, 0x00, 0x00, 0x80, 0x12, 0x30, 0x7F, 0x01]),
    ]
    frames = [
        Frame(0.02, 0x100, full[0]),
        Frame(0.01, 0x100, b"\x01\x02\x03\x04"),  # short (and out of order): left out
        Frame(0.03, 0x100, b"", is_remote=True, dlc=8),  # remote: left out
        Frame(0.04, 0x100, full[1]),
    ]
    decoder = Decoder(rows(frames, 0x100), info)
    assert isinstance(decoder.rows, array)
    assert list(decoder.positions) == [1, 3]
    for name in ("U", "S", "Be", "Bu"):
        column = decoder.column(sig(info, name))
        assert column is not None, name
        assert list(column.positions) == [1, 3]
        assert column.values == [decoded(info, data, name) for data in full], name
    signed = decoder.column(sig(info, "S"))
    assert signed is not None
    assert signed.raw == [-2, -32768] and signed.values == [-7, -32773]
    motorola = decoder.column(sig(info, "Be"))
    assert motorola is not None
    assert motorola.raw == [-1, 0x123] and motorola.values == [-1.5, 0x123 * 0.5 - 1]
    # The big-endian rows are converted once (an array for 8-byte rows) and shared.
    assert isinstance(decoder.big_rows(), array)
    assert decoder.big_rows() is decoder.big_rows()


def test_fd_rows_decode_float_and_motorola_signals_and_drop_non_finite_floats() -> None:
    info = info_of(FD, 0x200)

    def frame(ts: float, f32: float, f64: float, head: bytes = b"\xff\xf0") -> Frame:
        data = head + bytes(6) + struct.pack("<f", f32) + bytes(4) + struct.pack("<d", f64)
        return Frame(ts, 0x200, data, fd=True)

    frames = [
        frame(0.0, 1.5, -2.25),
        frame(0.1, math.nan, 1e300),  # NaN: left out of the F32 column only
        frame(0.2, -0.5, 0.0, head=b"\x00\x10"),
        frame(0.3, math.inf, 3.0),  # infinite: left out of the F32 column only
    ]
    key = rows(frames, 0x200)
    assert key.width == 64
    decoder = Decoder(key, info)
    assert isinstance(decoder.rows, list)
    assert decoder.positions == range(4)
    f32 = decoder.column(sig(info, "F32"))
    assert f32 is not None
    assert list(f32.positions) == [0, 2]
    assert f32.raw == [1.5, -0.5] and f32.values == [1.5, -0.5]
    f64 = decoder.column(sig(info, "F64"))
    assert f64 is not None
    assert f64.positions == range(4)
    assert f64.raw == [-2.25, 1e300, 0.0, 3.0]
    assert f64.values == [v * 2 + 1 for v in f64.raw]
    assert f64.values == [decoded(info, f.data, "F64") for f in frames]
    motorola = decoder.column(sig(info, "Be"))
    assert motorola is not None
    assert isinstance(decoder.big_rows(), list)
    assert motorola.values == [decoded(info, f.data, "Be") for f in frames]
    assert motorola.values == [-1.5, -1.5, -0.5, -1.5]


def test_keys_without_rows_and_undecodable_signals_give_no_column() -> None:
    info = info_of(CLASSIC, 0x100)
    frames = [Frame(0.0, 0x100, bytes(8)), Frame(0.1, 0x100, bytes(8))]
    # The summary pass keeps no payload rows at all.
    plain = collect(frames, max_ids=10, max_refs=5).keys[(None, 0x100, False)]
    decoder = Decoder(plain, info)
    assert decoder.rows is None
    assert decoder.positions == range(0)
    assert decoder.column(sig(info, "U")) is None
    assert decoder.big_rows() == [] and decoder.big_rows() == []
    # A key whose rows were dropped beyond the payload cap, and one that never had a frame.
    capped = collect(frames, max_ids=10, max_refs=5, keep_payloads=True, max_payload_bytes=8)
    dropped = capped.keys[(None, 0x100, False)]
    assert dropped.payload is None and Decoder(dropped, info).rows is None
    assert Decoder(KeyData(8), info).rows is None
    # Multiplexed signals are not decoded per column; the switch itself is.
    mux = info_of(CLASSIC, 0x101)
    key = rows([Frame(0.0, 0x101, b"\x01\x07")], 0x101)
    multiplexed = sig(mux, "A")
    assert not decodable(mux, multiplexed, key.width)
    assert Decoder(key, mux).column(multiplexed) is None
    switch = Decoder(key, mux).column(sig(mux, "Sw"))
    assert switch is not None and switch.values == [1]
    # A message longer than the key's rows (an FD message over classic rows).
    fd = info_of(FD, 0x200)
    assert Decoder(rows(frames, 0x100), fd).column(sig(fd, "F32")) is None
