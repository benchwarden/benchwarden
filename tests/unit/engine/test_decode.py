"""RT-ENG-4/5/6: DBCs, unknown ids and J1939 (T-ENG-dbc, -dbcset, -unknown, -j1939-id,
-j1939-dbc)."""

from __future__ import annotations

from pathlib import Path

import pytest

from benchwarden.analysis.errors import AnalysisError, DbcError
from benchwarden.engine import (
    DbcSet,
    Frame,
    build_timeline,
    decode_j1939_id,
    load_dbc_bytes,
    load_dbc_file,
    pgn_of,
    timeline_of_file,
)

from .conftest import gen


def test_signals_match_cantools(bus_files: dict[str, Path], bus_dbcs: DbcSet) -> None:
    """T-ENG-dbc: the engine's column decoding agrees with cantools on every frame (little and
    big endian, signed, offsets, scales)."""
    cantools = pytest.importorskip("cantools")
    db = cantools.database.load_file(str(gen.BUS_DBC))
    tl = timeline_of_file(bus_files["asc"], bus_dbcs)
    key = ("1", 0x100, False)
    info = tl.infos[key]
    rows = tl.keys[key]
    for signal in info.signals:
        series = tl.signal(key, signal)
        assert series is not None
        assert len(series.values) == len(rows.ns)
    payload = bytes(rows.payload or b"")
    for i in range(len(rows.ns)):
        expected = db.decode_message(0x100, payload[i * 8 : i * 8 + 8], decode_choices=False)
        for signal in info.signals:
            series = tl.signal(key, signal)
            assert series is not None
            assert series.values[i] == pytest.approx(expected[signal.name]), signal.name


def test_unknown_ids_are_kept_and_counted(bus_files: dict[str, Path], bus_dbcs: DbcSet) -> None:
    """T-ENG-unknown."""
    tl = timeline_of_file(bus_files["blf"], bus_dbcs)
    assert tl.meta.unknown_ids == {"1:0x7E0": 3}
    assert len(tl.keys[("1", 0x7E0, False)].ns) == 3
    assert ("1", 0x7E0, False) not in tl.infos
    assert tl.signal(("1", 0x7E0, False), tl.infos[("1", 0x100, False)].signals[0]) is None


def test_several_dbcs_first_wins(tmp_path: Path) -> None:
    """T-ENG-dbcset."""
    a = load_dbc_file(gen.BUS_DBC)
    other = gen.BUS_DBC.read_text().replace("BO_ 256 EngineData", "BO_ 256 OtherEngine")
    b = load_dbc_bytes("other.dbc", other.encode())
    dbcs = DbcSet([a, b])
    info = dbcs.lookup(0x100, False)
    assert info is not None and info.name == "EngineData"
    assert any(
        "other.dbc defines 0x100 (OtherEngine) again; bus.dbc wins" in c for c in dbcs.conflicts
    )
    listed = dbcs.to_list()
    assert listed[0]["file"] == "bus.dbc" and listed[0]["conflicts"] == []
    assert listed[1]["conflicts"] and listed[1]["messages"] == 3
    assert dbcs.message("EngineData") is info
    assert dbcs.signal("EngineData", "Speed") is not None
    assert dbcs.signal("EngineData", "Nope") is None
    assert dbcs.signal("Nope", "Speed") is None
    assert [m.name for m in dbcs.messages()][:2] == ["EngineData", "BodyStatus"]
    assert not dbcs.empty and DbcSet([]).empty


def test_dbc_errors(tmp_path: Path) -> None:
    with pytest.raises(DbcError, match="can't be read"):
        load_dbc_file(tmp_path / "missing.dbc")
    bad = tmp_path / "bad.dbc"
    bad.write_text('BO_ 1 M: 8 A\nCM_ "never closed\n' + "x" * 100)
    with pytest.raises(DbcError, match=r"^bad\.dbc: "):
        load_dbc_file(bad)
    big = tmp_path / "big.dbc"
    big.write_bytes(b" " * (16 * 1024 * 1024 + 1))
    with pytest.raises(DbcError, match="larger than"):
        load_dbc_file(big)


J1939_VECTORS = [
    # id, priority, pgn, sa, pdu, da, dp, edp
    (0x18FF0017, 6, 0xFF00, 0x17, "PDU2", None, 0, 0),
    (0x0CEA00FE, 3, 0xEA00, 0xFE, "PDU1", 0x00, 0, 0),
    (0x18EEFF80, 6, 0xEE00, 0x80, "PDU1", 0xFF, 0, 0),
    (0x1CECFF00, 7, 0xEC00, 0x00, "PDU1", 0xFF, 0, 0),
    (0x0DFE3D21, 3, 0x1FE3D, 0x21, "PDU2", None, 1, 0),
    (0x03F00401, 0, 0x3F004, 0x01, "PDU2", None, 1, 1),
    (0x1FFFFFFF, 7, 0x3FFFF, 0xFF, "PDU2", None, 1, 1),
    (0x00000000, 0, 0x0, 0x00, "PDU1", 0x00, 0, 0),
]


