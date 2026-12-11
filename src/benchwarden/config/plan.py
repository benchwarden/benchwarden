"""Plan document model (POLICY_SPEC §8).

A step is a mapping with exactly one op key plus optional `id`, `timeout` and `name`. Value
parameters may be matrix placeholders (`"{voltage}"`), substituted as whole values at expansion
time (P7). Device, channel, relay and action names are never templated.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    AliasChoices,
    ConfigDict,
    Discriminator,
    Field,
    PlainSerializer,
    PlainValidator,
    Tag,
    WithJsonSchema,
    model_validator,
)
from pydantic_core import PydanticCustomError

from benchwarden.config.ops import PLAN_OPS
from benchwarden.config.types import (
    DURATION_PATTERN,
    MAX_CAN_ID,
    TAG_PREFIX,
    CanIdOrRange,
    CanPattern,
    Duration,
    HexBytes,
    Identifier,
    MetadataValue,
    Regex,
    StrictModel,
    parse_duration,
    validate_can_data,
    validate_can_id,
    validate_can_pattern,
    validate_duration,
)

PLACEHOLDER_PATTERN = r"^\{([A-Za-z][A-Za-z0-9_-]{0,31})\}$"
_PLACEHOLDER_RE = re.compile(PLACEHOLDER_PATTERN)


class Placeholder(str):
    """A whole-value matrix placeholder such as "{voltage}"."""

    __slots__ = ()

    @property
    def var(self) -> str:
        match = _PLACEHOLDER_RE.match(self)
        assert match is not None  # noqa: S101 - constructed only from matching strings
        return match.group(1)


def _serialize(value: Any) -> Any:
    if isinstance(value, Duration | HexBytes | CanPattern):
        return str(value)
    if isinstance(value, Placeholder):
        return str(value)
    return value


_SER = PlainSerializer(_serialize, when_used="json")
_PH_SCHEMA = {"type": "string", "pattern": PLACEHOLDER_PATTERN}


def _templated(inner: Callable[[Any], Any], what: str) -> Callable[[Any], Any]:
    def validate(value: Any) -> Any:
        if isinstance(value, Placeholder):
            return value
        if isinstance(value, str) and value.startswith("{") and value.endswith("}"):
            if _PLACEHOLDER_RE.match(value):
                return Placeholder(value)
            raise PydanticCustomError(
                "bw_placeholder",
                "{value} is not a valid placeholder; use the name of a matrix variable, "
                "like {example}",
                {"value": repr(value), "example": '"{voltage}"'},
            )
        try:
            return inner(value)
        except PydanticCustomError as exc:
            message = exc.message()
            if "; got " in message:
                head, _, tail = message.partition("; got ")
                message = f"{head}, or a matrix placeholder like {{example}}; got {tail}"
            raise PydanticCustomError(exc.type, message, {"example": '"{var}"'}) from None

    validate.__doc__ = what
    return validate


def _number(value: Any) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    raise PydanticCustomError("bw_number", "must be a number; got {value}", {"value": repr(value)})


def _int(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise PydanticCustomError(
        "bw_int", "must be a whole number; got {value}", {"value": repr(value)}
    )


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise PydanticCustomError(
        "bw_bool", "must be true or false; got {value}", {"value": repr(value)}
    )


def _relay_state(value: Any) -> str:
    if value in ("open", "closed"):
        return str(value)
    raise PydanticCustomError(
        "bw_relay_state", "must be 'open' or 'closed'; got {value}", {"value": repr(value)}
    )


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    raise PydanticCustomError("bw_text", "must be a string; got {value}", {"value": repr(value)})


def _schema(base: dict[str, Any]) -> WithJsonSchema:
    return WithJsonSchema({"anyOf": [base, _PH_SCHEMA]})


PFloat = Annotated[
    float | Placeholder,
    PlainValidator(_templated(_number, "number")),
    _SER,
    _schema({"type": "number"}),
]
PInt = Annotated[
    int | Placeholder, PlainValidator(_templated(_int, "int")), _SER, _schema({"type": "integer"})
]
PBool = Annotated[
    bool | Placeholder,
    PlainValidator(_templated(_bool, "bool")),
    _SER,
    _schema({"type": "boolean"}),
]
PText = Annotated[
    str | Placeholder, PlainValidator(_templated(_text, "text")), _SER, _schema({"type": "string"})
]
PRelayState = Annotated[
    str | Placeholder,
    PlainValidator(_templated(_relay_state, "relay state")),
    _SER,
    _schema({"enum": ["open", "closed"]}),
]
PDuration = Annotated[
    Duration | Placeholder,
    PlainValidator(_templated(validate_duration, "duration")),
    _SER,
    _schema({"type": "string", "pattern": DURATION_PATTERN}),
]
PCanId = Annotated[
    int | Placeholder,
    PlainValidator(_templated(validate_can_id, "CAN id")),
    _SER,
    _schema({"type": "integer", "minimum": 0, "maximum": MAX_CAN_ID}),
]
PCanData = Annotated[
    HexBytes | Placeholder,
    PlainValidator(_templated(validate_can_data, "CAN data")),
    _SER,
    _schema({"type": "string"}),
]
PCanPattern = Annotated[
    CanPattern | Placeholder,
    PlainValidator(_templated(validate_can_pattern, "CAN data pattern")),
    _SER,
    _schema({"type": "string"}),
]

ActionArgValue = str | int | float | bool
MatrixValue = bool | int | float | str
SaveAs = Identifier


def _device_alias_schema(alias: str) -> Callable[[dict[str, Any]], None]:
    """JSON Schema hook: accept `alias` (bus/port) instead of `device`, but not both."""

    def extra(schema: dict[str, Any]) -> None:
        props = schema["properties"]
        props[alias] = dict(props["device"])
        required = schema.get("required", [])
        if "device" in required:
            required.remove("device")
            schema["oneOf"] = [{"required": ["device"]}, {"required": [alias]}]
        else:
            schema["not"] = {"required": ["device", alias]}

    return extra


_BUS_SCHEMA = ConfigDict(json_schema_extra=_device_alias_schema("bus"))
_PORT_SCHEMA = ConfigDict(json_schema_extra=_device_alias_schema("port"))


def _bus() -> Any:
    return Field(validation_alias=AliasChoices("device", "bus"))


def _port() -> Any:
    return Field(validation_alias=AliasChoices("device", "port"))


# ---------------------------------------------------------------------------- step args
class PsuSetArgs(StrictModel):
    device: Identifier
    channel: Identifier
    voltage: PFloat
    current_limit: PFloat


class PsuOutputArgs(StrictModel):
    device: Identifier
    channel: Identifier
    enabled: PBool


class PsuMeasureArgs(StrictModel):
    device: Identifier
    channel: Identifier
    save_as: SaveAs | None = None


class DmmMeasureArgs(StrictModel):
    device: Identifier
    point: Identifier
    quantity: Literal["dc_voltage"]
    save_as: SaveAs | None = None  # default: the step's id (ADR-0025)


class RelaySetArgs(StrictModel):
    device: Identifier
    relay: Identifier
    state: PRelayState


class CanSendArgs(StrictModel):
    model_config = _BUS_SCHEMA

    device: Identifier = _bus()
    id: PCanId
    data: PCanData
    extended: PBool = False
    fd: PBool = False
    brs: PBool = False


class CanPeriodicStartArgs(StrictModel):
    model_config = _BUS_SCHEMA

    device: Identifier = _bus()
    id: PCanId
    data: PCanData
    period_ms: PInt
    duration: PDuration | None = None
    extended: PBool = False
    fd: PBool = False


class CanPeriodicStopArgs(StrictModel):
    model_config = _BUS_SCHEMA

    device: Identifier = _bus()
    task_id: Identifier  # the `id` of an earlier can.periodic_start step (ADR-0013)


class CanReadArgs(StrictModel):
    model_config = _BUS_SCHEMA

    device: Identifier = _bus()
    duration_ms: PInt = 1000
    max_frames: PInt = 50
    ids: list[CanIdOrRange] | None = None
    save_artifact: bool = False


class SerialWriteArgs(StrictModel):
    model_config = _PORT_SCHEMA

    device: Identifier = _port()
    data: PText
    newline: PBool = True


class SerialReadArgs(StrictModel):
    model_config = _PORT_SCHEMA

    device: Identifier = _port()
    duration_ms: PInt = 1000
    max_bytes: PInt = 4096
    pattern: Regex | None = None


class ActionRunArgs(StrictModel):
    name: Identifier
    params: dict[Identifier, ActionArgValue] = Field(default_factory=dict)


class WaitArgs(StrictModel):
    duration: PDuration


class CanExpectArgs(StrictModel):
    model_config = _BUS_SCHEMA

    device: Identifier = _bus()
    id: PCanId
    within: PDuration
    data: PCanPattern | None = None
    min_count: PInt = 1
    save_as: SaveAs | None = None


class CanExpectAbsentArgs(StrictModel):
    model_config = _BUS_SCHEMA

    device: Identifier = _bus()
    id: PCanId
    during: PDuration


class SerialExpectArgs(StrictModel):
    model_config = _PORT_SCHEMA

    device: Identifier = _port()
    pattern: Regex
    within: PDuration
    save_as: SaveAs | None = None


_COMPARISONS = ("eq", "ne", "lt", "le", "gt", "ge", "in")
AssertValue = bool | int | float | str


class AssertArgs(StrictModel):
    var: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}\.[a-z_]+$")]
    eq: AssertValue | None = None
    ne: AssertValue | None = None
    lt: float | None = None
    le: float | None = None
    gt: float | None = None
    ge: float | None = None
    in_: list[AssertValue] | None = Field(default=None, alias="in")
    message: str | None = None

    @model_validator(mode="after")
    def _one_comparison(self) -> AssertArgs:
        if len(self.comparisons()) != 1:
            raise PydanticCustomError(
                "bw_condition",
                "assert needs exactly one comparison ({ops}) besides 'var'",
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


# ---------------------------------------------------------------------------- steps
class _Step(StrictModel):
    op: ClassVar[str]
    id: Identifier | None = None
    timeout: Duration | None = None
    name: str | None = None

    @property
    def args(self) -> StrictModel:
        """The op's parameter model."""
        value = getattr(self, self.op.replace(".", "_"))
        assert isinstance(value, StrictModel)  # noqa: S101 - every step class has its op field
        return value


