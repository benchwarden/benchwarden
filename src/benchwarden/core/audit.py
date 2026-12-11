"""Hash-chained JSONL audit: AuditWriter, AuditRecord, verify(), export() and tail().

Design (ARCHITECTURE §9, ADR-0006, ADR-0015):
- Files are `<audit_dir>/audit-YYYY-MM-DD.jsonl`, one canonical JSON record per line, append-only.
  The file is picked by the UTC date of the record's `ts`, but never moves back to an earlier
  file when the wall clock jumps backwards. `ts` is therefore not guaranteed to be monotonic;
  `seq` is.
- The first record ever is `genesis` (seq 0, `prev_hash` = 64 zeros). Every record's
  `hash = sha256_hex(prev_hash + canonical_json(record without "hash"))`, as plain hex. The chain
  continues across day files.
- Durability: `decision` and `result` records of actuation ops (and records appended with
  `sync=True`) are written and fsynced before `append` returns: the write-ahead record of INV-2.
  Other records are buffered and flushed (with fsync) once 100 are pending or 1 s has passed.
  A flush always writes the pending records in order, so an fsynced record also persists every
  buffered record before it.
- A single writer per audit directory, guarded by a lock file. Within the process, one lock
  serializes `append` from any thread.
- Any I/O error raises `AuditUnavailable`, and the writer stays broken from then on: the chain in
  memory may no longer match the disk, so failing closed is the only safe answer.
- A disk that hangs (a dead NFS mount, a failing USB disk) is an I/O error too (ADR-0024): file
  I/O runs on a daemon thread and a caller waits at most `io_timeout_s` (real time: it bounds a
  real disk, not bench logic) before the writer turns broken. A hung fsync therefore can't hold
  the executor, a lease or an approval forever; it fails closed like any other write error.
- On open, an incomplete last line (a crash mid-write) is cut off and a `system` record
  `torn_tail_discarded` with its length and sha256 is appended. That record was never
  acknowledged, so no actuation depended on it.
- Secret-like keys (`token`, `password`, `secret`, `authorization`, ...) are redacted, and known
  secret values (registered with `add_secret`) are scrubbed from every string (AUD-6, INV-14).

Limitation: a hash chain is tamper-evident, not tamper-proof. Someone with write access can
rewrite the whole chain, and records cut off the end of the newest file leave no trace.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import queue
import re
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import IO, Any, BinaryIO, Literal

from benchwarden.clock import Clock
from benchwarden.config.canonical import canonical_json
from benchwarden.config.ops import OPS, OpClass
from benchwarden.core.commands import Command
from benchwarden.core.policy.decision import Decision, format_utc
from benchwarden.errors import AuditUnavailable
from benchwarden.private_fs import make_private_dir, open_private_append

log = logging.getLogger(__name__)

GENESIS_PREV_HASH = "0" * 64
REDACTED = "[REDACTED]"
LOCK_FILE = "writer.lock"
FLUSH_INTERVAL_S = 1.0
FLUSH_MAX_RECORDS = 100
IO_TIMEOUT_S = 5.0  # longest wait for one write + fsync before the disk counts as failed

_FILE_RE = re.compile(r"audit-(\d{4}-\d{2}-\d{2})\.jsonl")
_TAIL_CHUNK = 64 * 1024


class AuditKind(StrEnum):
    """Record kinds (ARCHITECTURE §9). The sub-kind goes in the record's `event` field."""

    GENESIS = "genesis"
    DECISION = "decision"
    RESULT = "result"
    CHECK = "check"
    APPROVAL = "approval"
    SAFE_STATE = "safe_state"
    LEASE = "lease"
    LOCK = "lock"
    MODE_CHANGE = "mode_change"
    POLICY_CHANGE = "policy_change"
    RUN = "run"
    ADMIN = "admin"
    SYSTEM = "system"


# Every record carries every field, null when absent, so exports have a stable shape.
RECORD_FIELDS = (
    "seq",
    "ts",
    "kind",
    "event",
    "principal",
    "session_id",
    "run_id",
    "command",
    "decision",
    "result",
    "approval_id",
    "bench_hash",
    "policy_hash",
    "details",
    "prev_hash",
    "hash",
)
_FIELD_SET = frozenset(RECORD_FIELDS)


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """One committed audit record. `data` is the record exactly as written."""

    seq: int
    ts: str
    kind: str
    hash: str
    prev_hash: str
    data: Mapping[str, Any] = field(repr=False)


# ---------------------------------------------------------------------------- hashing
def record_hash(body: Mapping[str, Any]) -> str:
    """The chain hash of a record: sha256 hex of prev_hash + canonical JSON without "hash"."""
    content = {k: v for k, v in body.items() if k != "hash"}
    text = str(body["prev_hash"]) + canonical_json(content)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def audit_file_name(day: date) -> str:
    return f"audit-{day.isoformat()}.jsonl"


def audit_files(audit_dir: Path) -> list[tuple[date, Path]]:
    """The day files in `audit_dir`, oldest first. Other files are ignored."""
    if not audit_dir.is_dir():
        return []
    found = []
    for path in audit_dir.iterdir():
        match = _FILE_RE.fullmatch(path.name)
        if match and path.is_file():
            try:
                found.append((date.fromisoformat(match.group(1)), path))
            except ValueError:
                continue  # a name like audit-2026-13-45.jsonl is not ours
    return sorted(found)


