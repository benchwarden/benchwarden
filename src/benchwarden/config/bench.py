"""Bench document model (POLICY_SPEC §3): devices, connections, declared actions, safe state."""

from __future__ import annotations

import math
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Any, ClassVar, Literal, get_args

from pydantic import AfterValidator, Discriminator, Field, Tag, model_validator
from pydantic_core import PydanticCustomError

from benchwarden import patterns
from benchwarden.config.ops import DEVICE_TYPE_BY_DRIVER, SAFE_STATE_OPS, DeviceType
from benchwarden.config.types import (
    TAG_PREFIX,
    CanId,
    Duration,
    Identifier,
    MetadataValue,
    Regex,
    StrictModel,
    TimeZone,
    parse_duration,
)

NonNegativeFloat = Annotated[float, Field(ge=0)]
PositiveFloat = Annotated[float, Field(gt=0)]
NonNegativeInt = Annotated[int, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]


def _d(text: str) -> Duration:
    return parse_duration(text)


def _validate_rel_path(value: str) -> str:
    """A relative path inside the bench project: not absolute, no `..`, no backslashes."""
    windows = PureWindowsPath(value)
    if (
        not value
        or "\\" in value
        or PurePosixPath(value).is_absolute()
        or windows.is_absolute()
        or windows.drive
        or ".." in PurePosixPath(value).parts
    ):
        raise PydanticCustomError(
            "bw_rel_path",
            "{value} must be a relative path inside the bench project, using '/' and no '..'",
            {"value": repr(value)},
        )
    return value


RelPath = Annotated[str, AfterValidator(_validate_rel_path)]


# ---------------------------------------------------------------------------- device parts
class ChannelSpec(StrictModel):
    label: str = ""


class RelaySpec(StrictModel):
    label: str = ""
    safe: Literal["open", "closed"]
    index: NonNegativeInt | None = None


class NativeProtection(StrictModel):
    mode: Literal["required", "unsupported"] = "required"
    ovp_margin_v: NonNegativeFloat = 0.5
    ocp_margin_a: NonNegativeFloat = 0.2
    reverify_interval: Duration = Field(default_factory=lambda: _d("10m"))


class ScpiConnection(StrictModel):
    resource: str = Field(min_length=1)
    timeout: Duration = Field(default_factory=lambda: _d("2s"))
    backend: Literal["@py", "@ivi"] = "@py"


class CanConnection(StrictModel):
    interface: str = Field(min_length=1)
    channel: str | int
    bitrate: PositiveInt | None = None
    fd: bool = False
    data_bitrate: PositiveInt | None = None
    app_name: str | None = None


class SimCanConnection(StrictModel):
    channel: str = Field(min_length=1)


class SerialConnection(StrictModel):
    port: str = Field(min_length=1)
    baudrate: PositiveInt = 115200
    timeout: Duration = Field(default_factory=lambda: _d("1s"))


class ModbusConnection(StrictModel):
    transport: Literal["rtu", "tcp"]
    port: str | None = None
    host: str | None = None
    unit_id: Annotated[int, Field(ge=0, le=247)] = 1
    coil_base: NonNegativeInt = 0

    @model_validator(mode="after")
    def _endpoint(self) -> ModbusConnection:
        if self.transport == "rtu" and not self.port:
            raise PydanticCustomError("bw_modbus", "Modbus RTU needs 'port' (a serial port)")
        if self.transport == "tcp" and not self.host:
            raise PydanticCustomError("bw_modbus", "Modbus TCP needs 'host'")
        return self


# ---------------------------------------------------------------------------- sim.ecu
class SimEcuPower(StrictModel):
    psu: Identifier
    channel: Identifier
    relay: Annotated[
        str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}\.[A-Za-z][A-Za-z0-9_-]{0,31}$")
    ]


class VoltageRange(StrictModel):
    min: NonNegativeFloat
    max: PositiveFloat

    @model_validator(mode="after")
    def _ordered(self) -> VoltageRange:
        if self.min > self.max:
            raise PydanticCustomError("bw_range", "min must not be greater than max")
        return self


