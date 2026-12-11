"""SQLite state store: migrations, CRUD per table, immutability, compare-and-set, threads."""

from __future__ import annotations

import sqlite3
import stat
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from benchwarden.core.store import (
    MIGRATIONS,
    SCHEMA_VERSION,
    ApprovalRow,
    ArtifactRow,
    CaseRow,
    EventRow,
    PlanRow,
    RunRow,
    SessionRow,
    StepRow,
    Store,
    TokenRow,
    hash_token,
    state_db_path,
)
from benchwarden.errors import StoreConflict, StoreError

T0 = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)
PLAN_HASH = "sha256:" + "11" * 32


@pytest.fixture
def store(tmp_path: Path) -> Store:
    with Store.open(state_db_path(tmp_path)) as s:
        yield s  # type: ignore[misc]


def plan(store: Store) -> PlanRow:
    return store.add_plan(PlanRow(PLAN_HASH, "quick-smoke", "kind: Plan\n", {"cases": [1, 2]}, T0))


def run(store: Store, run_id: str = "run_00000001") -> RunRow:
    plan(store)
    row = RunRow(run_id, PLAN_HASH, "created", True, "agent1", T0, counters={"passed": 0})
    store.add_run(row)
    return row


# ---------------------------------------------------------------- opening and migrations
def test_fresh_database_is_at_the_latest_schema(tmp_path: Path) -> None:
    path = state_db_path(tmp_path / "data")
    with Store.open(path) as store:
        assert store.schema_version == SCHEMA_VERSION == len(MIGRATIONS)
        assert store.path == path
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "tokens",
        "sessions",
        "approvals",
        "plans",
        "runs",
        "cases",
        "steps",
        "artifacts",
        "events",
    } <= tables
    conn.close()


def test_reopen_keeps_data_and_runs_no_migration_twice(tmp_path: Path) -> None:
    path = state_db_path(tmp_path)
    with Store.open(path) as store:
        store.add_session(SessionRow("ses_00000001", "agent1", "stdio", T0, T0))
    with Store.open(path) as store:
        assert store.get_session("ses_00000001") is not None
        assert store.schema_version == SCHEMA_VERSION


def test_pending_migration_is_applied(tmp_path: Path) -> None:
    path = state_db_path(tmp_path)
    Store.open(path).close()
    v2 = (*MIGRATIONS, ("CREATE TABLE next_feature (id INTEGER PRIMARY KEY, x TEXT NOT NULL)",))
    with Store.open(path, migrations=v2) as store:
        assert store.schema_version == SCHEMA_VERSION + 1


def test_failing_migration_rolls_back(tmp_path: Path) -> None:
    path = state_db_path(tmp_path)
    Store.open(path).close()
    bad = (*MIGRATIONS, ("CREATE TABLE extra (x INTEGER)", "THIS IS NOT SQL"))
    with pytest.raises(StoreError, match="unusable"):
        Store.open(path, migrations=bad)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert "extra" not in names
    conn.close()


def test_migration_interrupted_by_a_non_sqlite_error_rolls_back(tmp_path: Path) -> None:
    class Boom(Exception):
        pass

    class Exploding(tuple[str, ...]):
        def __iter__(self):  # type: ignore[no-untyped-def]
            yield "CREATE TABLE half (x INTEGER)"
            raise Boom

    path = state_db_path(tmp_path)
    with pytest.raises(Boom):
        Store.open(path, migrations=(Exploding(),))
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    conn.close()


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    path = state_db_path(tmp_path)
    Store.open(path).close()
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
    conn.close()
    with pytest.raises(StoreError, match="supports up to") as err:
        Store.open(path)
    assert err.value.hint and "Upgrade BenchWarden" in err.value.hint


def test_garbage_file_is_refused(tmp_path: Path) -> None:
    path = state_db_path(tmp_path)
    path.write_bytes(b"this is not a database at all" * 100)
    with pytest.raises(StoreError, match="unusable"):
        Store.open(path)