# ---------------------------------------------------------------------------- redaction
_SECRET_WORDS = frozenset(
    {"token", "password", "passwords", "passwd", "secret", "secrets", "authorization"}
)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[^A-Za-z0-9]+")


def is_secret_key(key: str) -> bool:
    """True if a key names a secret: one of its words is token, password, secret, ...

    Keys are split on non-alphanumerics and camelCase, so `api_token`, `apiToken`,
    `X-Auth-Token` and `Authorization` are secret, but `tokens_per_s` and `max_tokens` are not.
    """
    words = _SPLIT.split(_CAMEL.sub("_", key))
    return any(w.lower() in _SECRET_WORDS for w in words)


def redact(value: Any, secrets: Iterable[str] = ()) -> Any:
    """A JSON-ready copy of `value` with secret keys redacted and known secrets scrubbed.

    Mappings become dicts and sequences become lists. Pure; `value` is not modified.
    """
    known = tuple(s for s in secrets if s)
    return _redact(value, known)


def _scrub(text: str, known: tuple[str, ...]) -> str:
    for secret in known:
        if secret in text:
            text = text.replace(secret, REDACTED)
    return text


def _redact(value: Any, known: tuple[str, ...]) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = _scrub(str(key), known)
            out[name] = REDACTED if is_secret_key(str(key)) else _redact(item, known)
        return out
    if isinstance(value, list | tuple):
        return [_redact(item, known) for item in value]
    if isinstance(value, str):
        return _scrub(value, known)
    return value


# ---------------------------------------------------------------------------- platform helpers
def _try_lock(fd: int) -> bool:
    """Take an exclusive, non-blocking lock on an open file. False if another holder has it."""
    if sys.platform == "win32":  # pragma: no cover - exercised by the Windows CI job
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _fsync_dir(path: Path) -> None:
    """Make a new directory entry durable (POSIX). Windows has no directory fsync."""
    if sys.platform == "win32":  # pragma: no cover - exercised by the Windows CI job
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _open_append(path: Path) -> BinaryIO:
    return open_private_append(path)  # the audit is for the owner only (0600 on POSIX)


def _lines_reversed(path: Path) -> Iterator[bytes]:
    """The complete lines of a file, last first, read backwards in chunks.

    A final piece without a trailing newline is yielded first, as is (a torn line).
    """
    with path.open("rb") as fh:
        end = fh.seek(0, os.SEEK_END)
        rest = b""
        while end > 0:
            start = max(0, end - _TAIL_CHUNK)
            fh.seek(start)
            chunk = fh.read(end - start) + rest
            end = start
            parts = chunk.split(b"\n")
            rest = parts[0]
            for part in reversed(parts[1:]):
                if part:
                    yield part
        if rest:
            yield rest


def _after_last_newline(fh: BinaryIO, size: int) -> int:
    """Offset just after the last newline of an open file (0 if it has none)."""
    end = size
    while end > 0:
        start = max(0, end - _TAIL_CHUNK)
        fh.seek(start)
        idx = fh.read(end - start).rfind(b"\n")
        if idx >= 0:
            return start + idx + 1
        end = start
    return 0


def _cut_torn_tail(path: Path) -> dict[str, Any] | None:
    """Cut the bytes after the last newline of `path` (fsynced). Returns what was cut, or None."""
    with path.open("r+b") as fh:
        size = fh.seek(0, os.SEEK_END)
        if size == 0:
            return None
        fh.seek(size - 1)
        if fh.read(1) == b"\n":
            return None
        keep = _after_last_newline(fh, size)
        fh.seek(keep)
        torn = fh.read()
        fh.truncate(keep)
        fh.flush()
        os.fsync(fh.fileno())
    log.warning("audit: cut %d bytes of an incomplete last line from %s", len(torn), path.name)
    return {"file": path.name, "bytes": len(torn), "sha256": hashlib.sha256(torn).hexdigest()}


def _parse_head(line: bytes, path: Path) -> Mapping[str, Any]:
    parsed = _parse_line(line)
    if parsed.data is None or parsed.problem is not None:
        raise AuditUnavailable(
            f"the last audit record in {path.name} is damaged: {parsed.problem}.",
            hint="Run `benchwarden audit verify` and restore the log before restarting.",
        )
    return parsed.data


# ---------------------------------------------------------------------------- the writer
def _is_actuation(command: Mapping[str, Any] | None) -> bool:
    """True unless the command is a known read or plan-only op. Unknown ops count as actuation."""
    if command is None:
        return False
    spec = OPS.get(str(command.get("op")))
    return spec is None or spec.op_class in (OpClass.ACTUATION, OpClass.SAFE_STATE_ONLY)


def command_fields(command: Command) -> dict[str, Any]:
    """The audit form of a command: op, device, channel, params and request_hash."""
    return {
        "op": command.op,
        "device": command.device,
        "channel": command.channel,
        "params": dict(command.params),
        "request_hash": command.request_hash(),
    }


@dataclass(frozen=True, slots=True)
class _Head:
    seq: int
    hash: str


class _DiskTimeout(Exception):
    """The disk did not finish an I/O job within the writer's timeout."""


