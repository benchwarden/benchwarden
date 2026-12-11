"""Sessions, leases, the control lock and the lease watchdog (SES-2..4, SES-6, AUD-8, INV-13)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from benchwarden.clock import FakeClock, SystemClock
from benchwarden.core.audit import AuditWriter, audit_files
from benchwarden.core.sessions import (
    ControlLock,
    LeaseWatchdog,
    Session,
    SessionManager,
    handle_expiry,
)
from benchwarden.core.store import Store, state_db_path
from benchwarden.errors import AuditUnavailable
from benchwarden.ids import IdFactory

T0 = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)
TTL = 20.0


class Env:
    def __init__(self, tmp_path: Path, clock: Any = None) -> None:
        self.clock = clock or FakeClock(T0, mono=1000.0)
        self.store = Store.open(state_db_path(tmp_path))
        self.audit = AuditWriter.open(tmp_path / "audit", self.clock, bench_name="b", version="0")
        self.lock = ControlLock()
        self.audit_failures: list[AuditUnavailable] = []
        self.sessions = SessionManager(
            self.store,
            self.audit,
            self.clock,
            IdFactory(),
            lambda: TTL,
            self.lock,
            on_audit_failure=self.audit_failures.append,
        )
        self.tmp = tmp_path

    def lease_records(self) -> list[dict[str, Any]]:
        self.audit.flush()
        out: list[dict[str, Any]] = []
        for _, path in audit_files(self.tmp / "audit"):
            out += [json.loads(x) for x in path.read_bytes().split(b"\n") if x]
        return [r for r in out if r["kind"] == "lease"]

    def close(self) -> None:
        self.audit.close()
        self.store.close()


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    yield e
    e.close()


# ---------------------------------------------------------------- SES-2
def test_first_call_creates_a_session(env: Env) -> None:
    s = env.sessions.touch("stdio-agent", "stdio")
    assert s.id.startswith("ses_") and s.principal == "stdio-agent" and s.kind == "stdio"
    assert s.holder == f"session:{s.id}"
    assert env.sessions.remaining("stdio-agent") == TTL
    stored = env.store.get_session(s.id)
    assert stored is not None and stored.principal == "stdio-agent"
    [rec] = env.lease_records()
    assert (rec["event"], rec["session_id"], rec["principal"]) == ("created", s.id, "stdio-agent")
    assert rec["details"] == {"kind": "stdio", "lease_ttl_s": TTL}


def test_one_session_per_principal_renewed_by_every_call(env: Env) -> None:
    a = env.sessions.touch("stdio-agent")
    env.clock.advance(15)
    assert env.sessions.remaining("stdio-agent") == 5
    b = env.sessions.touch("stdio-agent")
    assert b.id == a.id
    assert env.sessions.remaining("stdio-agent") == TTL
    other = env.sessions.touch("claude-agent", "http")
    assert other.id != a.id
    assert env.sessions.get("stdio-agent") is b
    assert env.sessions.get("nobody") is None
    assert env.sessions.remaining("nobody") is None
    assert sorted(s.principal for s in env.sessions.all()) == ["claude-agent", "stdio-agent"]


def test_lease_renewals_are_aggregated_once_a_minute(env: Env) -> None:
    """AUD-8: at most one lease record per session per minute."""
    s = env.sessions.touch("stdio-agent")
    for _ in range(59):
        env.clock.advance(1)
        env.sessions.touch("stdio-agent")
    assert [r["event"] for r in env.lease_records()] == ["created"]
    env.clock.advance(1)
    env.sessions.touch("stdio-agent")  # 60 s after the last lease record
    records = env.lease_records()
    assert [r["event"] for r in records] == ["created", "renewed-batch"]
    assert records[1]["details"] == {"renewals": 60, "lease_ttl_s": TTL}
    assert records[1]["session_id"] == s.id
    for _ in range(120):
        env.clock.advance(0.5)
        env.sessions.touch("stdio-agent")
    assert len(env.lease_records()) == 3  # 60 s more: exactly one more batch


# ---------------------------------------------------------------- release and expiry
def test_release_closes_the_session_and_its_lock(env: Env) -> None:
    s = env.sessions.touch("stdio-agent")
    assert env.lock.acquire(s.holder)
    env.clock.advance(5)
    env.sessions.touch("stdio-agent")
    released_lock, closed = env.sessions.release("stdio-agent")
    assert released_lock and closed is not None and closed.id == s.id
    assert env.lock.holder is None
    assert env.sessions.get("stdio-agent") is None
    assert [r["event"] for r in env.lease_records()] == ["created", "renewed-batch", "released"]
    stored = env.store.get_session(s.id)
    assert stored is not None and stored.end_reason == "released"
    assert env.sessions.release("stdio-agent") == (False, None)


def test_release_without_holding_the_lock(env: Env) -> None:
    env.sessions.touch("stdio-agent")
    other = env.sessions.touch("claude-agent")
    env.lock.acquire(other.holder)
    assert env.sessions.release("stdio-agent")[0] is False
    assert env.lock.holder == other.holder


def test_expire_due(env: Env) -> None:
    a = env.sessions.touch("stdio-agent")
    env.clock.advance(10)
    env.sessions.touch("claude-agent")
    env.clock.advance(10)  # stdio-agent: exactly TTL since its last call
    expired = env.sessions.expire_due()
    assert [s.id for s in expired] == [a.id]
    assert env.sessions.get("stdio-agent") is None
    assert env.sessions.get("claude-agent") is not None
    assert env.lease_records()[-1]["event"] == "created"  # no I/O before the expiry is handled
    env.sessions.record_expiry(expired[0])
    assert env.lease_records()[-1]["event"] == "expired"
    stored = env.store.get_session(a.id)
    assert stored is not None and stored.end_reason == "lease_expired"
    assert env.sessions.expire_due() == []


def test_expire_now_is_immediate(env: Env) -> None:
    """Stdio EOF (SES-5, wired in P6) expires the lease at once."""
    s = env.sessions.touch("stdio-agent")
    got = env.sessions.expire_now("stdio-agent")
    assert got is not None and got.id == s.id
    assert env.sessions.expire_now("stdio-agent") is None
    env.sessions.record_expiry(got)
    assert env.lease_records()[-1]["event"] == "expired"


def test_expiry_audit_failure_is_reported_not_raised(env: Env) -> None:
    env.sessions.touch("stdio-agent")
    env.audit.close()
    env.clock.advance(TTL)
    [expired] = env.sessions.expire_due()
    env.sessions.record_expiry(expired)
    assert len(env.audit_failures) == 1


def test_touch_audit_failure_raises(env: Env) -> None:
    env.audit.close()
    with pytest.raises(AuditUnavailable):
        env.sessions.touch("stdio-agent")
    assert env.sessions.get("stdio-agent") is None


# ---------------------------------------------------------------- SES-4 handle_expiry
class Calls:
    def __init__(self, lock: ControlLock) -> None:
        self.events: list[str] = []
        self.lock = lock

    def trigger(self, reason: str) -> None:
        self.events.append(f"safe_state:{reason}:holder={self.lock.holder}")


def expired_session(env: Env) -> Session:
    s = env.sessions.touch("stdio-agent")
    env.clock.advance(TTL)
    [got] = env.sessions.expire_due()
    assert got.id == s.id
    return got


def test_lock_holder_on_an_energized_bench_gets_safe_state(env: Env) -> None:
    s = env.sessions.touch("stdio-agent")
    env.lock.acquire(s.holder)
    env.clock.advance(TTL)
    [expired] = env.sessions.expire_due()
    calls = Calls(env.lock)
    outcome = handle_expiry(expired, env.lock, lambda: True, calls.trigger)
    assert outcome == "safe_state"
    # Safe-state was triggered while the lock was still held, then the lock was released.
    assert calls.events == [f"safe_state:lease of stdio-agent expired:holder={s.holder}"]
    assert env.lock.holder is None


def test_lock_holder_on_a_safe_bench_just_releases(env: Env) -> None:
    s = env.sessions.touch("stdio-agent")
    env.lock.acquire(s.holder)
    env.clock.advance(TTL)
    [expired] = env.sessions.expire_due()
    calls = Calls(env.lock)
    assert handle_expiry(expired, env.lock, lambda: False, calls.trigger) == "released"
    assert calls.events == [] and env.lock.holder is None


def test_non_holder_expiry_touches_nothing(env: Env) -> None:
    env.lock.acquire("run:run_00000001")
    expired = expired_session(env)
    calls = Calls(env.lock)
    assert handle_expiry(expired, env.lock, lambda: True, calls.trigger) == "closed"
    assert calls.events == [] and env.lock.holder == "run:run_00000001"


# ---------------------------------------------------------------- ControlLock (SES-6, INV-13)
def test_control_lock_basics() -> None:
    lock = ControlLock()
    assert lock.holder is None
    assert lock.acquire("session:a")
    assert lock.acquire("session:a")  # idempotent for the holder
    assert not lock.acquire("session:b")
    assert not lock.release("session:b")
    assert lock.transfer("session:a", "run:r1")
    assert lock.holder == "run:r1"
    assert not lock.transfer("session:a", "run:r2")
    assert lock.force_release() == "run:r1"
    assert lock.force_release() is None
    assert lock.acquire("session:b") and lock.release("session:b")


def test_at_most_one_holder_under_contention() -> None:
    lock = ControlLock()
    winners: list[str] = []
    barrier = threading.Barrier(16)

    def grab(i: int) -> None:
        barrier.wait()
        if lock.acquire(f"session:{i}"):
            winners.append(f"session:{i}")

    threads = [threading.Thread(target=grab, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(winners) == 1 and lock.holder == winners[0]


# ---------------------------------------------------------------- the watchdog
def test_check_once_handles_expired_sessions_and_deadlines(env: Env) -> None:
    seen: list[str] = []
    checks: list[str] = []
    dog = LeaseWatchdog(env.sessions, lambda s: seen.append(s.principal))
    dog.add_check(lambda: checks.append("deadline"))
    env.sessions.touch("stdio-agent")
    dog.check_once()
    assert seen == [] and checks == ["deadline"]
    env.clock.advance(TTL)
    dog.check_once()
    assert seen == ["stdio-agent"]


def test_watchdog_survives_failing_callbacks(env: Env) -> None:
    def boom(session: Session) -> None:
        raise RuntimeError("handler failed")

    dog = LeaseWatchdog(env.sessions, boom)
    dog.add_check(lambda: 1 / 0)
    env.sessions.touch("stdio-agent")
    env.clock.advance(TTL)
    dog.check_once()  # logged, not raised
    assert env.sessions.get("stdio-agent") is None


@pytest.mark.slow
def test_watchdog_thread_detects_expiry_within_its_tick(tmp_path: Path) -> None:
    e = Env(tmp_path, clock=SystemClock())
    fired = threading.Event()
    dog = LeaseWatchdog(e.sessions, lambda s: fired.set(), period_s=0.1)
    try:
        e.sessions = e.sessions  # same manager
        e.sessions._ttl = lambda: 0.2  # type: ignore[assignment,method-assign]
        e.sessions.touch("stdio-agent")
        dog.start()
        dog.start()  # idempotent
        start = time.monotonic()
        assert fired.wait(1.0)
        assert time.monotonic() - start < 0.2 + 0.3
    finally:
        dog.stop()
        dog.stop()
        e.close()


@pytest.mark.slow
def test_ses3_a_blocked_event_loop_does_not_stop_the_watchdog(tmp_path: Path) -> None:
    """SES-3: detection <= 1 s after TTL although the asyncio loop is blocked."""
    e = Env(tmp_path, clock=SystemClock())
    e.sessions._ttl = lambda: 0.2  # type: ignore[assignment,method-assign]
    fired_at: list[float] = []
    dog = LeaseWatchdog(e.sessions, lambda s: fired_at.append(time.monotonic()), period_s=0.1)
    e.sessions.touch("stdio-agent")
    expires = time.monotonic() + 0.2
    dog.start()

    async def hog() -> None:
        time.sleep(1.5)  # blocks the whole event loop on purpose

    try:
        asyncio.run(hog())
    finally:
        dog.stop()
        e.close()
    assert fired_at, "the watchdog never fired"
    assert fired_at[0] - expires <= 1.0


def test_store_errors_while_closing_are_logged(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchwarden.errors import StoreError

    env.sessions.touch("stdio-agent")

    def broken(*a: object, **k: object) -> bool:
        raise StoreError("disk gone")

    monkeypatch.setattr(env.store, "end_session", broken)
    assert env.sessions.release("stdio-agent")[1] is not None


def test_watchdog_survives_a_failing_sweep(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> list[Session]:
        raise RuntimeError("sweep failed")

    checks: list[int] = []
    dog = LeaseWatchdog(env.sessions, lambda s: None)
    dog.add_check(lambda: checks.append(1))
    monkeypatch.setattr(env.sessions, "expire_due", broken)
    dog.check_once()
    assert checks == [1]


# ---------------------------------------------------------------- review findings (ADR-0017)
def test_only_a_live_session_can_take_the_lock(env: Env) -> None:
    """Finding 4: a session that has ended can never take the control lock."""
    s = env.sessions.touch("stdio-agent")
    assert env.sessions.acquire_lock(s.id) is True
    assert env.lock.holder == s.holder
    assert env.sessions.acquire_lock(s.id) is True  # already holds it
    other = env.sessions.touch("claude-agent")
    assert env.sessions.acquire_lock(other.id) is False
    env.sessions.release("stdio-agent")
    assert env.lock.holder is None
    assert env.sessions.acquire_lock(s.id) is None
    assert env.lock.holder is None
    env.clock.advance(TTL)
    env.sessions.expire_due()
    assert env.sessions.acquire_lock(other.id) is None


def test_release_and_acquire_race_never_leaks_the_lock(env: Env) -> None:
    for _ in range(50):
        s = env.sessions.touch("stdio-agent")
        go = threading.Barrier(2)

        def acquire(sid: str = s.id, barrier: threading.Barrier = go) -> None:
            barrier.wait()
            env.sessions.acquire_lock(sid)

        t = threading.Thread(target=acquire)
        t.start()
        go.wait()
        env.sessions.release("stdio-agent")
        t.join()
        assert env.lock.holder is None or any(
            x.holder == env.lock.holder for x in env.sessions.all()
        )
        env.lock.force_release()


def test_the_watchdog_triggers_before_any_bookkeeping(env: Env) -> None:
    """Finding 9: safe-state is triggered before the expiry is audited or stored."""
    s = env.sessions.touch("stdio-agent")
    env.lock.acquire(s.holder)
    order: list[str] = []
    real_record = env.sessions.record_expiry

    def record(session: Session) -> None:
        order.append("record")
        real_record(session)

    env.sessions.record_expiry = record  # type: ignore[method-assign]
    watchdog = LeaseWatchdog(env.sessions, lambda session: order.append("safe_state"))
    env.clock.advance(TTL)
    watchdog.check_once()
    assert order == ["safe_state", "record"]
    assert env.lease_records()[-1]["event"] == "expired"


def test_a_slow_audit_never_hides_an_expired_lease(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The table mutex is never held across I/O: a stuck touch doesn't stop expiry."""
    a = env.sessions.touch("stdio-agent")
    release = threading.Event()
    real = env.audit.append

    def slow(*args: Any, **kw: Any) -> Any:
        release.wait(5)
        return real(*args, **kw)

    monkeypatch.setattr(env.audit, "append", slow)
    t = threading.Thread(target=env.sessions.touch, args=("claude-agent",))
    t.start()  # blocked in its "created" record
    time.sleep(0.05)
    env.clock.advance(TTL)
    started = time.monotonic()
    expired = env.sessions.expire_due()
    assert time.monotonic() - started < 0.5
    assert [s.id for s in expired] == [a.id]
    release.set()
    t.join(5)