class SimEcuFaults(StrictModel):
    seed: int = 0
    brownout_below_v: NonNegativeFloat | None = None
    brownout_fail_every: NonNegativeInt = 0
    brownout_fail_rate: Annotated[float, Field(ge=0, le=1)] = 0.0
    no_boot: bool = False
    stuck_heartbeat: bool = False
    overcurrent: bool = False


class SimEcuConfig(StrictModel):
    can: Identifier
    power: SimEcuPower
    serial: Identifier | None = None
    boot_delay: Duration = Field(default_factory=lambda: _d("200ms"))
    heartbeat_id: CanId = 0x100
    heartbeat_period: Duration = Field(default_factory=lambda: _d("100ms"))
    diag_request_id: CanId = 0x7E0
    diag_response_id: CanId = 0x7E8
    operating_voltage: VoltageRange = Field(default_factory=lambda: VoltageRange(min=9.0, max=16.0))
    idle_current_a: NonNegativeFloat = 0.12
    run_current_a: NonNegativeFloat = 0.35
    faults: SimEcuFaults = Field(default_factory=SimEcuFaults)


# ---------------------------------------------------------------------------- sim.sensor_node
# The test points the simulated SN-B board exposes to a sim.dmm (ADR-0025). TP_CLK carries a
# 16 MHz clock: a DC meter cannot measure it, so the simulator does not offer it.
SENSOR_NODE_TEST_POINTS: tuple[str, ...] = ("TP_VIN", "TP_5V0", "TP_3V3", "TP_GND")
# Board revisions the simulated SN-B models (drivers/sim/sensor_node.py); rev-b is the default.
SensorNodeVariant = Literal["rev-b", "rev-c"]
SENSOR_NODE_VARIANTS: tuple[str, ...] = get_args(SensorNodeVariant)
DEFAULT_SENSOR_NODE_VARIANT: SensorNodeVariant = "rev-b"

RelayRef = Annotated[
    str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,31}\.[A-Za-z][A-Za-z0-9_-]{0,31}$")
]


class SimBoardPower(StrictModel):
    psu: Identifier
    channel: Identifier
    relay: RelayRef | None = None  # optional relay between the PSU channel and the board


# Emulators that can run the board's firmware (ADR-0029): default executable and the arguments
# after it. Placeholders are filled by BenchWarden: {chip}, {image} (the working copy of the
# flash image) and {uart_port} (a free TCP port the emulator serves UART0 on). QEMU waits for
# the relay to connect before the guest boots, so no boot output is lost.
EMULATORS: dict[str, tuple[str, list[str]]] = {
    "qemu": (
        "qemu-system-xtensa",
        [
            "-nographic",
            "-machine",
            "{chip}",
            "-drive",
            "file={image},if=mtd,format=raw",
            "-serial",
            "tcp:127.0.0.1:{uart_port},server=on,wait=on",
            "-monitor",
            "none",
            "-global",
            "driver=timer.esp32.timg,property=wdt_disable,value=true",
        ],
    ),
    "esp-emu": (
        "esp-emu",
        ["--chip", "{chip}", "--firmware", "{image}", "--uart-tcp", "127.0.0.1:{uart_port}"],
    ),
}
FIRMWARE_PLACEHOLDERS = frozenset({"chip", "image", "uart_port"})


class SimFirmware(StrictModel):
    """Real firmware in an emulator stands in for the board's microcontroller (ADR-0029). The
    rails and currents stay modelled; the emulator process is the board's digital half, started
    with the board's power and killed with it."""

    image: str = Field(min_length=1)  # merged flash image (.bin or .bin.gz), relative to bench.yaml
    chip: Identifier = "esp32"
    emulator: Literal["qemu", "esp-emu"] = "qemu"
    executable: str | None = None  # the emulator binary: a name on PATH or a path; per emulator
    argv: list[Annotated[str, Field(min_length=1)]] | None = None  # the arguments after argv[0]
    boot_timeout: Duration = Field(default_factory=lambda: _d("10s"))  # process start + UART open

    @model_validator(mode="after")
    def _known_placeholders(self) -> SimFirmware:
        for element in self.argv or []:
            for key in PLACEHOLDER_RE.findall(element):
                if key not in FIRMWARE_PLACEHOLDERS:
                    raise ValueError(
                        f"argv element {element!r} uses an unknown placeholder {{{key}}}; "
                        f"the emulator template knows {', '.join(sorted(FIRMWARE_PLACEHOLDERS))}."
                    )
        return self


