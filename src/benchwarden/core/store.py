"""SQLite persistence for tokens, sessions, approvals, plans, runs, cases, steps, artifacts, events.

`<data_dir>/state.db` (ARCHITECTURE §14, ADR-0006). The store only persists; it never decides.
Callers pass timestamps (from their injected clock), so the store reads no clock.

Thread-safety pattern:
- One `sqlite3` connection per `Store`, opened with `check_same_thread=False` and guarded by a
  re-entrant lock. Every public method takes the lock for one short statement or transaction,
  so calls from the event loop (via `anyio.to_thread`), the watchdog and device workers
  serialize cleanly. No cursor or row object escapes a method.
- Writes run in `BEGIN IMMEDIATE` transactions (the write lock is taken up front, so there is no
  deadlock between two upgrading readers). Reads run in autocommit mode.
- WAL journal, `synchronous=FULL` (the volume is low, and state such as the P5 latch must survive
  a power cut), `foreign_keys=ON`, a 5 s busy timeout.
- One server per data directory (the audit writer lock enforces it); offline CLI readers may open
  the same file concurrently, which WAL allows.

Schema versions live in `PRAGMA user_version`. `MIGRATIONS[i]` upgrades version i to i + 1, inside
one transaction with the version bump, so a failing migration leaves the old schema intact.
A database newer than this code is refused.

Tokens are stored only as `token_hash` (sha256 hex of the secret, see `hash_token`); the
secret itself never reaches the database (INV-14).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Generic, TypeVar

from benchwarden.config.canonical import canonical_json
from benchwarden.core.policy.decision import format_utc
from benchwarden.errors import StoreConflict, StoreError

STATE_DB = "state.db"

# ---------------------------------------------------------------------------- schema
_V1: tuple[str, ...] = (
    """CREATE TABLE tokens (
        id TEXT PRIMARY KEY,
        principal TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        label TEXT,
        created_at TEXT NOT NULL,
        revoked_at TEXT,
        last_used_at TEXT
    )""",
    """CREATE TABLE sessions (
        id TEXT PRIMARY KEY,
        principal TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('stdio', 'http')),
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        ended_at TEXT,
        end_reason TEXT
    )""",
    "CREATE INDEX sessions_principal ON sessions (principal, ended_at)",
    """CREATE TABLE approvals (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('command', 'plan')),
        request_hash TEXT,
        plan_hash TEXT,
        summary TEXT NOT NULL,
        requested_by TEXT NOT NULL,
        session_id TEXT,
        status TEXT NOT NULL
            CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'used')),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        decided_by TEXT,
        decided_at TEXT,
        reason TEXT,
        used_at TEXT,
        CHECK ((kind = 'command' AND request_hash IS NOT NULL AND plan_hash IS NULL)
            OR (kind = 'plan' AND plan_hash IS NOT NULL AND request_hash IS NULL))
    )""",
    "CREATE INDEX approvals_status ON approvals (status, created_at)",
    """CREATE TABLE plans (
        hash TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        source TEXT NOT NULL,
        expanded TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TRIGGER plans_are_immutable BEFORE UPDATE ON plans
    BEGIN SELECT RAISE(ABORT, 'plans are immutable once stored'); END""",
    """CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        plan_hash TEXT NOT NULL REFERENCES plans (hash),
        status TEXT NOT NULL,
        unattended INTEGER NOT NULL CHECK (unattended IN (0, 1)),
        started_by TEXT NOT NULL,
        approval_id TEXT,
        deadline_at TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        counters TEXT NOT NULL,
        error_code TEXT,
        audit_seq_first INTEGER,
        audit_seq_last INTEGER
    )""",
    "CREATE INDEX runs_status ON runs (status, created_at)",
    """CREATE TABLE cases (
        run_id TEXT NOT NULL REFERENCES runs (id),
        idx INTEGER NOT NULL,
        name TEXT NOT NULL,
        instance TEXT NOT NULL,
        status TEXT NOT NULL,
        classification TEXT,
        attempts INTEGER NOT NULL,
        signature TEXT,
        started_at TEXT,
        finished_at TEXT,
        data TEXT NOT NULL,
        PRIMARY KEY (run_id, idx)
    )""",
    """CREATE TABLE steps (
        run_id TEXT NOT NULL,
        case_idx INTEGER NOT NULL,
        attempt INTEGER NOT NULL,
        idx INTEGER NOT NULL,
        step_id TEXT NOT NULL,
        op TEXT,
        status TEXT NOT NULL,
        error_code TEXT,
        started_at TEXT,
        finished_at TEXT,
        audit_seq INTEGER,
        data TEXT NOT NULL,
        PRIMARY KEY (run_id, case_idx, attempt, idx),
        FOREIGN KEY (run_id, case_idx) REFERENCES cases (run_id, idx)
    )""",
    """CREATE TABLE artifacts (
        path TEXT PRIMARY KEY,
        run_id TEXT REFERENCES runs (id),
        size INTEGER NOT NULL CHECK (size >= 0),
        sha256 TEXT NOT NULL,
        media_type TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX artifacts_run ON artifacts (run_id, created_at, path)",
    "CREATE INDEX artifacts_created ON artifacts (created_at, path)",
    """CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        kind TEXT NOT NULL,
        run_id TEXT,
        session_id TEXT,
        audit_seq INTEGER,
        data TEXT NOT NULL
    )""",
)

