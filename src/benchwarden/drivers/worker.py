"""DeviceWorker: one thread per device, priority queue, per-job timeouts, tickets (DRV-2, INV-1).

- Every job runs on the worker's own thread, one at a time, ordered by (priority, submission
  order). Safe-state jobs have priority 0 and run before any queued normal job (priority 1); they
  cannot interrupt a job that is already running.
- **Tickets (INV-1 runtime guard, ADR-0016).** `submit()` needs a `Ticket` minted by the worker's
  own `TicketIssuer`. Each ticket is single-use and bound to one device. The composition root hands
  the issuer only to the executor, the safety runtime and the monitor, so nothing else can make the
  worker touch a device. A hand-built `Ticket` is rejected because its nonce was never issued.
- **Timeouts.** A supervisor thread fails a job's future with DRIVER_TIMEOUT once its deadline
  passes. A Python thread can't be killed, so the worker is then *stuck*: every queued and new job
  fails at once with DEVICE_FAULT (safe-state never waits on a stuck device). When the hung call
  finally returns, its result is discarded, the worker accepts jobs again and `needs_reverify` is
  set: the device state is unknown until it is read back and re-verified.
- **Epoch fence (ADR-0017).** The issuer keeps a safety epoch; a safe-state pass calls `fence()`
  first. A NORMAL job whose ticket carries an older epoch is dropped (CANCELLED) when it is
  dequeued, so a command decided before safe-state began can never run after it. The executor
  stamps the epoch it read together with the safety state. Safe-state tickets ignore the epoch.
- Exceptions other than `ExecutionError` from a job become INTERNAL_ERROR (and are logged).
"""

from __future__ import annotations

import itertools
import logging
import queue
import secrets
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Generic, TypeVar

from benchwarden.clock import Clock, SystemClock
from benchwarden.errors import ExecCode, ExecutionError

log = logging.getLogger(__name__)

D = TypeVar("D")
T = TypeVar("T")

_SUPERVISOR_PERIOD_S = 0.02


class TicketKind(IntEnum):
    """The job's priority class; lower runs first."""

    SAFE_STATE = 0
    NORMAL = 1


@dataclass(frozen=True, slots=True)
class Ticket:
    """Permission to run one job on one device. Only a TicketIssuer makes valid ones."""

    device: str
    kind: TicketKind
    purpose: str  # the op or check, e.g. "psu.output" or "identity"
    request_hash: str | None = None
    nonce: str = field(default="", repr=False)
    epoch: int = 0


class TicketRejected(ExecutionError):
    """A job came without a valid ticket (forged, reused or for another device)."""

    def __init__(self, message: str) -> None:
        super().__init__(ExecCode.INTERNAL_ERROR, message)


class TicketIssuer:
    """Mints single-use tickets. Thread-safe. Give it only to executor, safety and monitor."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._issued: dict[str, Ticket] = {}
        self._epoch = 0

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    def fence(self) -> int:
        """Start a new safety epoch: queued NORMAL jobs of older epochs will not run."""
        with self._lock:
            self._epoch += 1
            return self._epoch

    def issue(
        self,
        device: str,
        kind: TicketKind,
        purpose: str,
        request_hash: str | None = None,
        *,
        epoch: int | None = None,
    ) -> Ticket:
        """Mint a ticket. `epoch` defaults to the current one (the executor passes a snapshot)."""
        with self._lock:
            stamp = self._epoch if epoch is None else epoch
        ticket = Ticket(device, kind, purpose, request_hash, secrets.token_hex(16), stamp)
        with self._lock:
            self._issued[ticket.nonce] = ticket
        return ticket

    def redeem(self, ticket: Ticket, device: str) -> None:
        """Consume a ticket for `device`. Raises TicketRejected if it isn't a valid, unused one."""
        with self._lock:
            issued = self._issued.get(ticket.nonce)
            if issued is None or issued != ticket:
                raise TicketRejected(
                    f"{device}: the job has no valid ticket; only the executor, the safety runtime "
                    "and the monitor may use devices."
                )
            if ticket.device != device:
                raise TicketRejected(f"{device}: the ticket was issued for {ticket.device}.")
            del self._issued[ticket.nonce]

    def outstanding(self) -> int:
        with self._lock:
            return len(self._issued)


@dataclass(eq=False)
class _Job(Generic[D]):
    fn: Callable[[D], Any]
    future: Future[Any]
    timeout: float
    ticket: Ticket
    deadline: float = 0.0


_STOP = object()