RISCV_CHIP_PREFIXES = ("esp32c", "esp32h", "esp32p")


def default_emulator_executable(firmware: SimFirmware) -> str:
    """The emulator binary for the configured emulator and chip (QEMU has one per ISA)."""
    if firmware.emulator == "esp-emu":
        return EMULATORS["esp-emu"][0]
    if firmware.chip.startswith(RISCV_CHIP_PREFIXES):
        return "qemu-system-riscv32"
    return EMULATORS["qemu"][0]


class SimSensorNodeConfig(StrictModel):
    """Wiring of the simulated SN-B sensor node; its behaviour is fixed (ADR-0025), unless real
    firmware runs its microcontroller in an emulator (ADR-0029)."""

    power: SimBoardPower
    serial: Identifier | None = None  # the sim.serial device on the board's debug UART
    dmm: Identifier | None = None  # the sim.dmm whose points probe the board's test points
    seed: int = 0  # seed of the small deterministic measurement noise
    firmware: SimFirmware | None = None  # emulated firmware instead of the modelled one
    variant: SensorNodeVariant = DEFAULT_SENSOR_NODE_VARIANT  # the revision the model behaves as


# ---------------------------------------------------------------------------- devices
class _DeviceBase(StrictModel):
    device_type: ClassVar[DeviceType | None]
    expect_identity: Regex | None = None
    allow_reads_when_disabled: bool = False


class _PsuBase(_DeviceBase):
    device_type: ClassVar[DeviceType | None] = DeviceType.PSU
    profile: Identifier
    native_protection: NativeProtection = Field(default_factory=NativeProtection)
    channels: dict[Identifier, ChannelSpec] = Field(min_length=1)


class SimPsuDevice(_PsuBase):
    driver: Literal["sim.psu"]


class ScpiPsuDevice(_PsuBase):
    driver: Literal["scpi.psu"]
    connection: ScpiConnection