@pytest.mark.parametrize("vector", J1939_VECTORS, ids=[f"0x{v[0]:08X}" for v in J1939_VECTORS])
def test_j1939_id(vector: tuple[int, int, int, int, str, int | None, int, int]) -> None:
    """T-ENG-j1939-id."""
    can_id, prio, pgn, sa, pdu, da, dp, edp = vector
    j = decode_j1939_id(can_id)
    assert (j.priority, j.pgn, j.source_address, j.pdu, j.destination_address) == (
        prio,
        pgn,
        sa,
        pdu,
        da,
    )
    assert (j.data_page, j.extended_data_page) == (dp, edp)
    assert pgn_of(can_id) == pgn
    d = j.to_dict()
    assert d["pgn"] == pgn and d["sa"] == sa and d["pdu"] == pdu


def test_j1939_id_out_of_range() -> None:
    with pytest.raises(AnalysisError, match="29-bit"):
        decode_j1939_id(0x20000000)
    with pytest.raises(AnalysisError, match="29-bit"):
        decode_j1939_id(-1)


def test_j1939_dbc_matches_by_pgn(bus_files: dict[str, Path], bus_dbcs: DbcSet) -> None:
    """T-ENG-j1939-dbc: the DBC defines source address 0xFE; the bus sends from 0x17."""
    tl = timeline_of_file(bus_files["csv"], bus_dbcs)
    key = ("1", gen.J1939_ID, True)
    info = tl.infos[key]
    assert info.name == "PropB_Status"
    level = tl.signal(key, info.signals[0])
    temp = tl.signal(key, info.signals[1])
    assert level is not None and temp is not None
    assert level.values[0] == pytest.approx(20.0) and temp.values[0] == pytest.approx(25.0)
    assert "1:0x18FF0017x" not in tl.meta.unknown_ids


def test_without_j1939_attributes_only_exact_ids_match() -> None:
    text = gen.J1939_DBC.read_text()
    plain = text.replace('BA_ "VFrameFormat" BO_ 2566848766 3;', "")
    dbcs = DbcSet([load_dbc_bytes("plain.dbc", plain.encode())])
    assert dbcs.lookup(0x18FF0017, True) is None
    assert dbcs.lookup(0x18FF00FE, True) is not None
    no_enum = plain.replace(
        'BA_DEF_ BO_ "VFrameFormat" ENUM "StandardCAN","ExtendedCAN","reserved","J1939PG";', ""
    )
    assert DbcSet([load_dbc_bytes("x.dbc", no_enum.encode())]).lookup(0x18FF0017, True) is None
    other_enum = text.replace('"J1939PG"', '"Other"')
    assert DbcSet([load_dbc_bytes("y.dbc", other_enum.encode())]).lookup(0x18FF0017, True) is None


def test_protocol_type_j1939_makes_every_extended_message_pgn_matched() -> None:
    text = gen.J1939_DBC.read_text().replace('BA_ "VFrameFormat" BO_ 2566848766 3;', "")
    text += 'BA_ "ProtocolType" "J1939";\n'
    dbcs = DbcSet([load_dbc_bytes("p.dbc", text.encode())])
    info = dbcs.lookup(0x18FF0017, True)
    assert info is not None and info.name == "PropB_Status"
    assert dbcs.lookup(0x18FF0017, True) is info  # cached
    assert dbcs.lookup(0x18FE0017, True) is None
    assert dbcs.lookup(0x7FF, False) is None


def test_decoded_values_from_frames() -> None:
    dbcs = DbcSet([load_dbc_file(gen.BUS_DBC)])
    frames = [
        Frame(i * 10_000_000, "1", 0x100, dlc=8, data=bytes([0x10, 0x27, 130, 2, i, 0, 0, 0]))
        for i in range(4)
    ]
    tl = build_timeline(frames, dbcs)
    info = tl.infos[("1", 0x100, False)]
    speed = tl.signal(("1", 0x100, False), info.signals[0])
    assert speed is not None and list(speed.values) == [100.0] * 4
    state = next(s for s in info.signals if s.name == "EngineState")
    series = tl.signal(("1", 0x100, False), state)
    assert series is not None and series.label(2) == "Run" and series.label(9) is None


def test_from_files_and_csv_direction_errors() -> None:
    import io

    from benchwarden.analysis.errors import TraceFormatError
    from benchwarden.engine import read_frames

    assert not DbcSet.from_files([gen.BUS_DBC]).empty
    bad = b"timestamp,id,data_hex,direction\n0.1,0x100,01,sideways\n"
    with pytest.raises(TraceFormatError, match="not rx or tx"):
        list(read_frames(io.BytesIO(bad), "csv"))
