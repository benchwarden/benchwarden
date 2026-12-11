"""DeviceWorker: serial execution, safe-state preemption, timeouts, tickets (DRV-2, INV-1)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from dataclasses import replace

import pytest

from benchwarden.drivers.worker import (
    DeviceWorker,
    Ticket,
    TicketIssuer,
    TicketKind,
    TicketRejected,
)
from benchwarden.errors import ExecCode, ExecutionError


class FakeDriver:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.closed = False
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def do(self, name: str, seconds: float = 0.0) -> str:
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(seconds)
        with self.lock:
            self.active -= 1
            self.calls.append(name)
        return name

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def issuer() -> TicketIssuer:
    return TicketIssuer()


@pytest.fixture
def driver() -> FakeDriver:
    return FakeDriver()


@pytest.fixture
def worker(driver: FakeDriver, issuer: TicketIssuer) -> Iterator[DeviceWorker[FakeDriver]]:
    w = DeviceWorker("psu1", driver, issuer)
    w.start()
    yield w
    w.shutdown()


def normal(issuer: TicketIssuer, purpose: str = "psu.set") -> Ticket:
    return issuer.issue("psu1", TicketKind.NORMAL, purpose)


def safe(issuer: TicketIssuer) -> Ticket:
    return issuer.issue("psu1", TicketKind.SAFE_STATE, "psu.output")


def test_runs_a_job_and_returns_its_result(
    worker: DeviceWorker[FakeDriver], issuer: TicketIssuer
) -> None:
    assert worker.call(normal(issuer), lambda d: d.do("a"), timeout=1.0) == "a"
    assert worker.driver_type is FakeDriver


def test_jobs_run_one_at_a_time_in_order(
    worker: DeviceWorker[FakeDriver], driver: FakeDriver, issuer: TicketIssuer
) -> None:
    futures = [
        worker.submit(normal(issuer), lambda d, i=i: d.do(f"j{i}", 0.002), timeout=1.0)
        for i in range(20)
    ]
    assert [f.result() for f in futures] == [f"j{i}" for i in range(20)]
    assert driver.calls == [f"j{i}" for i in range(20)]
    assert driver.max_active == 1


@pytest.mark.slow
def test_safe_state_job_jumps_ahead_of_50_queued_jobs(
    worker: DeviceWorker[FakeDriver], driver: FakeDriver, issuer: TicketIssuer
) -> None:
    """T-INV8-preempt at worker level."""
    gate = threading.Event()
    started = threading.Event()

    def block(d: FakeDriver) -> str:
        started.set()
        gate.wait(1.0)
        return d.do("blocker")

    blocker = worker.submit(normal(issuer), block, timeout=2)
    assert started.wait(1.0)
    queued = [
        worker.submit(normal(issuer), lambda d, i=i: d.do(f"n{i}"), timeout=2.0) for i in range(50)
    ]
    urgent = worker.submit(safe(issuer), lambda d: d.do("SAFE"), timeout=2.0)
    gate.set()
    urgent.result(timeout=2)
    for f in queued:
        f.result(timeout=2)
    blocker.result(timeout=2)
    assert driver.calls[0] == "blocker"  # running jobs are not interrupted
    assert driver.calls[1] == "SAFE"
    assert driver.calls[2:] == [f"n{i}" for i in range(50)]


def test_execution_errors_pass_through(
    worker: DeviceWorker[FakeDriver], issuer: TicketIssuer
) -> None:
    def fail(d: FakeDriver) -> None:
        raise ExecutionError(ExecCode.DRIVER_IO_ERROR, "psu1: link down")

    with pytest.raises(ExecutionError) as err:
        worker.call(normal(issuer), fail, timeout=1.0)
    assert err.value.code is ExecCode.DRIVER_IO_ERROR
    assert worker.call(normal(issuer), lambda d: d.do("after"), timeout=1.0) == "after"


def test_other_exceptions_become_internal_error(
    worker: DeviceWorker[FakeDriver], issuer: TicketIssuer
) -> None:
    def bug(d: FakeDriver) -> None:
        raise ZeroDivisionError("oops")

    with pytest.raises(ExecutionError) as err:
        worker.call(normal(issuer, "psu.measure"), bug, timeout=1.0)
    assert err.value.code is ExecCode.INTERNAL_ERROR
    assert "psu.measure failed unexpectedly" in err.value.message


@pytest.mark.slow
def test_a_hung_job_is_bounded_by_its_timeout_and_the_worker_fails_fast(
    worker: DeviceWorker[FakeDriver], driver: FakeDriver, issuer: TicketIssuer
) -> None:
    release = threading.Event()
    started = threading.Event()

    def hang(d: FakeDriver) -> bool:
        started.set()
        return release.wait(2.0)

    hung = worker.submit(normal(issuer), hang, timeout=0.1)
    assert started.wait(1.0)  # otherwise the safe-state job below would rightly run first
    queued = worker.submit(safe(issuer), lambda d: d.do("queued"), timeout=1.0)
    start = time.monotonic()
    with pytest.raises(ExecutionError) as err:
        hung.result(timeout=1.0)
    assert err.value.code is ExecCode.DRIVER_TIMEOUT
    assert time.monotonic() - start < 0.5
    with pytest.raises(ExecutionError) as err:
        queued.result(timeout=1.0)
    assert err.value.code is ExecCode.DEVICE_FAULT
    assert worker.stuck
    fresh = worker.submit(safe(issuer), lambda d: d.do("new"), timeout=1.0)
    with pytest.raises(ExecutionError) as err:
        fresh.result(timeout=0.1)
    assert err.value.code is ExecCode.DEVICE_FAULT
    assert "has not returned" in err.value.message
    # The hung call returns: the worker recovers but the device must be re-verified.
    release.set()
    deadline = time.monotonic() + 1.0
    while worker.stuck and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not worker.stuck
    assert worker.needs_reverify
    assert worker.call(normal(issuer), lambda d: d.do("ok"), timeout=1.0) == "ok"
    worker.clear_reverify()
    assert not worker.needs_reverify
    assert "queued" not in driver.calls and "new" not in driver.calls


def test_cancelled_future_is_skipped(
    worker: DeviceWorker[FakeDriver], driver: FakeDriver, issuer: TicketIssuer
) -> None:
    gate = threading.Event()
    first = worker.submit(normal(issuer), lambda d: gate.wait(1.0), timeout=2.0)
    second = worker.submit(normal(issuer), lambda d: d.do("skipped"), timeout=2.0)
    assert second.cancel()
    gate.set()
    first.result(timeout=2)
    worker.call(normal(issuer), lambda d: d.do("next"), timeout=1.0)
    assert driver.calls == ["next"]


def test_invalid_timeout(worker: DeviceWorker[FakeDriver], issuer: TicketIssuer) -> None:
    with pytest.raises(ValueError, match="positive"):
        worker.submit(normal(issuer), lambda d: None, timeout=0)


# ---------------------------------------------------------------- tickets (T-INV1-ticket)
def test_job_without_a_minted_ticket_is_rejected(
    worker: DeviceWorker[FakeDriver], driver: FakeDriver
) -> None:
    forged = Ticket("psu1", TicketKind.SAFE_STATE, "psu.output", nonce="0" * 32)
    with pytest.raises(TicketRejected, match="no valid ticket") as err:
        worker.submit(forged, lambda d: d.do("forged"), timeout=1.0)
    assert err.value.code is ExecCode.INTERNAL_ERROR
    assert driver.calls == []


def test_ticket_from_another_issuer_is_rejected(worker: DeviceWorker[FakeDriver]) -> None:
    other = TicketIssuer().issue("psu1", TicketKind.NORMAL, "psu.set")
    with pytest.raises(TicketRejected):
        worker.submit(other, lambda d: None, timeout=1.0)


def test_ticket_is_single_use(worker: DeviceWorker[FakeDriver], issuer: TicketIssuer) -> None:
    ticket = normal(issuer)
    worker.call(ticket, lambda d: d.do("once"), timeout=1.0)
    with pytest.raises(TicketRejected):
        worker.submit(ticket, lambda d: d.do("twice"), timeout=1.0)
    assert issuer.outstanding() == 0


def test_altered_ticket_is_rejected(worker: DeviceWorker[FakeDriver], issuer: TicketIssuer) -> None:
    ticket = normal(issuer)
    with pytest.raises(TicketRejected):
        worker.submit(replace(ticket, kind=TicketKind.SAFE_STATE), lambda d: None, timeout=1.0)


def test_ticket_for_another_device_is_rejected(
    worker: DeviceWorker[FakeDriver], issuer: TicketIssuer
) -> None:
    ticket = issuer.issue("relays", TicketKind.NORMAL, "relay.set")
    with pytest.raises(TicketRejected, match="issued for relays"):
        worker.submit(ticket, lambda d: None, timeout=1.0)
    with pytest.raises(TicketRejected):  # consumed by the failed attempt
        worker.submit(ticket, lambda d: None, timeout=1.0)


# ---------------------------------------------------------------- shutdown
def test_shutdown_cancels_pending_jobs_and_closes_the_driver(
    driver: FakeDriver, issuer: TicketIssuer
) -> None:
    w: DeviceWorker[FakeDriver] = DeviceWorker("psu1", driver, issuer)
    w.start()
    gate = threading.Event()
    started = threading.Event()

    def block(d: FakeDriver) -> str:
        started.set()
        gate.wait(1.0)
        return "done"

    running = w.submit(normal(issuer), block, timeout=2.0)
    assert started.wait(1.0)
    pending = w.submit(normal(issuer), lambda d: d.do("never"), timeout=2.0)
    threading.Timer(0.05, gate.set).start()
    assert w.shutdown(timeout=2.0)
    assert running.result() == "done"
    with pytest.raises(ExecutionError) as err:
        pending.result()
    assert err.value.code is ExecCode.CANCELLED
    assert driver.closed
    late = w.submit(normal(issuer), lambda d: None, timeout=1.0)
    with pytest.raises(ExecutionError) as err:
        late.result()
    assert err.value.code is ExecCode.CANCELLED
    assert w.shutdown()  # idempotent


def test_shutdown_of_a_worker_that_never_started(driver: FakeDriver, issuer: TicketIssuer) -> None:
    w: DeviceWorker[FakeDriver] = DeviceWorker("psu1", driver, issuer)
    assert w.shutdown()
    assert driver.closed


def test_driver_close_errors_are_logged_not_raised(issuer: TicketIssuer) -> None:
    class Bad(FakeDriver):
        def close(self) -> None:
            raise RuntimeError("close failed")

    w: DeviceWorker[Bad] = DeviceWorker("psu1", Bad(), issuer)
    w.start()
    assert w.shutdown()


def test_driver_without_close(issuer: TicketIssuer) -> None:
    w: DeviceWorker[object] = DeviceWorker("x", object(), issuer)
    w.start()
    assert w.shutdown()


@pytest.mark.slow
def test_shutdown_reports_a_worker_stuck_in_a_call(issuer: TicketIssuer) -> None:
    release = threading.Event()
    w: DeviceWorker[FakeDriver] = DeviceWorker("psu1", FakeDriver(), issuer)
    w.start()
    started = threading.Event()

    def hang(d: FakeDriver) -> bool:
        started.set()
        return release.wait(2.0)

    w.submit(normal(issuer), hang, timeout=5.0)
    assert started.wait(1.0)
    assert not w.shutdown(timeout=0.05)
    assert not w.shutdown()
    release.set()


# ---------------------------------------------------------------- epoch fence (ADR-0017)
def test_issuer_epoch_and_fence(issuer: TicketIssuer) -> None:
    assert issuer.epoch == 0
    assert issuer.fence() == 1
    assert issuer.epoch == 1
    assert issuer.issue("psu1", TicketKind.NORMAL, "x").epoch == 1
    assert issuer.issue("psu1", TicketKind.NORMAL, "x", epoch=0).epoch == 0


def test_normal_job_decided_before_a_fence_never_runs(
    worker: DeviceWorker[FakeDriver], driver: FakeDriver, issuer: TicketIssuer
) -> None:
    gate = threading.Event()
    started = threading.Event()

    def block(d: FakeDriver) -> str:
        started.set()
        gate.wait(1.0)
        return d.do("running")

    running = worker.submit(normal(issuer), block, timeout=2.0)
    assert started.wait(1.0)
    stale = worker.submit(normal(issuer), lambda d: d.do("stale"), timeout=2.0)
    issuer.fence()  # a safe-state pass begins
    urgent = worker.submit(safe(issuer), lambda d: d.do("SAFE"), timeout=2.0)
    fresh = worker.submit(normal(issuer), lambda d: d.do("fresh"), timeout=2.0)
    gate.set()
    assert running.result(timeout=2) == "running"  # in flight: not interrupted
    assert urgent.result(timeout=2) == "SAFE"
    with pytest.raises(ExecutionError) as err:
        stale.result(timeout=2)
    assert err.value.code is ExecCode.CANCELLED
    assert "safe-state" in err.value.message
    assert fresh.result(timeout=2) == "fresh"
    assert driver.calls == ["running", "SAFE", "fresh"]


def test_snapshot_epoch_is_honoured(
    worker: DeviceWorker[FakeDriver], driver: FakeDriver, issuer: TicketIssuer
) -> None:
    epoch = issuer.epoch  # the executor snapshots the epoch with the safety state
    issuer.fence()
    ticket = issuer.issue("psu1", TicketKind.NORMAL, "psu.set", epoch=epoch)
    with pytest.raises(ExecutionError) as err:
        worker.call(ticket, lambda d: d.do("late"), timeout=1.0)
    assert err.value.code is ExecCode.CANCELLED
    assert driver.calls == []


def test_safe_state_tickets_ignore_the_epoch(
    worker: DeviceWorker[FakeDriver], issuer: TicketIssuer
) -> None:
    ticket = issuer.issue("psu1", TicketKind.SAFE_STATE, "psu.output", epoch=0)
    issuer.fence()
    assert worker.call(ticket, lambda d: d.do("safe"), timeout=1.0) == "safe"