# Migration 2 (Phase 5): the persistent latch (ADR-0012) and runtime settings (ADR-0017).
_V2: tuple[str, ...] = (
    """CREATE TABLE latch (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        state TEXT NOT NULL CHECK (state IN ('LATCHED', 'SAFE_STATE_FAILED')),
        trigger TEXT NOT NULL,
        reason TEXT NOT NULL,
        at TEXT NOT NULL
    )""",
    """CREATE TABLE runtime (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
)

MIGRATIONS: tuple[tuple[str, ...], ...] = (_V1, _V2)
SCHEMA_VERSION = len(MIGRATIONS)


# ---------------------------------------------------------------------------- rows
def _json_field() -> Any:
    return field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TokenRow:
    id: str
    principal: str
    token_hash: str
    created_at: datetime
    label: str | None = None
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SessionRow:
    id: str
    principal: str
    kind: str  # stdio | http
    created_at: datetime
    last_seen_at: datetime
    ended_at: datetime | None = None
    end_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalRow:
    id: str
    kind: str  # command | plan
    summary: Mapping[str, Any]
    requested_by: str
    status: str  # pending | approved | denied | expired | used
    created_at: datetime
    expires_at: datetime
    request_hash: str | None = None
    plan_hash: str | None = None
    session_id: str | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    reason: str | None = None
    used_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PlanRow:
    hash: str
    name: str
    source: str
    expanded: Mapping[str, Any]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class RunRow:
    id: str
    plan_hash: str
    status: str
    unattended: bool
    started_by: str
    created_at: datetime
    approval_id: str | None = None
    deadline_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    counters: Mapping[str, Any] = _json_field()
    error_code: str | None = None
    audit_seq_first: int | None = None
    audit_seq_last: int | None = None


@dataclass(frozen=True, slots=True)
class CaseRow:
    run_id: str
    idx: int
    name: str
    status: str
    instance: Mapping[str, Any] = _json_field()
    classification: str | None = None
    attempts: int = 0
    signature: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    data: Mapping[str, Any] = _json_field()


@dataclass(frozen=True, slots=True)
class StepRow:
    run_id: str
    case_idx: int
    attempt: int
    idx: int
    step_id: str
    status: str
    op: str | None = None
    error_code: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    audit_seq: int | None = None
    data: Mapping[str, Any] = _json_field()


@dataclass(frozen=True, slots=True)
class ArtifactRow:
    path: str  # relative to the data dir, "/"-separated
    size: int
    sha256: str  # plain hex
    media_type: str
    created_at: datetime
    run_id: str | None = None


@dataclass(frozen=True, slots=True)
class EventRow:
    ts: datetime
    kind: str
    run_id: str | None = None
    session_id: str | None = None
    audit_seq: int | None = None
    data: Mapping[str, Any] = _json_field()
    id: int | None = None  # assigned by the store


@dataclass(frozen=True, slots=True)
class LatchRow:
    """The persisted latch (one row at most). Present = latched until an admin reset."""

    state: str  # LATCHED | SAFE_STATE_FAILED
    trigger: str
    reason: str
    at: datetime


R = TypeVar("R")


@dataclass(frozen=True, slots=True)
class _Table(Generic[R]):
    name: str
    row: type[R]
    key: tuple[str, ...]
    json_cols: frozenset[str] = frozenset()
    time_cols: frozenset[str] = frozenset()
    bool_cols: frozenset[str] = frozenset()

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(f.name for f in fields(self.row))  # type: ignore[arg-type]

    def encode(self, row: R) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name in self.columns:
            value = getattr(row, name)
            if value is None:
                out[name] = None
            elif name in self.json_cols:
                out[name] = canonical_json(dict(value))
            elif name in self.time_cols:
                out[name] = format_utc(value)
            elif name in self.bool_cols:
                out[name] = int(bool(value))
            else:
                out[name] = value
        return out

    def decode(self, values: sqlite3.Row) -> R:
        kwargs: dict[str, Any] = {}
        for name in self.columns:
            value = values[name]
            if value is None:
                kwargs[name] = None
            elif name in self.json_cols:
                kwargs[name] = MappingProxyType(json.loads(value))
            elif name in self.time_cols:
                kwargs[name] = datetime.fromisoformat(value)
            elif name in self.bool_cols:
                kwargs[name] = bool(value)
            else:
                kwargs[name] = value
        return self.row(**kwargs)


def _t(*names: str) -> frozenset[str]:
    return frozenset(names)


TOKENS = _Table(
    "tokens", TokenRow, ("id",), time_cols=_t("created_at", "revoked_at", "last_used_at")
)
SESSIONS = _Table(
    "sessions", SessionRow, ("id",), time_cols=_t("created_at", "last_seen_at", "ended_at")
)
APPROVALS = _Table(
    "approvals",
    ApprovalRow,
    ("id",),
    json_cols=_t("summary"),
    time_cols=_t("created_at", "expires_at", "decided_at", "used_at"),
)
PLANS = _Table("plans", PlanRow, ("hash",), json_cols=_t("expanded"), time_cols=_t("created_at"))
RUNS = _Table(
    "runs",
    RunRow,
    ("id",),
    json_cols=_t("counters"),
    time_cols=_t("deadline_at", "created_at", "started_at", "finished_at"),
    bool_cols=_t("unattended"),
)
CASES = _Table(
    "cases",
    CaseRow,
    ("run_id", "idx"),
    json_cols=_t("instance", "data"),
    time_cols=_t("started_at", "finished_at"),
)
STEPS = _Table(
    "steps",
    StepRow,
    ("run_id", "case_idx", "attempt", "idx"),
    json_cols=_t("data"),
    time_cols=_t("started_at", "finished_at"),
)
ARTIFACTS = _Table("artifacts", ArtifactRow, ("path",), time_cols=_t("created_at"))
EVENTS = _Table("events", EventRow, ("id",), json_cols=_t("data"), time_cols=_t("ts"))


def hash_token(secret: str) -> str:
    """The stored form of a bearer token: sha256 hex. Tokens are high-entropy, so no KDF."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------- the store
def _create_private(path: Path) -> None:
    """Create the database file with mode 0600 on POSIX (it holds token hashes)."""
    if path.exists():
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)


