"""DBC decoding for can.read (DRV-13, SHOULD) with a tiny DBC."""

from __future__ import annotations

from pathlib import Path

from benchwarden.services.traces import DbcDecoder

DBC = """VERSION ""

BU_: ECU

BO_ 256 Heartbeat: 2 ECU
 SG_ Counter : 0|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ State : 8|8@1+ (1,0) [0|255] "" Vector__XXX
"""


def test_frames_the_dbc_knows_are_decoded(tmp_path: Path) -> None:
    (tmp_path / "ecu.dbc").write_text(DBC)
    dec = DbcDecoder(tmp_path, {"can0": "ecu.dbc", "can1": None})
    frames = [
        {"id": 0x100, "data_hex": "07 02"},
        {"id": 0x7E8, "data_hex": "01"},  # not in the DBC: raw only
        {"id": 0x100, "data_hex": "zz"},  # undecodable: raw only
    ]
    out = dec.decode("can0", frames)
    assert out[0]["decoded"] == {"message": "Heartbeat", "signals": {"Counter": 7, "State": 2}}
    assert "decoded" not in out[1] and "decoded" not in out[2]
    assert dec.decode("can1", frames) == frames  # no DBC on that bus


def test_a_broken_dbc_leaves_frames_raw(tmp_path: Path) -> None:
    (tmp_path / "bad.dbc").write_text("BO_ nonsense")
    dec = DbcDecoder(tmp_path, {"can0": "bad.dbc"})
    frames = [{"id": 0x100, "data_hex": "0702"}]
    assert dec.decode("can0", frames) == frames
    assert dec.decode("can0", frames) == frames  # the failure is cached


def test_a_missing_dbc_file_leaves_frames_raw(tmp_path: Path) -> None:
    dec = DbcDecoder(tmp_path, {"can0": "nope.dbc"})
    frames = [{"id": 0x100, "data_hex": "0702"}]
    assert dec.decode("can0", frames) == frames and dec.dbc("can0") is None