class _RelayBase(_DeviceBase):
    device_type: ClassVar[DeviceType | None] = DeviceType.RELAY
    profile: Identifier | None = None
    relays: dict[Identifier, RelaySpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_index(self) -> _RelayBase:
        indexes = [r.index for r in self.relays.values() if r.index is not None]
        if len(indexes) != len(set(indexes)):
            raise PydanticCustomError("bw_duplicate", "relay 'index' values must be unique")
        return self


class SimRelayDevice(_RelayBase):
    driver: Literal["sim.relay"]


class ModbusRelayDevice(_RelayBase):
    driver: Literal["modbus.relay"]
    connection: ModbusConnection


class SimCanDevice(_DeviceBase):
    device_type: ClassVar[DeviceType | None] = DeviceType.CAN
    driver: Literal["sim.can"]
    profile: Identifier | None = None
    connection: SimCanConnection | None = None
    dbc: RelPath | None = None


class CanBusDevice(_DeviceBase):
    device_type: ClassVar[DeviceType | None] = DeviceType.CAN
    driver: Literal["can"]
    profile: Identifier | None = None
    connection: CanConnection
    dbc: RelPath | None = None


class SimSerialDevice(_DeviceBase):
    device_type: ClassVar[DeviceType | None] = DeviceType.SERIAL
    driver: Literal["sim.serial"]
    profile: Identifier | None = None


class SerialDevice(_DeviceBase):
    device_type: ClassVar[DeviceType | None] = DeviceType.SERIAL
    driver: Literal["serial"]
    profile: Identifier | None = None
    connection: SerialConnection


class DmmPointSpec(StrictModel):
    """A named test point the meter reaches through its scanner (ADR-0025)."""

    label: str = ""


class _DmmBase(_DeviceBase):
    device_type: ClassVar[DeviceType | None] = DeviceType.DMM
    points: dict[Identifier, DmmPointSpec] = Field(min_length=1)


class SimDmmDevice(_DmmBase):
    driver: Literal["sim.dmm"]


class SimEcuDevice(StrictModel):
    """A simulated world device: it has no operations and cannot be referenced by policy."""

    device_type: ClassVar[DeviceType | None] = None
    driver: Literal["sim.ecu"]
    sim: SimEcuConfig


class SimSensorNodeDevice(StrictModel):
    """The simulated SN-B sensor node board: a world device like sim.ecu (ADR-0025)."""

    device_type: ClassVar[DeviceType | None] = None
    driver: Literal["sim.sensor_node"]
    sim: SimSensorNodeConfig


_DEVICE_CLASSES: dict[str, type[StrictModel]] = {
    "sim.psu": SimPsuDevice,
    "scpi.psu": ScpiPsuDevice,
    "sim.relay": SimRelayDevice,
    "modbus.relay": ModbusRelayDevice,
    "sim.can": SimCanDevice,
    "can": CanBusDevice,
    "sim.serial": SimSerialDevice,
    "serial": SerialDevice,
    "sim.dmm": SimDmmDevice,
    "sim.ecu": SimEcuDevice,
    "sim.sensor_node": SimSensorNodeDevice,
}
assert set(_DEVICE_CLASSES) == set(DEVICE_TYPE_BY_DRIVER)  # noqa: S101 - import-time consistency


def _driver_tag(value: Any) -> str | None:
    driver = value.get("driver") if isinstance(value, dict) else getattr(value, "driver", None)
    return f"{TAG_PREFIX}{driver}" if driver in _DEVICE_CLASSES else None


Device = Annotated[
    Annotated[SimPsuDevice, Tag(f"{TAG_PREFIX}sim.psu")]
    | Annotated[ScpiPsuDevice, Tag(f"{TAG_PREFIX}scpi.psu")]
    | Annotated[SimRelayDevice, Tag(f"{TAG_PREFIX}sim.relay")]
    | Annotated[ModbusRelayDevice, Tag(f"{TAG_PREFIX}modbus.relay")]
    | Annotated[SimCanDevice, Tag(f"{TAG_PREFIX}sim.can")]
    | Annotated[CanBusDevice, Tag(f"{TAG_PREFIX}can")]
    | Annotated[SimSerialDevice, Tag(f"{TAG_PREFIX}sim.serial")]
    | Annotated[SerialDevice, Tag(f"{TAG_PREFIX}serial")]
    | Annotated[SimDmmDevice, Tag(f"{TAG_PREFIX}sim.dmm")]
    | Annotated[SimEcuDevice, Tag(f"{TAG_PREFIX}sim.ecu")]
    | Annotated[SimSensorNodeDevice, Tag(f"{TAG_PREFIX}sim.sensor_node")],
    Discriminator(
        _driver_tag,
        custom_error_type="bw_driver",
        custom_error_message=(
            "Device 'driver' must be one of: " + ", ".join(sorted(_DEVICE_CLASSES))
        ),
    ),
]

PsuDevice = SimPsuDevice | ScpiPsuDevice
RelayDevice = SimRelayDevice | ModbusRelayDevice
CanDevice = SimCanDevice | CanBusDevice
SerialPortDevice = SimSerialDevice | SerialDevice
DmmDevice = SimDmmDevice


# ---------------------------------------------------------------------------- actions
class _ParamBase(StrictModel):
    description: str = ""
    required: bool = True


class FileParam(_ParamBase):
    type: Literal["file"]
    allowed_dirs: list[RelPath] = Field(min_length=1)
    extensions: list[Annotated[str, Field(pattern=r"^\.[A-Za-z0-9_.-]+$")]] = Field(
        default_factory=list
    )
    must_exist: bool = False


class StringParam(_ParamBase):
    type: Literal["string"]
    pattern: Regex | None = None
    max_length: Annotated[int, Field(ge=1, le=4096)] = 256
    # A value starting with '-' becomes its own argv element and could be read as an option
    # (`--output=/etc/passwd`), so it is refused unless the bench author opts in.
    allow_leading_dash: bool = False


class IntParam(_ParamBase):
    type: Literal["int"]
    min: int | None = None
    max: int | None = None


class FloatParam(_ParamBase):
    type: Literal["float"]
    min: float | None = None
    max: float | None = None


class EnumParam(_ParamBase):
    type: Literal["enum"]
    values: list[str] = Field(min_length=1)


_PARAM_TYPES = ("file", "string", "int", "float", "enum")


def _param_tag(value: Any) -> str | None:
    t = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    return f"{TAG_PREFIX}{t}" if t in _PARAM_TYPES else None


ActionParam = Annotated[
    Annotated[FileParam, Tag(f"{TAG_PREFIX}file")]
    | Annotated[StringParam, Tag(f"{TAG_PREFIX}string")]
    | Annotated[IntParam, Tag(f"{TAG_PREFIX}int")]
    | Annotated[FloatParam, Tag(f"{TAG_PREFIX}float")]
    | Annotated[EnumParam, Tag(f"{TAG_PREFIX}enum")],
    Discriminator(
        _param_tag,
        custom_error_type="bw_param_type",
        custom_error_message="Action param 'type' must be one of: " + ", ".join(_PARAM_TYPES),
    ),
]

PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class Action(StrictModel):
    """A declared action: an argv list (never a shell string) with typed placeholders."""

    description: str = ""
    argv: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)
    params: dict[Identifier, ActionParam] = Field(default_factory=dict)
    allowed_executables: list[str] = Field(default_factory=list)
    env_allowlist: list[str] = Field(default_factory=lambda: ["PATH"])
    timeout: Duration = Field(default_factory=lambda: _d("120s"))
    energizes: bool = False