def _migrate(conn: sqlite3.Connection, migrations: Sequence[Sequence[str]]) -> None:
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current > len(migrations):
        raise StoreError(
            f"state.db has schema version {current}, but this BenchWarden supports up to "
            f"{len(migrations)}.",
            hint="Upgrade BenchWarden, or use a separate data directory for the older version.",
        )
    for version in range(current, len(migrations)):
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in migrations[version]:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version + 1}")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


class Store:
    """The operational state store. Open with `Store.open()`; thread-safe (see module doc)."""

    def __init__(self, conn: sqlite3.Connection, path: Path) -> None:
        # Use Store.open().
        self._conn = conn
        self._lock = threading.RLock()
        self.path = path

    @classmethod
    def open(cls, path: Path, *, migrations: Sequence[Sequence[str]] = MIGRATIONS) -> Store:
        """Open (creating if needed) the database at `path` and migrate it to the latest schema.

        Side effects: creates the parent directory and the file, sets WAL mode, runs pending
        migrations. Raises StoreError if the file is unreadable or its schema is newer.
        """
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _create_private(path)
            conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=5.0)
        except (OSError, sqlite3.Error) as exc:
            raise StoreError(
                f"state.db at {path} can't be opened ({exc}).",
                hint="Check that the data directory exists and is writable.",
            ) from exc
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise StoreError(f"state.db can't use WAL mode (got {mode}).")
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("PRAGMA foreign_keys = ON")
            _migrate(conn, migrations)
        except sqlite3.Error as exc:
            conn.close()
            raise StoreError(f"state.db at {path} is unusable ({exc}).") from exc
        except BaseException:
            conn.close()
            raise
        return cls(conn, path)

    @property
    def schema_version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ plumbing
    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StoreError(f"state.db is not writable ({exc}).") from exc
            try:
                yield self._conn
            except sqlite3.IntegrityError as exc:
                self._conn.execute("ROLLBACK")
                raise StoreConflict(f"state.db rejected the change ({exc}).") from exc
            except sqlite3.Error as exc:
                self._conn.execute("ROLLBACK")
                raise StoreError(f"state.db write failed ({exc}).") from exc
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            try:
                return list(self._conn.execute(sql, params))
            except sqlite3.Error as exc:
                raise StoreError(f"state.db read failed ({exc}).") from exc

    def _insert(self, table: _Table[R], row: R) -> None:
        values = table.encode(row)
        cols = [c for c in table.columns if not (c == "id" and values[c] is None)]
        sql = (
            f"INSERT INTO {table.name} ({', '.join(cols)}) "  # noqa: S608 - fixed column names
            f"VALUES ({', '.join('?' for _ in cols)})"
        )
        with self._tx() as conn:
            conn.execute(sql, [values[c] for c in cols])

    def _get(self, table: _Table[R], *key: Any) -> R | None:
        where = " AND ".join(f"{k} = ?" for k in table.key)
        rows = self._query(f"SELECT * FROM {table.name} WHERE {where}", key)  # noqa: S608
        return table.decode(rows[0]) if rows else None

    def _update(
        self,
        table: _Table[R],
        key: Sequence[Any],
        changes: Mapping[str, Any],
        *,
        expect: Mapping[str, Any] | None = None,
    ) -> bool:
        """Update columns of one row; with `expect`, only if those columns still match.

        Returns False if no row matched (missing, or a compare-and-set lost).
        """
        bad = (set(changes) | set(expect or {})) - set(table.columns) | set(changes) & set(
            table.key
        )
        if bad or not changes:
            raise ValueError(f"cannot update {table.name} columns {sorted(bad)}")
        with self._lock:
            current = self._get(table, *key)
            if current is None:
                return False
            return self._update_row(table, current, key, changes, expect)

    def _update_row(
        self,
        table: _Table[R],
        current: R,
        key: Sequence[Any],
        changes: Mapping[str, Any],
        expect: Mapping[str, Any] | None,
    ) -> bool:
        encoded = table.encode(replace(current, **changes))  # type: ignore[type-var]
        sets = ", ".join(f"{c} = ?" for c in changes)
        where = [f"{k} = ?" for k in table.key]
        params: list[Any] = [encoded[c] for c in changes] + list(key)
        if expect:
            probe = table.encode(replace(current, **expect))  # type: ignore[type-var]
            for col in expect:
                where.append(f"{col} IS ?")
                params.append(probe[col])
        sql = f"UPDATE {table.name} SET {sets} WHERE {' AND '.join(where)}"  # noqa: S608
        with self._tx() as conn:
            return conn.execute(sql, params).rowcount == 1

    # ------------------------------------------------------------------ tokens
    def add_token(self, row: TokenRow) -> None:
        """Store a token record (hash only). Raises StoreConflict on a duplicate id or hash."""
        self._insert(TOKENS, row)

    def token_by_hash(self, token_hash: str) -> TokenRow | None:
        rows = self._query("SELECT * FROM tokens WHERE token_hash = ?", (token_hash,))
        return TOKENS.decode(rows[0]) if rows else None

    def get_token(self, token_id: str) -> TokenRow | None:
        return self._get(TOKENS, token_id)

    def list_tokens(self, *, include_revoked: bool = False) -> list[TokenRow]:
        where = "" if include_revoked else " WHERE revoked_at IS NULL"
        rows = self._query(f"SELECT * FROM tokens{where} ORDER BY created_at, id")  # noqa: S608
        return [TOKENS.decode(r) for r in rows]

    def revoke_token(self, token_id: str, at: datetime) -> bool:
        """Revoke an active token. False if it doesn't exist or is already revoked."""
        return self._update(TOKENS, (token_id,), {"revoked_at": at}, expect={"revoked_at": None})

    def touch_token(self, token_id: str, at: datetime) -> bool:
        return self._update(TOKENS, (token_id,), {"last_used_at": at})

    # ------------------------------------------------------------------ sessions
    def add_session(self, row: SessionRow) -> None:
        self._insert(SESSIONS, row)

    def get_session(self, session_id: str) -> SessionRow | None:
        return self._get(SESSIONS, session_id)

    def list_sessions(self, *, active_only: bool = True) -> list[SessionRow]:
        where = " WHERE ended_at IS NULL" if active_only else ""
        rows = self._query(f"SELECT * FROM sessions{where} ORDER BY created_at, id")  # noqa: S608
        return [SESSIONS.decode(r) for r in rows]

    def touch_session(self, session_id: str, at: datetime) -> bool:
        return self._update(SESSIONS, (session_id,), {"last_seen_at": at})

    def end_session(self, session_id: str, at: datetime, reason: str) -> bool:
        """End an open session. False if it doesn't exist or has already ended."""
        return self._update(
            SESSIONS,
            (session_id,),
            {"ended_at": at, "end_reason": reason},
            expect={"ended_at": None},
        )

    # ------------------------------------------------------------------ approvals
    def add_approval(self, row: ApprovalRow) -> None:
        self._insert(APPROVALS, row)

    def get_approval(self, approval_id: str) -> ApprovalRow | None:
        return self._get(APPROVALS, approval_id)

    def list_approvals(self, *, status: str | None = None) -> list[ApprovalRow]:
        if status is None:
            rows = self._query("SELECT * FROM approvals ORDER BY created_at, id")
        else:
            rows = self._query(
                "SELECT * FROM approvals WHERE status = ? ORDER BY created_at, id", (status,)
            )
        return [APPROVALS.decode(r) for r in rows]

    def transition_approval(
        self, approval_id: str, *, from_status: str, to_status: str, **changes: Any
    ) -> bool:
        """Move an approval from one status to another atomically (compare-and-set).

        `changes` may set decided_by, decided_at, reason and used_at. Returns False if the
        approval is missing or no longer in `from_status`, so a single-use approval can't be used
        twice even by racing callers (INV-5).
        """
        allowed = {"decided_by", "decided_at", "reason", "used_at"}
        if set(changes) - allowed:
            raise ValueError(f"cannot change approval fields {sorted(set(changes) - allowed)}")
        return self._update(
            APPROVALS,
            (approval_id,),
            {"status": to_status, **changes},
            expect={"status": from_status},
        )

    # ------------------------------------------------------------------ plans
    def add_plan(self, row: PlanRow) -> PlanRow:
        """Store a plan by hash. Storing the same hash again returns the stored row unchanged."""
        existing = self.get_plan(row.hash)
        if existing is not None:
            return existing
        self._insert(PLANS, row)
        return row

    def get_plan(self, plan_hash: str) -> PlanRow | None:
        return self._get(PLANS, plan_hash)

    # ------------------------------------------------------------------ runs, cases, steps
    def add_run(self, row: RunRow) -> None:
        self._insert(RUNS, row)

    def get_run(self, run_id: str) -> RunRow | None:
        return self._get(RUNS, run_id)

    def list_runs(self, *, status: str | None = None, limit: int = 20) -> list[RunRow]:
        """Newest first."""
        sql = "SELECT * FROM runs"
        params: list[Any] = []
        if status is not None:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(limit)
        return [RUNS.decode(r) for r in self._query(sql, params)]

    def runs_overlapping(self, since: datetime, until: datetime) -> list[RunRow]:
        """Runs that started at or before `until` and had not finished before `since` (still
        running counts), oldest start first. Runs that never started are left out. Times are
        stored by `format_utc` (fixed width, UTC), so text order is time order."""
        sql = (
            "SELECT * FROM runs WHERE started_at IS NOT NULL AND started_at <= ? "
            "AND (finished_at IS NULL OR finished_at >= ?) ORDER BY started_at, id"
        )
        rows = self._query(sql, (format_utc(until), format_utc(since)))
        return [RUNS.decode(r) for r in rows]

    def newest_run_not_in(self, statuses: Sequence[str]) -> RunRow | None:
        """The newest run whose status is none of `statuses` (one query), or None. An empty
        `statuses` excludes nothing: the newest run."""
        where = ""
        if statuses:
            marks = ", ".join("?" for _ in statuses)
            where = f" WHERE status NOT IN ({marks})"
        order = " ORDER BY created_at DESC, id DESC LIMIT 1"
        sql = f"SELECT * FROM runs{where}{order}"  # noqa: S608 - placeholders only
        rows = self._query(sql, list(statuses))
        return RUNS.decode(rows[0]) if rows else None

    def update_run(self, run_id: str, *, expect_status: str | None = None, **changes: Any) -> bool:
        """Update run columns; with `expect_status`, only if the run is still in that status."""
        expect = {"status": expect_status} if expect_status is not None else None
        return self._update(RUNS, (run_id,), changes, expect=expect)

    def put_case(self, row: CaseRow) -> None:
        """Insert or replace one case row."""
        values = CASES.encode(row)
        cols = CASES.columns
        sql = (
            f"INSERT OR REPLACE INTO cases ({', '.join(cols)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in cols)})"
        )
        with self._tx() as conn:
            conn.execute(sql, [values[c] for c in cols])

    def list_cases(self, run_id: str) -> list[CaseRow]:
        rows = self._query("SELECT * FROM cases WHERE run_id = ? ORDER BY idx", (run_id,))
        return [CASES.decode(r) for r in rows]

    def add_step(self, row: StepRow) -> None:
        self._insert(STEPS, row)

    def list_steps(self, run_id: str, case_idx: int | None = None) -> list[StepRow]:
        sql = "SELECT * FROM steps WHERE run_id = ?"
        params: list[Any] = [run_id]
        if case_idx is not None:
            sql += " AND case_idx = ?"
            params.append(case_idx)
        sql += " ORDER BY case_idx, attempt, idx"
        return [STEPS.decode(r) for r in self._query(sql, params)]

    # ------------------------------------------------------------------ artifacts
    def add_artifact(self, row: ArtifactRow) -> None:
        self._insert(ARTIFACTS, row)

    def put_artifact(self, row: ArtifactRow) -> None:
        """Insert or replace an artifact row (regenerated reports)."""
        values = ARTIFACTS.encode(row)
        cols = list(ARTIFACTS.columns)
        sql = (
            f"INSERT OR REPLACE INTO artifacts ({', '.join(cols)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in cols)})"
        )
        with self._tx() as conn:
            conn.execute(sql, [values[c] for c in cols])

    def get_artifact(self, path: str) -> ArtifactRow | None:
        return self._get(ARTIFACTS, path)

    def list_artifacts(
        self,
        *,
        run_id: str | None = None,
        after: tuple[datetime, str] | None = None,
        limit: int = 50,
    ) -> list[ArtifactRow]:
        """Artifacts ordered by (created_at, path), starting after the (created_at, path) key."""
        where: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            where.append("run_id = ?")
            params.append(run_id)
        if after is not None:
            where.append("(created_at, path) > (?, ?)")
            params.extend((format_utc(after[0]), after[1]))
        sql = "SELECT * FROM artifacts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, path LIMIT ?"
        params.append(limit)
        return [ARTIFACTS.decode(r) for r in self._query(sql, params)]

    # ------------------------------------------------------------------ events
    def add_event(self, row: EventRow) -> int:
        """Append an event and return its id."""
        values = EVENTS.encode(row)
        cols = [c for c in EVENTS.columns if c != "id"]
        sql = (
            f"INSERT INTO events ({', '.join(cols)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in cols)})"
        )
        with self._tx() as conn:
            cur = conn.execute(sql, [values[c] for c in cols])
            return int(cur.lastrowid or 0)

    def list_events(
        self, *, after_id: int = 0, kind: str | None = None, limit: int = 100
    ) -> list[EventRow]:
        sql = "SELECT * FROM events WHERE id > ?"
        params: list[Any] = [after_id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY id LIMIT ?"
        params.append(limit)
        return [EVENTS.decode(r) for r in self._query(sql, params)]

    # ------------------------------------------------------------------ latch (ADR-0012)
    def get_latch(self) -> LatchRow | None:
        """The persisted latch, if any. Raises StoreError if it can't be read (callers latch)."""
        rows = self._query("SELECT state, trigger, reason, at FROM latch WHERE id = 1")
        if not rows:
            return None
        r = rows[0]
        return LatchRow(r["state"], r["trigger"], r["reason"], datetime.fromisoformat(r["at"]))

    def set_latch(self, row: LatchRow) -> None:
        """Persist (or replace) the latch. Side effect: one fsynced write (synchronous=FULL)."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO latch (id, state, trigger, reason, at) "
                "VALUES (1, ?, ?, ?, ?)",
                (row.state, row.trigger, row.reason, format_utc(row.at)),
            )

    def clear_latch(self) -> bool:
        """Remove the latch (admin reset). False if there was none."""
        with self._tx() as conn:
            return conn.execute("DELETE FROM latch WHERE id = 1").rowcount == 1

    # ------------------------------------------------------------------ runtime settings
    def get_runtime(self, key: str) -> Any:
        rows = self._query("SELECT value FROM runtime WHERE key = ?", (key,))
        return json.loads(rows[0]["value"]) if rows else None

    def set_runtime(self, key: str, value: Any) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO runtime (key, value) VALUES (?, ?)",
                (key, canonical_json(value)),
            )

    def delete_runtime(self, key: str) -> bool:
        with self._tx() as conn:
            return conn.execute("DELETE FROM runtime WHERE key = ?", (key,)).rowcount == 1


def state_db_path(data_dir: Path) -> Path:
    return data_dir / STATE_DB
