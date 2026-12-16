"""Bench runtime composition and bench-level service functions.

`BenchRuntime` (Phase 5) is the composition root: it builds every component from validated
configuration and offers the service functions the MCP adapter and the admin API call (P6).

Phase 4 added `doctor()` (CLI-3): a read-only health check of a bench project. It is composition
code, the one place outside the core dispatchers allowed to import `drivers` (import-linter
contract `drivers-choke-point`, ADR-0016). It never actuates: per device it only connects, asks
for the identity and reads the programmed protection levels. When a BenchWarden server is
running on the same data directory, the device probes are skipped (the server owns the
connections; a serial port or VISA session must not be opened twice).
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import json
import logging
import os
import stat
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from benchwarden import __version__
from benchwarden.api_version import API_VERSION
from benchwarden.clock import Clock, SystemClock
from benchwarden.config.bench import (
    SENSOR_NODE_VARIANTS,
    Bench,
    PsuDevice,
    SimSensorNodeDevice,
)
from benchwarden.config.crossval import validate_files
from benchwarden.config.loader import ProfileSet, load_profiles
from benchwarden.core.approvals import ApprovalService
from benchwarden.core.artifacts import ArtifactStore
from benchwarden.core.audit import AuditKind, AuditWriter, verify
from benchwarden.core.commands import Command
from benchwarden.core.executor import ExecutionResult, Executor, SubmitContext
from benchwarden.core.monitor import MeasurementMonitor
from benchwarden.core.policy import CompiledPolicy, Principal
from benchwarden.core.policy.context import SafetyState
from benchwarden.core.runs.model import FINAL_RUN_STATES
from benchwarden.core.safety import (
    SafeStateController,
    SafeStateOutcome,
    StateCell,
    Trigger,
    latch_file_path,
)
from benchwarden.core.sessions import (
    ControlLock,
    LeaseWatchdog,
    Session,
    SessionKind,
    SessionManager,
    handle_expiry,
)
from benchwarden.core.state import BenchLayout, BenchState
from benchwarden.core.store import Store, state_db_path
from benchwarden.drivers.actions import DeclaredActions
from benchwarden.drivers.base import Driver, PowerSupply
from benchwarden.drivers.checks import check_identity
from benchwarden.drivers.registry import (
    WORLD_DRIVERS,
    DriverContext,
    build_driver,
    build_drivers,
    driver_unavailable,
    needs_world,
)
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.drivers.worker import DeviceWorker, TicketIssuer
from benchwarden.errors import (
    AuditUnavailable,
    BenchWardenError,
    ExecCode,
    ExecutionError,
    ReasonCode,
    StoreError,
)
from benchwarden.ids import IdFactory
from benchwarden.private_fs import make_private_dir
from benchwarden.services.notify import Notifier
from benchwarden.services.tokens import TokenService

log = logging.getLogger(__name__)
# Created owner-only at startup; the data directory itself is 0700 too (POSIX).
PRIVATE_SUBDIRS = ("audit", "run", "secrets")

Status = Literal["ok", "warn", "fail", "skip"]
PROBE_TIMEOUT_S = 2.0

# (distribution, pip extra, drivers that need it)
_OPTIONAL = (
    ("pyvisa", "visa", ("scpi.psu",)),
    ("pyvisa-py", "visa", ("scpi.psu",)),
    ("pyserial", "serial", ("serial",)),
    ("pymodbus", "modbus", ("modbus.relay",)),
    ("cantools", "dbc", ()),
)
_CORE = ("pydantic", "python-can", "mcp", "PyYAML", "typer")


@dataclass(frozen=True, slots=True)
class Check:
    area: str
    name: str
    status: Status
    message: str
    hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "area": self.area,
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "hint": self.hint,
        }


@dataclass
class DoctorReport:
    checks: list[Check] = field(default_factory=list)
    config_ok: bool = True

    def add(
        self, area: str, name: str, status: Status, message: str, hint: str | None = None
    ) -> None:
        self.checks.append(Check(area, name, status, message, hint))

    @property
    def ok(self) -> bool:
        return self.config_ok and not any(c.status == "fail" for c in self.checks)

    def count(self, status: Status) -> int:
        return sum(1 for c in self.checks if c.status == status)


def _version(dist: str) -> str | None:
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return None


def _check_packages(report: DoctorReport, bench: Bench | None) -> None:
    report.add(
        "python",
        "python",
        "ok" if sys.version_info >= (3, 11) else "fail",
        f"Python {sys.version.split()[0]}, BenchWarden {__version__}",
    )
    for dist in _CORE:
        version = _version(dist)
        report.add("packages", dist, "ok" if version else "fail", version or "not installed")
    used = {d.driver for d in bench.devices.values()} if bench is not None else set()
    for dist, extra, drivers in _OPTIONAL:
        version = _version(dist)
        needed_by = sorted(used & set(drivers))
        if version is not None:
            report.add("packages", dist, "ok", version)
        elif needed_by:
            report.add(
                "packages",
                dist,
                "fail",
                f"not installed, needed by {', '.join(needed_by)}",
                f"pip install benchwarden[{extra}]",
            )
        else:
            report.add("packages", dist, "skip", f"not installed (optional, extra '{extra}')")


def server_running(data_dir: Path) -> int | None:
    """The pid in <data_dir>/run/server.json if that process is alive, else None."""
    path = data_dir / "run" / "server.json"
    try:
        pid = int(json.loads(path.read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if sys.platform == "win32":  # pragma: no cover - exercised by the Windows CI job
        return pid if _windows_pid_alive(pid) else None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return pid
    return pid


def _windows_pid_alive(pid: int) -> bool:  # pragma: no cover - Windows only
    """OpenProcess + GetExitCodeProcess; os.kill(pid, 0) would send CTRL_C_EVENT on Windows."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        query_limited_information = 0x1000
        still_active = 259
        access_denied = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(query_limited_information, False, pid)
        if not handle:
            return bool(ctypes.get_last_error() == access_denied)  # exists, not ours to query
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True  # can't tell: fail closed (skip the device probes)
            return bool(code.value == still_active)
        finally:
            kernel32.CloseHandle(handle)
    return False


