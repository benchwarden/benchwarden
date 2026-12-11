"""Synthetic CAN traces for the engine tests (ENGINE_SPEC §9). No real data, fixed seeds.

`scenario(...)` builds the frames of a small bus (EngineData 10 ms, BodyStatus 100 ms on
channel 2, a CAN FD message, a proprietary J1939 message, a tester's diagnostic requests that no
DBC knows) with optional injected faults; `write_trace(...)` writes them with python-can's own
writers (ASC, BLF, MF4) or as BenchWarden CSV text, so the engine's readers are checked against
an independent implementation.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from benchwarden.engine.model import Frame

HERE = Path(__file__).parent
BUS_DBC = HERE / "bus.dbc"
J1939_DBC = HERE / "j1939.dbc"
MS = 1_000_000
J1939_ID = 0x18FF0017  # priority 6, PGN 0xFF00 (proprietary B), source address 0x17


@dataclass(frozen=True)
class Faults:
    """Faults to inject. Times in seconds."""

    dropout: tuple[int, float, float] | None = None  # (id, from, until): the id is not sent
    cycle_ms: tuple[int, float, float] | None = None  # (id, new period ms, from)
    error_burst: tuple[str, float, int, float] | None = None  # (channel, at, count, spacing ms)
    speed_override: tuple[float, float, float] | None = None  # (from, until, km/h) e.g. 400
    counter_frozen_from: float | None = None
    state_fault_at: float | None = None  # EngineState goes to Fault (3)
    extra_ids: Sequence[int] = field(default_factory=tuple)
    dropouts: Sequence[tuple[int, float, float]] = ()  # more dropouts
    cycles: Sequence[tuple[int, float, float]] = ()  # more cycle changes
    bursts: Sequence[tuple[str, float, int, float]] = ()  # more error bursts
    silent: Sequence[int] = ()  # ids never sent

    def all_dropouts(self) -> list[tuple[int, float, float]]:
        return ([self.dropout] if self.dropout else []) + list(self.dropouts)

    def all_cycles(self) -> list[tuple[int, float, float]]:
        return ([self.cycle_ms] if self.cycle_ms else []) + list(self.cycles)

    def all_bursts(self) -> list[tuple[str, float, int, float]]:
        return ([self.error_burst] if self.error_burst else []) + list(self.bursts)


def _engine_payload(i: int, t: float, f: Faults, frozen_counter: int | None) -> bytes:
    speed = 50.0 + 20.0 * (t % 1.0)  # km/h, a saw tooth
    if f.speed_override and f.speed_override[0] <= t < f.speed_override[1]:
        speed = f.speed_override[2]
    raw_speed = min(round(speed / 0.01), 0xFFFF)
    temp = 90 + 40  # 90 degC
    state = 2 if t >= 0.1 else 1  # Crank, then Run
    if f.state_fault_at is not None and t >= f.state_fault_at:
        state = 3
    counter = frozen_counter if frozen_counter is not None else i % 16
    torque = round(120.0 / 0.5) & 0xFFF  # 120 Nm, big endian (Motorola) 12 bit
    data = bytearray(8)
    data[0] = raw_speed & 0xFF
    data[1] = raw_speed >> 8
    data[2] = temp
    data[3] = state & 0x0F
    data[4] = counter & 0x0F
    # Motorola start bit 47 = byte 5 bit 7 (MSB first), 12 bits: byte 5 and the high nibble of 6.
    data[5] = (torque >> 4) & 0xFF
    data[6] = (torque & 0x0F) << 4
    data[7] = (sum(data[:7]) * 7 + 3) & 0xFF
    return bytes(data)


def scenario(
    faults: Faults | None = None, *, duration_s: float = 2.0, seed: int = 1
) -> list[Frame]:
    """The frames of the synthetic bus, in time order, timestamps in whole microseconds."""
    f = faults or Faults()
    rng = random.Random(seed)  # noqa: S311  (test data, not cryptography)
    frames: list[Frame] = []

    def jitter() -> int:
        return rng.randint(-20, 20) * 1000  # ±20 µs

    def periodic(can_id: int, period_ms: float, start_ms: float) -> list[float]:
        out: list[float] = []
        if can_id in f.silent:
            return out
        t = start_ms / 1000
        while t < duration_s:
            if not any(d[0] == can_id and d[1] <= t < d[2] for d in f.all_dropouts()):
                out.append(t)
            period = period_ms
            for c in f.all_cycles():
                if c[0] == can_id and t >= c[2]:
                    period = c[1]
            t = round(t + period / 1000, 9)
        return out

    frozen: int | None = None
    for i, t in enumerate(periodic(0x100, 10, 0)):
        if f.counter_frozen_from is not None and t >= f.counter_frozen_from and frozen is None:
            frozen = i % 16
        ts = max(0, round(t * 1e9) + (jitter() if i else 0))
        frames.append(
            Frame(ts, "1", 0x100, False, False, 8, _engine_payload(i, t, f, frozen), direction="rx")
        )
    for t in periodic(0x200, 100, 5):
        door = 1 if 0.8 <= t < 1.2 else 0
        frames.append(
            Frame(
                round(t * 1e9) + jitter(),
                "2",
                0x200,
                False,
                False,
                2,
                bytes([door, 80]),
                direction="rx",
            )
        )
    for i, t in enumerate(periodic(0x300, 200, 7)):
        payload = bytes([i & 0xFF]) + bytes(7) + (1013).to_bytes(2, "little") + bytes(2)
        frames.append(
            Frame(round(t * 1e9) + jitter(), "1", 0x300, False, True, 12, payload, direction="rx")
        )
    for i, t in enumerate(periodic(J1939_ID, 100, 3)):
        level = 50 + i % 10
        temp = int((25 + 273) / 0.03125)
        payload = bytes([level]) + temp.to_bytes(2, "little") + bytes(5)
        frames.append(
            Frame(round(t * 1e9) + jitter(), "1", J1939_ID, True, False, 8, payload, direction="rx")
        )
    for k, t in enumerate((0.25, 0.75, 1.25)):
        frames.append(
            Frame(
                round(t * 1e9),
                "1",
                0x7E0,
                False,
                False,
                8,
                bytes([2, 0x10, 0x03 + k, 0, 0, 0, 0, 0]),
                direction="tx",
            )
        )
    frames.append(
        Frame(round(0.5 * 1e9), "2", 0x200, False, False, 2, b"", direction="rx", is_remote=True)
    )
    for extra in f.extra_ids:
        for t in periodic(extra, 50, 11):
            frames.append(
                Frame(
                    round(t * 1e9), "1", extra, False, False, 4, b"\x01\x02\x03\x04", direction="rx"
                )
            )
    for channel, at, count, spacing in f.all_bursts():
        for k in range(count):
            frames.append(
                Frame(round((at + k * spacing / 1000) * 1e9), channel, 0, is_error_frame=True)
            )
    frames.sort(key=lambda x: (x.timestamp_ns, x.channel or "", x.arbitration_id))
    return frames


# ------------------------------------------------------------------ writers (python-can)
def _messages(frames: Sequence[Frame], base: float = 0.0, channel_offset: int = -1) -> list[object]:
    import can

    out = []
    for fr in frames:
        channel = int(fr.channel) + channel_offset if fr.channel is not None else None
        out.append(
            can.Message(
                timestamp=base + fr.timestamp_ns / 1e9,
                arbitration_id=fr.arbitration_id,
                is_extended_id=fr.is_extended,
                is_remote_frame=fr.is_remote,
                is_error_frame=fr.is_error_frame,
                is_fd=fr.is_fd,
                is_rx=fr.direction != "tx",
                channel=channel,
                dlc=fr.dlc,
                data=None if fr.is_remote or fr.is_error_frame else fr.data,
            )
        )
    return out


def csv_text(frames: Sequence[Frame]) -> str:
    lines = ["timestamp,id,data_hex,extended,dlc,error,fd,channel,remote,direction"]
    for fr in frames:
        lines.append(
            f"{fr.timestamp_ns / 1e9:.6f},{fr.arbitration_id:X},{fr.data.hex()},"
            f"{int(fr.is_extended)},{fr.dlc},{int(fr.is_error_frame)},{int(fr.is_fd)},"
            f"{fr.channel or ''},{int(fr.is_remote)},{fr.direction or ''}"
        )
    return "\n".join(lines) + "\n"


def write_trace(frames: Sequence[Frame], path: Path) -> Path:
    """Write `frames` in the format of `path`'s suffix with python-can's writer (CSV: text)."""
    import can

    suffix = path.suffix.lower()
    if suffix == ".csv":
        path.write_text(csv_text(frames), encoding="utf-8")
        return path
    if suffix == ".mf4":
        from can.io.mf4 import MF4Writer

        writer = MF4Writer(str(path))
        start = writer._start_time  # python-can stores times relative to its own start
        for msg in _messages(frames, base=start, channel_offset=0):
            writer.on_message_received(msg)  # type: ignore[arg-type]
        writer.stop()
        return path
    writer_cls = {".asc": can.ASCWriter, ".blf": can.BLFWriter}[suffix]
    w = writer_cls(str(path))
    for msg in _messages(frames):
        w.on_message_received(msg)  # type: ignore[arg-type]
    w.stop()
    return path
