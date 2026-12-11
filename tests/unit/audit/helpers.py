"""Shared helpers for the audit tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from benchwarden.clock import FakeClock
from benchwarden.config.canonical import canonical_json
from benchwarden.core.audit import AuditKind, AuditWriter, audit_files, record_hash

T0 = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)
VERSION = "0.1.0.dev0"
REQ_HASH = "sha256:" + "ab" * 32

ACTUATION = {
    "op": "psu.output",
    "device": "psu1",
    "channel": "ch1",
    "params": {"channel": "ch1", "enabled": True},
    "request_hash": REQ_HASH,
}
READ = {
    "op": "psu.measure",
    "device": "psu1",
    "channel": "ch1",
    "params": {"channel": "ch1"},
    "request_hash": REQ_HASH,
}
ALLOW = {"outcome": "allow", "reasons": [], "policy_hash": "sha256:" + "cd" * 32}
DENY = {
    "outcome": "deny",
    "reasons": [{"code": "LIMIT_EXCEEDED", "message": "too high", "rule_id": "x", "details": {}}],
    "policy_hash": "sha256:" + "cd" * 32,
}


def clock(at: datetime = T0) -> FakeClock:
    return FakeClock(at, mono=1000.0)


def open_writer(audit_dir: Path, fake: FakeClock, **kwargs: Any) -> AuditWriter:
    return AuditWriter.open(audit_dir, fake, bench_name="sim-bench", version=VERSION, **kwargs)


def lines(audit_dir: Path) -> list[dict[str, Any]]:
    """Every record on disk, in file order."""
    out: list[dict[str, Any]] = []
    for _, path in audit_files(audit_dir):
        out.extend(json.loads(x) for x in path.read_bytes().split(b"\n") if x)
    return out


def only_file(audit_dir: Path) -> Path:
    files = audit_files(audit_dir)
    assert len(files) == 1
    return files[0][1]


def edit_lines(path: Path, fn: Callable[[list[bytes]], list[bytes]]) -> None:
    """Rewrite a day file line by line (a tamper helper)."""
    raw = [x for x in path.read_bytes().split(b"\n") if x]
    path.write_bytes(b"".join(x + b"\n" for x in fn(raw)))


def encode(record: dict[str, Any]) -> bytes:
    return canonical_json(record).encode("utf-8")


def rehashed(record: dict[str, Any]) -> dict[str, Any]:
    out = dict(record)
    out["hash"] = record_hash(out)
    return out


def fill(writer: AuditWriter, n: int, **kwargs: Any) -> None:
    """Append n buffered system records."""
    for i in range(n):
        writer.append(AuditKind.SYSTEM, event=f"e{i}", **kwargs)
