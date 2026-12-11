"""The shared trace pass keeps payloads when failure triage asks for them (ADR-0020): fixed-width
rows per (channel, id, id type), in time order after `sort()`, with each frame's real length,
and every error-frame timestamp; nothing of that when it is not asked for."""

from __future__ import annotations

from benchwarden.analysis import Frame
from benchwarden.analysis.collect import collect


def test_payloads_are_kept_in_time_order_with_their_lengths() -> None:
    frames = [
        Frame(0.02, 0x100, b"\x02\x02"),
        Frame(0.01, 0x100, b"\x01"),  # out of order and short
        Frame(0.015, 0, is_error=True),
        Frame(0.03, 0x100, b"", is_remote=True, dlc=2),
        Frame(0.04, 0x200, bytes(range(12)), fd=True),
        Frame(0.05, 0x200, b"\x09"),
    ]
    out = collect(frames, max_ids=10, max_refs=5, keep_payloads=True, max_payload_bytes=1 << 20)
    key = out.keys[(None, 0x100, False)]
    key.sort()
    assert list(key.stamps) == [0.01, 0.02, 0.03]
    assert key.width == 8
    assert bytes(key.payload) == b"\x01" + bytes(7) + b"\x02\x02" + bytes(6) + bytes(8)
    assert list(key.lengths) == [1, 2, 0]
    fd = out.keys[(None, 0x200, False)]
    assert fd.width == 64 and bytes(fd.payload) == bytes(range(12)) + bytes(52) + b"\x09" + bytes(
        63
    )
    assert list(out.error_times) == [0.015]
    assert not out.payloads_dropped


def test_payloads_are_dropped_beyond_the_cap_and_not_kept_by_default() -> None:
    frames = [Frame(i * 0.01, 0x100, bytes(8)) for i in range(10)]
    capped = collect(frames, max_ids=10, max_refs=5, keep_payloads=True, max_payload_bytes=40)
    assert capped.payloads_dropped
    assert all(not k.payload for k in capped.keys.values())
    plain = collect(frames, max_ids=10, max_refs=5)
    assert plain.keys[(None, 0x100, False)].payload is None and plain.error_times is None