def param_problem(spec: ActionParam, value: Any) -> str | None:
    """Why `value` does not fit a declared action param, or None. Pure: no filesystem access.

    File params are checked by spelling only: relative, no `..`, inside `allowed_dirs`, with an
    allowed extension. Existence (`must_exist`) and symlink confinement need the filesystem and
    are checked at load time (plans) and by the action runner (SEC-3).
    """
    if isinstance(spec, FileParam):
        if not isinstance(value, str):
            return f"{value!r} must be a file path string."
        pure = PurePosixPath(value)
        if not value or pure.is_absolute() or ".." in pure.parts or "\\" in value:
            return f"{value!r} must be a relative path without '..'."
        if not any(
            pure.parts[: len(PurePosixPath(d).parts)] == PurePosixPath(d).parts
            for d in spec.allowed_dirs
        ):
            return f"{value!r} is not inside an allowed directory ({', '.join(spec.allowed_dirs)})."
        if spec.extensions and pure.suffix not in spec.extensions:
            return f"{value!r} must have one of the extensions {', '.join(spec.extensions)}."
        return None
    if isinstance(spec, StringParam):
        if not isinstance(value, str):
            return f"{value!r} must be a string."
        if len(value) > spec.max_length:
            return f"Value is longer than {spec.max_length} characters."
        if value.startswith("-") and not spec.allow_leading_dash:
            return (
                f"{value!r} starts with '-' and could be read as a command-line option; pass a "
                "value without a leading '-' (the bench author can allow it with "
                "allow_leading_dash: true)."
            )
        if spec.pattern is not None:
            try:
                ok = patterns.fullmatch(spec.pattern, value)  # bounded: the value is the agent's
            except patterns.PatternTooSlow as exc:
                return str(exc)
            if not ok:
                return f"{value!r} does not match the pattern {spec.pattern!r}."
        return None
    if isinstance(spec, IntParam | FloatParam):
        ok_type = (
            isinstance(value, int) if isinstance(spec, IntParam) else isinstance(value, int | float)
        )
        if isinstance(value, bool) or not ok_type:
            kind = "a whole number" if isinstance(spec, IntParam) else "a number"
            return f"{value!r} must be {kind}."
        if isinstance(value, float) and not math.isfinite(value):
            return f"{value!r} must be a finite number."
        if spec.min is not None and value < spec.min:
            return f"{value} is below the minimum {spec.min}."
        if spec.max is not None and value > spec.max:
            return f"{value} is above the maximum {spec.max}."
        return None
    if value not in spec.values:
        return f"{value!r} must be one of {', '.join(spec.values)}."
    return None