@contextlib.contextmanager
def _driver(device_id: str, ctx: DriverContext) -> Iterator[Driver]:
    driver = build_driver(device_id, ctx)
    try:
        yield driver
    finally:
        with contextlib.suppress(ExecutionError):
            driver.close()


def _probe_device(report: DoctorReport, device_id: str, ctx: DriverContext) -> None:
    device = ctx.bench.devices[device_id]
    area = "device"
    reason = driver_unavailable(device.driver)
    if reason is not None:
        report.add(area, device_id, "fail", reason)
        return
    try:
        with _driver(device_id, ctx) as driver:
            report.add(area, device_id, "ok", f"{device.driver} connected")
            _probe_identity(report, device_id, device, driver)
            if isinstance(device, PsuDevice) and isinstance(driver, PowerSupply):
                _probe_psu(report, device_id, device, driver, ctx.profiles)
    except ExecutionError as exc:
        report.add(
            area, device_id, "fail", exc.message, "Check the connection fields in bench.yaml."
        )


def _probe_identity(report: DoctorReport, device_id: str, device: Any, driver: Driver) -> None:
    expect = getattr(device, "expect_identity", None)
    caps = getattr(driver, "capabilities", None)
    if not getattr(caps, "identity", False):
        report.add("device", f"{device_id} identity", "skip", "the driver has no identity query")
        return
    result = check_identity(driver, expect, timeout=PROBE_TIMEOUT_S)
    if not result.ok:
        report.add(
            "device",
            f"{device_id} identity",
            "fail",
            result.reason or "mismatch",
            "Fix expect_identity or connect the right instrument.",
        )
    elif expect is None:
        report.add(
            "device",
            f"{device_id} identity",
            "warn",
            f"{result.identity} (not pinned)",
            "Set expect_identity so a swapped instrument is refused.",
        )
    else:
        report.add("device", f"{device_id} identity", "ok", f"{result.identity}")


def _probe_psu(
    report: DoctorReport, device_id: str, device: PsuDevice, psu: PowerSupply, profiles: ProfileSet
) -> None:
    profile = profiles.get(device.profile)
    if profile is not None and not profile.verified:
        report.add(
            "device",
            f"{device_id} profile",
            "warn",
            f"profile {profile.id} is verified: false (not yet tested on hardware)",
            "See TEST_PLAN §7 before relying on it.",
        )
    elif profile is not None:
        report.add("device", f"{device_id} profile", "ok", f"profile {profile.id} (verified)")
    caps = psu.capabilities
    mode = device.native_protection.mode
    if mode == "unsupported":
        report.add(
            "device",
            f"{device_id} protection",
            "warn",
            "native protection is 'unsupported': no hardware backstop for the limits",
        )
        return
    if not caps.ovp:
        report.add(
            "device",
            f"{device_id} protection",
            "fail",
            "native protection is required, but the driver cannot program OVP",
            "Use a profile with OVP templates, or set native_protection.mode: unsupported.",
        )
        return
    supported = "OVP + OCP" if caps.ocp else "OVP"
    report.add("device", f"{device_id} protection", "ok", f"native protection: {supported}")
    for channel in device.channels:
        try:
            levels = psu.get_protection(channel, timeout=PROBE_TIMEOUT_S)
        except ExecutionError as exc:
            report.add("device", f"{device_id}.{channel} levels", "warn", exc.message)
            continue
        off = " (switched off)"
        text = f"OVP {levels.ovp:g} V" if levels.ovp is not None else "OVP not reported"
        text += off if levels.ovp_enabled is False else ""
        if levels.ocp is not None:
            text += f", OCP {levels.ocp:g} A" + (off if levels.ocp_enabled is False else "")
        report.add(
            "device",
            f"{device_id}.{channel} levels",
            "ok",
            f"{text} (programmed and switched on before the first actuation)",
        )


def _check_actions(report: DoctorReport, bench: Bench, bench_dir: Path, data_dir: Path) -> None:
    runner = DeclaredActions(bench.actions, bench_dir=bench_dir, data_dir=data_dir)
    for name in sorted(bench.actions):
        problem = runner.check_executable(name)
        if problem is None:
            report.add("actions", name, "ok", f"executable {bench.actions[name].argv[0]!r} found")
        else:
            report.add("actions", name, "fail", problem, "Fix argv[0] / allowed_executables.")


def _check_firmware(report: DoctorReport, bench: Bench, bench_dir: Path) -> None:
    """Emulated firmware (ADR-0029): the emulator binary is on this host and the image exists."""
    from benchwarden.drivers.sim.emulator import default_executable, resolve_executable

    for device_id, device in bench.devices.items():
        if not isinstance(device, SimSensorNodeDevice) or device.sim.firmware is None:
            continue
        fw = device.sim.firmware
        exe = resolve_executable(fw, bench_dir)
        wanted = fw.executable or default_executable(fw)
        if exe is None:
            report.add(
                "firmware",
                device_id,
                "fail",
                f"emulator {wanted!r} not found",
                "Install it or set devices.<id>.sim.firmware.executable (docs/EMULATION.md).",
            )
        else:
            report.add("firmware", device_id, "ok", f"emulator {exe} ({fw.emulator}, {fw.chip})")
        image = (bench_dir / fw.image).resolve()
        if image.is_file():
            report.add(
                "firmware", f"{device_id} image", "ok", f"{image} ({image.stat().st_size} bytes)"
            )
        else:
            report.add("firmware", f"{device_id} image", "fail", f"{image} not found")