def _op_field(alias: str) -> Any:
    return Field(alias=alias)


class PsuSetStep(_Step):
    op: ClassVar[str] = "psu.set"
    psu_set: PsuSetArgs = _op_field("psu.set")


class PsuOutputStep(_Step):
    op: ClassVar[str] = "psu.output"
    psu_output: PsuOutputArgs = _op_field("psu.output")


class PsuMeasureStep(_Step):
    op: ClassVar[str] = "psu.measure"
    psu_measure: PsuMeasureArgs = _op_field("psu.measure")


class DmmMeasureStep(_Step):
    op: ClassVar[str] = "dmm.measure"
    dmm_measure: DmmMeasureArgs = _op_field("dmm.measure")

    @property
    def saved_as(self) -> str | None:
        """Where the reading is saved: `save_as`, else the step id (`<id>.value`)."""
        return self.dmm_measure.save_as or self.id


class RelaySetStep(_Step):
    op: ClassVar[str] = "relay.set"
    relay_set: RelaySetArgs = _op_field("relay.set")


class CanSendStep(_Step):
    op: ClassVar[str] = "can.send"
    can_send: CanSendArgs = _op_field("can.send")


class CanPeriodicStartStep(_Step):
    op: ClassVar[str] = "can.periodic_start"
    can_periodic_start: CanPeriodicStartArgs = _op_field("can.periodic_start")