class _DiskThread:
    """Runs the writer's file I/O so a caller can stop waiting on a disk that hangs.

    A daemon thread: a write stuck in the kernel never keeps the process from exiting. Jobs run
    one at a time, in order; the writer submits the next one only after the previous finished.
    """

    def __init__(self) -> None:
        self._jobs: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None

    def run(self, fn: Callable[[], None], timeout_s: float) -> None:
        """Run `fn` on the disk thread. Re-raises its exception; raises _DiskTimeout if it
        has not finished within `timeout_s` (it may still finish later, unobserved)."""
        done = threading.Event()
        failure: list[BaseException] = []

        def job() -> None:
            try:
                fn()
            except BaseException as exc:  # handed back to the waiting caller
                failure.append(exc)
            finally:
                done.set()

        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="audit-disk", daemon=True)
            self._thread.start()
        self._jobs.put(job)
        if not done.wait(timeout_s):
            raise _DiskTimeout
        if failure:
            raise failure[0]

    def stop(self) -> None:
        """Let the thread end after its current job (a stuck job keeps it, harmlessly)."""
        if self._thread is not None:
            self._jobs.put(None)

    def _loop(self) -> None:
        while (job := self._jobs.get()) is not None:
            job()


class AuditWriter:
    """The single, lock-protected writer of one audit directory.

    Open it with `AuditWriter.open()`. Thread-safe: `append`, `flush` and `tick` may be called
    from any thread. Close it with `close()` (or use it as a context manager).
    """

    def __init__(
        self,
        audit_dir: Path,
        clock: Clock,
        lock_fd: int,
        *,
        flush_interval_s: float,
        flush_max_records: int,
        open_file: Callable[[Path], BinaryIO],
        io_timeout_s: float = IO_TIMEOUT_S,
    ) -> None:
        # Use AuditWriter.open(); the constructor assumes the lock is held.
        self._dir = audit_dir
        self._clock = clock
        self._lock_fd = lock_fd
        self._flush_interval = flush_interval_s
        self._flush_max = flush_max_records
        self._open_file = open_file
        self._lock = threading.Lock()
        self._head: _Head | None = None
        self._file: BinaryIO | None = None
        self._file_day: date | None = None
        self._pending: list[bytes] = []
        self._pending_since = 0.0
        self._broken: str | None = None
        self._closed = False
        self._secrets: set[str] = set()
        self._flusher: threading.Thread | None = None
        self._stop = threading.Event()
        self._io_timeout = io_timeout_s
        self._disk = _DiskThread()
        self._hung = False  # the disk stopped answering: never touch the file again

    # ------------------------------------------------------------------ opening
    @classmethod
    def open(
        cls,
        audit_dir: Path,
        clock: Clock,
        *,
        bench_name: str,
        version: str,
        flush_interval_s: float = FLUSH_INTERVAL_S,
        flush_max_records: int = FLUSH_MAX_RECORDS,
        open_file: Callable[[Path], BinaryIO] = _open_append,
        io_timeout_s: float = IO_TIMEOUT_S,
    ) -> AuditWriter:
        """Open (or create) the audit log in `audit_dir` and resume its chain.
        `io_timeout_s` bounds every later write + fsync (a hung disk fails closed).

        Side effects: creates the directory, takes the writer lock, may cut off a torn last line
        (audited), and writes the genesis record into an empty log. Raises AuditUnavailable if
        the log can't be opened, is locked by another process, or its last record is damaged.
        """
        try:
            make_private_dir(audit_dir)
            lock_fd = os.open(audit_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise AuditUnavailable(
                f"the audit directory {audit_dir} can't be opened ({exc.strerror or exc}).",
                hint="Check that the data directory exists and is writable.",
            ) from exc
        if not _try_lock(lock_fd):
            os.close(lock_fd)
            raise AuditUnavailable(
                f"another BenchWarden process is writing the audit log in {audit_dir}.",
                hint="Run one server per data directory; stop the other server first.",
            )
        writer = cls(
            audit_dir,
            clock,
            lock_fd,
            flush_interval_s=flush_interval_s,
            flush_max_records=flush_max_records,
            open_file=open_file,
            io_timeout_s=io_timeout_s,
        )
        try:
            writer._resume(bench_name, version)
        except BaseException:
            writer._release()
            raise
        return writer

    def _resume(self, bench_name: str, version: str) -> None:
        torn: dict[str, Any] | None = None
        last: Mapping[str, Any] | None = None
        try:
            files = audit_files(self._dir)
            if files:
                # Only the newest file can legitimately end in a torn line; damage in older
                # files is left for `audit verify` to report.
                torn = _cut_torn_tail(files[-1][1])
            for day, path in reversed(files):
                line = next(_lines_reversed(path), None)
                if line is not None:
                    last = _parse_head(line, path)
                    self._file_day = day
                    break
        except OSError as exc:
            raise AuditUnavailable(f"the audit log can't be read ({exc}).") from exc
        if last is None:
            self._append_locked(
                AuditKind.GENESIS,
                {
                    "details": {
                        "bench": bench_name,
                        "benchwarden_version": version,
                        "created_at": format_utc(self._clock.now_utc()),
                    }
                },
                sync=True,
                genesis=True,
            )
        else:
            self._head = _Head(int(last["seq"]), str(last["hash"]))
        if torn is not None:
            self._append_locked(
                AuditKind.SYSTEM, {"event": "torn_tail_discarded", "details": torn}, sync=True
            )

    # ------------------------------------------------------------------ public API
    @property
    def head(self) -> tuple[int, str]:
        """(seq, hash) of the last record appended."""
        with self._lock:
            head = self._head or _Head(-1, GENESIS_PREV_HASH)  # always set once open() returns
            return head.seq, head.hash

    @property
    def secrets(self) -> tuple[str, ...]:
        """The secret values registered so far (for redacting what is read back)."""
        with self._lock:
            return tuple(self._secrets)

    def add_secret(self, value: str) -> None:
        """Register a secret value (e.g. an issued token) to scrub from every later record."""
        if value:
            with self._lock:
                self._secrets.add(value)

    def append(
        self,
        kind: AuditKind,
        *,
        event: str | None = None,
        principal: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        command: Command | Mapping[str, Any] | None = None,
        decision: Decision | Mapping[str, Any] | None = None,
        result: Mapping[str, Any] | None = None,
        approval_id: str | None = None,
        bench_hash: str | None = None,
        policy_hash: str | None = None,
        details: Mapping[str, Any] | None = None,
        sync: bool = False,
        lock_timeout: float | None = None,
    ) -> AuditRecord:
        """Append one record and return it (with its seq and hash).

        Side effects: writes to the audit file. Decision/result records of actuation ops and
        `sync=True` records are fsynced before returning; others are buffered.
        Raises AuditUnavailable on I/O errors, on a broken or closed writer, or when the lock
        isn't free within `lock_timeout` seconds. Raises ValueError for a record that isn't
        JSON-serializable (nothing is written and no seq is used).
        """
        if kind is AuditKind.GENESIS:
            raise ValueError("the genesis record is written by the writer itself")
        fields: dict[str, Any] = {
            "event": event,
            "principal": principal,
            "session_id": session_id,
            "run_id": run_id,
            "command": command_fields(command) if isinstance(command, Command) else command,
            "decision": decision.to_dict() if isinstance(decision, Decision) else decision,
            "result": result,
            "approval_id": approval_id,
            "bench_hash": bench_hash,
            "policy_hash": policy_hash,
            "details": details,
        }
        durable = sync or (
            kind in (AuditKind.DECISION, AuditKind.RESULT) and _is_actuation(fields["command"])
        )
        acquired = self._lock.acquire(timeout=-1 if lock_timeout is None else lock_timeout)
        if not acquired:
            raise AuditUnavailable(f"the audit writer stayed busy for {lock_timeout} s.")
        try:
            return self._append_locked(kind, fields, sync=durable)
        finally:
            self._lock.release()

    def flush(self) -> None:
        """Write and fsync every pending record. Raises AuditUnavailable on failure."""
        with self._lock:
            self._check_usable()
            self._flush_locked()

    def tick(self) -> None:
        """Flush if the oldest pending record has waited the flush interval. Thread-safe."""
        with self._lock:
            self._check_usable()
            if self._pending and self._due():
                self._flush_locked()

    def start_flusher(
        self,
        period_s: float = 0.1,
        on_failure: Callable[[AuditUnavailable], object] | None = None,
    ) -> None:
        """Start a daemon thread that calls `tick()` every `period_s` (real time). If a flush
        fails, the thread calls `on_failure` (e.g. safe-state + latch, AUD-5) and stops."""
        if self._flusher is not None:
            return
        self._stop.clear()
        self._flusher = threading.Thread(
            target=self._flush_loop,
            args=(period_s, on_failure),
            name="audit-flusher",
            daemon=True,
        )
        self._flusher.start()

    def close(self) -> None:
        """Flush (unless broken), close the file and release the writer lock. Idempotent."""
        self._stop.set()
        if self._flusher is not None:
            self._flusher.join()
            self._flusher = None
        with self._lock:
            if self._closed:
                return
            try:
                if self._broken is None:
                    self._flush_locked()
            finally:
                self._closed = True
                self._release()

    def __enter__(self) -> AuditWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ internals
    def _flush_loop(
        self, period_s: float, on_failure: Callable[[AuditUnavailable], object] | None
    ) -> None:
        while not self._stop.wait(period_s):
            try:
                self.tick()
            except AuditUnavailable as exc:
                log.error("audit flusher stopped: %s", exc.message)
                if on_failure is not None:
                    try:
                        on_failure(exc)
                    except Exception:
                        log.exception("audit flusher: the failure callback failed")
                return

    def _release(self) -> None:
        if self._file is not None and not self._hung:
            try:
                self._file.close()
            except OSError:
                log.exception("audit: closing the audit file failed")
        elif self._hung:
            log.error("audit: the disk stopped answering; the audit file is left open")
        self._file = None
        self._disk.stop()
        os.close(self._lock_fd)  # releases the writer lock

    def _check_usable(self) -> None:
        if self._closed:
            raise AuditUnavailable("the audit writer is closed.")
        if self._broken is not None:
            raise AuditUnavailable(
                f"the audit writer failed earlier ({self._broken}) and accepts no more records.",
                hint="Fix the disk problem and restart the server.",
            )

    def _due(self) -> bool:
        return self._clock.monotonic() - self._pending_since >= self._flush_interval

    def _io(self, fn: Callable[[], None]) -> None:
        """Run file I/O with the writer's timeout. Raises OSError from the I/O itself, or
        AuditUnavailable (and breaks the writer) when the disk does not answer in time."""
        try:
            self._disk.run(fn, self._io_timeout)
        except _DiskTimeout:
            self._hung = True
            self._broken = f"the disk did not answer within {self._io_timeout:g} s"
            self._pending.clear()
            log.error("audit write failed: %s", self._broken)
            raise AuditUnavailable(
                f"the audit log can't be written ({self._broken}).",
                hint="Check the disk or mount that holds the data directory.",
            ) from None

    def _fail(self, exc: OSError) -> AuditUnavailable:
        self._broken = exc.strerror or str(exc)
        self._pending.clear()
        log.error("audit write failed: %s", self._broken)
        return AuditUnavailable(f"the audit log can't be written ({self._broken}).")

    def _append_locked(
        self, kind: AuditKind, fields: Mapping[str, Any], *, sync: bool, genesis: bool = False
    ) -> AuditRecord:
        self._check_usable()
        now = self._clock.now_utc()
        prev = GENESIS_PREV_HASH if genesis or self._head is None else self._head.hash
        seq = 0 if genesis or self._head is None else self._head.seq + 1
        body: dict[str, Any] = dict.fromkeys(RECORD_FIELDS)
        body.update(redact(dict(fields), self._secrets))
        body.update(seq=seq, ts=format_utc(now), kind=kind.value, prev_hash=prev)
        try:
            body["hash"] = record_hash(body)
            line = (canonical_json(body) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"audit record is not JSON-serializable: {exc}") from None

        day = now.date()
        if self._file_day is not None and day < self._file_day:
            day = self._file_day  # the wall clock went backwards: never reopen an older file
        try:
            if day != self._file_day or self._file is None:
                self._switch_file(day)
            if not self._pending:
                self._pending_since = self._clock.monotonic()
            self._pending.append(line)
            self._head = _Head(seq, body["hash"])
            if sync or len(self._pending) >= self._flush_max or self._due():
                self._flush_locked()
        except OSError as exc:
            raise self._fail(exc) from exc
        return AuditRecord(seq, body["ts"], kind.value, body["hash"], prev, MappingProxyType(body))

    def _switch_file(self, day: date) -> None:
        if self._file is not None:
            self._flush_locked()
            old, self._file = self._file, None
            self._io(old.close)
        path = self._dir / audit_file_name(day)
        opened: list[BinaryIO] = []

        def open_day_file() -> None:
            is_new = not path.exists()
            opened.append(self._open_file(path))
            if is_new:
                _fsync_dir(self._dir)

        self._io(open_day_file)
        self._file = opened[0]
        self._file_day = day

    def _flush_locked(self) -> None:
        if not self._pending or self._file is None:
            return
        data = b"".join(self._pending)
        file = self._file

        def write() -> None:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())

        try:
            self._io(write)
        except OSError as exc:
            raise self._fail(exc) from exc
        self._pending.clear()