def test_a_session_created_concurrently_is_shared(env: Env) -> None:
    got: list[Session] = []
    threads = [
        threading.Thread(target=lambda: got.append(env.sessions.touch("stdio-agent")))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({s.id for s in got}) == 1


def test_a_call_in_progress_keeps_the_lease(env: Env) -> None:
    """ADR-0018: the agent is waiting for our answer; the lease runs from the end of the call."""
    s = env.sessions.begin_call("stdio-agent")
    env.clock.advance(TTL * 3)
    assert env.sessions.expire_due() == []
    env.sessions.end_call(s)
    assert env.sessions.remaining("stdio-agent") == TTL
    env.clock.advance(TTL)
    assert [x.id for x in env.sessions.expire_due()] == [s.id]


def test_stdio_eof_expires_even_a_busy_session(env: Env) -> None:
    env.sessions.begin_call("stdio-agent")
    assert env.sessions.expire_now("stdio-agent") is not None


def test_end_call_never_shortens_a_lease(env: Env) -> None:
    s = env.sessions.begin_call("stdio-agent")
    s.expires_mono = env.clock.monotonic() + TTL * 10  # e.g. a heartbeat with a longer TTL
    env.sessions.end_call(s)
    env.sessions.end_call(s)  # an extra end is harmless
    assert s.busy == 0
    assert env.sessions.remaining("stdio-agent") == TTL * 10
