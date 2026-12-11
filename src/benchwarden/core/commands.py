"""Command value object, the operation registry and canonical request hashing.

The registry adds a strict parameter schema and an energizing classification to every op of the
catalogue in `config/ops.py` (POLICY_SPEC §2). The plan-only observation steps (`can.expect`,
`serial.expect`, `assert`, ...) are not commands: the plan runner evaluates them itself.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, Field

from benchwarden.config.canonical import canonical_json, sha256_hex
from benchwarden.config.ops import OPS, DeviceType, OpClass
from benchwarden.config.types import (
    CanData,
    CanId,
    CanIdOrRange,
    Duration,
    Identifier,
    Regex,
    StrictModel,
)

Volts = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Amps = Annotated[float, Field(gt=0, allow_inf_nan=False)]
PositiveInt = Annotated[int, Field(gt=0)]
ActionArgValue = str | int | float | bool

# Serial writes are bounded (SEC-4). The engine checks the UTF-8 size; this caps the characters.
MAX_SERIAL_WRITE_BYTES = 4096


class Origin(StrEnum):
    """Where a command came from. Not part of the request hash."""

    INTERACTIVE = "interactive"
    RUN = "run"
    SAFE_STATE = "safe_state"
    ADMIN = "admin"


class Energy(StrEnum):
    """Energizing classification of a command (POLICY_SPEC §2)."""

    ENERGIZING = "energizing"
    NEUTRAL = "neutral"  # actuation that neither energizes nor de-energizes (setpoints, frames)
    DE_ENERGIZING = "de_energizing"  # never denied by interlocks or max_step
    READ = "read"
    NONE = "none"  # run.start, wait


# ---------------------------------------------------------------------------- param models
class PsuSetParams(StrictModel):
    channel: Identifier
    voltage: Volts
    current_limit: Amps


class PsuOutputParams(StrictModel):
    channel: Identifier
    enabled: bool


class PsuMeasureParams(StrictModel):
    channel: Identifier


class RelaySetParams(StrictModel):
    relay: Identifier
    state: Literal["open", "closed"]


class RelaySetSafeParams(StrictModel):
    relay: Identifier | None = None


class CanSendParams(StrictModel):
    id: CanId
    data: CanData
    extended: bool = False
    fd: bool = False
    brs: bool = False


class CanPeriodicStartParams(StrictModel):
    id: CanId
    data: CanData
    period_ms: PositiveInt
    duration: Duration | None = None
    extended: bool = False
    fd: bool = False


class CanPeriodicStopParams(StrictModel):
    task_id: Identifier


class NoParams(StrictModel):
    pass


class CanReadParams(StrictModel):
    duration_ms: PositiveInt = 1000
    max_frames: PositiveInt = 50
    ids: list[CanIdOrRange] | None = None
    save_artifact: bool = False


class SerialWriteParams(StrictModel):
    data: Annotated[str, Field(max_length=MAX_SERIAL_WRITE_BYTES)]
    newline: bool = True


class SerialReadParams(StrictModel):
    duration_ms: PositiveInt = 1000
    max_bytes: PositiveInt = 4096
    pattern: Regex | None = None


class DmmMeasureParams(StrictModel):
    point: Identifier
    quantity: Literal["dc_voltage"]


class ActionRunParams(StrictModel):
    name: Identifier
    params: dict[Identifier, ActionArgValue] = Field(default_factory=dict)


class RunStartParams(StrictModel):
    plan_hash: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    unattended: bool = False
    deadline: Duration | None = None


class WaitParams(StrictModel):
    duration: Duration


# ---------------------------------------------------------------------------- registry
@dataclass(frozen=True, slots=True)
class CommandSpec:
    """An op that can be submitted as a command: catalogue facts plus its parameter schema."""

    name: str
    device_type: DeviceType | None
    op_class: OpClass
    params_model: type[StrictModel]

    def parse(self, params: Mapping[str, Any]) -> StrictModel:
        """Validate params strictly. Raises pydantic.ValidationError."""
        return self.params_model.model_validate(dict(params))


_PARAM_MODELS: MappingProxyType[str, type[StrictModel]] = MappingProxyType(
    {
        "psu.set": PsuSetParams,
        "psu.output": PsuOutputParams,
        "psu.measure": PsuMeasureParams,
        "relay.set": RelaySetParams,
        "relay.set_safe": RelaySetSafeParams,
        "can.send": CanSendParams,
        "can.periodic_start": CanPeriodicStartParams,
        "can.periodic_stop": CanPeriodicStopParams,
        "can.periodic_stop_all": NoParams,
        "can.read": CanReadParams,
        "serial.write": SerialWriteParams,
        "serial.read": SerialReadParams,
        "dmm.measure": DmmMeasureParams,
        "action.run": ActionRunParams,
        "action.cancel_all": NoParams,
        "run.start": RunStartParams,
        "wait": WaitParams,
    }
)

COMMANDS: MappingProxyType[str, CommandSpec] = MappingProxyType(
    {
        name: CommandSpec(name, OPS[name].device_type, OPS[name].op_class, model)
        for name, model in _PARAM_MODELS.items()
    }
)


def parse_params(op: str, params: Mapping[str, Any]) -> StrictModel:
    """Validate `params` for `op`. Raises KeyError (unknown op) or pydantic.ValidationError."""
    return COMMANDS[op].parse(params)


def normalize_params(op: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """The canonical JSON form of valid params (defaults filled, CAN data as "02 10 01").

    Two requests that mean the same thing normalize to equal dicts and so share a request hash.
    """
    dumped: dict[str, Any] = parse_params(op, params).model_dump(mode="json", by_alias=True)
    return dumped


# ---------------------------------------------------------------------------- energy
class EnergyFacts(Protocol):
    """Bench facts the energizing classification needs (implemented by state.BenchLayout)."""

    def relay_safe_position(self, device: str, relay: str) -> str | None:
        """The declared safe position (`open`/`closed`), or None for an unknown relay."""
        ...

    def action_energizes(self, name: str) -> bool | None:
        """Whether a declared action energizes the bench, or None for an unknown action."""
        ...


def classify(op: str, device: str | None, params: BaseModel, facts: EnergyFacts) -> Energy:
    """Energizing classification of a command with validated params (POLICY_SPEC §2).

    Unknown relays and actions classify as energizing, so they never get the de-energizing
    exemption from interlocks.
    """
    spec = COMMANDS[op]
    if spec.op_class is OpClass.READ:
        return Energy.READ
    if spec.op_class is OpClass.SAFE_STATE_ONLY or op == "can.periodic_stop":
        return Energy.DE_ENERGIZING
    if isinstance(params, PsuOutputParams):
        return Energy.ENERGIZING if params.enabled else Energy.DE_ENERGIZING
    if isinstance(params, RelaySetParams):
        safe = facts.relay_safe_position(device or "", params.relay)
        return Energy.DE_ENERGIZING if safe == params.state else Energy.ENERGIZING
    if isinstance(params, ActionRunParams):
        return Energy.NEUTRAL if facts.action_energizes(params.name) is False else Energy.ENERGIZING
    if op == "can.periodic_start":
        return Energy.ENERGIZING
    if op in ("psu.set", "can.send", "serial.write"):
        return Energy.NEUTRAL
    return Energy.NONE


# ---------------------------------------------------------------------------- Command
NON_FINITE_KEY = "non_finite"


def _json_safe(value: Any) -> Any:
    """`value` with every NaN/infinity replaced by `{"non_finite": "nan"}` (or "inf"/"-inf").

    NaN and infinity are not JSON, so a command carrying one could be neither hashed nor
    audited. The marker keeps the request auditable and is rejected by every parameter model
    (no field accepts a mapping in its place), so such a request is always refused as
    INVALID_PARAMS; it is never clamped or turned into a usable value.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return {NON_FINITE_KEY: repr(value)}
    if isinstance(value, Mapping):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_json_safe(v) for v in value)
    return value


def _frozen(params: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType({k: _json_safe(v) for k, v in params.items()})


@dataclass(frozen=True, slots=True)
class Command:
    """A request to run one op on one device (ARCHITECTURE §5).

    `params` is the JSON-compatible parameter mapping as submitted (the executor normalizes it
    first). It is copied into a read-only mapping, so no later code can change a request; a
    non-finite number is replaced by an always-invalid marker on the way (`_json_safe`).
    """

    op: str
    device: str | None
    params: Mapping[str, Any] = field(default_factory=dict)
    origin: Origin = Origin.INTERACTIVE
    principal: str = ""
    session_id: str | None = None
    run_id: str | None = None
    approval_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", _frozen(self.params))

    @property
    def channel(self) -> str | None:
        value = self.params.get("channel")
        return value if isinstance(value, str) else None

    def request_hash(self) -> str:
        """sha256 of the canonical JSON of (op, device, channel, params).

        Origin, principal, session/run/approval references and timestamps are excluded, so
        identical requests share a hash and an approval binds to exactly what was asked.
        """
        payload = {
            "op": self.op,
            "device": self.device,
            "channel": self.channel,
            "params": dict(self.params),
        }
        return sha256_hex(canonical_json(payload))