class DeviceWorker(Generic[D]):
    """Runs driver calls for one device on one thread. Start with `start()`."""

    def __init__(
        self,
        device_id: str,
        driver: D,
        issuer: TicketIssuer,
        *,
        clock: Clock | None = None,
    ) -> None:
        self.device_id = device_id
        self._driver = driver
        self._issuer = issuer
        self._clock: Clock = clock or SystemClock()
        self._queue: queue.PriorityQueue[tuple[int, int, Any]] = queue.PriorityQueue()
        self._seq = itertools.count()
        self._lock = threading.Lock()
        self._current: _Job[D] | None = None
        self._stuck = False
        self._needs_reverify = False
        self._closing = False
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"device-{device_id}", daemon=True)
        self._supervisor = threading.Thread(
            target=self._supervise, name=f"device-{device_id}-supervisor", daemon=True
        )

    # ------------------------------------------------------------------ public API
    def start(self) -> None:
        self._thread.start()
        self._supervisor.start()

    @property
    def driver_type(self) -> type:
        return type(self._driver)

    @property
    def stuck(self) -> bool:
        with self._lock:
            return self._stuck

    @property
    def needs_reverify(self) -> bool:
        """Set after a timed-out call returned: the device state must be read back."""
        with self._lock:
            return self._needs_reverify

    def clear_reverify(self) -> None:
        with self._lock:
            self._needs_reverify = False

    def submit(self, ticket: Ticket, fn: Callable[[D], T], *, timeout: float) -> Future[T]:
        """Queue `fn(driver)` and return its future. Side effect: consumes the ticket.

        Raises TicketRejected for a missing/forged/reused ticket. The future fails with
        DEVICE_FAULT if the worker is stuck, CANCELLED if it is shutting down, DRIVER_TIMEOUT if
        the call overruns `timeout` seconds.
        """
        self._issuer.redeem(ticket, self.device_id)
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        future: Future[T] = Future()
        job: _Job[D] = _Job(fn, future, timeout, ticket)
        with self._lock:
            if self._closing:
                future.set_exception(
                    ExecutionError(ExecCode.CANCELLED, f"{self.device_id}: the worker is stopping.")
                )
                return future
            if self._stuck:
                future.set_exception(self._stuck_error())
                return future
            self._queue.put((int(ticket.kind), next(self._seq), job))
        return future

    def call(self, ticket: Ticket, fn: Callable[[D], T], *, timeout: float) -> T:
        """Submit and wait for the result (raises the job's ExecutionError)."""
        return self.submit(ticket, fn, timeout=timeout).result()

    def shutdown(self, timeout: float = 2.0) -> bool:
        """Cancel pending jobs, close the driver on the worker thread and stop. Idempotent.

        Returns False if the worker thread did not stop in time (it is stuck in a driver call).
        """
        with self._lock:
            if self._closing:
                return not self._thread.is_alive()
            self._closing = True
            self._drain(ExecutionError(ExecCode.CANCELLED, f"{self.device_id}: worker stopped."))
            self._queue.put((-1, next(self._seq), _STOP))
        self._stopped.set()
        if self._thread.ident is None:  # never started
            self._close_driver()
            return True
        self._thread.join(timeout)
        self._supervisor.join(timeout)
        alive = self._thread.is_alive()
        if alive:
            log.error("device %s: worker did not stop within %.1f s", self.device_id, timeout)
        return not alive

    # ------------------------------------------------------------------ internals
    def _stuck_error(self) -> ExecutionError:
        return ExecutionError(
            ExecCode.DEVICE_FAULT,
            f"{self.device_id}: a previous call timed out and has not returned; "
            "the device is not usable until it does.",
        )

    def _drain(self, error: ExecutionError) -> None:
        """Fail every queued job (lock held)."""
        while True:
            try:
                _, _, job = self._queue.get_nowait()
            except queue.Empty:
                return
            if isinstance(job, _Job) and not job.future.done():
                job.future.set_exception(error)

    def _close_driver(self) -> None:
        close = getattr(self._driver, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                log.exception("device %s: closing the driver failed", self.device_id)

    def _run(self) -> None:
        while True:
            _, _, item = self._queue.get()
            if item is _STOP:
                self._close_driver()
                return
            job: _Job[D] = item
            if not job.future.set_running_or_notify_cancel():
                continue  # cancelled by the caller (or failed by a drain) before it started
            if job.ticket.kind is TicketKind.NORMAL and job.ticket.epoch < self._issuer.epoch:
                job.future.set_exception(
                    ExecutionError(
                        ExecCode.CANCELLED,
                        f"{self.device_id}: {job.ticket.purpose} was superseded by safe-state.",
                    )
                )
                continue
            with self._lock:
                job.deadline = self._clock.monotonic() + job.timeout
                self._current = job
            try:
                result = job.fn(self._driver)
            except ExecutionError as exc:
                self._finish(job, exc=exc)
            except Exception as exc:
                log.exception("device %s: job %s raised", self.device_id, job.ticket.purpose)
                self._finish(
                    job,
                    exc=ExecutionError(
                        ExecCode.INTERNAL_ERROR,
                        f"{self.device_id}: {job.ticket.purpose} failed unexpectedly: {exc!r}",
                    ),
                )
            else:
                self._finish(job, result=result)

    def _finish(
        self, job: _Job[D], *, result: Any = None, exc: BaseException | None = None
    ) -> None:
        with self._lock:
            self._current = None
            if self._stuck:
                # The hung call returned after its timeout: discard its outcome.
                self._stuck = False
                self._needs_reverify = True
                log.warning("device %s: timed-out call returned; re-verify needed", self.device_id)
                return
        if exc is not None:
            job.future.set_exception(exc)
        else:
            job.future.set_result(result)

    def _supervise(self) -> None:
        while not self._stopped.wait(_SUPERVISOR_PERIOD_S):
            with self._lock:
                job = self._current
                if job is None or self._stuck or self._clock.monotonic() < job.deadline:
                    continue
                self._stuck = True
                if not job.future.done():
                    job.future.set_exception(
                        ExecutionError(
                            ExecCode.DRIVER_TIMEOUT,
                            f"{self.device_id}: {job.ticket.purpose} did not finish within "
                            f"{job.timeout:g} s.",
                        )
                    )
                self._drain(self._stuck_error())
                log.error(
                    "device %s: %s timed out; worker stuck", self.device_id, job.ticket.purpose
                )