# ---------------------------------------------------------------------------- reading
@dataclass(frozen=True, slots=True)
class _Parsed:
    """A parsed line. `data` is set for a well-formed record, even one whose hash is wrong."""

    data: dict[str, Any] | None
    problem: str | None = None
    modified: bool = False


def _parse_line(line: bytes) -> _Parsed:
    try:
        data = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _Parsed(None, "the line is not valid JSON")
    if not isinstance(data, dict) or set(data) != _FIELD_SET:
        return _Parsed(None, "the line does not have the audit record fields")
    seq = data["seq"]
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        return _Parsed(None, "seq is not a non-negative integer")
    for key in ("hash", "prev_hash", "kind", "ts"):
        if not isinstance(data[key], str):
            return _Parsed(None, f"{key} is not a string")
    if record_hash(data) != data["hash"]:
        return _Parsed(data, "the record does not match its hash (it was changed)", modified=True)
    return _Parsed(data)


def _check_line(line: bytes) -> dict[str, Any] | None:
    """The record on a line if it is well-formed and matches its hash, else None."""
    parsed = _parse_line(line)
    return parsed.data if parsed.problem is None else None


def _peek_seq(raw: bytes) -> int | None:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    seq = data.get("seq") if isinstance(data, dict) else None
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else None


def _in_range(day: date, from_date: date | None, to_date: date | None) -> bool:
    return (from_date is None or day >= from_date) and (to_date is None or day <= to_date)