def test_unopenable_path_is_refused(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(StoreError, match="can't be opened") as err:
        Store.open(blocker / "state.db")
    assert err.value.hint and "writable" in err.value.hint


def test_non_wal_journal_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = sqlite3.connect

    class Conn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self.inner = inner
            self.closed = False

        def __getattr__(self, name: str) -> object:
            return getattr(self.inner, name)

        def __setattr__(self, name: str, value: object) -> None:
            if name in ("inner", "closed"):
                object.__setattr__(self, name, value)
            else:
                setattr(self.inner, name, value)

        def execute(self, sql: str, *args: object) -> object:
            if sql.startswith("PRAGMA journal_mode"):
                return self.inner.execute("SELECT 'delete'")
            return self.inner.execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: Conn(real_connect(*a, **k)))
    with pytest.raises(StoreError, match="WAL"):
        Store.open(state_db_path(tmp_path))


@pytest.mark.posix_only
def test_database_file_is_private(tmp_path: Path) -> None:
    path = state_db_path(tmp_path)
    Store.open(path).close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ---------------------------------------------------------------- tokens
def test_tokens_store_only_the_hash(store: Store) -> None:
    secret = "bwt_example_secret_value"  # noqa: S105 - a test value
    row = TokenRow("tok_00000001", "agent1", hash_token(secret), T0, label="ci")
    store.add_token(row)
    assert store.token_by_hash(hash_token(secret)) == row
    assert store.token_by_hash(hash_token("other")) is None
    assert store.get_token("tok_00000001") == row
    raw = Path(store.path).read_bytes() + store.path.with_name("state.db-wal").read_bytes()
    assert secret.encode() not in raw
    assert len(row.token_hash) == 64


def test_token_revocation_and_listing(store: Store) -> None:
    store.add_token(TokenRow("tok_00000001", "a", hash_token("1"), T0))
    store.add_token(TokenRow("tok_00000002", "b", hash_token("2"), T0 + timedelta(seconds=1)))
    assert store.revoke_token("tok_00000001", T0)
    assert not store.revoke_token("tok_00000001", T0)  # already revoked
    assert not store.revoke_token("tok_99999999", T0)  # unknown
    assert [t.id for t in store.list_tokens()] == ["tok_00000002"]
    assert [t.id for t in store.list_tokens(include_revoked=True)] == [
        "tok_00000001",
        "tok_00000002",
    ]
    assert store.touch_token("tok_00000002", T0 + timedelta(hours=1))
    token = store.get_token("tok_00000002")
    assert token is not None and token.last_used_at == T0 + timedelta(hours=1)


def test_duplicate_token_hash_conflicts(store: Store) -> None:
    store.add_token(TokenRow("tok_00000001", "a", hash_token("same"), T0))
    with pytest.raises(StoreConflict):
        store.add_token(TokenRow("tok_00000002", "b", hash_token("same"), T0))


# ---------------------------------------------------------------- sessions
def test_session_lifecycle(store: Store) -> None:
    store.add_session(SessionRow("ses_00000001", "agent1", "http", T0, T0))
    store.add_session(SessionRow("ses_00000002", "agent2", "stdio", T0, T0))
    assert store.touch_session("ses_00000001", T0 + timedelta(seconds=5))
    assert store.end_session("ses_00000001", T0 + timedelta(seconds=9), "released")
    assert not store.end_session("ses_00000001", T0, "again")
    assert not store.touch_session("ses_99999999", T0)
    ended = store.get_session("ses_00000001")
    assert ended is not None
    assert (ended.end_reason, ended.last_seen_at) == ("released", T0 + timedelta(seconds=5))
    assert [s.id for s in store.list_sessions()] == ["ses_00000002"]
    assert len(store.list_sessions(active_only=False)) == 2
    assert store.get_session("ses_99999999") is None


def test_session_kind_is_checked(store: Store) -> None:
    with pytest.raises(StoreConflict):
        store.add_session(SessionRow("ses_00000001", "a", "carrier-pigeon", T0, T0))


def test_duplicate_id_conflicts(store: Store) -> None:
    store.add_session(SessionRow("ses_00000001", "a", "stdio", T0, T0))
    with pytest.raises(StoreConflict, match="rejected"):
        store.add_session(SessionRow("ses_00000001", "b", "stdio", T0, T0))


