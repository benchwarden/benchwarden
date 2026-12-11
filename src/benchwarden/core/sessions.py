"""Sessions, leases, the control lock and the lease watchdog (ARCHITECTURE §8.3, ADR-0003, -0009).

- **One interactive session per principal** (`SessionManager`), created by the first tool call
  and renewed by every call and `session_heartbeat` (SES-2). A call in progress counts as
  activity (`begin_call`/`end_call`): its lease can't expire while the agent waits for the
  result (e.g. a 30 s `action_run`), and runs again from the end of the call (ADR-0018). Calls
  are bounded by their own timeouts; stdio EOF still expires the lease at once. Leases use the
  monotonic clock and TTL `session.lease_ttl`. They are not tied to MCP transport sessions
  (ADR-0003).
- **Lease audit is aggregated** (AUD-8): `created`, then at most one `renewed-batch` record per
  session per minute (with the renewal count), then `released` or `expired`.
- **ControlLock** (SES-6, INV-13): at most one holder, `session:<id>` or `run:<id>`. Acquire,
  release and transfer are compare-and-set; the executor acquires on the first actuation.
- **LeaseWatchdog** (SES-3, ADR-0009): a plain OS thread ticking every 100 ms on the monotonic
  clock, independent of the event loop, so a blocked loop can't stop it. Each tick expires due
  sessions (`handle_expiry` via the callback) and runs the registered checks (run deadlines,
  P7). A failing callback is logged and never stops the thread.

Lease expiry (SES-4, `handle_expiry`): if the session holds the lock and the bench is (or may
be) energized, safe-state is triggered first (`lease_expired_energized`), then the lock is
released; otherwise the lock (if held) is just released. A session not holding the lock is
only closed. Lease expiry never affects a run (runs have their own deadline).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from benchwarden.clock import Clock
from benchwarden.core.audit import AuditKind, AuditWriter
from benchwarden.core.store import SessionRow, Store
from benchwarden.errors import AuditUnavailable, StoreConflict, StoreError
from benchwarden.ids import IdFactory

log = logging.getLogger(__name__)

RENEWAL_AUDIT_S = 60.0
WATCHDOG_PERIOD_S = 0.1
SessionKind = Literal["stdio", "http"]


@dataclass
class Session:
    id: str
    principal: str
    kind: str
    expires_mono: float
    last_audit_mono: float
    renewals: int = 0  # renewals since the last lease record
    busy: int = 0  # tool calls in progress

    @property
    def holder(self) -> str:
        """The control-lock holder name of this session."""
        return f"session:{self.id}"


class ControlLock:
    """The exclusive actuation right. Thread-safe; at most one holder (INV-13)."""

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._holder: str | None = None

    @property
    def holder(self) -> str | None:
        with self._mutex:
            return self._holder

    def acquire(self, holder: str) -> bool:
        """Take the lock if it is free. True if `holder` holds it now (also if it already did)."""
        with self._mutex:
            if self._holder is None:
                self._holder = holder
            return self._holder == holder

    def release(self, holder: str) -> bool:
        """Release the lock if `holder` has it. False otherwise."""
        with self._mutex:
            if self._holder != holder:
                return False
            self._holder = None
            return True

    def transfer(self, from_holder: str, to_holder: str) -> bool:
        """Hand the lock over (session -> run at run_start). False if `from_holder` lacks it."""
        with self._mutex:
            if self._holder != from_holder:
                return False
            self._holder = to_holder
            return True

    def force_release(self) -> str | None:
        """Admin force-release. Returns the previous holder (None if the lock was free)."""
        with self._mutex:
            previous, self._holder = self._holder, None
            return previous


class SessionManager:
    """Interactive sessions keyed by principal. Thread-safe.

    The mutex guards only the in-memory table and is never held during audit or store I/O, so
    the lease watchdog can always find expired leases at once (SES-3). Taking the control lock
    for a session (`acquire_lock`) and releasing a session happen under the same mutex: a
    session that has ended can never take the lock (INV-13).
    """

    def __init__(
        self,
        store: Store,
        audit: AuditWriter,
        clock: Clock,
        ids: IdFactory,
        lease_ttl: Callable[[], float],
        lock: ControlLock,
        *,
        on_audit_failure: Callable[[AuditUnavailable], None] | None = None,
    ) -> None:
        self._store = store
        self._audit = audit
        self._clock = clock
        self._ids = ids
        self._ttl = lease_ttl
        self._lock = lock
        self._on_audit_failure = on_audit_failure
        self._mutex = threading.Lock()  # the table only; never held across I/O
        self._create_lock = threading.Lock()  # one creation at a time (I/O, not the table)
        self._sessions: dict[str, Session] = {}

    # ------------------------------------------------------------------ helpers
    def _record(self, event: str, session: Session, **details: object) -> None:
        self._audit.append(
            AuditKind.LEASE,
            event=event,
            principal=session.principal,
            session_id=session.id,
            details={**details, "lease_ttl_s": self._ttl()},
        )

    def _take_renewals(self, session: Session) -> int:
        """Reset the renewal count for a lease record (mutex held)."""
        renewals, session.renewals = session.renewals, 0
        if renewals:
            session.last_audit_mono = self._clock.monotonic()
        return renewals

    def _end(self, session: Session, reason: str) -> None:
        """Close a session in the store; store errors are logged (the session is gone anyway)."""
        try:
            self._store.end_session(session.id, self._clock.now_utc(), reason)
        except StoreError:
            log.exception("session %s: could not record its end", session.id)

    def _report(self, exc: AuditUnavailable) -> None:
        log.error("lease audit failed: %s", exc.message)
        if self._on_audit_failure is not None:
            self._on_audit_failure(exc)

    # ------------------------------------------------------------------ public API
    def touch(self, principal: str, kind: SessionKind = "stdio") -> Session:
        """Create or renew the principal's session (every tool call). Raises AuditUnavailable."""
        session = self._renew(principal)
        if session is not None:
            return session
        with self._create_lock:
            session = self._renew(principal)  # created by a concurrent call meanwhile?
            if session is not None:
                return session
            return self._create(principal, kind, self._clock.monotonic())

    def _renew(self, principal: str) -> Session | None:
        now = self._clock.monotonic()
        with self._mutex:
            session = self._sessions.get(principal)
            if session is None:
                return None
            session.expires_mono = now + self._ttl()
            session.renewals += 1
            renewals = (
                self._take_renewals(session)
                if now - session.last_audit_mono >= RENEWAL_AUDIT_S
                else 0
            )
        if renewals:
            self._record("renewed-batch", session, renewals=renewals)
            self._store.touch_session(session.id, self._clock.now_utc())
        return session

    def begin_call(self, principal: str, kind: SessionKind = "stdio") -> Session:
        """`touch` plus: the session can't expire until `end_call`. Raises AuditUnavailable."""
        session = self.touch(principal, kind)
        with self._mutex:
            session.busy += 1
        return session

    def end_call(self, session: Session) -> None:
        """A call finished: its lease runs again from now."""
        with self._mutex:
            session.busy = max(0, session.busy - 1)
            session.expires_mono = max(session.expires_mono, self._clock.monotonic() + self._ttl())

    def _create(self, principal: str, kind: str, now: float) -> Session:
        at = self._clock.now_utc()
        while True:
            session = Session(self._ids.session(), principal, kind, now + self._ttl(), now)
            try:
                self._store.add_session(SessionRow(session.id, principal, kind, at, at))
                break
            except StoreConflict:  # pragma: no cover - a 32-bit id collision
                continue
        try:
            self._record("created", session, kind=kind)
        except AuditUnavailable:
            self._end(session, "audit_unavailable")
            raise
        with self._mutex:
            self._sessions[principal] = session
        return session

    def get(self, principal: str) -> Session | None:
        with self._mutex:
            return self._sessions.get(principal)

    def all(self) -> list[Session]:
        with self._mutex:
            return list(self._sessions.values())

    def remaining(self, principal: str) -> float | None:
        """Seconds left on the principal's lease, or None without a session."""
        with self._mutex:
            session = self._sessions.get(principal)
            return None if session is None else session.expires_mono - self._clock.monotonic()

    def acquire_lock(self, session_id: str) -> bool | None:
        """Take the control lock for a live session (the executor's first actuation).

        None if no live session has this id (it ended or expired); otherwise whether the
        session holds the lock now. Atomic with `release` and lease expiry.
        """
        with self._mutex:
            if not any(s.id == session_id for s in self._sessions.values()):
                return None
            return self._lock.acquire(f"session:{session_id}")

    def release(self, principal: str) -> tuple[bool, Session | None]:
        """End the principal's session (session_release). Returns (released_lock, session).
        Raises AuditUnavailable (the session has ended anyway)."""
        with self._mutex:
            session = self._sessions.pop(principal, None)
            if session is None:
                return False, None
            released = self._lock.release(session.holder)
            renewals = self._take_renewals(session)
        try:
            if renewals:
                self._record("renewed-batch", session, renewals=renewals)
            self._record("released", session, released_lock=released)
            if released:
                self._audit.append(
                    AuditKind.LOCK,
                    event="released",
                    principal=session.principal,
                    session_id=session.id,
                    details={"holder": session.holder, "why": "session_release"},
                )
        finally:
            self._end(session, "released")
        return released, session

    def expire_due(self) -> list[Session]:
        """Remove and return every session whose lease has run out. No I/O: the caller handles
        the expiry (safe-state first), then calls `record_expiry` for each."""
        now = self._clock.monotonic()
        with self._mutex:
            due = [s for s in self._sessions.values() if now >= s.expires_mono and not s.busy]
            for session in due:
                del self._sessions[session.principal]
            return due

    def expire_now(self, principal: str) -> Session | None:
        """Expire one session at once (stdio EOF, SES-5). Returns it, or None. No I/O: the
        caller handles the expiry, then calls `record_expiry`."""
        with self._mutex:
            return self._sessions.pop(principal, None)

    def record_expiry(self, session: Session) -> None:
        """Audit and store an expiry (after it was handled). Never raises for audit."""
        with self._mutex:
            renewals = self._take_renewals(session)
        try:
            if renewals:
                self._record("renewed-batch", session, renewals=renewals)
            self._record("expired", session)
        except AuditUnavailable as exc:
            self._report(exc)
        self._end(session, "lease_expired")