# ---------------------------------------------------------------------------- misc sections
class Connection(StrictModel):
    from_: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)
    note: str = ""


NotificationEvent = Literal[
    "approval_requested", "safe_state", "latched", "safe_state_failed", "run_finished"
]


def _all_events() -> list[NotificationEvent]:
    return ["approval_requested", "safe_state", "latched", "safe_state_failed", "run_finished"]


class Notifications(StrictModel):
    webhook_url: Annotated[str, Field(pattern=r"^https?://\S+$")] | None = None
    events: list[NotificationEvent] = Field(default_factory=_all_events)


# ---------------------------------------------------------------------------- safe state
class PsuOffParams(StrictModel):
    enabled: Literal[False]


class SafePsuOutput(StrictModel):
    op: Literal["psu.output"]
    device: Identifier
    channel: Identifier
    params: PsuOffParams


class RelaySafeParams(StrictModel):
    relay: Identifier | None = None


class SafeRelaySetSafe(StrictModel):
    op: Literal["relay.set_safe"]
    device: Identifier
    params: RelaySafeParams = Field(default_factory=RelaySafeParams)


class SafeCanStopAll(StrictModel):
    op: Literal["can.periodic_stop_all"]
    device: Identifier


class SafeActionCancelAll(StrictModel):
    op: Literal["action.cancel_all"]


class WaitParams(StrictModel):
    duration: Duration


class SafeWait(StrictModel):
    op: Literal["wait"]
    params: WaitParams


_SAFE_STEP_OPS = tuple(sorted(SAFE_STATE_OPS))


def _safe_op_tag(value: Any) -> str | None:
    op = value.get("op") if isinstance(value, dict) else getattr(value, "op", None)
    return f"{TAG_PREFIX}{op}" if op in _SAFE_STEP_OPS else None


SafeStateStep = Annotated[
    Annotated[SafePsuOutput, Tag(f"{TAG_PREFIX}psu.output")]
    | Annotated[SafeRelaySetSafe, Tag(f"{TAG_PREFIX}relay.set_safe")]
    | Annotated[SafeCanStopAll, Tag(f"{TAG_PREFIX}can.periodic_stop_all")]
    | Annotated[SafeActionCancelAll, Tag(f"{TAG_PREFIX}action.cancel_all")]
    | Annotated[SafeWait, Tag(f"{TAG_PREFIX}wait")],
    Discriminator(
        _safe_op_tag,
        custom_error_type="bw_safe_state_op",
        custom_error_message=(
            "safe_state steps may only use the de-energizing ops: " + ", ".join(_SAFE_STEP_OPS)
        ),
    ),
]


class SafeState(StrictModel):
    steps: list[SafeStateStep] = Field(min_length=1)
    step_timeout: Duration = Field(default_factory=lambda: _d("2s"))
    retries: NonNegativeInt = 2


# ---------------------------------------------------------------------------- document
class Bench(StrictModel):
    """What is physically on the bench."""

    kind: Literal["Bench"]
    version: Literal[1]
    name: Identifier
    description: str = ""
    timezone: TimeZone | None = None
    dut: dict[str, MetadataValue] = Field(default_factory=dict)
    devices: dict[Identifier, Device] = Field(min_length=1)
    actions: dict[Identifier, Action] = Field(default_factory=dict)
    connections: list[Connection] = Field(default_factory=list)
    notifications: Notifications = Field(default_factory=Notifications)
    safe_state: SafeState

    def device_type(self, device_id: str) -> DeviceType | None:
        """The device type of a bench device, or None for world devices / unknown ids."""
        device = self.devices.get(device_id)
        return None if device is None else device.device_type
