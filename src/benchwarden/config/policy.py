"""Policy document model (POLICY_SPEC §6): principals, rules, limits, interlocks, windows, modes.

Anything not explicitly allowed is denied. Defaults where the spec only shows examples are the
conservative ones of POLICY_SPEC §6.5 (ADR-0013).
"""

from __future__ import annotations

import re
from typing import Annotated, Any, ClassVar, Literal

from pydantic import AfterValidator, Field, model_validator
from pydantic_core import PydanticCustomError

from benchwarden.config.ops import OPS
from benchwarden.config.types import (
    CanData,
    CanId,
    CanIdOrRange,
    Duration,
    Identifier,
    StrictModel,
    TimeZone,
    parse_duration,
)

PositiveFloat = Annotated[float, Field(gt=0)]
NonNegativeFloat = Annotated[float, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]

Mode = Literal["observe", "assisted", "autonomous"]
Role = Literal["observer", "operator", "admin"]
PrincipalKind = Literal["agent", "human"]
ApprovalSetting = Literal["never", "always"]
UnattendedSetting = Literal["allow", "deny"]
Day = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LatchTrigger = Literal[
    "boot",
    "manual_admin",
    "manual_agent",
    "session_end",
    "lease_expired_energized",
    "run_deadline",
    "run_end",
    "driver_fault",
    "audit_unavailable",
    "monitor_violation",
]


def _d(text: str) -> Duration:
    return parse_duration(text)


def _positive(value: Duration) -> Duration:
    if value.ms <= 0:
        raise PydanticCustomError("bw_positive_duration", "Duration must be greater than zero")
    return value


PositiveDuration = Annotated[Duration, AfterValidator(_positive)]

_CLOCK_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$|^24:00$")


def _clock_time(value: str) -> str:
    if not _CLOCK_RE.match(value):
        raise PydanticCustomError(
            "bw_clock_time",
            '{value} is not a time of day; use "HH:MM" from "00:00" to "24:00"',
            {"value": repr(value)},
        )
    return value


ClockTime = Annotated[str, AfterValidator(_clock_time)]


def _minutes(clock: str) -> int:
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


def _default_latch_on() -> list[LatchTrigger]:
    return ["lease_expired_energized", "run_deadline", "manual_agent"]


# ---------------------------------------------------------------------------- sections
class Principal(StrictModel):
    kind: PrincipalKind
    role: Role


class SessionConfig(StrictModel):
    lease_ttl: PositiveDuration = Field(default_factory=lambda: _d("120s"))
    latch_on: list[LatchTrigger] = Field(default_factory=_default_latch_on)


class ApprovalsConfig(StrictModel):
    command_ttl: PositiveDuration = Field(default_factory=lambda: _d("15m"))
    plan_ttl: PositiveDuration = Field(default_factory=lambda: _d("60m"))


class WindowEntry(StrictModel):
    days: list[Day] = Field(min_length=1)
    from_: ClockTime = Field(alias="from")
    to: ClockTime

    @model_validator(mode="after")
    def _valid_interval(self) -> WindowEntry:
        if self.from_ == "24:00":
            raise PydanticCustomError("bw_window", '"24:00" is only allowed in "to"')
        if self.from_ == self.to:
            raise PydanticCustomError("bw_window", "'from' and 'to' must differ")
        if len(set(self.days)) != len(self.days):
            raise PydanticCustomError("bw_duplicate", "days contains duplicates")
        return self

    @property
    def wraps_midnight(self) -> bool:
        return _minutes(self.from_) > _minutes(self.to)