@dataclass(frozen=True, slots=True)
class _Line:
    file: str
    line: int
    raw: bytes


def _iter_lines(files: Iterable[Path]) -> Iterator[_Line]:
    """Every line of the files in order, split on b"\\n" only.

    `str.splitlines` would also split on U+2028, which may appear inside a record. A torn last
    line (no trailing newline) is yielded too.
    """
    for path in files:
        parts = path.read_bytes().split(b"\n")
        if parts[-1] == b"":
            parts.pop()
        for number, raw in enumerate(parts, start=1):
            yield _Line(path.name, number, raw)


class IssueKind(StrEnum):
    UNREADABLE = "unreadable"  # not JSON, wrong fields, incomplete last line
    MODIFIED = "modified"  # the record doesn't match its own hash
    CHAIN_BROKEN = "chain_broken"  # prev_hash doesn't match the hash of the record seq - 1
    MISSING = "missing"  # seqs absent from the log (deleted records or files)
    DUPLICATE = "duplicate"  # a seq appears twice (inserted or copied record)
    REORDERED = "reordered"  # a seq appears out of order
    BAD_GENESIS = "bad_genesis"  # the chain doesn't start with genesis, or genesis repeats
    NO_RECORDS = "no_records"


@dataclass(frozen=True, slots=True)
class Issue:
    kind: IssueKind
    seq: int | None
    file: str | None
    line: int | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "seq": self.seq,
            "file": self.file,
            "line": self.line,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class VerifyReport:
    """Result of `verify()`. `first_bad_seq` is the seq of the first failing record, if any."""

    records: int
    files: tuple[str, ...]
    first_seq: int | None
    last_seq: int | None
    head_hash: str | None
    anchor_seq: int | None
    issues: tuple[Issue, ...]
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def first_bad_seq(self) -> int | None:
        return next((i.seq for i in self.issues if i.seq is not None), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "records": self.records,
            "files": list(self.files),
            "first_seq": self.first_seq,
            "last_seq": self.last_seq,
            "head_hash": self.head_hash,
            "anchor_seq": self.anchor_seq,
            "first_bad_seq": self.first_bad_seq,
            "issues": [i.to_dict() for i in self.issues],
            "issues_truncated": self.truncated,
        }


