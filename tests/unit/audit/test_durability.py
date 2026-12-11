"""AuditWriter durability and failure: fsync for actuation, buffered flush, AuditUnavailable.

AUD-2 (writer level) and AUD-5. The executor-level ordering (T-INV2-order) and the fault-injected
deny + safe-state (T-INV2-auditfail) follow in Phase 5 on top of these guarantees.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from benchwarden.clock import SystemClock
from benchwarden.core.audit import AuditKind, AuditWriter, verify
from benchwarden.errors import AuditUnavailable

from .helpers import ACTUATION, ALLOW, READ, VERSION, clock, fill, lines, only_file, open_writer


class FsyncSpy:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, fd: int) -> None:
        self.calls += 1


@pytest.fixture
def fsync(monkeypatch: pytest.MonkeyPatch) -> FsyncSpy:
    spy = FsyncSpy()
    monkeypatch.setattr(os, "fsync", spy)
    return spy


def on_disk(audit_dir: Path) -> list[int]:
    return [r["seq"] for r in lines(audit_dir)]


# ---------------------------------------------------------------- fsync for actuation (AUD-2)
@pytest.mark.parametrize("kind", [AuditKind.DECISION, AuditKind.RESULT])
def test_actuation_decision_and_result_are_fsynced_before_return(
    tmp_path: Path, fsync: FsyncSpy, kind: AuditKind
) -> None:
    with open_writer(tmp_path, clock()) as writer:
        before = fsync.calls
        rec = writer.append(kind, command=ACTUATION, decision=ALLOW)
        assert fsync.calls > before
        assert rec.seq in on_disk(tmp_path)


@pytest.mark.parametrize(
    "op", ["psu.output", "relay.set", "can.send", "action.run", "run.start", "relay.set_safe"]
)
def test_every_actuation_op_is_durable(tmp_path: Path, fsync: FsyncSpy, op: str) -> None:
    with open_writer(tmp_path, clock()) as writer:
        before = fsync.calls
        writer.append(AuditKind.DECISION, command={**ACTUATION, "op": op}, decision=ALLOW)
        assert fsync.calls == before + 1


def test_unknown_op_counts_as_actuation(tmp_path: Path, fsync: FsyncSpy) -> None:
    with open_writer(tmp_path, clock()) as writer:
        before = fsync.calls
        writer.append(AuditKind.DECISION, command={**ACTUATION, "op": "psu.explode"})
        assert fsync.calls == before + 1


@pytest.mark.parametrize("op", ["psu.measure", "can.read", "serial.read", "wait"])
def test_read_decisions_are_buffered(tmp_path: Path, fsync: FsyncSpy, op: str) -> None:
    with open_writer(tmp_path, clock()) as writer:
        before = fsync.calls
        rec = writer.append(AuditKind.DECISION, command={**READ, "op": op}, decision=ALLOW)
        assert fsync.calls == before
        assert rec.seq not in on_disk(tmp_path)
        writer.flush()
        assert rec.seq in on_disk(tmp_path)
        assert fsync.calls == before + 1


@pytest.mark.parametrize(
    "kind", [AuditKind.LEASE, AuditKind.CHECK, AuditKind.SYSTEM, AuditKind.APPROVAL]
)
def test_other_kinds_are_buffered(tmp_path: Path, fsync: FsyncSpy, kind: AuditKind) -> None:
    with open_writer(tmp_path, clock()) as writer:
        before = fsync.calls
        # Even with an actuation command attached, a `check` (policy_check) is not write-ahead.
        writer.append(kind, command=ACTUATION)
        assert fsync.calls == before


def test_decision_without_command_is_buffered(tmp_path: Path, fsync: FsyncSpy) -> None:
    with open_writer(tmp_path, clock()) as writer:
        before = fsync.calls
        writer.append(AuditKind.DECISION)
        assert fsync.calls == before


def test_sync_flag_forces_fsync(tmp_path: Path, fsync: FsyncSpy) -> None:
    with open_writer(tmp_path, clock()) as writer:
        before = fsync.calls
        rec = writer.append(AuditKind.SAFE_STATE, event="triggered", sync=True)
        assert fsync.calls == before + 1
        assert rec.seq in on_disk(tmp_path)


def test_genesis_is_fsynced(tmp_path: Path, fsync: FsyncSpy) -> None:
    open_writer(tmp_path, clock()).close()
    assert fsync.calls >= 1
    assert on_disk(tmp_path) == [0]


def test_actuation_record_persists_buffered_records_before_it_in_order(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 3)
        assert on_disk(tmp_path) == [0]
        writer.append(AuditKind.DECISION, command=ACTUATION, decision=ALLOW)
        assert on_disk(tmp_path) == [0, 1, 2, 3, 4]


# ---------------------------------------------------------------- buffered flush
def test_flush_at_100_pending_records(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 99)
        assert on_disk(tmp_path) == [0]
        fill(writer, 1)
        assert on_disk(tmp_path) == list(range(101))


def test_flush_max_records_is_configurable(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock(), flush_max_records=3) as writer:
        fill(writer, 2)
        assert len(on_disk(tmp_path)) == 1
        fill(writer, 1)
        assert len(on_disk(tmp_path)) == 4


def test_tick_flushes_after_one_second(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        fill(writer, 1)
        fake.advance(0.5)
        writer.tick()
        assert on_disk(tmp_path) == [0]
        fake.advance(0.5)
        writer.tick()
        assert on_disk(tmp_path) == [0, 1]
        writer.tick()  # nothing pending: no-op


def test_append_flushes_when_the_oldest_pending_record_is_due(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        fill(writer, 1)
        fake.advance(1.0)
        fill(writer, 1)
        assert on_disk(tmp_path) == [0, 1, 2]


def test_buffer_age_counts_from_the_first_pending_record(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        fill(writer, 1)
        fake.advance(0.6)
        fill(writer, 1)
        fake.advance(0.4)
        writer.tick()
        assert on_disk(tmp_path) == [0, 1, 2]


def test_close_flushes(tmp_path: Path) -> None:
    writer = open_writer(tmp_path, clock())
    fill(writer, 5)
    writer.close()
    assert on_disk(tmp_path) == list(range(6))


@pytest.mark.slow
def test_flusher_thread_flushes_in_real_time(tmp_path: Path) -> None:
    writer = AuditWriter.open(
        tmp_path, SystemClock(), bench_name="b", version=VERSION, flush_interval_s=0.1
    )
    writer.start_flusher(period_s=0.02)
    writer.start_flusher()  # a second start is a no-op
    try:
        fill(writer, 1)
        deadline = time.monotonic() + 0.5
        while on_disk(tmp_path) != [0, 1] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert on_disk(tmp_path) == [0, 1]
    finally:
        writer.close()


# ---------------------------------------------------------------- failures (AUD-5)
class FailingFile:
    """Wraps a real file; the Nth write (1-based) or every fsync after arming raises."""

    def __init__(self, inner: BinaryIO, fail_on_write: int | None) -> None:
        self.inner = inner
        self.fail_on_write = fail_on_write
        self.writes = 0

    def write(self, data: bytes) -> int:
        self.writes += 1
        if self.fail_on_write is not None and self.writes >= self.fail_on_write:
            raise OSError(errno.ENOSPC, "No space left on device")
        return self.inner.write(data)

    def flush(self) -> None:
        self.inner.flush()

    def fileno(self) -> int:
        return self.inner.fileno()

    def close(self) -> None:
        self.inner.close()


def failing_opener(fail_on_write: int | None, made: list[FailingFile]) -> Any:
    def opener(path: Path) -> Any:
        f = FailingFile(path.open("ab"), fail_on_write)
        made.append(f)
        return f

    return opener


def test_write_failure_raises_and_the_writer_stays_broken(tmp_path: Path) -> None:
    made: list[FailingFile] = []
    writer = open_writer(tmp_path, clock(), open_file=failing_opener(2, made))
    with pytest.raises(AuditUnavailable, match="No space left") as err:
        writer.append(AuditKind.DECISION, command=ACTUATION, decision=ALLOW)
    assert err.value.code.value == "AUDIT_UNAVAILABLE"
    made[0].fail_on_write = None  # the disk recovers, but the writer must not
    with pytest.raises(AuditUnavailable, match="failed earlier"):
        writer.append(AuditKind.SYSTEM)
    with pytest.raises(AuditUnavailable, match="failed earlier"):
        writer.tick()
    with pytest.raises(AuditUnavailable):
        writer.flush()
    writer.close()  # releases the lock without flushing
    assert on_disk(tmp_path) == [0]
    assert verify(tmp_path).ok


def test_failed_buffered_flush_fails_the_next_append(tmp_path: Path) -> None:
    made: list[FailingFile] = []
    fake = clock()
    writer = open_writer(tmp_path, fake, open_file=failing_opener(2, made))
    fill(writer, 1)  # buffered: not written yet
    fake.advance(1.0)
    with pytest.raises(AuditUnavailable):
        writer.tick()
    with pytest.raises(AuditUnavailable):
        writer.append(AuditKind.DECISION, command=ACTUATION, decision=ALLOW)
    writer.close()


def test_fsync_failure_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    writer = open_writer(tmp_path, clock())

    def broken(fd: int) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(AuditUnavailable, match="Input/output error"):
        writer.append(AuditKind.RESULT, command=ACTUATION, result={"ok": True})
    monkeypatch.undo()
    writer.close()


def test_close_raises_when_the_final_flush_fails(tmp_path: Path) -> None:
    made: list[FailingFile] = []
    writer = open_writer(tmp_path, clock(), open_file=failing_opener(2, made))
    fill(writer, 1)
    with pytest.raises(AuditUnavailable):
        writer.close()
    # The lock was still released.
    open_writer(tmp_path, clock()).close()


def test_close_tolerates_a_failing_file_close(tmp_path: Path) -> None:
    made: list[FailingFile] = []
    writer = open_writer(tmp_path, clock(), open_file=failing_opener(None, made))

    def bad_close() -> None:
        raise OSError(errno.EIO, "close failed")

    made[0].close = bad_close  # type: ignore[method-assign]
    writer.close()


def test_new_day_file_that_cannot_be_created(tmp_path: Path) -> None:
    fake = clock()
    calls = {"n": 0}

    def opener(path: Path) -> BinaryIO:
        calls["n"] += 1
        if calls["n"] > 1:
            raise PermissionError(errno.EACCES, "Permission denied")
        return path.open("ab")

    writer = open_writer(tmp_path, fake, open_file=opener)
    fake.advance(86400)
    with pytest.raises(AuditUnavailable, match="Permission denied"):
        writer.append(AuditKind.SYSTEM)
    writer.close()


def test_audit_dir_that_is_a_file(tmp_path: Path) -> None:
    target = tmp_path / "audit"
    target.write_text("not a directory")
    with pytest.raises(AuditUnavailable, match="can't be opened") as err:
        open_writer(target, clock())
    assert err.value.hint and "writable" in err.value.hint


@pytest.mark.posix_only
@pytest.mark.skipif(
    sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root ignores file permissions",
)
def test_read_only_audit_dir(tmp_path: Path) -> None:
    fake = clock()
    open_writer(tmp_path, fake).close()
    only_file(tmp_path).chmod(0o444)
    tmp_path.chmod(0o555)
    try:
        with pytest.raises(AuditUnavailable):
            open_writer(tmp_path, fake)
    finally:
        tmp_path.chmod(0o755)


def test_unreadable_log_on_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = clock()
    open_writer(tmp_path, fake).close()

    def boom(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(Path, "open", boom)
    with pytest.raises(AuditUnavailable, match="can't be read"):
        open_writer(tmp_path, fake)


def test_second_writer_is_refused(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake):
        with pytest.raises(AuditUnavailable, match="another BenchWarden process") as err:
            open_writer(tmp_path, fake)
        assert err.value.hint and "one server per data directory" in err.value.hint
    open_writer(tmp_path, fake).close()  # free again after close


@pytest.mark.slow
def test_lock_timeout_raises_instead_of_waiting(tmp_path: Path) -> None:
    release = threading.Event()
    entered = threading.Event()

    class SlowFile(FailingFile):
        def write(self, data: bytes) -> int:
            entered.set()
            release.wait(0.5)
            return super().write(data)

    made: list[Any] = []

    def opener(path: Path) -> Any:
        f = SlowFile(path.open("ab"), None)
        made.append(f)
        return f

    writer = AuditWriter.open(tmp_path, clock(), bench_name="b", version=VERSION)
    writer.close()
    writer = AuditWriter.open(tmp_path, clock(), bench_name="b", version=VERSION, open_file=opener)
    worker = threading.Thread(
        target=lambda: writer.append(AuditKind.SAFE_STATE, event="step", sync=True)
    )
    worker.start()
    assert entered.wait(0.5)
    with pytest.raises(AuditUnavailable, match="busy"):
        writer.append(AuditKind.SAFE_STATE, event="other", lock_timeout=0.05)
    release.set()
    worker.join()
    writer.close()


@pytest.mark.slow
def test_flusher_stops_when_the_writer_breaks(tmp_path: Path) -> None:
    made: list[FailingFile] = []
    writer = AuditWriter.open(
        tmp_path,
        SystemClock(),
        bench_name="b",
        version=VERSION,
        flush_interval_s=0.05,
        open_file=failing_opener(2, made),
    )
    fill(writer, 1)
    failures: list[AuditUnavailable] = []
    writer.start_flusher(period_s=0.01, on_failure=failures.append)
    flusher = writer._flusher
    assert flusher is not None
    flusher.join(timeout=0.5)
    assert not flusher.is_alive()  # it reported the failure and stopped
    assert len(failures) == 1  # AUD-5: the runtime turns this into safe-state + latch
    writer.close()


def test_a_failing_flusher_callback_is_logged(tmp_path: Path) -> None:
    made: list[FailingFile] = []
    writer = AuditWriter.open(
        tmp_path,
        SystemClock(),
        bench_name="b",
        version=VERSION,
        flush_interval_s=0.05,
        open_file=failing_opener(2, made),
    )
    fill(writer, 1)

    def broken(exc: AuditUnavailable) -> None:
        raise RuntimeError("callback bug")

    writer.start_flusher(period_s=0.01, on_failure=broken)
    flusher = writer._flusher
    assert flusher is not None
    flusher.join(timeout=0.5)
    assert not flusher.is_alive()
    writer.close()


def test_threads_append_without_breaking_the_chain(tmp_path: Path) -> None:
    writer = open_writer(tmp_path, clock(), flush_max_records=7)
    threads = [threading.Thread(target=fill, args=(writer, 50)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    writer.close()
    assert on_disk(tmp_path) == list(range(201))
    assert verify(tmp_path).ok


# ---------------------------------------------------------------- a hung disk (ADR-0024)
class HungDisk:
    """Once armed, os.fsync blocks until released, like a dead NFS mount or a failing USB disk."""

    def __init__(self) -> None:
        self.armed = False
        self.release = threading.Event()


@pytest.fixture
def hung_fsync(monkeypatch: pytest.MonkeyPatch) -> Iterator[HungDisk]:
    disk = HungDisk()
    real = os.fsync

    def fsync(fd: int) -> None:
        if disk.armed:
            disk.release.wait(10)
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    yield disk
    disk.release.set()


def test_a_hung_fsync_is_audit_unavailable_within_the_io_timeout(
    tmp_path: Path, hung_fsync: HungDisk
) -> None:
    """A durable append never blocks forever: it fails closed after `io_timeout_s`."""
    writer = AuditWriter.open(
        tmp_path / "audit", SystemClock(), bench_name="b", version=VERSION, io_timeout_s=0.2
    )
    hung_fsync.armed = True
    start = time.monotonic()
    with pytest.raises(AuditUnavailable, match="did not answer"):
        writer.append(AuditKind.DECISION, command=ACTUATION, decision=ALLOW)
    assert time.monotonic() - start < 2.0
    # the writer stays broken: later records fail at once instead of queueing behind the disk
    start = time.monotonic()
    with pytest.raises(AuditUnavailable):
        writer.append(AuditKind.SYSTEM, event="x", sync=True)
    assert time.monotonic() - start < 0.5
    writer.close()  # returns although the I/O thread is still stuck


def test_a_waiter_behind_a_hung_fsync_fails_closed_too(
    tmp_path: Path, hung_fsync: HungDisk
) -> None:
    writer = AuditWriter.open(
        tmp_path / "audit", SystemClock(), bench_name="b", version=VERSION, io_timeout_s=0.3
    )
    hung_fsync.armed = True
    errors: list[BaseException] = []

    def append() -> None:
        try:
            writer.append(AuditKind.DECISION, command=ACTUATION, decision=ALLOW)
        except AuditUnavailable as exc:
            errors.append(exc)

    threads = [threading.Thread(target=append) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(3)
    assert not any(t.is_alive() for t in threads) and len(errors) == 3
    writer.close()
