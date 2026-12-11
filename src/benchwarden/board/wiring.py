"""Step 3: the wiring checklist, derived from the plan (deterministic).

One line per physical connection the plan needs: the supply channel to the input connector,
one meter probe per test point the plan measures (plus the ground reference), and the serial
port to the debug UART. Each line says which requirements use it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from benchwarden.board.bench import BenchInfo
from benchwarden.board.models import PlanSpec, TestBasis


@dataclass
class WiringItem:
    instrument: str  # e.g. psu1.ch1
    connect_to: str  # e.g. J1 (VIN), return to GND
    note: str = ""
    used_by: list[str] = field(default_factory=list)


def _bench_note(bench: BenchInfo, key: str) -> str:
    notes = [
        str(c.get("note", ""))
        for c in bench.connections
        if str(c.get("from", "")) == key or str(c.get("from", "")).startswith(key + ".")
    ]
    label = ""
    dev, _, sub = key.partition(".")
    device = bench.devices.get(dev)
    if device and sub and sub in device.labels:
        label = device.labels[sub]
    return "; ".join(x for x in [label, *notes] if x)


def checklist(spec: PlanSpec, basis: TestBasis, bench: BenchInfo) -> list[WiringItem]:
    items: dict[str, WiringItem] = {}
    nets = {tp.name: tp.net for tp in basis.test_points}
    ground = basis.ground or "board ground"

    def add(key: str, to: str, note: str, req: str) -> None:
        item = items.setdefault(key, WiringItem(key, to, note))
        if req not in item.used_by:
            item.used_by.append(req)

    for case in spec.cases:
        for s in case.steps:
            if s.op.startswith("psu.") and s.device and s.channel:
                key = f"{s.device}.{s.channel}"
                to = (
                    f"{basis.supply.connector} input (+ to {basis.supply.net}, − to {ground}); "
                    f"output off before connecting"
                )
                add(key, to, _bench_note(bench, key), case.requirement_id)
            elif s.op == "dmm.measure" and s.device and s.point:
                key = f"{s.device}.{s.point}"
                net = nets.get(s.point)
                to = f"probe on {s.point}" + (f" (net {net})" if net else "") + f", COM to {ground}"
                add(key, to, _bench_note(bench, key), case.requirement_id)
            elif s.op.startswith("serial.") and s.device:
                key = s.device
                to = basis.serial_interface or "the board's debug UART"
                add(
                    key,
                    f"{to}; TX to RX, RX to TX, GND to GND",
                    _bench_note(bench, key),
                    case.requirement_id,
                )
    order = {"psu": 0, "dmm": 1, "serial": 2}

    def rank(item: WiringItem) -> tuple[int, str]:
        dev = bench.devices.get(item.instrument.split(".", 1)[0])
        return (order.get(dev.type if dev else "", 9), item.instrument)

    return sorted(items.values(), key=rank)