def _check_mode(report: DoctorReport, name: str, path: Path) -> None:
    if not path.exists():
        return
    if sys.platform == "win32":  # pragma: no cover - POSIX permission bits only
        report.add("files", name, "skip", "permission bits are not checked on Windows")
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        report.add(
            "files",
            name,
            "fail",
            f"{path} is accessible by other users (mode {mode:o})",
            f"chmod 600 {path}",
        )
    else:
        report.add("files", name, "ok", f"{path} mode {mode:o}")


def _check_files(report: DoctorReport, data_dir: Path) -> None:
    if data_dir.is_dir():
        writable = os.access(data_dir, os.W_OK)
        report.add(
            "files",
            "data dir",
            "ok" if writable else "fail",
            f"{data_dir} {'is writable' if writable else 'is not writable'}",
        )
    elif data_dir.exists():
        report.add("files", "data dir", "fail", f"{data_dir} is not a directory")
    else:
        report.add("files", "data dir", "skip", f"{data_dir} does not exist yet (created by serve)")
    _check_mode(report, "admin token", data_dir / "secrets" / "admin.token")
    _check_mode(report, "state.db", data_dir / "state.db")
    audit_dir = data_dir / "audit"
    if not audit_dir.is_dir():
        report.add("audit", "chain", "skip", "no audit log yet")
        return
    result = verify(audit_dir)
    if result.ok:
        report.add("audit", "chain", "ok", f"{result.records} records verify")
    else:
        report.add(
            "audit",
            "chain",
            "fail",
            f"broken at seq {result.first_bad_seq}",
            "Run benchwarden audit verify for details.",
        )


def doctor(
    bench_path: Path,
    policy_path: Path | None,
    data_dir: Path,
    *,
    probe_devices: bool = True,
    clock: Clock | None = None,
    world: SimWorld | None = None,
    visa_backend: str | None = None,
) -> DoctorReport:
    """Check a bench project and its devices without actuating anything (CLI-3).

    Side effects: opens device connections and sends identity / protection read queries; builds
    a SimWorld for simulated benches (closed again). Never writes to devices or the data dir.
    """
    report = DoctorReport()
    validation = validate_files(bench_path, policy_path)
    bench = validation.bench.model if validation.bench is not None else None
    _check_packages(report, bench)
    if not validation.ok or bench is None:
        report.config_ok = False
        report.add(
            "config",
            "validate",
            "fail",
            f"{len(validation.errors)} configuration error(s)",
            "Run benchwarden validate for details.",
        )
        return report
    report.add(
        "config",
        "validate",
        "warn" if validation.warnings else "ok",
        f"bench {bench.name} valid ({len(validation.warnings)} warning(s))",
    )
    bench_dir = bench_path.resolve().parent
    profiles = load_profiles(bench_dir)
    _check_actions(report, bench, bench_dir, data_dir)
    _check_firmware(report, bench, bench_dir)
    _check_files(report, data_dir)
    pid = server_running(data_dir)
    if pid is not None or not probe_devices:
        why = f"a BenchWarden server (pid {pid}) owns the devices" if pid else "--no-devices"
        for device_id, device in bench.devices.items():
            if device.driver not in WORLD_DRIVERS:
                report.add("device", device_id, "skip", f"not probed: {why}")
        return report
    own_world = world is None and needs_world(bench)
    sim = world or (
        SimWorld.from_bench(bench, profiles, clock or SystemClock(), data_dir, bench_dir=bench_dir)
        if own_world
        else None
    )
    ctx = DriverContext(
        bench, profiles, bench_dir, data_dir, sim, clock or SystemClock(), visa_backend
    )
    try:
        for device_id, device in bench.devices.items():
            if device.driver not in WORLD_DRIVERS:
                _probe_device(report, device_id, ctx)
    finally:
        if own_world and sim is not None:
            sim.close()
    return report


# ============================================================================ the runtime
class ServiceError(BenchWardenError):
    """A service call that can't be honoured (unknown principal, wrong role, ...)."""

    def __init__(self, code: ReasonCode, message: str, *, hint: str | None = None) -> None:
        super().__init__(code, message, hint=hint)