class TimeWindows(StrictModel):
    timezone: TimeZone | None = None
    windows: dict[Identifier, list[WindowEntry]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _needs_timezone(self) -> TimeWindows:
        if self.windows and self.timezone is None:
            raise PydanticCustomError(
                "bw_window", "time_windows.timezone is required when windows are defined"
            )
        for name, entries in self.windows.items():
            if not entries:
                raise PydanticCustomError(
                    "bw_window", "window {name} has no entries", {"name": name}
                )
        return self


class RunsConfig(StrictModel):
    allow: bool = False
    max_duration: PositiveDuration = Field(default_factory=lambda: _d("14h"))
    unattended: UnattendedSetting = "deny"
    approval: Literal["auto", "always"] = "always"
    windows: list[Identifier] = Field(default_factory=list)
    cap_deadline_to_window_end: bool = False
    on_infrastructure_error: Literal["abort", "continue"] = "abort"


class MonitorConfig(StrictModel):
    enabled: bool = True
    interval: PositiveDuration = Field(default_factory=lambda: _d("1s"))
    voltage_tolerance: NonNegativeFloat = 0.3


class LimitsConfig(StrictModel):
    max_tool_output_bytes: PositiveInt = 32768
    max_plan_steps: PositiveInt = 20000
    max_cases: PositiveInt = 2000
    max_read_duration: PositiveDuration = Field(default_factory=lambda: _d("10s"))


# ---------------------------------------------------------------------------- rules
class LimitRange(StrictModel):
    min: float | None = None
    max: float | None = None

    @model_validator(mode="after")
    def _ordered(self) -> LimitRange:
        if self.min is None and self.max is None:
            raise PydanticCustomError("bw_limit", "A limit needs 'min', 'max' or both")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise PydanticCustomError(
                "bw_limit",
                "Limit min ({lo}) must not be greater than max ({hi})",
                {"lo": self.min, "hi": self.max},
            )
        return self


class RateLimit(StrictModel):
    max: PositiveInt
    per: PositiveDuration


class _Rule(StrictModel):
    """Fields that apply to every op rule (POLICY_SPEC §6.1)."""

    op: ClassVar[str]
    allow: bool = False
    limits: dict[str, LimitRange] = Field(default_factory=dict)
    rate_limit: RateLimit | None = None
    approval: ApprovalSetting = "never"
    unattended: UnattendedSetting = "allow"
    windows: list[Identifier] = Field(default_factory=list)

    @model_validator(mode="after")
    def _limit_params(self) -> _Rule:
        numeric = OPS[self.op].numeric_params
        unknown = sorted(set(self.limits) - set(numeric))
        if unknown:
            allowed = ", ".join(numeric) if numeric else "none"
            raise PydanticCustomError(
                "bw_limit_param",
                "{op} has no numeric parameter {names} to limit (allowed: {allowed})",
                {"op": self.op, "names": ", ".join(unknown), "allowed": allowed},
            )
        return self


class _ChannelRule(_Rule):
    channels: list[Identifier] | None = None


class PsuSetRule(_ChannelRule):
    op: ClassVar[str] = "psu.set"
    max_step: dict[str, PositiveFloat] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _step_params(self) -> PsuSetRule:
        unknown = sorted(set(self.max_step) - set(OPS[self.op].numeric_params))
        if unknown:
            raise PydanticCustomError(
                "bw_limit_param",
                "max_step can only constrain voltage or current_limit; got {names}",
                {"names": ", ".join(unknown)},
            )
        return self


class PsuOutputRule(_ChannelRule):
    op: ClassVar[str] = "psu.output"


class PsuMeasureRule(_ChannelRule):
    op: ClassVar[str] = "psu.measure"


class SubRule(StrictModel):
    """Per-relay / per-action rule."""

    allow: bool = False
    approval: ApprovalSetting = "never"
    unattended: UnattendedSetting = "allow"


class RelaySetRule(_Rule):
    op: ClassVar[str] = "relay.set"
    relays: dict[Identifier, SubRule] | None = None


class PayloadRule(StrictModel):
    id: CanId
    data_prefix: CanData
    allow: bool | None = None
    approval: ApprovalSetting | None = None
    note: str = ""


class _CanIdsRule(_Rule):
    ids: list[CanIdOrRange] | None = None
    extended: bool = False
    fd: bool = False


class CanSendRule(_CanIdsRule):
    op: ClassVar[str] = "can.send"
    max_dlc: Annotated[int, Field(ge=0, le=64)] | None = None
    payload_rules: list[PayloadRule] = Field(default_factory=list)

    @property
    def effective_max_dlc(self) -> int:
        """`max_dlc` default: 8, or 64 if CAN FD is allowed (POLICY_SPEC §6.1)."""
        if self.max_dlc is not None:
            return self.max_dlc
        return 64 if self.fd else 8


class CanPeriodicStartRule(_CanIdsRule):
    op: ClassVar[str] = "can.periodic_start"
    min_period_ms: PositiveInt = 10
    max_tasks: PositiveInt = 4


class CanPeriodicStopRule(_Rule):
    op: ClassVar[str] = "can.periodic_stop"


class CanReadRule(_Rule):
    op: ClassVar[str] = "can.read"


class SerialWriteRule(_Rule):
    op: ClassVar[str] = "serial.write"


class SerialReadRule(_Rule):
    op: ClassVar[str] = "serial.read"


class DmmMeasureRule(_Rule):
    """`dmm.measure`: optionally only some of the meter's declared points (ADR-0025)."""

    op: ClassVar[str] = "dmm.measure"
    points: list[Identifier] | None = None  # default: every point declared on the bench


class ActionRunRule(_Rule):
    op: ClassVar[str] = "action.run"
    actions: dict[Identifier, SubRule] | None = None


class DeviceRules(StrictModel):
    """op → rule for one device. Ops absent here are denied."""

    psu_set: PsuSetRule | None = Field(default=None, alias="psu.set")
    psu_output: PsuOutputRule | None = Field(default=None, alias="psu.output")
    psu_measure: PsuMeasureRule | None = Field(default=None, alias="psu.measure")
    relay_set: RelaySetRule | None = Field(default=None, alias="relay.set")
    can_send: CanSendRule | None = Field(default=None, alias="can.send")
    can_periodic_start: CanPeriodicStartRule | None = Field(
        default=None, alias="can.periodic_start"
    )
    can_periodic_stop: CanPeriodicStopRule | None = Field(default=None, alias="can.periodic_stop")
    can_read: CanReadRule | None = Field(default=None, alias="can.read")
    serial_write: SerialWriteRule | None = Field(default=None, alias="serial.write")
    serial_read: SerialReadRule | None = Field(default=None, alias="serial.read")
    dmm_measure: DmmMeasureRule | None = Field(default=None, alias="dmm.measure")
    action_run: ActionRunRule | None = Field(default=None, alias="action.run")

    def rules(self) -> dict[str, _Rule]:
        """The configured rules keyed by op name."""
        out: dict[str, _Rule] = {}
        for name in type(self).model_fields:
            rule = getattr(self, name)
            if rule is not None:
                out[rule.op] = rule
        return out

    def rule(self, op: str) -> _Rule | None:
        return self.rules().get(op)


# ---------------------------------------------------------------------------- interlocks
ConditionValue = bool | int | float | str
_COMPARISONS = ("eq", "ne", "lt", "le", "gt", "ge", "in")


class Condition(StrictModel):
    """`{state: <key>, <op>: <value>}` with exactly one comparison."""

    state: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z][A-Za-z0-9_-]*)+$")]
    eq: ConditionValue | None = None
    ne: ConditionValue | None = None
    lt: float | None = None
    le: float | None = None
    gt: float | None = None
    ge: float | None = None
    in_: list[ConditionValue] | None = Field(default=None, alias="in")

    @model_validator(mode="after")
    def _one_comparison(self) -> Condition:
        if len(self.comparisons()) != 1:
            raise PydanticCustomError(
                "bw_condition",
                "A condition needs exactly one comparison ({ops}) besides 'state'",
                {"ops": ", ".join(_COMPARISONS)},
            )
        return self

    def comparisons(self) -> dict[str, Any]:
        values = {
            "eq": self.eq,
            "ne": self.ne,
            "lt": self.lt,
            "le": self.le,
            "gt": self.gt,
            "ge": self.ge,
            "in": self.in_,
        }
        return {k: v for k, v in values.items() if v is not None}

    @property
    def comparison(self) -> tuple[str, Any]:
        ((op, value),) = self.comparisons().items()
        return op, value


