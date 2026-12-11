"""BenchState (commanded/measured/unknown values), energized() and command projection.

State keys follow POLICY_SPEC §5. Every key may be unknown: device-backed keys start unknown
until read back, and become unknown again after a driver error. Runtime counters
(`<can>.periodic_tasks`, `actions.running`, `actions.energizing`) are owned by this process, so
they start at a known 0.

Everything here is immutable and pure: `project()` returns a new state, it never mutates.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Literal

from pydantic import ValidationError

from benchwarden.config.bench import (
    Bench,
    SafeActionCancelAll,
    SafeCanStopAll,
    SafePsuOutput,
    SafeRelaySetSafe,
    SafeStateStep,
    _DmmBase,
    _PsuBase,
    _RelayBase,
)
from benchwarden.config.ops import DeviceType
from benchwarden.core.commands import (
    ActionRunParams,
    CanPeriodicStartParams,
    CanPeriodicStopParams,
    Command,
    NoParams,
    PsuOutputParams,
    PsuSetParams,
    RelaySetParams,
    RelaySetSafeParams,
    parse_params,
)

KeyType = Literal["bool", "number", "relay", "int"]
Value = bool | int | float | str

ENERGIZED_KEY = "bench.energized"
_PSU_KEYS: tuple[tuple[str, KeyType], ...] = (
    ("output", "bool"),
    ("voltage", "number"),
    ("current_limit", "number"),
    ("voltage_meas", "number"),
    ("current_meas", "number"),
)
_RUNTIME_ACTION_KEYS = ("actions.running", "actions.energizing")


# ---------------------------------------------------------------------------- layout
@dataclass(frozen=True)
class BenchLayout:
    """The state-relevant facts of a bench: keys, types, safe positions and safe-state steps."""

    key_types: Mapping[str, KeyType]
    device_types: Mapping[str, DeviceType | None]
    psu_channels: Mapping[str, tuple[str, ...]]
    dmm_points: Mapping[str, tuple[str, ...]]
    relay_safe: Mapping[str, Mapping[str, str]]
    can_devices: tuple[str, ...]
    actions_energizing: Mapping[str, bool]
    safe_steps: tuple[SafeStateStep, ...]
    allow_reads_when_disabled: frozenset[str]

    @classmethod
    def from_bench(cls, bench: Bench) -> BenchLayout:
        keys: dict[str, KeyType] = {}
        psu: dict[str, tuple[str, ...]] = {}
        dmm: dict[str, tuple[str, ...]] = {}
        relays: dict[str, Mapping[str, str]] = {}
        can: list[str] = []
        reads_ok: set[str] = set()
        for dev_id, device in bench.devices.items():
            if isinstance(device, _PsuBase):
                psu[dev_id] = tuple(device.channels)
                for ch in device.channels:
                    keys.update({f"{dev_id}.{ch}.{k}": t for k, t in _PSU_KEYS})
            elif isinstance(device, _DmmBase):
                # No state keys: a reading is returned and audited, never kept (ADR-0025).
                dmm[dev_id] = tuple(device.points)
            elif isinstance(device, _RelayBase):
                relays[dev_id] = MappingProxyType({r: s.safe for r, s in device.relays.items()})
                keys.update({f"{dev_id}.{r}": "relay" for r in device.relays})
            elif device.device_type is DeviceType.CAN:
                can.append(dev_id)
                keys[f"{dev_id}.periodic_tasks"] = "int"
            if getattr(device, "allow_reads_when_disabled", False):
                reads_ok.add(dev_id)
        keys.update({k: "int" for k in _RUNTIME_ACTION_KEYS})
        keys[ENERGIZED_KEY] = "bool"
        device_types: dict[str, DeviceType | None] = {
            d: dev.device_type for d, dev in bench.devices.items()
        }
        device_types["actions"] = DeviceType.ACTIONS
        device_types["bench"] = DeviceType.BENCH
        return cls(
            key_types=MappingProxyType(keys),
            device_types=MappingProxyType(device_types),
            psu_channels=MappingProxyType(psu),
            dmm_points=MappingProxyType(dmm),
            relay_safe=MappingProxyType(relays),
            can_devices=tuple(can),
            actions_energizing=MappingProxyType(
                {name: a.energizes for name, a in bench.actions.items()}
            ),
            safe_steps=tuple(bench.safe_state.steps),
            allow_reads_when_disabled=frozenset(reads_ok),
        )

    def device_type(self, device: str) -> DeviceType | None:
        """Type of a device id (incl. the pseudo-devices `actions` and `bench`); None if none."""
        return self.device_types.get(device)

    def relay_safe_position(self, device: str, relay: str) -> str | None:
        return self.relay_safe.get(device, {}).get(relay)

    def action_energizes(self, name: str) -> bool | None:
        return self.actions_energizing.get(name)

    def reads_when_disabled(self, device: str) -> bool:
        return device in self.allow_reads_when_disabled


# ---------------------------------------------------------------------------- entries
@dataclass(frozen=True, slots=True)
class StateEntry:
    """One state key: last commanded value, last read-back/measured value, unknown flag, time."""

    commanded: Value | None = None
    measured: Value | None = None
    unknown: bool = True
    updated_at: datetime | None = None

    @property
    def value(self) -> Value | None:
        """The read-back value if there is one, else the commanded value (kept while unknown)."""
        return self.measured if self.measured is not None else self.commanded


_UNKNOWN = StateEntry()
_ZERO = StateEntry(commanded=0, unknown=False)


def _not_on_bench(what: str) -> ValueError:
    return ValueError(f"{what} is not on this bench")


@dataclass(frozen=True)
class BenchState:
    """An immutable snapshot of the bench state. Derived key `bench.energized` is computed."""

    layout: BenchLayout
    entries: Mapping[str, StateEntry]

    @classmethod
    def initial(cls, layout: BenchLayout) -> BenchState:
        """State at process start: device keys unknown, runtime counters known 0."""
        entries: dict[str, StateEntry] = {}
        for key in layout.key_types:
            if key == ENERGIZED_KEY:
                continue
            runtime = key in _RUNTIME_ACTION_KEYS or key.endswith(".periodic_tasks")
            entries[key] = _ZERO if runtime else _UNKNOWN
        return cls(layout, MappingProxyType(entries))

    # ------------------------------------------------------------------ reading
    def entry(self, key: str) -> StateEntry:
        """The entry for a key. Raises KeyError for keys this bench does not have."""
        if key == ENERGIZED_KEY:
            tri = self.energized_state()
            return StateEntry(commanded=tri, unknown=tri is None)
        return self.entries[key]

    def lookup(self, key: str) -> tuple[bool, Value | None]:
        """(known, value): (False, None) when the key is unknown. Raises KeyError."""
        entry = self.entry(key)
        if entry.unknown:
            return False, None
        return True, entry.value

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """All keys as `{value, unknown, updated_at}` (bench_status form)."""
        out: dict[str, dict[str, Any]] = {}
        for key in self.layout.key_types:
            e = self.entry(key)
            out[key] = {
                "value": e.value,
                "unknown": e.unknown,
                "updated_at": e.updated_at.isoformat() if e.updated_at else None,
            }
        return out

    # ------------------------------------------------------------------ updating
    def _replace(self, changes: Mapping[str, StateEntry]) -> BenchState:
        for key in changes:
            if key not in self.entries:
                raise KeyError(key)
        return BenchState(self.layout, MappingProxyType({**self.entries, **changes}))

    def with_commanded(self, values: Mapping[str, Value], at: datetime | None) -> BenchState:
        """New state with commanded values set (known; any older read-back is superseded)."""
        return self._replace(
            {k: StateEntry(commanded=v, unknown=False, updated_at=at) for k, v in values.items()}
        )

    def with_measured(self, values: Mapping[str, Value], at: datetime | None) -> BenchState:
        """New state with read-back/measured values set (known)."""
        changes: dict[str, StateEntry] = {}
        for key, v in values.items():
            old = self.entries.get(key, _UNKNOWN)
            changes[key] = replace(old, measured=v, unknown=False, updated_at=at)
        return self._replace(changes)

    def with_entries_from(self, other: BenchState, keys: Iterable[str]) -> BenchState:
        """New state with the entries of `keys` taken from `other` (e.g. a projection)."""
        return self._replace({key: other.entries[key] for key in keys})

    def mark_unknown(self, keys: Iterable[str], at: datetime | None) -> BenchState:
        """New state with `keys` unknown. The last value is kept for display only."""
        changes: dict[str, StateEntry] = {}
        for key in keys:
            old = self.entries.get(key, _UNKNOWN)
            changes[key] = replace(old, unknown=True, updated_at=at)
        return self._replace(changes)

    # ------------------------------------------------------------------ projection
    def project(self, command: Command, at: datetime | None = None) -> BenchState:
        """The state as it would be after `command` succeeded (pure; nothing is mutated).

        `action.run` projects the state *while* the action runs (running counters + 1).
        Reads, `run.start` and `wait` leave the state unchanged. Raises ValueError for invalid
        params or entities that are not on this bench.
        """
        try:
            params = parse_params(command.op, command.params)
        except ValidationError as exc:
            raise ValueError(f"invalid params for {command.op}: {exc}") from None
        return self._replace(self._changes(command.op, command.device or "", params, at))

    def _changes(self, op: str, dev: str, params: Any, at: datetime | None) -> dict[str, Any]:
        def known(value: Value) -> StateEntry:
            return StateEntry(commanded=value, unknown=False, updated_at=at)

        if isinstance(params, PsuSetParams | PsuOutputParams):
            if params.channel not in self.layout.psu_channels.get(dev, ()):
                raise _not_on_bench(f"PSU channel {dev}.{params.channel}")
            prefix = f"{dev}.{params.channel}"
            if isinstance(params, PsuOutputParams):
                return {f"{prefix}.output": known(params.enabled)}
            return {
                f"{prefix}.voltage": known(params.voltage),
                f"{prefix}.current_limit": known(params.current_limit),
            }
        if isinstance(params, RelaySetParams | RelaySetSafeParams):
            safe = self.layout.relay_safe.get(dev)
            if safe is None:
                raise _not_on_bench(f"Relay board {dev}")
            if isinstance(params, RelaySetParams):
                if params.relay not in safe:
                    raise _not_on_bench(f"Relay {dev}.{params.relay}")
                return {f"{dev}.{params.relay}": known(params.state)}
            if params.relay is not None and params.relay not in safe:
                raise _not_on_bench(f"Relay {dev}.{params.relay}")
            targets = [params.relay] if params.relay is not None else list(safe)
            return {f"{dev}.{r}": known(safe[r]) for r in targets}
        if isinstance(params, CanPeriodicStartParams | CanPeriodicStopParams) or (
            op == "can.periodic_stop_all"
        ):
            if dev not in self.layout.can_devices:
                raise _not_on_bench(f"CAN device {dev}")
            key = f"{dev}.periodic_tasks"
            if op == "can.periodic_stop_all":
                return {key: known(0)}
            return {key: self._count(key, +1 if op == "can.periodic_start" else -1, at)}
        if isinstance(params, ActionRunParams):
            changes = {"actions.running": self._count("actions.running", +1, at)}
            if self.layout.action_energizes(params.name) is not False:
                changes["actions.energizing"] = self._count("actions.energizing", +1, at)
            return changes
        if op == "action.cancel_all" and isinstance(params, NoParams):
            return {k: known(0) for k in _RUNTIME_ACTION_KEYS}
        return {}

    def _count(self, key: str, delta: int, at: datetime | None) -> StateEntry:
        known, value = self.lookup(key)
        if not known or not isinstance(value, int):
            return replace(self.entries[key], unknown=True, updated_at=at)
        return StateEntry(commanded=max(0, value + delta), unknown=False, updated_at=at)

    # ------------------------------------------------------------------ energized
    def energized_state(self) -> bool | None:
        """Three-valued `bench.energized`: True, False, or None when it depends on unknowns.

        Energized (PRD glossary): any PSU output on, any relay not in its safe position, periodic
        CAN active, or an energizing action running.
        """
        unknown = False
        for dev, channels in self.layout.psu_channels.items():
            for ch in channels:
                k, v = self.lookup(f"{dev}.{ch}.output")
                if not k:
                    unknown = True
                elif v is True:
                    return True
        for dev, relays in self.layout.relay_safe.items():
            for relay, safe in relays.items():
                k, v = self.lookup(f"{dev}.{relay}")
                if not k:
                    unknown = True
                elif v != safe:
                    return True
        counters = [f"{d}.periodic_tasks" for d in self.layout.can_devices]
        for key in [*counters, "actions.energizing"]:
            k, v = self.lookup(key)
            if not k:
                unknown = True
            elif isinstance(v, int) and v > 0:
                return True
        return None if unknown else False

    def energized(self) -> bool:
        """True if the bench is (or may be) energized. Unknown counts as energized."""
        return self.energized_state() is not False


def _safe_step_command(step: SafeStateStep) -> Command | None:
    if isinstance(step, SafePsuOutput):
        return Command("psu.output", step.device, {"channel": step.channel, "enabled": False})
    if isinstance(step, SafeRelaySetSafe):
        params = {} if step.params.relay is None else {"relay": step.params.relay}
        return Command("relay.set_safe", step.device, params)
    if isinstance(step, SafeCanStopAll):
        return Command("can.periodic_stop_all", step.device, {})
    if isinstance(step, SafeActionCancelAll):
        return Command("action.cancel_all", "actions", {})
    return None  # wait


def safe_projection(layout: BenchLayout, at: datetime | None = None) -> BenchState:
    """The state after the bench's safe-state sequence ran from an all-unknown start.

    Used by plan preflight and offline `policy check` (STA-1…3). Keys the sequence does not
    cover (setpoints, measurements, channels missing from `safe_state.steps`) stay unknown.
    """
    state = BenchState.initial(layout)
    for step in layout.safe_steps:
        command = _safe_step_command(step)
        if command is not None:
            state = state.project(command, at)
    return state
