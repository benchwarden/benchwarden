"""The webhook notifier (APR-6) and CAN trace captures/summaries."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import can
import pytest

from benchwarden.services.notify import Notifier, _post
from benchwarden.services.traces import asc_capture, summarize

EVENTS = ["approval_requested", "safe_state", "latched", "safe_state_failed", "run_finished"]


# ------------------------------------------------------------------ notifier
def test_events_are_posted_as_json() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []
    n = Notifier(
        "http://hook", EVENTS, bench="b", send=lambda u, b, t: sent.append((u, json.loads(b)))
    )
    assert n.enabled and n.notify("latched", {"trigger": "manual_agent"})
    assert n.flush(2)
    n.close()
    assert sent == [
        ("http://hook", {"event": "latched", "bench": "b", "data": {"trigger": "manual_agent"}})
    ]


def test_unselected_events_and_a_disabled_notifier_send_nothing() -> None:
    sent: list[bytes] = []
    n = Notifier("http://hook", ["latched"], bench="b", send=lambda u, b, t: sent.append(b))
    assert not n.notify("safe_state", {})
    n.close()
    off = Notifier(None, EVENTS, bench="b")
    assert not off.enabled and not off.notify("latched", {}) and off.flush()
    off.close()
    assert sent == []


def test_a_failing_endpoint_never_raises() -> None:
    def broken(url: str, body: bytes, timeout: float) -> None:
        raise OSError("connection refused")

    n = Notifier("http://hook", EVENTS, bench="b", send=broken)
    assert n.notify("latched", {}) and n.flush(2)
    n.close()


def test_a_full_queue_drops_events() -> None:
    gate = threading.Event()
    n = Notifier("http://hook", EVENTS, bench="b", send=lambda u, b, t: gate.wait(2))
    results = [n.notify("latched", {"i": i}) for i in range(150)]
    assert results.count(False) > 0
    gate.set()
    n.close()


def test_real_post_to_a_local_server() -> None:
    received: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            received.append(json.loads(self.rfile.read(length)))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.handle_request)
    t.start()
    _post(f"http://127.0.0.1:{server.server_port}/hook", b'{"event": "x"}', 2.0)
    t.join(2)
    server.server_close()
    assert received == [{"event": "x"}]


# ------------------------------------------------------------------ traces
def frame(ts: float, can_id: int = 0x100, data: str = "01 02") -> dict[str, Any]:
    return {"ts": ts, "id": can_id, "extended": False, "data_hex": data}


def test_capture_round_trip_and_gaps(tmp_path: Path) -> None:
    frames = [frame(1000 + i * 0.1) for i in range(10)] + [frame(1003.0)]
    frames += [frame(1000.05, 0x7E8, "06 50 01")]
    path = tmp_path / "t.asc"
    path.write_bytes(asc_capture(frames))
    s = summarize(path)
    assert s["frames"] == 12 and s["error_frames"] == 0 and not s["truncated"]
    by_id = {x["id"]: x for x in s["per_id"]}
    assert by_id[0x100]["count"] == 11 and by_id[0x100]["min_gap_ms"] == pytest.approx(100.0)
    assert by_id[0x7E8]["count"] == 1 and by_id[0x7E8]["rate_hz"] is None
    assert s["gaps"] == [
        {
            "id": 0x100,
            "extended": False,
            "channel": "1",  # an ASC capture is channel 1
            "at": pytest.approx(3.0),
            "gap_ms": pytest.approx(2100.0),
            "cycle_ms": pytest.approx(100.0),
            "missing_frames": 20,
        }
    ]


def test_error_frames_and_blf(tmp_path: Path) -> None:
    path = tmp_path / "t.blf"
    with can.BLFWriter(str(path)) as w:
        w.on_message_received(can.Message(timestamp=1.0, arbitration_id=0x10, data=b"\x01"))
        w.on_message_received(can.Message(timestamp=2.0, is_error_frame=True))
    s = summarize(path)
    assert s["frames"] == 2 and s["error_frames"] == 1


def test_not_a_trace(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a CAN trace"):
        summarize(tmp_path / "x.txt")


def test_reading_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import benchwarden.analysis.load as load

    monkeypatch.setattr(load, "MAX_FRAMES", 3)
    path = tmp_path / "t.asc"
    path.write_bytes(asc_capture([frame(1000 + i) for i in range(5)]))
    s = summarize(path)
    assert s["frames"] == 3 and s["truncated"]


def test_csv_and_triage_helpers(tmp_path: Path) -> None:
    from benchwarden.services.traces import triage

    path = tmp_path / "t.csv"
    path.write_text("timestamp,id,data_hex\n" + "".join(f"{i * 0.01},100,01\n" for i in range(5)))
    assert summarize(path)["frames"] == 5
    t = triage(path, bitrate=500_000)
    assert t["bus_load"][0]["bitrate"] == 500_000 and t["findings"] == []