class CanPeriodicStopStep(_Step):
    op: ClassVar[str] = "can.periodic_stop"
    can_periodic_stop: CanPeriodicStopArgs = _op_field("can.periodic_stop")


class CanReadStep(_Step):
    op: ClassVar[str] = "can.read"
    can_read: CanReadArgs = _op_field("can.read")


class SerialWriteStep(_Step):
    op: ClassVar[str] = "serial.write"
    serial_write: SerialWriteArgs = _op_field("serial.write")


class SerialReadStep(_Step):
    op: ClassVar[str] = "serial.read"
    serial_read: SerialReadArgs = _op_field("serial.read")


class ActionRunStep(_Step):
    op: ClassVar[str] = "action.run"
    action_run: ActionRunArgs = _op_field("action.run")


class WaitStep(_Step):
    op: ClassVar[str] = "wait"
    wait: WaitArgs


class CanExpectStep(_Step):
    op: ClassVar[str] = "can.expect"
    can_expect: CanExpectArgs = _op_field("can.expect")


class CanExpectAbsentStep(_Step):
    op: ClassVar[str] = "can.expect_absent"
    can_expect_absent: CanExpectAbsentArgs = _op_field("can.expect_absent")


class SerialExpectStep(_Step):
    op: ClassVar[str] = "serial.expect"
    serial_expect: SerialExpectArgs = _op_field("serial.expect")


class AssertStep(_Step):
    op: ClassVar[str] = "assert"
    assert_: AssertArgs = _op_field("assert")

    @property
    def args(self) -> StrictModel:
        return self.assert_


STEP_CLASSES: dict[str, type[_Step]] = {
    cls.op: cls
    for cls in (
        PsuSetStep,
        PsuOutputStep,
        PsuMeasureStep,
        RelaySetStep,
        CanSendStep,
        CanPeriodicStartStep,
        CanPeriodicStopStep,
        CanReadStep,
        SerialWriteStep,
        SerialReadStep,
        DmmMeasureStep,
        ActionRunStep,
        WaitStep,
        CanExpectStep,
        CanExpectAbsentStep,
        SerialExpectStep,
        AssertStep,
    )
}
assert set(STEP_CLASSES) == set(PLAN_OPS)  # noqa: S101 - import-time consistency check