# ---------------------------------------------------------------- approvals
def approval(**kw: object) -> ApprovalRow:
    base: dict[str, object] = {
        "id": "apr_7f3a2c1e",
        "kind": "command",
        "summary": {"op": "action.run", "name": "flash_ecu"},
        "requested_by": "agent1",
        "status": "pending",
        "created_at": T0,
        "expires_at": T0 + timedelta(minutes=15),
        "request_hash": "sha256:" + "aa" * 32,
    }
    base.update(kw)
    return ApprovalRow(**base)  # type: ignore[arg-type]


def test_approval_round_trip(store: Store) -> None:
    row = approval()
    store.add_approval(row)
    got = store.get_approval(row.id)
    assert got == row
    assert got is not None and dict(got.summary) == {"op": "action.run", "name": "flash_ecu"}
    assert got.expires_at.tzinfo is not None


def test_approval_is_single_use_by_compare_and_set(store: Store) -> None:
    store.add_approval(approval())
    later = T0 + timedelta(minutes=1)
    assert store.transition_approval(
        "apr_7f3a2c1e",
        from_status="pending",
        to_status="approved",
        decided_by="lab-admin",
        decided_at=later,
    )
    assert store.transition_approval(
        "apr_7f3a2c1e", from_status="approved", to_status="used", used_at=later
    )
    assert not store.transition_approval(
        "apr_7f3a2c1e", from_status="approved", to_status="used", used_at=later
    )
    row = store.get_approval("apr_7f3a2c1e")
    assert row is not None
    assert (row.status, row.decided_by, row.used_at) == ("used", "lab-admin", later)
    assert not store.transition_approval("apr_00000000", from_status="pending", to_status="denied")


