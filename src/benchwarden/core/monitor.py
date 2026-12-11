"""MeasurementMonitor: watches PSU readings while the bench is energized (EXE-7, ARCHITECTURE §8.7).

Every `monitor.interval` while the bench is (or may be) energized, the monitor reads each PSU
channel's voltage and current and, where the profile can, the protection trip flag. A violation
triggers safe-state with `monitor_violation` (always latching):
- a measured voltage above the policy maximum (or the rating) + `monitor.voltage_tolerance`
- an OVP/OCP trip flag
- a periodic native-protection re-verification that disabled a device (§8.6)

This catches a manual front-panel change, a failing instrument or wiring errors. A device that
was disabled is still watched while energized. A failed read marks the readings unknown, asks
for re-verification and counts toward the executor's fault threshold (3 consecutive failures, or
one DEVICE_FAULT, trigger `driver_fault`, EXE-6). The monitor is a plain thread (ADR-0017), the
third component allowed to use device workers (reads only, INV-1). Its readings update the
measured state but are not audited one by one; violations are (through the safe-state record).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from benchwarden.clock import Clock
from benchwarden.config.bench import Bench, PsuDevice
from benchwarden.config.loader import ProfileSet
from benchwarden.config.policy import MonitorConfig
from benchwarden.core.executor import Executor
from benchwarden.core.policy import CompiledPolicy
from benchwarden.core.safety import SafeStateController, StateCell, Trigger
from benchwarden.drivers.worker import DeviceWorker, TicketIssuer, TicketKind
from benchwarden.errors import AuditUnavailable, ExecutionError

log = logging.getLogger(__name__)

READ_TIMEOUT_S = 2.0


class MeasurementMonitor:
    """Periodic PSU checks while energized. `check_once()` is one round; `start()` a thread."""

    def __init__(
        self,
        *,
        bench: Bench,
        compiled: Callable[[], CompiledPolicy],
        config: Callable[[], MonitorConfig],
        profiles: ProfileSet,
        workers: dict[str, DeviceWorker[Any]],
        issuer: TicketIssuer,
        state: StateCell,
        safety: SafeStateController,
        executor: Executor,
        clock: Clock,
    ) -> None:
        self._bench = bench
        self._compiled = compiled
        self._config = config
        self._profiles = profiles
        self._workers = workers
        self._issuer = issuer
        self._state = state
        self._safety = safety
        self._executor = executor
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _voltage_limit(self, device: str, cfg: PsuDevice) -> float:
        rule = self._compiled().rules.get((device, "psu.set"))
        limit = (getattr(rule, "limits", {}) or {}).get("voltage")
        if limit is not None and limit.max is not None:
            return float(limit.max)
        profile = self._profiles.get(cfg.profile)
        return profile.ratings.voltage_max if profile is not None else 0.0

    def _read(
        self, device: str, channel: str
    ) -> tuple[float, float, bool | None] | ExecutionError | None:
        """The reading, the error of a failed read, or None for a device without a driver."""
        worker = self._workers.get(device)
        if worker is None:
            return None

        def job(d: Any) -> tuple[float, float, bool | None]:
            m = d.measure(channel, timeout=READ_TIMEOUT_S)
            tripped = (
                d.protection_tripped(channel, timeout=READ_TIMEOUT_S)
                if d.capabilities.trip_query
                else None
            )
            return m.voltage, m.current, tripped

        ticket = self._issuer.issue(device, TicketKind.NORMAL, "monitor")
        try:
            return worker.call(ticket, job, timeout=READ_TIMEOUT_S * 3)
        except ExecutionError as exc:
            log.warning("monitor: reading %s.%s failed: %s", device, channel, exc.message)
            return exc

    def check_once(self) -> list[str]:
        """One monitoring round. Returns the violations found (and triggers safe-state)."""
        config = self._config()
        if not config.enabled or not self._state.get().energized():
            return []
        violations: list[str] = []
        for device, cfg in self._bench.devices.items():
            if not isinstance(cfg, PsuDevice):
                continue
            limit = self._voltage_limit(device, cfg) + config.voltage_tolerance
            for channel in cfg.channels:
                reading = self._read(device, channel)
                if reading is None:
                    continue
                if isinstance(reading, ExecutionError):
                    keys = [f"{device}.{channel}.voltage_meas", f"{device}.{channel}.current_meas"]
                    self._executor.record_read_failure(device, reading, keys)
                    continue
                self._executor.record_read_success(device)
                voltage, current, tripped = reading
                self._record(
                    {
                        f"{device}.{channel}.voltage_meas": voltage,
                        f"{device}.{channel}.current_meas": current,
                    }
                )
                if voltage > limit:
                    violations.append(
                        f"{device}.{channel} measures {voltage:g} V, above {limit:g} V"
                    )
                if tripped:
                    violations.append(f"{device}.{channel} reports a protection trip")
        try:
            newly = self._executor.reverify_due()
        except AuditUnavailable as exc:
            self._safety.trigger(Trigger.AUDIT_UNAVAILABLE, f"audit write failed: {exc.message}")
            return violations
        violations += [f"{d}: protection re-verification failed" for d in newly]
        if violations:
            log.error("monitor violation: %s", "; ".join(violations))
            self._safety.trigger(Trigger.MONITOR_VIOLATION, "; ".join(violations))
        return violations

    def _record(self, measured: dict[str, float]) -> None:
        at = self._clock.now_utc()
        self._state.update(lambda s: s.with_measured(measured, at))

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="measurement-monitor", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self._config().interval.seconds):
            try:
                self.check_once()
            except Exception:
                log.exception("monitor round failed")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