def _anchor(earlier: Sequence[Path]) -> dict[str, Any] | None:
    """The last good record before the verified range (trusted, not verified)."""
    for path in reversed(earlier):
        for raw in _lines_reversed(path):
            record = _check_line(raw)
            if record is not None:
                return record
    return None


# Chain links are checked between seq s and s - 1 within this many recent records. Seq problems
# (missing, duplicate, reordered) are reported instead of the link problems they cause.
_LINK_WINDOW = 4096


class _Verifier:
    """One pass over the lines of the range; collects issues."""

    def __init__(self, present: set[int], anchor: Mapping[str, Any] | None, max_issues: int):
        self.present = present
        self.max_issues = max_issues
        self.issues: list[Issue] = []
        self.seen: set[int] = set()
        self.links: dict[int, str] = {}  # seq -> hash, for the most recent records
        self.prev_seq = -1
        self.started = False  # a genesis (or anchor) has been seen, or a line with a seq
        self.count = 0
        self.first_seq: int | None = None
        self.last: Mapping[str, Any] | None = None
        if anchor is not None:
            self._remember(anchor)

    def add(self, kind: IssueKind, item: _Line | None, seq: int | None, message: str) -> None:
        if len(self.issues) <= self.max_issues:
            file, line = (item.file, item.line) if item else (None, None)
            self.issues.append(Issue(kind, seq, file, line, message))

    def _remember(self, rec: Mapping[str, Any]) -> None:
        seq: int = rec["seq"]
        self.seen.add(seq)
        self.prev_seq = seq
        self.started = True
        if seq not in self.links:
            self.links[seq] = rec["hash"]
            if len(self.links) > _LINK_WINDOW:
                del self.links[next(iter(self.links))]

    def feed(self, item: _Line) -> None:
        parsed = _parse_line(item.raw)
        rec = parsed.data
        if rec is None:
            raw_seq = _peek_seq(item.raw)
            label = f"seq {raw_seq}: " if raw_seq is not None else ""
            self.add(IssueKind.UNREADABLE, item, raw_seq, f"{label}{parsed.problem}")
            if raw_seq is not None:
                self.seen.add(raw_seq)
                self.prev_seq = raw_seq
                self.started = True
            return
        seq: int = rec["seq"]
        self.count += 1
        self.first_seq = seq if self.first_seq is None else self.first_seq
        if parsed.modified:
            self.add(IssueKind.MODIFIED, item, seq, f"seq {seq}: {parsed.problem}")
        else:
            problem = self._seq_problem(rec) or self._link_problem(rec)
            if problem is not None:
                self.add(problem[0], item, seq, problem[1])
        self._remember(rec)
        self.last = rec

    def _seq_problem(self, rec: Mapping[str, Any]) -> tuple[IssueKind, str] | None:
        seq: int = rec["seq"]
        is_genesis = rec["kind"] == AuditKind.GENESIS.value
        if not self.started:
            if not is_genesis or seq != 0 or rec["prev_hash"] != GENESIS_PREV_HASH:
                return IssueKind.BAD_GENESIS, f"seq {seq}: the log does not start with genesis"
            return None
        if is_genesis:
            return IssueKind.BAD_GENESIS, f"seq {seq}: a second genesis record"
        if seq in self.seen:
            return IssueKind.DUPLICATE, f"seq {seq} appears twice (an inserted or copied record)"
        expected = self.prev_seq + 1
        if seq < expected:
            return IssueKind.REORDERED, f"seq {seq} comes after seq {self.prev_seq}"
        between = range(expected, seq)
        absent = [s for s in between if s not in self.present]
        if absent:
            span = str(absent[0]) if len(absent) == 1 else f"{absent[0]}..{absent[-1]}"
            return IssueKind.MISSING, f"seq {span} missing before seq {seq}"
        later = [s for s in between if s not in self.seen]
        if later:
            return IssueKind.REORDERED, f"seq {seq} comes before seq {later[0]}"
        return None

    def _link_problem(self, rec: Mapping[str, Any]) -> tuple[IssueKind, str] | None:
        seq: int = rec["seq"]
        before = self.links.get(seq - 1)
        if before is not None and rec["prev_hash"] != before:
            return IssueKind.CHAIN_BROKEN, (
                f"seq {seq}: prev_hash does not match the hash of seq {seq - 1}"
            )
        return None


def verify(
    audit_dir: Path,
    *,
    from_date: date | None = None,
    to_date: date | None = None,
    max_issues: int = 100,
) -> VerifyReport:
    """Recompute the chain over the day files in [from_date, to_date] and report every problem.

    With `from_date`, the chain is anchored on the last good record of the files before the
    range (that record itself is trusted). Read-only; never modifies the log.
    """
    all_files = audit_files(audit_dir)
    files = [p for d, p in all_files if _in_range(d, from_date, to_date)]
    earlier = [p for d, p in all_files if from_date is not None and d < from_date]
    anchor = _anchor(earlier)
    present = {s for item in _iter_lines(files) if (s := _peek_seq(item.raw)) is not None}
    v = _Verifier(present, anchor, max_issues)
    for item in _iter_lines(files):
        v.feed(item)
    if v.count == 0 and not v.issues:
        v.add(IssueKind.NO_RECORDS, None, None, "no audit records were found in the range")
    return VerifyReport(
        records=v.count,
        files=tuple(p.name for p in files),
        first_seq=v.first_seq,
        last_seq=v.last["seq"] if v.last is not None else None,
        head_hash=v.last["hash"] if v.last is not None else None,
        anchor_seq=anchor["seq"] if anchor is not None else None,
        issues=tuple(v.issues[:max_issues]),
        truncated=len(v.issues) > max_issues,
    )


