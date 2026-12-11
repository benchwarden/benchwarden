"""ArtifactStore: path confinement (SEC-3), atomic writes, sha256, bounded and paginated reads."""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from benchwarden.clock import FakeClock
from benchwarden.core.artifacts import (
    DEFAULT_READ_BYTES,
    MAX_READ_BYTES,
    ArtifactStore,
    confine,
)
from benchwarden.core.store import PlanRow, RunRow, Store, state_db_path
from benchwarden.errors import ArtifactError, ArtifactNotFound, ReasonCode

T0 = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)
RUN = "run_0000abcd"
TRACE = f"runs/{RUN}/artifacts/case1/trace.asc"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    path = tmp_path / ".benchwarden"
    path.mkdir()
    return path


@pytest.fixture
def store(data_dir: Path) -> Store:
    with Store.open(state_db_path(data_dir)) as s:
        s.add_plan(PlanRow("sha256:p", "p", "src", {}, T0))
        s.add_run(RunRow(RUN, "sha256:p", "running", False, "agent1", T0))
        yield s  # type: ignore[misc]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


@pytest.fixture
def artifacts(data_dir: Path, store: Store, clock: FakeClock) -> ArtifactStore:
    return ArtifactStore(data_dir, store, clock)


def symlink(link: Path, target: Path, *, is_dir: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:  # Windows without the symlink privilege
        pytest.skip(f"cannot create symlinks here: {exc}")


# ---------------------------------------------------------------- confinement (SEC-3)
@pytest.mark.parametrize(
    "rel",
    [
        "",
        "../secrets/admin.token",
        "runs/../secrets/admin.token",
        f"runs/{RUN}/../../state.db",
        "runs/./x",
        "runs//x",
        "runs/x/",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "C:foo",
        "runs\\..\\secrets\\admin.token",
        "runs/x\x00.asc",
        "runs/trace.asc:stream",
        "\\\\server\\share\\x",
    ],
)
def test_traversal_spellings_are_rejected(artifacts: ArtifactStore, rel: str) -> None:
    with pytest.raises(ArtifactError) as err:
        artifacts.resolve(rel)
    assert err.value.code is ReasonCode.INVALID_PARAMS


@pytest.mark.parametrize(
    "rel",
    ["secrets/admin.token", "state.db", "audit/audit-2026-10-02.jsonl", "run/server.json", "runs"],
)
def test_only_artifact_roots_are_reachable(
    artifacts: ArtifactStore, data_dir: Path, rel: str
) -> None:
    (data_dir / "secrets").mkdir()
    (data_dir / "secrets" / "admin.token").write_text("bwt_super_secret")
    with pytest.raises(ArtifactError, match="not under an artifact directory"):
        artifacts.read(rel)


def test_symlink_pointing_outside_is_rejected(artifacts: ArtifactStore, data_dir: Path) -> None:
    (data_dir / "secrets").mkdir()
    (data_dir / "secrets" / "admin.token").write_text("bwt_super_secret")
    run_dir = data_dir / "runs" / RUN
    run_dir.mkdir(parents=True)
    symlink(run_dir / "token.txt", data_dir / "secrets" / "admin.token")
    with pytest.raises(ArtifactError, match="leads outside"):
        artifacts.read(f"runs/{RUN}/token.txt")


def test_symlinked_directory_pointing_outside_is_rejected(
    artifacts: ArtifactStore, data_dir: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x.txt").write_text("outside")
    (data_dir / "runs").mkdir()
    symlink(data_dir / "runs" / RUN, outside, is_dir=True)
    with pytest.raises(ArtifactError, match="leads outside"):
        artifacts.read(f"runs/{RUN}/x.txt")
    with pytest.raises(ArtifactError, match="leads outside"):
        artifacts.write(f"runs/{RUN}/new.txt", b"x")
    assert not (outside / "new.txt").exists()


def test_symlink_from_runs_into_captures_is_rejected(
    artifacts: ArtifactStore, data_dir: Path
) -> None:
    artifacts.write("captures/agent1/c.asc", b"frames")
    (data_dir / "runs").mkdir()
    symlink(data_dir / "runs" / "c.asc", data_dir / "captures" / "agent1" / "c.asc")
    with pytest.raises(ArtifactError, match="leads outside runs/"):
        artifacts.read("runs/c.asc")


def test_symlink_inside_the_root_is_allowed(artifacts: ArtifactStore, data_dir: Path) -> None:
    artifacts.write(TRACE, b"date Thu Oct 2\n", run_id=RUN)
    symlink(data_dir / "runs" / "latest", data_dir / "runs" / RUN, is_dir=True)
    assert artifacts.read("runs/latest/artifacts/case1/trace.asc").data == b"date Thu Oct 2\n"


def test_root_itself_may_be_a_symlink(
    artifacts: ArtifactStore, data_dir: Path, tmp_path: Path
) -> None:
    big_disk = tmp_path / "big-disk-runs"
    big_disk.mkdir()
    symlink(data_dir / "runs", big_disk, is_dir=True)
    artifacts.write(TRACE, b"ok", run_id=RUN)
    assert (big_disk / RUN / "artifacts" / "case1" / "trace.asc").read_bytes() == b"ok"
    assert artifacts.read(TRACE).data == b"ok"


def test_confine_returns_the_resolved_path(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    assert confine(tmp_path, "a/b.txt") == (tmp_path / "a" / "b.txt").resolve()
    with pytest.raises(ArtifactError, match=r"'\.\.'"):
        confine(tmp_path, "a/../../b")


# ---------------------------------------------------------------- writing
def test_write_registers_size_and_sha256(
    artifacts: ArtifactStore, store: Store, data_dir: Path
) -> None:
    data = b"date Thu Oct 2 12:00:00 2026\nbase hex timestamps absolute\n"
    row = artifacts.write(TRACE, data, run_id=RUN)
    assert row.path == TRACE
    assert row.size == len(data)
    assert row.sha256 == hashlib.sha256(data).hexdigest()
    assert row.media_type == "text/plain"
    assert row.created_at == T0
    assert row.run_id == RUN
    assert store.get_artifact(TRACE) == row
    assert artifacts.info(TRACE) == row
    assert (data_dir / TRACE).read_bytes() == data
    assert artifacts.sha256(TRACE) == row.sha256


def test_streaming_write(artifacts: ArtifactStore) -> None:
    with artifacts.open_write("captures/agent1/psu.csv", media_type="text/csv") as out:
        for i in range(1000):
            out.write(f"{i},12.0,0.5\n".encode())
    row = artifacts.info("captures/agent1/psu.csv")
    assert row is not None
    assert row.media_type == "text/csv"
    assert row.run_id is None
    assert artifacts.sha256("captures/agent1/psu.csv") == row.sha256


def test_failed_write_leaves_nothing(artifacts: ArtifactStore, data_dir: Path) -> None:
    with pytest.raises(RuntimeError), artifacts.open_write(TRACE) as out:
        out.write(b"partial")
        raise RuntimeError("capture failed")
    assert artifacts.info(TRACE) is None
    leftovers = list((data_dir / "runs").rglob("*"))
    assert all(p.is_dir() for p in leftovers)


def test_artifacts_are_never_replaced(artifacts: ArtifactStore) -> None:
    artifacts.write(TRACE, b"first", run_id=RUN)
    with pytest.raises(ArtifactError, match="already exists"):
        artifacts.write(TRACE, b"second", run_id=RUN)
    assert artifacts.read(TRACE).data == b"first"


@pytest.mark.parametrize(
    ("name", "media_type"),
    [
        ("a.asc", "text/plain"),
        ("a.log", "text/plain"),
        ("a.json", "application/json"),
        ("a.blf", "application/octet-stream"),
    ],
)
def test_media_type_guess(artifacts: ArtifactStore, name: str, media_type: str) -> None:
    assert artifacts.write(f"captures/x/{name}", b"x").media_type == media_type


# ---------------------------------------------------------------- reading
def test_bounded_paginated_read(artifacts: ArtifactStore) -> None:
    data = bytes(range(256)) * 300  # 76800 bytes
    artifacts.write(TRACE, data, run_id=RUN)
    first = artifacts.read(TRACE)
    assert len(first.data) == DEFAULT_READ_BYTES
    assert (first.offset, first.size, first.eof) == (0, len(data), False)
    collected = first.data
    offset = first.next_offset
    while offset is not None:
        chunk = artifacts.read(TRACE, offset=offset, length=MAX_READ_BYTES)
        assert len(chunk.data) <= MAX_READ_BYTES
        collected += chunk.data
        offset = chunk.next_offset
    assert collected == data
    assert artifacts.sha256(TRACE) == hashlib.sha256(data).hexdigest()


def test_read_past_the_end(artifacts: ArtifactStore) -> None:
    artifacts.write(TRACE, b"abc", run_id=RUN)
    chunk = artifacts.read(TRACE, offset=10)
    assert (chunk.data, chunk.eof, chunk.next_offset) == (b"", True, None)


def test_read_of_an_empty_file(artifacts: ArtifactStore) -> None:
    artifacts.write(TRACE, b"", run_id=RUN)
    chunk = artifacts.read(TRACE)
    assert (chunk.data, chunk.eof) == (b"", True)
    assert artifacts.sha256(TRACE) == hashlib.sha256(b"").hexdigest()


@pytest.mark.parametrize(("offset", "length"), [(0, 0), (0, MAX_READ_BYTES + 1), (-1, 10)])
def test_read_bounds_are_enforced(artifacts: ArtifactStore, offset: int, length: int) -> None:
    artifacts.write(TRACE, b"abc", run_id=RUN)
    with pytest.raises(ArtifactError):
        artifacts.read(TRACE, offset=offset, length=length)


def test_read_of_a_missing_artifact(artifacts: ArtifactStore) -> None:
    with pytest.raises(ArtifactNotFound, match="does not exist"):
        artifacts.read(TRACE)


def test_read_of_a_directory(artifacts: ArtifactStore, data_dir: Path) -> None:
    (data_dir / "runs" / RUN).mkdir(parents=True)
    with pytest.raises(ArtifactError, match="not a regular file"):
        artifacts.read(f"runs/{RUN}")


@pytest.mark.posix_only
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
def test_read_of_a_fifo_never_blocks(artifacts: ArtifactStore, data_dir: Path) -> None:
    run_dir = data_dir / "runs" / RUN
    run_dir.mkdir(parents=True)
    fifo = run_dir / "pipe"
    os.mkfifo(fifo)
    # With no writer, opening the FIFO would block forever; read() must not open it.
    with pytest.raises(ArtifactError, match="not a regular file"):
        artifacts.read(f"runs/{RUN}/pipe")


def test_info_checks_the_path(artifacts: ArtifactStore) -> None:
    with pytest.raises(ArtifactError):
        artifacts.info("secrets/admin.token")
    assert artifacts.info(TRACE) is None


# ---------------------------------------------------------------- listing
def test_listing_pages_with_a_cursor(artifacts: ArtifactStore, clock: FakeClock) -> None:
    for i in range(5):
        artifacts.write(f"runs/{RUN}/artifacts/t{i}.asc", b"x", run_id=RUN)
        clock.advance(1)
    artifacts.write("captures/agent1/c.asc", b"y")
    page = artifacts.list(run_id=RUN, limit=2)
    assert [r.path[-6:] for r in page.items] == ["t0.asc", "t1.asc"]
    seen = [r.path for r in page.items]
    while page.next_cursor is not None:
        page = artifacts.list(run_id=RUN, cursor=page.next_cursor, limit=2)
        seen += [r.path for r in page.items]
    assert len(seen) == 5 and len(set(seen)) == 5
    assert len(artifacts.list().items) == 6


@pytest.mark.parametrize("cursor", ["!!!", "bm90IGpzb24", "WzFd"])
def test_bad_cursor(artifacts: ArtifactStore, cursor: str) -> None:
    with pytest.raises(ArtifactError, match="cursor"):
        artifacts.list(cursor=cursor)


@pytest.mark.parametrize("limit", [0, 201])
def test_bad_limit(artifacts: ArtifactStore, limit: int) -> None:
    with pytest.raises(ArtifactError, match="limit"):
        artifacts.list(limit=limit)