class StartupError(BenchWardenError):
    """The bench can't be started (invalid configuration, store or audit unusable)."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(ExecCode.INTERNAL_ERROR, message, hint=hint)


SAFE_STATE_WAIT_S = 30.0


def _with_sim_variant(bench: Bench, variant: str | None) -> Bench:
    """`bench` with every simulated SN-B board set to `variant` (None: unchanged). Raises
    StartupError for an unknown variant."""
    if variant is None:
        return bench
    if variant not in SENSOR_NODE_VARIANTS:
        raise StartupError(
            f"{variant!r} is not a simulated sensor node variant "
            f"({', '.join(SENSOR_NODE_VARIANTS)})."
        )
    devices = {
        device_id: device.model_copy(
            update={"sim": device.sim.model_copy(update={"variant": variant})}
        )
        if isinstance(device, SimSensorNodeDevice)
        else device
        for device_id, device in bench.devices.items()
    }
    return bench.model_copy(update={"devices": devices})


MODES = ("observe", "assisted", "autonomous")


class BenchRuntime:
    """The composition root (ARCHITECTURE §3): one per bench process.

    Builds store, audit, drivers, device workers, safety, sessions, approvals, executor, monitor
    and the lease watchdog from validated configuration. The TicketIssuer is handed only to the
    executor, the safety runtime and the monitor (INV-1). Safe-on-boot runs before any command is
    accepted (EXE-4). Service functions take a principal *name* and return plain dicts / results
    for the MCP adapter and the admin API (P6).
    """

    clock: Clock
    bench: Bench
    policy: Any  # config.policy.Policy
    bench_hash: str
    policy_hash: str
    bench_dir: Path
    data_dir: Path
    profiles: ProfileSet
    compiled: CompiledPolicy
    store: Store
    audit: AuditWriter
    artifacts: ArtifactStore
    tokens: TokenService
    notifier: Notifier
    bench_path: Path
    policy_path: Path
    bench_doc: Any  # LoadedDocument[Bench]
    policy_doc: Any  # LoadedDocument[Policy]
    runs: Any  # services.runs.RunService
    world: SimWorld | None
    layout: BenchLayout
    state: StateCell
    safety: SafeStateController
    lock: ControlLock
    approvals: ApprovalService
    sessions: SessionManager
    executor: Executor
    monitor: MeasurementMonitor
    watchdog: LeaseWatchdog
    boot_outcome: SafeStateOutcome
    _ids: IdFactory
    _drivers: Any  # drivers.registry.BuiltDrivers
    _issuer: TicketIssuer
    _workers: dict[str, DeviceWorker[Any]]
    _abort_hooks: list[Callable[[str], object]]
    _mode: Any
    sim_variant_devices: tuple[str, ...]  # boards `start(sim_variant=)` really set
    _sim_variant: str | None

    def __init__(self) -> None:  # use BenchRuntime.start()
        self._closed = False
        self._sim_variant = None
        self.sim_variant_devices = ()

    @classmethod
    def start(
        cls,
        bench_path: Path,
        policy_path: Path,
        data_dir: Path,
        *,
        clock: Clock | None = None,
        world: SimWorld | None = None,
        visa_backend: str | None = None,
        ids: IdFactory | None = None,
        start_threads: bool = True,
        sleep: Callable[[float], None] | None = None,
        bootstrap_admin: bool = True,
        sim_variant: str | None = None,
    ) -> BenchRuntime:
        """Validate, compose and boot the bench. Raises StartupError. With `bootstrap_admin`,
        `<data_dir>/secrets/admin.token` is created for the first human admin if missing. With
        `sim_variant`, every simulated SN-B board (sim.sensor_node) starts as that variant
        instead of the bench file's (`serve --sim-variant`, used by `benchwarden board run`);
        the bench file is not changed and relative paths resolve next to it as usual. The boards
        really set are in `sim_variant_devices` and in the `start` audit record; none (real
        hardware, no simulated sensor node) leaves both empty."""
        validation = validate_files(bench_path, policy_path)
        if not validation.ok or validation.bench is None or validation.policy is None:
            problems = "; ".join(i.format() for i in validation.errors[:5])
            raise StartupError(
                f"the bench configuration is invalid: {problems}",
                hint="Run benchwarden validate for details.",
            )
        rt = cls()
        rt.clock = clock or SystemClock()
        rt.bench = _with_sim_variant(validation.bench.model, sim_variant)
        rt._sim_variant = sim_variant
        rt.policy = validation.policy.model
        rt.bench_hash = validation.bench.hash
        rt.policy_hash = validation.policy.hash
        rt.bench_dir = bench_path.resolve().parent
        rt.bench_path = bench_path
        rt.policy_path = policy_path
        rt.bench_doc = validation.bench
        rt.policy_doc = validation.policy
        rt.data_dir = data_dir
        rt.profiles = load_profiles(rt.bench_dir)
        rt.compiled = CompiledPolicy.compile(rt.policy, rt.bench, rt.policy_hash)
        rt._ids = ids or IdFactory()
        try:
            make_private_dir(data_dir)  # audit, state and secrets: owner only (0700)
            for sub in PRIVATE_SUBDIRS:
                make_private_dir(data_dir / sub)
            rt.store = Store.open(state_db_path(data_dir))
            rt.audit = AuditWriter.open(
                data_dir / "audit", rt.clock, bench_name=rt.bench.name, version=__version__
            )
        except (StoreError, AuditUnavailable, OSError) as exc:
            raise StartupError(f"the data directory {data_dir} is unusable: {exc}") from exc
        rt._compose(world, visa_backend, sleep)
        if sim_variant is not None and rt.world is not None:  # also a world built by the caller
            with rt.world.lock:  # a caller's world may already tick
                for board in rt.world.boards.values():
                    board.set_variant(sim_variant)
                rt.sim_variant_devices = tuple(sorted(rt.world.boards))
        rt._boot(start_threads, bootstrap_admin)
        return rt

    # ------------------------------------------------------------------ composition
    def _compose(
        self,
        world: SimWorld | None,
        visa_backend: str | None,
        sleep: Callable[[float], None] | None,
    ) -> None:
        if world is None and needs_world(self.bench):
            world = SimWorld.from_bench(
                self.bench, self.profiles, self.clock, self.data_dir, bench_dir=self.bench_dir
            )
        self.world = world
        built = build_drivers(
            DriverContext(
                self.bench,
                self.profiles,
                self.bench_dir,
                self.data_dir,
                world,
                self.clock,
                visa_backend,
            )
        )
        self._drivers = built
        self._issuer = TicketIssuer()  # only executor, safety and monitor ever see it
        self._workers = {}
        for device_id, driver in built.drivers.items():
            worker: DeviceWorker[Any] = DeviceWorker(device_id, driver, self._issuer)
            worker.start()
            self._workers[device_id] = worker
        self.layout = BenchLayout.from_bench(self.bench)
        self.state = StateCell(BenchState.initial(self.layout))
        self.safety = SafeStateController(
            bench=self.bench,
            layout=self.layout,
            workers=self._workers,
            issuer=self._issuer,
            state=self.state,
            store=self.store,
            audit=self.audit,
            clock=self.clock,
            latch_on=lambda: self.policy.session.latch_on,
            latch_file=latch_file_path(self.data_dir),
            **({"sleep": sleep} if sleep is not None else {}),
        )
        self.lock = ControlLock()
        self.approvals = ApprovalService(
            self.store,
            self.audit,
            self.clock,
            self._ids,
            lambda: self.policy.approvals.command_ttl.timedelta,
            lambda: self.policy.approvals.plan_ttl.timedelta,
        )
        self.sessions = SessionManager(
            self.store,
            self.audit,
            self.clock,
            self._ids,
            lambda: self.policy.session.lease_ttl.seconds,
            self.lock,
            on_audit_failure=self._on_audit_failure,
        )
        stored_mode = self.store.get_runtime("mode")
        self._mode = stored_mode if stored_mode in MODES else None
        self.executor = Executor(
            bench=self.bench,
            compiled=lambda: self.compiled,
            profiles=self.profiles,
            workers=self._workers,
            issuer=self._issuer,
            safety=self.safety,
            state=self.state,
            audit=self.audit,
            approvals=self.approvals,
            lock=self.lock,
            session_lock=self.sessions.acquire_lock,
            clock=self.clock,
            mode=lambda: self._mode,
            disabled={d: e.message for d, e in built.failures.items()},
            bench_hash=self.bench_hash,
        )
        self.monitor = MeasurementMonitor(
            bench=self.bench,
            compiled=lambda: self.compiled,
            config=lambda: self.policy.monitor,
            profiles=self.profiles,
            workers=self._workers,
            issuer=self._issuer,
            state=self.state,
            safety=self.safety,
            executor=self.executor,
            clock=self.clock,
        )
        self.watchdog = LeaseWatchdog(self.sessions, self._on_lease_expired)
        self._abort_hooks = []
        self.artifacts = ArtifactStore(self.data_dir, self.store, self.clock)
        self.tokens = TokenService(self.store, self.audit, self.clock, self._ids)
        notifications = self.bench.notifications
        self.notifier = Notifier(
            notifications.webhook_url, notifications.events, bench=self.bench.name
        )
        self._notified: set[str] = set()
        self.safety.add_listener(self._on_safety_change)
        from benchwarden.services.runs import RunService

        self.runs = RunService(self)
        self.watchdog.add_check(self.runs.tick)

    def _boot(self, start_threads: bool, bootstrap_admin: bool = True) -> None:
        try:
            self.audit.append(
                AuditKind.SYSTEM,
                event="start",
                sync=True,
                bench_hash=self.bench_hash,
                policy_hash=self.policy_hash,
                details={
                    "version": __version__,
                    "mode": self._mode or self.policy.mode,
                    "disabled": self.executor.disabled_devices(),
                    **(
                        {
                            "sim_variant": {
                                "variant": self._sim_variant,
                                "devices": list(self.sim_variant_devices),
                            }
                        }
                        if self.sim_variant_devices
                        else {}
                    ),
                },
            )
        except AuditUnavailable as exc:
            log.error("start record not written: %s", exc.message)
        if self.world is not None and start_threads:
            self.world.start()
        self.boot_outcome = self.safety.boot()  # EXE-4: before any command is accepted
        if bootstrap_admin:
            try:
                self.tokens.bootstrap_admin(self.data_dir, self.first_human_admin())
            except (AuditUnavailable, StoreError, OSError) as exc:
                log.error("the bootstrap admin token could not be created: %s", exc)
        restarted = self.runs.recover_after_restart()  # RUN-10, after safe-on-boot
        if restarted:
            log.warning("runs left by a previous process marked error: %s", restarted)
        if start_threads:
            self.watchdog.start()
            self.monitor.start()
            self.runs.start_thread()
            self.audit.start_flusher(on_failure=self._on_audit_failure)

    def record_system(self, event: str, details: Mapping[str, Any]) -> None:
        """An fsynced `system` audit record (e.g. an insecure LAN bind). Raises AuditUnavailable."""
        self.audit.append(AuditKind.SYSTEM, event=event, sync=True, details=dict(details))

    def first_human_admin(self) -> str | None:
        """The first `kind: human, role: admin` principal of the policy (bootstrap token)."""
        for name, entry in self.policy.principals.items():
            if entry.kind == "human" and entry.role == "admin":
                return str(name)
        return None

    def _on_safety_change(self, state: SafetyState, trigger: str | None, why: str | None) -> None:
        """Webhook events for safe-state passes and latches (APR-6)."""
        if trigger == "reset":
            return
        data = {"safety_state": state.value, "trigger": trigger, "reason": why}
        self.notifier.notify("safe_state", data)
        if state is SafetyState.LATCHED:
            self.notifier.notify("latched", data)
        elif state is SafetyState.SAFE_STATE_FAILED:
            self.notifier.notify("safe_state_failed", data)

    def _on_audit_failure(self, exc: AuditUnavailable) -> None:
        self.safety.trigger(Trigger.AUDIT_UNAVAILABLE, f"audit write failed: {exc.message}")

    def _on_lease_expired(self, session: Session) -> None:
        outcome = handle_expiry(
            session,
            self.lock,
            lambda: self.state.get().energized(),
            lambda why: self.safety.trigger(
                Trigger.LEASE_EXPIRED_ENERGIZED, why, principal=session.principal
            ),
        )
        if outcome != "closed":
            try:
                self.audit.append(
                    AuditKind.LOCK,
                    event="released",
                    principal=session.principal,
                    session_id=session.id,
                    details={
                        "holder": session.holder,
                        "why": "lease_expired",
                        "safe_state": outcome == "safe_state",
                    },
                )
            except AuditUnavailable as exc:
                self._on_audit_failure(exc)

    def add_abort_hook(self, hook: Callable[[str], object]) -> None:
        """Called at shutdown to abort runs (P7)."""
        self._abort_hooks.append(hook)

    # ------------------------------------------------------------------ principals and calls
    @property
    def mode(self) -> str:
        return str(self._mode or self.policy.mode)

    def principal(self, name: str) -> Principal:
        """Resolve a principal name against the policy (SES-1). Raises ServiceError."""
        entry = self.policy.principals.get(name)
        if entry is None:
            raise ServiceError(
                ReasonCode.ROLE_FORBIDS,
                f"{name!r} is not a principal of this bench.",
                hint="Declare it under principals: in policy.yaml.",
            )
        return Principal(name, entry.kind, entry.role)

    def _session(self, who: str, kind: SessionKind) -> Session | ExecutionResult:
        try:
            return self.sessions.touch(who, kind)
        except AuditUnavailable as exc:
            return self.executor._audit_failed(exc)

    def touch(self, who: str, kind: SessionKind = "stdio") -> ExecutionResult | None:
        """Renew the principal's lease for a tool that runs no command (MCP_INTERFACE §1.3).
        None on success; the fail-closed result if the lease can't be audited."""
        self.principal(who)
        session = self._session(who, kind)
        return session if isinstance(session, ExecutionResult) else None

    def call(
        self,
        who: str,
        op: str,
        device: str | None,
        params: Mapping[str, Any],
        *,
        approval_id: str | None = None,
        kind: SessionKind = "stdio",
        wait_s: float = 30.0,
    ) -> ExecutionResult:
        """Submit one command for a principal (renews their session first)."""
        principal = self.principal(who)
        try:
            session = self.sessions.begin_call(who, kind)
        except AuditUnavailable as exc:
            return self.executor._audit_failed(exc)
        try:
            ctx = SubmitContext(principal, session_id=session.id, wait_s=wait_s)
            command = Command(op, device, params, approval_id=approval_id)
            result = self.executor.submit(command, ctx)
        finally:
            self.sessions.end_call(session)
        if result.approval_id and result.approval_id not in self._notified:
            self._notified.add(result.approval_id)
            self.notifier.notify(
                "approval_requested",
                {"approval_id": result.approval_id, "principal": who, "op": op, "device": device},
            )
        return result

    def policy_check(
        self, who: str, op: str, device: str | None, params: Mapping[str, Any]
    ) -> ExecutionResult:
        principal = self.principal(who)
        session = self._session(who, "stdio")
        if isinstance(session, ExecutionResult):
            return session
        ctx = SubmitContext(principal, session_id=session.id)
        return self.executor.check(Command(op, device, params), ctx)

    # ------------------------------------------------------------------ typed service functions
    def psu_set(
        self,
        who: str,
        device: str,
        channel: str,
        voltage: float,
        current_limit: float,
        *,
        approval_id: str | None = None,
    ) -> ExecutionResult:
        params = {"channel": channel, "voltage": voltage, "current_limit": current_limit}
        return self.call(who, "psu.set", device, params, approval_id=approval_id)

    def psu_output(
        self, who: str, device: str, channel: str, enabled: bool, *, approval_id: str | None = None
    ) -> ExecutionResult:
        params = {"channel": channel, "enabled": enabled}
        return self.call(who, "psu.output", device, params, approval_id=approval_id)

    def psu_measure(self, who: str, device: str, channel: str) -> ExecutionResult:
        return self.call(who, "psu.measure", device, {"channel": channel})

    def relay_set(
        self, who: str, device: str, relay: str, state: str, *, approval_id: str | None = None
    ) -> ExecutionResult:
        return self.call(
            who, "relay.set", device, {"relay": relay, "state": state}, approval_id=approval_id
        )

    def can_send(self, who: str, device: str, **params: Any) -> ExecutionResult:
        approval_id = params.pop("approval_id", None)
        return self.call(who, "can.send", device, params, approval_id=approval_id)

    def can_read(self, who: str, device: str, **params: Any) -> ExecutionResult:
        return self.call(who, "can.read", device, params)

    def serial_write(
        self, who: str, device: str, data: str, newline: bool = True
    ) -> ExecutionResult:
        return self.call(who, "serial.write", device, {"data": data, "newline": newline})

    def serial_read(self, who: str, device: str, **params: Any) -> ExecutionResult:
        return self.call(who, "serial.read", device, params)

    def action_run(
        self,
        who: str,
        name: str,
        params: Mapping[str, Any] | None = None,
        *,
        wait_s: float = 30.0,
        approval_id: str | None = None,
    ) -> ExecutionResult:
        return self.call(
            who,
            "action.run",
            "actions",
            {"name": name, "params": dict(params or {})},
            approval_id=approval_id,
            wait_s=wait_s,
        )

    def action_status(self, who: str, action_id: str) -> dict[str, Any]:
        """Status of an action (bookkeeping only; no device is touched)."""
        self.principal(who)
        runner = self._drivers.drivers["actions"]
        status = runner.status(action_id)
        return {
            "action_id": status.action_id,
            "status": status.state,
            "exit_code": status.exit_code,
            "duration_ms": status.duration_ms,
            "device_text": status.output_tail,
        }

    # ------------------------------------------------------------------ session and safety tools
    def session_heartbeat(self, who: str) -> dict[str, Any]:
        self.principal(who)
        session = self._session(who, "stdio")
        if isinstance(session, ExecutionResult):
            return session.to_dict()
        return {"lease_expires_in_s": round(self.sessions.remaining(who) or 0.0, 3)}

    def session_release(self, who: str, safe_state: bool = False) -> dict[str, Any]:
        """End the principal's session; with safe_state, a non-latching safe-state first (SES-7)."""
        self.principal(who)
        outcome = None
        if safe_state:
            handle = self.safety.trigger(
                Trigger.SESSION_END, f"{who} released the session", principal=who
            )
            outcome = handle.wait(SAFE_STATE_WAIT_S)
        released, _ = self.sessions.release(who)
        return {
            "released_lock": released,
            "safe_state": outcome.to_dict() if outcome is not None else None,
            "warnings": self.warnings(),
        }

    def warnings(self) -> list[dict[str, str]]:
        """Conditions a human should know about (ADR-0017 addendum, decision 4)."""
        out: list[dict[str, str]] = []
        if self.state.get().energized() and self.lock.holder is None:
            out.append(
                {
                    "code": "energized_without_holder",
                    "message": "The bench may be energized and no session or run holds it; "
                    "no lease will switch it off, but the monitor keeps watching it.",
                }
            )
        return out

    def bench_safe_state(self, who: str, reason: str) -> dict[str, Any]:
        """The e-stop: any authenticated principal (ADR-0011); latching by default."""
        self.principal(who)
        handle = self.safety.trigger(Trigger.MANUAL_AGENT, reason, principal=who)
        outcome = handle.wait(SAFE_STATE_WAIT_S)
        if outcome is None:
            return {"safety_state": self.safety.state.value, "confirmed": False, "steps": []}
        return outcome.to_dict()

    def approval_status(self, who: str, approval_id: str) -> dict[str, Any]:
        """Status of an approval for its requester (or an admin)."""
        principal = self.principal(who)
        row = self.approvals.get(approval_id)
        if row is None or (row.requested_by != who and principal.role != "admin"):
            raise ServiceError(ReasonCode.APPROVAL_INVALID, f"There is no approval {approval_id}.")
        return {
            "approval_id": row.id,
            "status": row.status,
            "kind": row.kind,
            "summary": dict(row.summary),
            "expires_at": row.expires_at.isoformat(),
            "decided_by": row.decided_by,
            "decision_note": row.reason,
        }

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        state = self.state.get()
        energized = state.energized_state()
        return {
            "api_version": API_VERSION,
            "bench": self.bench.name,
            "safety_state": self.safety.state.value,
            "trigger": self.safety.gate.trigger,
            "reason": self.safety.gate.reason,
            "mode": self.mode,
            "energized": energized,
            "lock_holder": self.lock.holder,
            "sessions": [
                {
                    "principal": s.principal,
                    "session_id": s.id,
                    "lease_expires_in_s": round(s.expires_mono - self.clock.monotonic(), 3),
                }
                for s in self.sessions.all()
            ],
            "disabled_devices": self.executor.disabled_devices(),
            "pending_approvals": len(self.approvals.list(status="pending")),
            "warnings": self.warnings(),
            "state": state.snapshot(),
        }

    def describe(self) -> dict[str, Any]:
        devices = []
        for device_id, device in self.bench.devices.items():
            entry: dict[str, Any] = {
                "id": device_id,
                "driver": device.driver,
                "type": getattr(device.device_type, "value", None),
            }
            if isinstance(device, PsuDevice):
                profile = self.profiles.get(device.profile)
                entry.update(
                    profile=device.profile,
                    profile_verified=bool(profile and profile.verified),
                    channels=list(device.channels),
                    native_protection=device.native_protection.mode,
                )
            relays = getattr(device, "relays", None)
            if relays:
                entry["relays"] = {r: {"label": s.label, "safe": s.safe} for r, s in relays.items()}
            points = getattr(device, "points", None)
            if points:
                entry["points"] = {p: {"label": s.label} for p, s in points.items()}
            entry["disabled"] = self.executor.disabled_devices().get(device_id)
            devices.append(entry)
        return {
            "bench": {
                "name": self.bench.name,
                "description": self.bench.description,
                "dut": dict(self.bench.dut),
            },
            "mode": self.mode,
            "safety_state": self.safety.state.value,
            "devices": devices,
            "interlocks": [
                {"id": i.id, "description": i.description} for i in self.policy.interlocks
            ],
            "safe_state": {"steps": [s.op for s in self.bench.safe_state.steps]},
            "session": {"lease_ttl_s": self.policy.session.lease_ttl.seconds},
        }

    # ------------------------------------------------------------------ admin-only internals
    def reload_policy(self, admin: str) -> dict[str, Any]:
        """Validate policy.yaml again and swap it in atomically (CFG-8). Audited first
        (`policy_change` with the old and new hash). An invalid policy is rejected and the
        running one is kept. Raises ServiceError or AuditUnavailable."""
        validation = validate_files(self.bench_path, self.policy_path)
        if not validation.ok or validation.policy is None or validation.bench is None:
            problems = "; ".join(i.format() for i in validation.errors[:5])
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"The new policy is invalid, so the running policy is kept: {problems}",
                hint="Run benchwarden validate for details.",
            )
        if validation.bench.hash != self.bench_hash:
            raise ServiceError(
                ReasonCode.NOT_ALLOWED,
                "bench.yaml has changed since the server started, so the policy is not reloaded.",
                hint="Restart the server to apply bench changes.",
            )
        old, new = self.policy_hash, validation.policy.hash
        if new == old:
            return {"changed": False, "policy_hash": old}
        compiled = CompiledPolicy.compile(validation.policy.model, self.bench, new)
        self.audit.append(
            AuditKind.POLICY_CHANGE,
            principal=admin,
            sync=True,
            policy_hash=new,
            details={"old_hash": old, "new_hash": new},
        )
        self.policy, self.compiled, self.policy_hash = validation.policy.model, compiled, new
        self.policy_doc = validation.policy
        # Native protection follows the policy maxima: re-program it now, not only on the next
        # energizing command or monitor tick (the monitor may be disabled; ADR-0022).
        try:
            self.executor.reverify_due()
        except AuditUnavailable as exc:
            self.safety.trigger(Trigger.AUDIT_UNAVAILABLE, f"audit write failed: {exc.message}")
        return {"changed": True, "old_hash": old, "policy_hash": new}

    def select_sim_variant(self, who: str, variant: str, *, busy: str | None = None) -> bool:
        """Make every simulated SN-B board (sim.sensor_node) behave as `variant`: the board
        validator calls it for a revision's simulator.json. Returns whether anything changed:
        False on real hardware, without a simulated sensor node, or when the boards already are
        that variant.

        A change is refused while any run is not final (validating, pending approval, queued
        or running), or when the caller gives a `busy` reason (another board job). It is
        audited (`admin` / `sim_variant`, synced) before the swap. A no-op is neither refused
        nor audited. Not checked: an interactive session that holds the control lock without a
        run; its next reading follows the new variant.

        Only the swap holds the world lock. The run check is repeated under it: a run's
        simulated readings also take the world lock, so a run that starts after the re-check
        reads the new variant from its first step. A run that slipped in between the two checks
        refuses the swap and is audited as `sim_variant_aborted`. Raises ServiceError or
        AuditUnavailable."""
        if variant not in SENSOR_NODE_VARIANTS:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"{variant!r} is not a simulated sensor node variant "
                f"({', '.join(SENSOR_NODE_VARIANTS)}).",
            )
        world = self.world
        if world is None:
            return False
        boards = sorted(d for d, b in world.boards.items() if b.variant != variant)
        if not boards:
            return False
        self._refuse_if_busy(variant, busy or self._active_run())
        old = ", ".join(sorted({world.boards[d].variant for d in boards}))
        details = {"devices": boards, "old": old, "new": variant}
        self.audit.append(
            AuditKind.ADMIN, event="sim_variant", principal=who, sync=True, details=details
        )
        with world.lock:
            late = self._active_run()
            if late is None:
                for device_id in boards:
                    world.boards[device_id].set_variant(variant)
        if late is not None:
            self.audit.append(
                AuditKind.ADMIN,
                event="sim_variant_aborted",
                principal=who,
                sync=True,
                details={**details, "reason": late},
            )
            self._refuse_if_busy(variant, late)
        log.info("simulated sensor node %s: variant %s", ", ".join(boards), variant)
        return True

    @staticmethod
    def _refuse_if_busy(variant: str, reason: str | None) -> None:
        if reason is not None:
            raise ServiceError(
                ReasonCode.NOT_ALLOWED,
                f"The simulated board can't change to {variant} now: {reason}.",
                hint="Validate again when it has finished.",
            )

    def _active_run(self) -> str | None:
        """Why the bench is busy with a run (any status that is not final), else None."""
        row = self.store.newest_run_not_in(sorted(s.value for s in FINAL_RUN_STATES))
        return f"run {row.id} is {row.status.replace('_', ' ')}" if row is not None else None

    def _set_mode(self, mode: str | None) -> None:
        """Persist first, then apply: a mode that can't be saved is not used (ADR-0017)."""
        if mode is None:
            self.store.delete_runtime("mode")
        else:
            self.store.set_runtime("mode", mode)
        self._mode = mode

    # ------------------------------------------------------------------ shutdown (§8.8)
    def shutdown(self, reason: str = "shutdown") -> SafeStateOutcome | None:
        """Stop accepting commands, abort runs, safe-state, flush the audit, close everything.
        Idempotent; returns the safe-state outcome of the first call."""
        if self._closed:
            return None
        self._closed = True
        # The safe state comes first (ADR-0024): nothing the run does (a flash, a teardown) may
        # delay it past a service manager's stop timeout (systemd TimeoutStopSec=30).
        self.executor.close()  # no new commands, from agents or from the run
        self.runs.request_shutdown()  # the run kills its action and skips its teardown
        for hook in list(self._abort_hooks):
            try:
                hook(reason)
            except Exception:
                log.exception("run abort hook failed")
        outcome = self.safety.trigger(Trigger.SHUTDOWN, reason).wait(SAFE_STATE_WAIT_S)
        self.runs.stop(reason)  # the run records its final status (a run_end pass follows)
        self.watchdog.stop()
        self.monitor.stop()
        try:
            self.audit.append(AuditKind.SYSTEM, event="stop", sync=True, details={"reason": reason})
        except AuditUnavailable as exc:
            log.error("stop record not written: %s", exc.message)
        for worker in self._workers.values():
            worker.shutdown(timeout=2.0)
        if self.world is not None:
            self.world.close()
        if not self.safety.close(2.0):
            log.error("safe-state audit records were still pending at shutdown")
        with contextlib.suppress(AuditUnavailable):
            self.audit.close()
        self.store.close()
        self.notifier.flush(2.0)
        self.notifier.close()
        return outcome