def iter_records(
    audit_dir: Path, *, from_date: date | None = None, to_date: date | None = None
) -> Iterator[dict[str, Any]]:
    """Every well-formed record in the date range, in log order. Damaged lines are skipped."""
    files = [p for d, p in audit_files(audit_dir) if _in_range(d, from_date, to_date)]
    for item in _iter_lines(files):
        record = _check_line(item.raw)
        if record is not None:
            yield record


@dataclass(frozen=True, slots=True)
class RecordFilter:
    """Filters for export and tail. None means "any"."""

    kind: str | None = None
    outcome: str | None = None
    principal: str | None = None
    run_id: str | None = None

    def matches(self, rec: Mapping[str, Any]) -> bool:
        decision = rec.get("decision")
        outcome = decision.get("outcome") if isinstance(decision, Mapping) else None
        return (
            (self.kind is None or rec.get("kind") == self.kind)
            and (self.outcome is None or outcome == self.outcome)
            and (self.principal is None or rec.get("principal") == self.principal)
            and (self.run_id is None or rec.get("run_id") == self.run_id)
        )


def tail(audit_dir: Path, n: int = 20, filt: RecordFilter | None = None) -> list[dict[str, Any]]:
    """The last `n` matching well-formed records, oldest first. Reads from the end of the log."""
    filt = filt or RecordFilter()
    found: list[dict[str, Any]] = []
    if n <= 0:
        return found
    for _, path in reversed(audit_files(audit_dir)):
        for raw in _lines_reversed(path):
            record = _check_line(raw)
            if record is not None and filt.matches(record):
                found.append(record)
                if len(found) == n:
                    return found[::-1]
    return found[::-1]


_SEQ_RE = re.compile(rb'"seq":\s*(\d+)')


def _fast_seq(raw: bytes) -> int | None:
    """The seq of a line without a JSON parse when the text names it exactly once."""
    found = _SEQ_RE.findall(raw)
    if len(found) == 1:
        return int(found[0])
    return _peek_seq(raw)  # a nested "seq" key: parse to be sure


def _last_seq(path: Path) -> int | None:
    """The seq of the last readable line of a day file, read from the end. A line must parse
    as JSON: a torn last line (`{"seq": 12` without its end) names no seq, and taking its
    digits would skip a file that still holds newer records."""
    for raw in _lines_reversed(path):
        seq = _peek_seq(raw)
        if seq is not None:
            return seq
    return None


def _first_after(files: Sequence[Path], after_seq: int) -> int:
    """The index of the first day file that may hold a seq above `after_seq`: the one after the
    newest file whose last record is at or below it (0 when there is none)."""
    for i in range(len(files) - 1, -1, -1):
        last = _last_seq(files[i])
        if last is not None and last <= after_seq:
            return i + 1
    return 0


