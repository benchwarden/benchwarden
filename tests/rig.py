"""A simulated bench wired like the server (but with explicit parts) for core tests.

`Rig` builds the reference sim bench: SimWorld (FakeClock), drivers, one started DeviceWorker per
device, a TicketIssuer, the store, the audit writer, a StateCell and the SafeStateController.
Tests reach the physical truth through `rig.world`.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from benchwarden.clock import FakeClock
from benchwarden.config.bench import Bench
from benchwarden.config.loader import load_profiles
from benchwarden.config.policy import Policy
from benchwarden.core.audit import AuditWriter, audit_files
from benchwarden.core.safety import SafeStateController, StateCell, latch_file_path
from benchwarden.core.state import BenchLayout, BenchState
from benchwarden.core.store import Store, state_db_path
from benchwarden.drivers.registry import DriverContext, build_drivers
from benchwarden.drivers.sim.world import SimWorld
from benchwarden.drivers.worker import DeviceWorker, TicketIssuer
from tests.sim_project import SIM, sim_bench, sim_policy

T0 = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)


class Rig:
    def __init__(
        self,
        tmp_path: Path,
        *,
        bench: Bench | None = None,
        policy: Policy | None = None,
        clock: Any = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.bench = bench or sim_bench()
        self.policy = policy or sim_policy()
        self.clock = clock or FakeClock(T0, mono=100.0)
        self.data_dir = tmp_path / ".benchwarden"
        self.profiles = load_profiles(SIM)
        self.world = SimWorld.from_bench(
            self.bench,
            self.profiles,
            self.clock,
            self.data_dir,
            can_channels={"can0": f"bw-rig-{uuid.uuid4().hex[:8]}"},
        )
        self.built = build_drivers(
            DriverContext(self.bench, self.profiles, SIM, self.data_dir, self.world, self.clock)
        )
        self.issuer = TicketIssuer()
        self.workers: dict[str, DeviceWorker[Any]] = {}
        for device_id, driver in self.built.drivers.items():
            worker: DeviceWorker[Any] = DeviceWorker(device_id, driver, self.issuer)
            worker.start()
            self.workers[device_id] = worker
        self.store = Store.open(state_db_path(self.data_dir))
        self.audit = AuditWriter.open(
            self.data_dir / "audit", self.clock, bench_name=self.bench.name, version="test"
        )
        self.layout = BenchLayout.from_bench(self.bench)
        self.state = StateCell(BenchState.initial(self.layout))
        self.slept: list[float] = []
        self.safety = SafeStateController(
            bench=self.bench,
            layout=self.layout,
            workers=self.workers,
            issuer=self.issuer,
            state=self.state,
            store=self.store,
            audit=self.audit,
            clock=self.clock,
            latch_on=lambda: self.policy.session.latch_on,
            latch_file=latch_file_path(self.data_dir),
            sleep=sleep or self.slept.append,
        )

    # ------------------------------------------------------------------ helpers
    def records(self, kind: str | None = None) -> list[dict[str, Any]]:
        with contextlib.suppress(Exception):  # a test may have broken the writer on purpose
            self.audit.flush()
        out: list[dict[str, Any]] = []
        for _, path in audit_files(self.data_dir / "audit"):
            out += [json.loads(x) for x in path.read_bytes().split(b"\n") if x]
        return [r for r in out if kind is None or r["kind"] == kind]

    def energize(self) -> None:
        """Put the sim bench physically into an energized state (bypassing BenchWarden)."""
        with self.world.lock:
            ch = self.world.psu_channel("psu1", "ch1")
            ch.voltage, ch.current_limit, ch.output = 12.0, 2.0, True
            self.world.relays["relays"]["K1"] = "closed"
            self.world.relays["relays"]["K2"] = "closed"

    def physically_safe(self) -> bool:
        truth = self.world.psu_truth("psu1", "ch1")
        relays = self.world.relays["relays"]
        safe = self.layout.relay_safe["relays"]
        return not truth.output and all(relays[r] == safe[r] for r in safe)

    def close(self) -> None:
        self.safety.close(2.0)
        for worker in self.workers.values():
            worker.shutdown(timeout=1.0)
        self.world.close()
        with contextlib.suppress(Exception):
            self.audit.close()
        self.store.close()


class ExecRig(Rig):
    """A Rig plus control lock, approvals and the Executor (policy = sim policy by default)."""

    def __init__(self, tmp_path: Path, **kwargs: Any) -> None:
        from datetime import timedelta

        from benchwarden.config.canonical import document_hash
        from benchwarden.core.approvals import ApprovalService
        from benchwarden.core.executor import Executor
        from benchwarden.core.policy import CompiledPolicy
        from benchwarden.core.sessions import ControlLock
        from benchwarden.ids import IdFactory

        disabled = kwargs.pop("disabled", None)
        super().__init__(tmp_path, **kwargs)
        self.compiled = CompiledPolicy.compile(self.policy, self.bench, document_hash(self.policy))
        self.lock = ControlLock()
        self.approvals = ApprovalService(
            self.store,
            self.audit,
            self.clock,
            IdFactory(),
            lambda: timedelta(seconds=self.policy.approvals.command_ttl.seconds),
        )
        self.mode: Any = None
        self.ended: set[str] = set()  # session ids that have ended (for session_lock)
        self.executor = Executor(
            bench=self.bench,
            compiled=lambda: self.compiled,
            profiles=self.profiles,
            workers=self.workers,
            issuer=self.issuer,
            safety=self.safety,
            state=self.state,
            audit=self.audit,
            approvals=self.approvals,
            lock=self.lock,
            session_lock=lambda sid: (
                None if sid in self.ended else self.lock.acquire(f"session:{sid}")
            ),
            clock=self.clock,
            mode=lambda: self.mode,
            disabled=disabled,
        )

    def principal(self, name: str = "stdio-agent") -> Any:
        from benchwarden.core.policy import Principal

        entry = self.policy.principals[name]
        return Principal(name, entry.kind, entry.role)

    def ctx(self, name: str = "stdio-agent", session: str | None = None, **kw: Any) -> Any:
        from benchwarden.core.executor import SubmitContext

        sid = session if session is not None else f"ses_{abs(hash(name)) % 16**8:08x}"
        return SubmitContext(self.principal(name), session_id=sid, **kw)

    def submit(
        self,
        op: str,
        device: str | None,
        params: dict[str, Any],
        *,
        who: str = "stdio-agent",
        approval_id: str | None = None,
        **kw: Any,
    ) -> Any:
        from benchwarden.core.commands import Command

        command = Command(op, device, params, approval_id=approval_id)
        return self.executor.submit(command, self.ctx(who, **kw))

    # the demo's power-up sequence
    def power_up(self, voltage: float = 12.0) -> None:
        assert self.submit("relay.set", "relays", {"relay": "K1", "state": "closed"}).ok
        assert self.submit(
            "psu.set", "psu1", {"channel": "ch1", "voltage": voltage, "current_limit": 2.0}
        ).ok
        assert self.submit("psu.output", "psu1", {"channel": "ch1", "enabled": True}).ok