class ForbidSpec(StrictModel):
    all_: list[Condition] = Field(alias="all", min_length=1)


class RequireSpec(StrictModel):
    when: list[Condition] = Field(min_length=1)
    then: list[Condition] = Field(min_length=1)


class Interlock(StrictModel):
    id: Identifier
    description: str = ""
    forbid: ForbidSpec | None = None
    require: RequireSpec | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Interlock:
        if (self.forbid is None) == (self.require is None):
            raise PydanticCustomError(
                "bw_interlock", "An interlock needs exactly one of 'forbid' or 'require'"
            )
        return self

    def conditions(self) -> list[Condition]:
        if self.forbid is not None:
            return list(self.forbid.all_)
        assert self.require is not None  # noqa: S101 - guaranteed by _one_kind
        return [*self.require.when, *self.require.then]


# ---------------------------------------------------------------------------- document
class Policy(StrictModel):
    """What principals may do on the bench."""

    kind: Literal["Policy"]
    version: Literal[1]
    name: Identifier
    mode: Mode
    principals: dict[Identifier, Principal] = Field(min_length=1)
    session: SessionConfig = Field(default_factory=SessionConfig)
    approvals: ApprovalsConfig = Field(default_factory=ApprovalsConfig)
    time_windows: TimeWindows = Field(default_factory=TimeWindows)
    runs: RunsConfig = Field(default_factory=RunsConfig)
    monitor: MonitorConfig = Field(default_factory=MonitorConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    devices: dict[Identifier, DeviceRules] = Field(default_factory=dict)
    interlocks: list[Interlock] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_interlocks(self) -> Policy:
        ids = [i.id for i in self.interlocks]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise PydanticCustomError(
                "bw_duplicate",
                "Interlock ids must be unique; duplicated: {ids}",
                {"ids": ", ".join(dupes)},
            )
        return self