ExpiryOutcome = Literal["safe_state", "released", "closed"]


def handle_expiry(
    session: Session,
    lock: ControlLock,
    energized: Callable[[], bool],
    trigger_safe_state: Callable[[str], object],
) -> ExpiryOutcome:
    """Apply ARCHITECTURE §8.3 to an expired session (SES-4). Side effects as documented.

    `energized()` must count unknown as energized. Safe-state is triggered *before* the lock is
    released, so nobody can take the lock in between.
    """
    if lock.holder != session.holder:
        return "closed"
    outcome: ExpiryOutcome = "released"
    if energized():
        trigger_safe_state(f"lease of {session.principal} expired")
        outcome = "safe_state"
    lock.release(session.holder)
    return outcome


class LeaseWatchdog:
    """A dedicated OS thread that expires leases and runs deadline checks every 100 ms."""

    def __init__(
        self,
        sessions: SessionManager,
        on_expired: Callable[[Session], object],
        *,
        period_s: float = WATCHDOG_PERIOD_S,
    ) -> None:
        self._sessions = sessions
        self._on_expired = on_expired
        self._period = period_s
        self._checks: list[Callable[[], object]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def add_check(self, check: Callable[[], object]) -> None:
        """Run `check()` on every tick (e.g. run deadlines, P7)."""
        self._checks.append(check)

    def check_once(self) -> None:
        """One tick: expire due sessions (safe-state first, bookkeeping after), then run the
        checks. Never raises."""
        try:
            expired = self._sessions.expire_due()
        except Exception:
            log.exception("watchdog: expiring sessions failed")
            expired = []
        for session in expired:
            try:
                self._on_expired(session)
            except Exception:
                log.exception("watchdog: handling the expiry of %s failed", session.id)
        for session in expired:
            try:
                self._sessions.record_expiry(session)
            except Exception:
                log.exception("watchdog: recording the expiry of %s failed", session.id)
        for check in list(self._checks):
            try:
                check()
            except Exception:
                log.exception("watchdog: a check failed")

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="lease-watchdog", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self._period):
            self.check_once()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