def test_racing_approval_use_succeeds_once(store: Store) -> None:
    store.add_approval(approval(status="approved"))
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def use() -> None:
        barrier.wait()
        results.append(
            store.transition_approval("apr_7f3a2c1e", from_status="approved", to_status="used")
        )

    threads = [threading.Thread(target=use) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1


def test_approval_transition_rejects_other_fields(store: Store) -> None:
    store.add_approval(approval())
    with pytest.raises(ValueError, match="request_hash"):
        store.transition_approval(
            "apr_7f3a2c1e", from_status="pending", to_status="approved", request_hash="x"
        )


def test_approval_kind_needs_its_hash(store: Store) -> None:
    with pytest.raises(StoreConflict):
        store.add_approval(approval(kind="plan"))  # plan approval with a request_hash
    with pytest.raises(StoreConflict):
        store.add_approval(approval(status="maybe"))


def test_list_approvals_by_status(store: Store) -> None:
    store.add_approval(approval())
    store.add_approval(
        approval(
            id="apr_00000002",
            kind="plan",
            request_hash=None,
            plan_hash=PLAN_HASH,
            status="denied",
            created_at=T0 + timedelta(seconds=1),
        )
    )
    assert [a.id for a in store.list_approvals()] == ["apr_7f3a2c1e", "apr_00000002"]
    assert [a.id for a in store.list_approvals(status="denied")] == ["apr_00000002"]


# ---------------------------------------------------------------- plans
def test_plans_are_stored_once_and_immutable(store: Store) -> None:
    first = plan(store)
    again = store.add_plan(PlanRow(PLAN_HASH, "renamed", "other", {}, T0 + timedelta(days=1)))
    assert again == first
    assert store.get_plan(PLAN_HASH) == first
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        store._conn.execute("UPDATE plans SET name = 'x'")
    assert store.get_plan("sha256:" + "00" * 32) is None


# ---------------------------------------------------------------- runs, cases, steps
def test_run_round_trip_and_update(store: Store) -> None:
    row = run(store)
    assert store.get_run(row.id) == row
    assert store.update_run(row.id, expect_status="created", status="running", started_at=T0)
    assert not store.update_run(row.id, expect_status="created", status="running")
    assert store.update_run(row.id, counters={"passed": 3}, audit_seq_last=99)
    got = store.get_run(row.id)
    assert got is not None
    assert (got.status, got.started_at, dict(got.counters), got.unattended) == (
        "running",
        T0,
        {"passed": 3},
        True,
    )
    assert not store.update_run("run_99999999", status="x")


def test_update_rejects_unknown_and_key_columns(store: Store) -> None:
    row = run(store)
    with pytest.raises(ValueError, match="nonsense"):
        store.update_run(row.id, nonsense=1)
    with pytest.raises(ValueError, match="id"):
        store.update_run(row.id, id="run_00000002")
    with pytest.raises(ValueError):
        store.update_run(row.id)


def test_run_needs_a_stored_plan(store: Store) -> None:
    with pytest.raises(StoreConflict):
        store.add_run(RunRow("run_00000001", "sha256:" + "99" * 32, "created", False, "a", T0))


def test_list_runs_newest_first(store: Store) -> None:
    plan(store)
    for i in range(3):
        store.add_run(
            RunRow(
                f"run_0000000{i}",
                PLAN_HASH,
                "finished" if i else "aborted",
                False,
                "a",
                T0 + timedelta(minutes=i),
            )
        )
    assert [r.id for r in store.list_runs()] == ["run_00000002", "run_00000001", "run_00000000"]
    assert [r.id for r in store.list_runs(status="aborted")] == ["run_00000000"]
    assert len(store.list_runs(limit=1)) == 1


def test_newest_run_not_in(store: Store) -> None:
    assert store.newest_run_not_in([]) is None  # no runs at all
    plan(store)
    for i, status in enumerate(("running", "completed", "aborted")):
        store.add_run(
            RunRow(f"run_0000000{i}", PLAN_HASH, status, False, "a", T0 + timedelta(minutes=i))
        )
    newest = store.newest_run_not_in([])  # excludes nothing: the newest run
    assert newest is not None and newest.id == "run_00000002"
    active = store.newest_run_not_in(["completed", "aborted"])
    assert active is not None and active.id == "run_00000000"
    assert store.newest_run_not_in(["running", "completed", "aborted"]) is None


def test_cases_and_steps(store: Store) -> None:
    row = run(store)
    case = CaseRow(row.id, 0, "boot@9V", "running", instance={"voltage": 9.0})
    store.put_case(case)
    store.put_case(CaseRow(row.id, 1, "boot@12V", "pending", instance={"voltage": 12.0}))
    store.put_case(CaseRow(row.id, 0, "boot@9V", "flaky", instance={"voltage": 9.0}, attempts=2))
    cases = store.list_cases(row.id)
    assert [(c.idx, c.status, c.attempts) for c in cases] == [(0, "flaky", 2), (1, "pending", 0)]
    store.add_step(StepRow(row.id, 0, 1, 0, "power_on", "failed", op="psu.output", audit_seq=7))
    store.add_step(StepRow(row.id, 0, 2, 0, "power_on", "passed", op="psu.output"))
    store.add_step(StepRow(row.id, 1, 1, 0, "power_on", "passed", data={"v": 12.01}))
    assert [(s.case_idx, s.attempt) for s in store.list_steps(row.id)] == [(0, 1), (0, 2), (1, 1)]
    assert [s.status for s in store.list_steps(row.id, case_idx=0)] == ["failed", "passed"]
    assert dict(store.list_steps(row.id, case_idx=1)[0].data) == {"v": 12.01}


def test_step_needs_its_case(store: Store) -> None:
    row = run(store)
    with pytest.raises(StoreConflict):
        store.add_step(StepRow(row.id, 5, 1, 0, "x", "passed"))


# ---------------------------------------------------------------- artifacts
def test_artifacts_page_in_order(store: Store) -> None:
    row = run(store)
    for i in range(5):
        store.add_artifact(
            ArtifactRow(
                f"runs/{row.id}/artifacts/t{i}.asc",
                i * 10,
                "ab" * 32,
                "text/plain",
                T0 + timedelta(seconds=i),
                run_id=row.id,
            )
        )
    store.add_artifact(ArtifactRow("captures/agent1/x.asc", 1, "cd" * 32, "text/plain", T0))
    page1 = store.list_artifacts(run_id=row.id, limit=2)
    assert [a.path.rsplit("/", 1)[1] for a in page1] == ["t0.asc", "t1.asc"]
    page2 = store.list_artifacts(
        run_id=row.id, after=(page1[-1].created_at, page1[-1].path), limit=10
    )
    assert [a.path.rsplit("/", 1)[1] for a in page2] == ["t2.asc", "t3.asc", "t4.asc"]
    assert len(store.list_artifacts()) == 6
    assert store.get_artifact("captures/agent1/x.asc") is not None
    assert store.get_artifact("nope") is None


def test_artifact_size_is_checked(store: Store) -> None:
    with pytest.raises(StoreConflict):
        store.add_artifact(ArtifactRow("a", -1, "00", "text/plain", T0))


# ---------------------------------------------------------------- events
def test_events_append_and_page(store: Store) -> None:
    ids = [
        store.add_event(EventRow(T0, "safe_state", data={"trigger": "boot"})),
        store.add_event(EventRow(T0, "approval_requested", session_id="ses_00000001")),
        store.add_event(EventRow(T0, "safe_state", audit_seq=12)),
    ]
    assert ids == [1, 2, 3]
    assert [e.id for e in store.list_events()] == [1, 2, 3]
    assert [e.id for e in store.list_events(after_id=1, kind="safe_state")] == [3]
    assert dict(store.list_events(limit=1)[0].data) == {"trigger": "boot"}


# ---------------------------------------------------------------- errors and threads
def test_errors_are_wrapped(store: Store) -> None:
    with pytest.raises(StoreError, match="read failed"):
        store._query("SELECT * FROM no_such_table")
    store.close()
    with pytest.raises(StoreError, match="not writable"):
        store.add_event(EventRow(T0, "x"))


def test_non_sqlite_error_in_a_transaction_rolls_back(store: Store) -> None:
    with pytest.raises(RuntimeError), store._tx() as conn:
        conn.execute("INSERT INTO events (ts, kind, data) VALUES ('t', 'k', '{}')")
        raise RuntimeError("caller failed")
    assert store.list_events() == []


def test_sqlite_operational_error_in_a_transaction(store: Store) -> None:
    with pytest.raises(StoreError, match="write failed"), store._tx() as conn:
        conn.execute("INSERT INTO nowhere VALUES (1)")


def test_concurrent_writers(store: Store) -> None:
    def work(n: int) -> None:
        for i in range(25):
            store.add_event(EventRow(T0, f"k{n}", data={"i": i}))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(store.list_events(limit=1000)) == 100


# ---------------------------------------------------------------- migration 2: latch + runtime
def test_schema_has_latch_and_runtime(store: Store) -> None:
    assert store.schema_version == 2


def test_latch_round_trip(store: Store) -> None:
    from benchwarden.core.store import LatchRow

    assert store.get_latch() is None
    row = LatchRow("LATCHED", "driver_fault", "psu1 timed out 3 times", T0)
    store.set_latch(row)
    assert store.get_latch() == row
    store.set_latch(LatchRow("SAFE_STATE_FAILED", "boot", "psu1 output did not turn off", T0))
    got = store.get_latch()
    assert got is not None and got.state == "SAFE_STATE_FAILED"  # one row, replaced
    assert store.clear_latch()
    assert not store.clear_latch()
    assert store.get_latch() is None


def test_latch_state_is_checked(store: Store) -> None:
    from benchwarden.core.store import LatchRow

    with pytest.raises(StoreConflict):
        store.set_latch(LatchRow("NORMAL", "boot", "", T0))


def test_latch_survives_reopen(tmp_path: Path) -> None:
    from benchwarden.core.store import LatchRow

    path = state_db_path(tmp_path)
    with Store.open(path) as s:
        s.set_latch(LatchRow("LATCHED", "manual_agent", "e-stop", T0))
    with Store.open(path) as s:
        latch = s.get_latch()
        assert latch is not None and latch.trigger == "manual_agent"


def test_runtime_values(store: Store) -> None:
    assert store.get_runtime("mode") is None
    store.set_runtime("mode", "observe")
    store.set_runtime("mode", "assisted")
    assert store.get_runtime("mode") == "assisted"
    store.set_runtime("limits", {"a": [1, 2]})
    assert store.get_runtime("limits") == {"a": [1, 2]}
    assert store.delete_runtime("mode")
    assert not store.delete_runtime("mode")
    assert store.get_runtime("mode") is None


def test_migration_from_version_1(tmp_path: Path) -> None:
    path = state_db_path(tmp_path)
    with Store.open(path, migrations=MIGRATIONS[:1]) as s:
        assert s.schema_version == 1
        s.add_session(SessionRow("ses_00000001", "a", "stdio", T0, T0))
    with Store.open(path) as s:
        assert s.schema_version == 2
        assert s.get_session("ses_00000001") is not None
        assert s.get_latch() is None