def step_op_keys(value: Any) -> list[str]:
    """The op keys present in a raw step mapping."""
    return [k for k in value if k in STEP_CLASSES] if isinstance(value, dict) else []


def _step_tag(value: Any) -> str | None:
    if isinstance(value, _Step):
        return f"{TAG_PREFIX}{value.op}"
    keys = step_op_keys(value)
    return f"{TAG_PREFIX}{keys[0]}" if len(keys) == 1 else None


PlanStep = Annotated[
    Annotated[PsuSetStep, Tag(f"{TAG_PREFIX}psu.set")]
    | Annotated[PsuOutputStep, Tag(f"{TAG_PREFIX}psu.output")]
    | Annotated[PsuMeasureStep, Tag(f"{TAG_PREFIX}psu.measure")]
    | Annotated[RelaySetStep, Tag(f"{TAG_PREFIX}relay.set")]
    | Annotated[CanSendStep, Tag(f"{TAG_PREFIX}can.send")]
    | Annotated[CanPeriodicStartStep, Tag(f"{TAG_PREFIX}can.periodic_start")]
    | Annotated[CanPeriodicStopStep, Tag(f"{TAG_PREFIX}can.periodic_stop")]
    | Annotated[CanReadStep, Tag(f"{TAG_PREFIX}can.read")]
    | Annotated[SerialWriteStep, Tag(f"{TAG_PREFIX}serial.write")]
    | Annotated[SerialReadStep, Tag(f"{TAG_PREFIX}serial.read")]
    | Annotated[DmmMeasureStep, Tag(f"{TAG_PREFIX}dmm.measure")]
    | Annotated[ActionRunStep, Tag(f"{TAG_PREFIX}action.run")]
    | Annotated[WaitStep, Tag(f"{TAG_PREFIX}wait")]
    | Annotated[CanExpectStep, Tag(f"{TAG_PREFIX}can.expect")]
    | Annotated[CanExpectAbsentStep, Tag(f"{TAG_PREFIX}can.expect_absent")]
    | Annotated[SerialExpectStep, Tag(f"{TAG_PREFIX}serial.expect")]
    | Annotated[AssertStep, Tag(f"{TAG_PREFIX}assert")],
    Discriminator(
        _step_tag,
        custom_error_type="bw_plan_step",
        custom_error_message=(
            "A plan step needs exactly one operation key (for example psu.set or wait), "
            "plus optional id, timeout and name"
        ),
    ),
]


# ---------------------------------------------------------------------------- document
def _d(text: str) -> Duration:
    return parse_duration(text)


class OnFailure(StrictModel):
    retry: Annotated[int, Field(ge=0)] = 0
    recover: list[PlanStep] = Field(default_factory=list)


class Case(StrictModel):
    id: Identifier
    description: str = ""
    matrix: dict[Identifier, Annotated[list[MatrixValue], Field(min_length=1)]] = Field(
        default_factory=dict
    )
    repeat: Annotated[int, Field(ge=1)] = 1
    steps: list[PlanStep] = Field(min_length=1)
    on_failure: OnFailure | None = None

    @property
    def instance_count(self) -> int:
        """Number of case instances after expansion: product of matrix sizes x repeat."""
        count = self.repeat
        for values in self.matrix.values():
            count *= len(values)
        return count


class CapturePsu(StrictModel):
    device: Identifier
    channel: Identifier
    interval: Duration


class Capture(StrictModel):
    can: list[Identifier] = Field(default_factory=list)
    psu: list[CapturePsu] = Field(default_factory=list)


class PlanDefaults(StrictModel):
    step_timeout: Duration = Field(default_factory=lambda: _d("5s"))


class Plan(StrictModel):
    """A test run definition: setup, cases (matrix x repeat) and teardown."""

    kind: Literal["Plan"]
    version: Literal[1]
    name: Identifier
    description: str = ""
    dut: dict[str, MetadataValue] = Field(default_factory=dict)
    unattended: bool = False
    deadline: Duration | None = None
    defaults: PlanDefaults = Field(default_factory=PlanDefaults)
    capture: Capture = Field(default_factory=Capture)
    on_infrastructure_error: Literal["abort", "continue"] | None = None
    setup: list[PlanStep] = Field(default_factory=list)
    cases: list[Case] = Field(min_length=1)
    teardown: list[PlanStep] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_case_ids(self) -> Plan:
        ids = [c.id for c in self.cases]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise PydanticCustomError(
                "bw_duplicate",
                "Case ids must be unique; duplicated: {ids}",
                {"ids": ", ".join(dupes)},
            )
        return self

    @property
    def case_instance_count(self) -> int:
        return sum(c.instance_count for c in self.cases)
