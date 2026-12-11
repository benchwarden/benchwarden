"""AuditWriter: genesis, chain, record shape, resume, day rollover and torn tails (AUD-1)."""

from __future__ import annotations

import hashlib
import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from benchwarden.config.canonical import canonical_json
from benchwarden.core.audit import (
    GENESIS_PREV_HASH,
    RECORD_FIELDS,
    AuditKind,
    audit_file_name,
    audit_files,
    record_hash,
    verify,
)
from benchwarden.core.commands import Command
from benchwarden.core.policy.decision import Decision, Outcome, Reason
from benchwarden.errors import AuditUnavailable, ReasonCode

from .helpers import ACTUATION, ALLOW, T0, VERSION, clock, lines, only_file, open_writer


def test_genesis_record(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        assert writer.head[0] == 0
    path = only_file(tmp_path)
    assert path.name == "audit-2026-10-02.jsonl"
    [genesis] = lines(tmp_path)
    assert genesis["kind"] == "genesis"
    assert genesis["seq"] == 0
    assert genesis["prev_hash"] == GENESIS_PREV_HASH
    assert genesis["details"] == {
        "bench": "sim-bench",
        "benchwarden_version": VERSION,
        "created_at": "2026-10-02T12:00:00.000000Z",
    }
    assert genesis["hash"] == record_hash(genesis)
    assert len(genesis["hash"]) == 64
    assert int(genesis["hash"], 16) >= 0  # plain hex, no "sha256:" prefix


def test_chain_links_and_seq(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        first = writer.append(AuditKind.SYSTEM, event="start")
        fake.advance(0.25)
        second = writer.append(AuditKind.DECISION, command=ACTUATION, decision=ALLOW)
    assert (first.seq, second.seq) == (1, 2)
    assert second.prev_hash == first.hash
    records = lines(tmp_path)
    assert [r["seq"] for r in records] == [0, 1, 2]
    for before, after in itertools.pairwise(records):
        assert after["prev_hash"] == before["hash"]
        assert after["hash"] == record_hash(after)
    assert records[2]["ts"] == "2026-10-02T12:00:00.250000Z"
    assert verify(tmp_path).ok


def test_line_is_canonical_json_with_every_field(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        rec = writer.append(AuditKind.LOCK, event="acquired", principal="agent1")
    raw = only_file(tmp_path).read_bytes().split(b"\n")[1]
    data = json.loads(raw)
    assert raw.decode() == canonical_json(data)
    assert tuple(sorted(data)) == tuple(sorted(RECORD_FIELDS))
    assert data["command"] is None and data["details"] is None
    assert dict(rec.data) == data
    assert (rec.kind, rec.ts) == ("lock", "2026-10-02T12:00:00.000000Z")


def test_command_and_decision_objects_are_serialized(tmp_path: Path) -> None:
    command = Command("psu.set", "psu1", {"channel": "ch1", "voltage": 12.5, "current_limit": 1.0})
    decision = Decision(
        Outcome.DENY,
        (Reason(ReasonCode.LIMIT_EXCEEDED, "too high", "devices.psu1.psu.set.limits.voltage.max"),),
        "sha256:" + "cd" * 32,
        T0,
    )
    with open_writer(tmp_path, clock()) as writer:
        writer.append(AuditKind.DECISION, command=command, decision=decision, principal="a")
    rec = lines(tmp_path)[1]
    assert rec["command"] == {
        "op": "psu.set",
        "device": "psu1",
        "channel": "ch1",
        "params": {"channel": "ch1", "voltage": 12.5, "current_limit": 1.0},
        "request_hash": command.request_hash(),
    }
    assert rec["decision"]["outcome"] == "deny"
    assert rec["decision"]["reasons"][0]["code"] == "LIMIT_EXCEEDED"


def test_floats_round_trip(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        writer.append(AuditKind.RESULT, result={"ok": True, "v": 0.1 + 0.2, "big": 1e300})
    rec = lines(tmp_path)[1]
    assert rec["result"]["v"] == 0.1 + 0.2
    assert verify(tmp_path).ok


def test_unicode_line_separators_stay_inside_one_line(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        writer.append(AuditKind.SYSTEM, details={"text": "a\u2028b\u2029c\u0085d é"})
    assert verify(tmp_path).ok
    assert lines(tmp_path)[1]["details"]["text"] == "a\u2028b\u2029c\u0085d é"


def test_genesis_cannot_be_appended(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer, pytest.raises(ValueError, match="genesis"):
        writer.append(AuditKind.GENESIS)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), object()])
def test_unserializable_record_uses_no_seq(tmp_path: Path, bad: object) -> None:
    with open_writer(tmp_path, clock()) as writer:
        with pytest.raises(ValueError, match="not JSON-serializable"):
            writer.append(AuditKind.SYSTEM, details={"x": bad})
        assert writer.append(AuditKind.SYSTEM).seq == 1
    assert verify(tmp_path).ok


def test_reopen_resumes_the_chain(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        writer.append(AuditKind.SYSTEM, event="stop")
        head = writer.head
    fake.advance(60)
    with open_writer(tmp_path, fake) as writer:
        assert writer.head == head
        rec = writer.append(AuditKind.SYSTEM, event="start")
    assert rec.seq == head[0] + 1
    assert rec.prev_hash == head[1]
    assert [r["kind"] for r in lines(tmp_path)].count("genesis") == 1
    assert verify(tmp_path).ok


def test_day_rollover_continues_the_chain(tmp_path: Path) -> None:
    fake = clock(datetime(2026, 10, 2, 23, 59, 59, 500000, tzinfo=UTC))
    with open_writer(tmp_path, fake) as writer:
        last_of_day = writer.append(AuditKind.SYSTEM, event="late")
        fake.advance(0.5)
        first_of_day = writer.append(AuditKind.SYSTEM, event="early")
        fake.advance(timedelta(days=1))
        writer.append(AuditKind.SYSTEM, event="next")
    names = [p.name for _, p in audit_files(tmp_path)]
    assert names == [
        "audit-2026-10-02.jsonl",
        "audit-2026-10-03.jsonl",
        "audit-2026-10-04.jsonl",
    ]
    second_file = audit_files(tmp_path)[1][1]
    first_line = json.loads(second_file.read_bytes().split(b"\n")[0])
    assert first_line["seq"] == first_of_day.seq
    assert first_line["prev_hash"] == last_of_day.hash
    assert first_line["ts"] == "2026-10-03T00:00:00.000000Z"
    report = verify(tmp_path)
    assert report.ok
    assert report.records == 4
    assert report.files == tuple(names)


def test_clock_going_back_never_reopens_an_older_file(tmp_path: Path) -> None:
    fake = clock(datetime(2026, 10, 3, 0, 0, 1, tzinfo=UTC))
    with open_writer(tmp_path, fake) as writer:
        fake.set_utc(datetime(2026, 10, 2, 23, 59, 0, tzinfo=UTC))  # an NTP step backwards
        writer.append(AuditKind.SYSTEM, event="after-step")
    path = only_file(tmp_path)
    assert path.name == "audit-2026-10-03.jsonl"
    assert lines(tmp_path)[1]["ts"].startswith("2026-10-02T23:59")
    assert verify(tmp_path).ok


def test_reopen_after_clock_step_keeps_newest_file(tmp_path: Path) -> None:
    fake = clock(datetime(2026, 10, 3, 0, 0, 1, tzinfo=UTC))
    open_writer(tmp_path, fake).close()
    fake.set_utc(datetime(2026, 10, 2, 22, 0, tzinfo=UTC))
    with open_writer(tmp_path, fake) as writer:
        writer.append(AuditKind.SYSTEM)
    assert only_file(tmp_path).name == audit_file_name(datetime(2026, 10, 3).date())


def test_torn_last_line_is_cut_and_audited(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        good = writer.append(AuditKind.SYSTEM, event="last-good")
    path = only_file(tmp_path)
    torn = b'{"seq":2,"ts":"2026-10-02T12:00:00.0'
    with path.open("ab") as fh:
        fh.write(torn)
    assert not verify(tmp_path).ok
    with open_writer(tmp_path, fake) as writer:
        rec = writer.append(AuditKind.SYSTEM, event="after")
    records = lines(tmp_path)
    notice = records[2]
    assert notice["kind"] == "system"
    assert notice["event"] == "torn_tail_discarded"
    assert notice["prev_hash"] == good.hash
    assert notice["details"] == {
        "file": path.name,
        "bytes": len(torn),
        "sha256": hashlib.sha256(torn).hexdigest(),
    }
    assert rec.seq == 3
    assert verify(tmp_path).ok


def test_torn_line_alone_in_newest_file_resumes_from_older_file(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        good = writer.append(AuditKind.SYSTEM)
    newer = tmp_path / "audit-2026-10-03.jsonl"
    newer.write_bytes(b'{"seq":2,"ts"')
    fake.advance(timedelta(days=1))
    with open_writer(tmp_path, fake) as writer:
        assert writer.head[0] == good.seq + 1  # the torn_tail_discarded record
    assert newer.read_bytes().count(b"\n") == 1
    assert verify(tmp_path).ok


def test_torn_line_longer_than_a_read_chunk(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        writer.append(AuditKind.SYSTEM)
    path = only_file(tmp_path)
    with path.open("ab") as fh:
        fh.write(b"x" * 200_000)
    with open_writer(tmp_path, fake):
        pass
    assert lines(tmp_path)[-1]["details"]["bytes"] == 200_000
    assert verify(tmp_path).ok


def test_whole_file_torn_without_any_newline(tmp_path: Path) -> None:
    (tmp_path / "audit-2026-10-02.jsonl").write_bytes(b'{"seq":0')
    with open_writer(tmp_path, clock()):
        pass
    records = lines(tmp_path)
    assert [r["kind"] for r in records] == ["genesis", "system"]
    assert verify(tmp_path).ok


def test_empty_files_mean_a_fresh_log(tmp_path: Path) -> None:
    (tmp_path / "audit-2026-10-01.jsonl").write_bytes(b"")
    with open_writer(tmp_path, clock()):
        pass
    assert lines(tmp_path)[0]["kind"] == "genesis"


def test_long_last_record_is_found_across_chunks(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        big = writer.append(AuditKind.SYSTEM, details={"blob": "y" * 150_000})
    with open_writer(tmp_path, fake) as writer:
        assert writer.head == (big.seq, big.hash)


def test_damaged_last_record_refuses_to_open(tmp_path: Path) -> None:
    fake = clock()
    with open_writer(tmp_path, fake) as writer:
        writer.append(AuditKind.SYSTEM, event="x")
    path = only_file(tmp_path)
    path.write_bytes(path.read_bytes().replace(b'"event":"x"', b'"event":"y"'))
    with pytest.raises(AuditUnavailable, match="damaged") as err:
        open_writer(tmp_path, fake)
    assert err.value.code is ReasonCode.AUDIT_UNAVAILABLE
    assert err.value.hint and "audit verify" in err.value.hint


def test_garbage_last_line_refuses_to_open(tmp_path: Path) -> None:
    fake = clock()
    open_writer(tmp_path, fake).close()
    with only_file(tmp_path).open("ab") as fh:
        fh.write(b"not json\n")
    with pytest.raises(AuditUnavailable, match="not valid JSON"):
        open_writer(tmp_path, fake)
    # The lock was released, so a fixed log can be opened again.
    path = only_file(tmp_path)
    path.write_bytes(path.read_bytes().replace(b"not json\n", b""))
    open_writer(tmp_path, fake).close()


def test_other_files_in_the_audit_dir_are_ignored(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("hi")
    (tmp_path / "audit-2026-13-45.jsonl").write_text("junk")
    (tmp_path / "audit-2026-10-01.jsonl").mkdir()
    with open_writer(tmp_path, clock()):
        pass
    assert [p.name for _, p in audit_files(tmp_path)] == ["audit-2026-10-02.jsonl"]
    assert audit_files(tmp_path / "missing") == []


def test_closed_writer_refuses_appends_and_close_is_idempotent(tmp_path: Path) -> None:
    writer = open_writer(tmp_path, clock())
    writer.close()
    writer.close()
    with pytest.raises(AuditUnavailable, match="closed"):
        writer.append(AuditKind.SYSTEM)
    with pytest.raises(AuditUnavailable, match="closed"):
        writer.flush()


def test_head_tracks_the_last_record(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        rec = writer.append(AuditKind.SYSTEM)
        assert writer.head == (rec.seq, rec.hash)
