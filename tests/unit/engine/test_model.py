"""The engine's value objects (ENGINE_SPEC §2)."""

from __future__ import annotations

from benchwarden.engine import (
    DecodedSignal,
    Event,
    Finding,
    Frame,
    Subject,
    from_analysis,
    to_analysis,
)
from benchwarden.engine.model import id_text, key_text


def test_frame_conversions() -> None:
    f = Frame(1_500_000_000, "1", 0x18FF0017, True, False, 8, bytes(8), False, "tx", False)
    assert f.key == ("1", 0x18FF0017, True)
    assert from_analysis(to_analysis(f)) == f


def test_texts() -> None:
    assert id_text(0x123, False) == "0x123" and id_text(0x18FF0017, True) == "0x18FF0017x"
    assert key_text((None, 0x1, False)) == "-:0x1"
    assert Subject("1").text() == "1:*" and Subject().text() == "-:*"
    assert Subject("1").name() == "CAN 1" and Subject().name() == "the bus"
    s = Subject("1", 0x100, False, "EngineData", "Speed")
    assert s.text() == "1:0x100:EngineData.Speed" and s.name() == "EngineData.Speed"
    assert Subject("1", 0x100, False, None, "Speed").name() == "Speed"
    assert Subject("1", 0x100, False, "EngineData").name() == "EngineData (0x100)"
    assert Subject("1", 0x100).name() == "0x100"
    assert s.to_dict()["signal"] == "Speed"


def test_finding() -> None:
    a = Finding("r.x", "error", "m", Subject("1", 0x1), 5, 7, {"b": 1})
    b = Finding("r.x", "warning", "m", Subject("1", 0x1), None)
    assert a.id == "r.x@1:0x1@5" and b.id == "r.x@1:0x1@-"
    assert a.order() < b.order()
    d = a.to_dict()
    assert d["evidence"] == {"b": 1} and d["t_end_ns"] == 7 and d["subject"]["id"] == 1


def test_event_and_signal_dicts() -> None:
    e = Event("gap", 3, "1", "EngineData (0x100)", {"gap_ns": 5})
    assert e.to_dict() == {
        "kind": "gap",
        "t_ns": 3,
        "channel": "1",
        "subject": "EngineData (0x100)",
        "details": {"gap_ns": 5},
    }
    d = DecodedSignal("M", "S", 1, 2.5, 5, "V", None).to_dict()
    assert d == {
        "message": "M",
        "signal": "S",
        "t_ns": 1,
        "value": 2.5,
        "raw": 5,
        "unit": "V",
        "label": None,
    }