def read_after(
    audit_dir: Path, after_seq: int, limit: int, filt: RecordFilter | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` matching well-formed records with `seq > after_seq`, oldest first.

    Day files whose last record is at or below `after_seq` are not read. Inside a file, old
    lines are skipped by a text scan, and each kept line is parsed once. Stops at `limit`.
    """
    found: list[dict[str, Any]] = []
    if limit <= 0:
        return found
    files = [path for _, path in audit_files(audit_dir)]
    for path in files[_first_after(files, after_seq) :]:
        parts = path.read_bytes().split(b"\n")
        for raw in parts:
            if not raw:
                continue
            seq = _fast_seq(raw)
            if seq is None or seq <= after_seq:
                continue
            parsed = _parse_line(raw)
            record = parsed.data if parsed.problem is None else None
            if record is not None and (filt is None or filt.matches(record)):
                found.append(record)
                if len(found) == limit:
                    return found
    return found


class AuditCursor:
    """`read_after` for a reader that polls the log, like the console's event stream.

    It keeps the day file and the byte offset of the next unread line, so each `read` reads
    only the bytes written since the last one. It moves on to the next day file when one
    appears. In the newest file it never moves past a line without its newline (a record being
    written): that line is read again, whole, next time. In an older file such a line is a
    torn tail the writer has left behind, and it is skipped. When the file it was reading is
    gone, replaced or shorter than its offset (rotated, truncated), the next `read` starts
    afresh like `read_after`, from `after_seq`. Records come out once, oldest first, with
    `seq > after_seq`; `after_seq` follows the last well-formed record read. Not thread-safe:
    one cursor per stream."""

    def __init__(self, audit_dir: Path, after_seq: int) -> None:
        self.audit_dir = audit_dir
        self.after_seq = after_seq
        self.path: Path | None = None  # the day file of the next unread line
        self.offset = 0  # its byte offset in `path`
        self.bytes_read = 0  # every byte read so far (for tests and diagnostics)
        self._ident: tuple[int, int] | None = None  # (st_dev, st_ino) of `path`

    def read(self, limit: int, filt: RecordFilter | None = None) -> list[dict[str, Any]]:
        """Up to `limit` matching well-formed records after the cursor, oldest first."""
        found: list[dict[str, Any]] = []
        files = [path for _, path in audit_files(self.audit_dir)]
        if limit <= 0 or not files:
            return found
        resumed = self._resume(files)
        if resumed is None:  # afresh; the newest file is read even when it is all old, so the
            # cursor takes its place there and the next read starts at its end
            resumed = (min(_first_after(files, self.after_seq), len(files) - 1), 0)
        first, offset = resumed
        for i in range(first, len(files)):
            newest = i == len(files) - 1
            if self._read_file(files[i], offset if i == first else 0, newest, limit, filt, found):
                break
        return found

    def _resume(self, files: list[Path]) -> tuple[int, int] | None:
        """Where the last read stopped, or None when it can't be trusted any more."""
        if self.path is None or self.path not in files:
            return None
        try:
            st = self.path.stat()
        except OSError:
            return None
        if (st.st_dev, st.st_ino) != self._ident or st.st_size < self.offset:
            return None  # replaced or truncated: read afresh
        return files.index(self.path), self.offset

    def _read_file(
        self,
        path: Path,
        offset: int,
        newest: bool,
        limit: int,
        filt: RecordFilter | None,
        found: list[dict[str, Any]],
    ) -> bool:
        """Read `path` from `offset` into `found` and move the cursor. True at `limit`."""
        try:
            with path.open("rb") as fh:
                st = os.fstat(fh.fileno())
                fh.seek(offset)
                data = fh.read()
        except OSError:  # gone between the listing and the read: start afresh next time
            self.path = None
            return False
        self.bytes_read += len(data)
        self.path, self._ident = path, (st.st_dev, st.st_ino)
        pos = offset
        lines = data.split(b"\n")
        tail = lines.pop()  # b"" after a newline, else a line still being written
        for raw in lines:
            pos += len(raw) + 1
            seq = _fast_seq(raw) if raw else None
            if seq is None or seq <= self.after_seq:
                continue
            parsed = _parse_line(raw)
            if parsed.problem is not None or parsed.data is None:
                continue
            self.after_seq = seq
            if filt is None or filt.matches(parsed.data):
                found.append(parsed.data)
                if len(found) == limit:
                    self.offset = pos
                    return True
        self.offset = pos if newest else pos + len(tail)
        return False


CSV_COLUMNS = (
    "seq",
    "ts",
    "kind",
    "event",
    "principal",
    "session_id",
    "run_id",
    "op",
    "device",
    "channel",
    "request_hash",
    "outcome",
    "codes",
    "ok",
    "error_code",
    "approval_id",
    "policy_hash",
    "hash",
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def compact(rec: Mapping[str, Any]) -> dict[str, Any]:
    """The flat summary of a record used by CSV export and `audit tail`."""
    command = _mapping(rec.get("command"))
    decision = _mapping(rec.get("decision"))
    result = _mapping(rec.get("result"))
    reasons = decision.get("reasons") or []
    codes = [r.get("code") for r in reasons if isinstance(r, Mapping)]
    return {
        "seq": rec.get("seq"),
        "ts": rec.get("ts"),
        "kind": rec.get("kind"),
        "event": rec.get("event"),
        "principal": rec.get("principal"),
        "session_id": rec.get("session_id"),
        "run_id": rec.get("run_id"),
        "op": command.get("op"),
        "device": command.get("device"),
        "channel": command.get("channel"),
        "request_hash": command.get("request_hash"),
        "outcome": decision.get("outcome"),
        "codes": ";".join(str(c) for c in codes if c),
        "ok": result.get("ok"),
        "error_code": result.get("error_code"),
        "approval_id": rec.get("approval_id"),
        "policy_hash": rec.get("policy_hash") or decision.get("policy_hash"),
        "hash": rec.get("hash"),
    }


def export(
    audit_dir: Path,
    out: IO[str],
    *,
    fmt: Literal["json", "csv"] = "json",
    from_date: date | None = None,
    to_date: date | None = None,
    filt: RecordFilter | None = None,
) -> int:
    """Write matching records to `out` as a JSON array (full records) or CSV (compact columns).

    JSON is exact. In CSV a text cell starting with = + - @, a tab or a carriage return gets a
    leading "'" so spreadsheets don't evaluate it (`_csv_cell`).

    Returns the number of records written. Damaged lines are skipped; run `verify` for those.
    """
    filt = filt or RecordFilter()
    records = (r for r in iter_records(audit_dir, from_date=from_date, to_date=to_date))
    count = 0
    if fmt == "csv":
        writer = csv.DictWriter(out, fieldnames=CSV_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for rec in records:
            if filt.matches(rec):
                writer.writerow({k: _csv_cell(v) for k, v in compact(rec).items()})
                count += 1
        return count
    out.write("[")
    for rec in records:
        if filt.matches(rec):
            out.write(",\n" if count else "\n")
            out.write(json.dumps(rec, sort_keys=True, ensure_ascii=False))
            count += 1
    out.write("\n]\n" if count else "]\n")
    return count


# A spreadsheet runs a cell starting with one of these as a formula (CSV injection): agent text
# such as an unknown device name must never become one.
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value: Any) -> Any:
    """A CSV cell: '' for None, true/false for booleans, and a string that a spreadsheet would
    read as a formula prefixed with "'" (so `=HYPERLINK(...)` stays text)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value.startswith(CSV_FORMULA_PREFIXES):
        return "'" + value
    return value
