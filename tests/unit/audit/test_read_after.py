"""read_after(): the forward reader the console feed and the event stream use."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from benchwarden.core.audit import AuditCursor, RecordFilter, read_after

from .helpers import clock, edit_lines, fill, only_file, open_writer


def seqs(records: list[dict[str, object]]) -> list[object]:
    return [r["seq"] for r in records]


def test_read_after_returns_newer_in_order(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 6)
    everything = read_after(tmp_path, -1, 100)
    assert seqs(everything) == list(range(len(everything)))
    mid = everything[2]["seq"]
    assert seqs(read_after(tmp_path, mid, 100)) == list(range(mid + 1, len(everything)))
    assert seqs(read_after(tmp_path, mid, 2)) == [mid + 1, mid + 2]
    assert read_after(tmp_path, everything[-1]["seq"], 10) == []
    assert read_after(tmp_path, 0, 0) == []


def test_read_after_applies_the_filter(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 3, run_id="run_0000abcd")
        fill(writer, 2)
    got = read_after(tmp_path, -1, 100, RecordFilter(run_id="run_0000abcd"))
    assert len(got) == 3
    assert all(r["run_id"] == "run_0000abcd" for r in got)


def test_read_after_crosses_day_files(tmp_path: Path) -> None:
    fake = clock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    with open_writer(tmp_path, fake) as writer:
        fill(writer, 3)
        fake.advance(timedelta(days=1))
        fill(writer, 3)
    got = read_after(tmp_path, 1, 100)
    assert seqs(got) == list(range(2, len(seqs(read_after(tmp_path, -1, 100)))))
    assert len({r["ts"][:10] for r in got}) == 2  # type: ignore[index]


def test_read_after_skips_torn_line(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 4)
    path = only_file(tmp_path)
    edit_lines(path, lambda raw: [*raw[:3], b'{"seq": 99, "kin', *raw[3:]])
    with path.open("ab") as fh:
        fh.write(b'{"seq": 100, "ki')  # a torn tail, no newline
    got = read_after(tmp_path, -1, 100)
    assert 99 not in seqs(got) and 100 not in seqs(got)
    assert len(got) == 5


def test_a_torn_last_line_does_not_hide_a_day_file(tmp_path: Path) -> None:
    """A9: the torn tail's digits (here `{"seq": 1`) are no seq. Read from the end, they made
    the file look all old, so the records above `after_seq` in it were never read."""
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 6)
    path = only_file(tmp_path)
    everything = seqs(read_after(tmp_path, -1, 100))
    with path.open("ab") as fh:
        fh.write(b'{"seq": 1')  # a torn tail, no newline
    after = int(str(everything[2]))
    assert seqs(read_after(tmp_path, after, 100)) == everything[3:]


def test_read_after_does_not_read_old_day_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = clock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    with open_writer(tmp_path, fake) as writer:
        fill(writer, 3)
        fake.advance(timedelta(days=1))
        fill(writer, 3)
    files = sorted(tmp_path.glob("audit-*.jsonl"))
    old_last = max(r["seq"] for r in read_after(tmp_path, -1, 100) if r["ts"][:10] == "2026-10-01")
    read: list[str] = []
    original = Path.read_bytes

    def spy(self: Path) -> bytes:
        read.append(self.name)
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", spy)
    got = read_after(tmp_path, old_last, 100)
    assert got and all(r["seq"] > old_last for r in got)
    assert files[0].name not in read
    assert files[1].name in read


# ------------------------------------------------------------------ AuditCursor
def test_the_second_read_reads_only_the_appended_bytes(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 4)
        writer.flush()
        head = writer.head[0]
        cursor = AuditCursor(tmp_path, head)
        assert cursor.read(100) == []  # the first read finds its place
        path = only_file(tmp_path)
        start = path.stat().st_size
        assert (cursor.path, cursor.offset) == (path, start)
        before = cursor.bytes_read
        fill(writer, 2)
        writer.flush()
        end = path.stat().st_size
        assert seqs(cursor.read(100)) == [head + 1, head + 2]
        assert cursor.bytes_read - before == end - start  # the new bytes only
        assert cursor.offset == end
        assert cursor.read(100) == []
        assert cursor.bytes_read - before == end - start  # nothing new: nothing read


def test_the_cursor_follows_the_next_day_file(tmp_path: Path) -> None:
    fake = clock(datetime(2026, 10, 1, 23, 0, tzinfo=UTC))
    with open_writer(tmp_path, fake) as writer:
        fill(writer, 2)
        writer.flush()
        cursor = AuditCursor(tmp_path, writer.head[0])
        assert cursor.read(100) == []
        fake.advance(timedelta(hours=2))
        fill(writer, 3)
        writer.flush()
        head = writer.head[0]
        got = cursor.read(100)
    assert seqs(got) == list(range(head - 2, head + 1))
    newest = sorted(tmp_path.glob("audit-*.jsonl"))[-1]
    assert newest.name == "audit-2026-10-02.jsonl"
    assert (cursor.path, cursor.offset) == (newest, newest.stat().st_size)


def test_the_cursor_waits_for_a_line_being_written(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 2)
    path = only_file(tmp_path)
    whole = path.read_bytes()
    lines = whole.split(b"\n")
    last = lines[-2] + b"\n"
    path.write_bytes(whole[: -len(last)])
    head = read_after(tmp_path, -1, 100)[-1]["seq"]
    cursor = AuditCursor(tmp_path, head)
    assert cursor.read(100) == []
    with path.open("ab") as fh:
        fh.write(last[:10])  # half a line: not read, and the cursor stays before it
    assert cursor.read(100) == []
    assert cursor.offset == len(whole) - len(last)
    with path.open("ab") as fh:
        fh.write(last[10:])
    assert seqs(cursor.read(100)) == [head + 1]


def test_the_cursor_reads_afresh_after_a_truncation_or_a_rotation(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 4)
    path = only_file(tmp_path)
    everything = read_after(tmp_path, -1, 100)
    mid = everything[2]["seq"]
    cursor = AuditCursor(tmp_path, mid)
    assert seqs(cursor.read(100)) == seqs(everything[3:])
    whole = path.read_bytes()
    # truncated: shorter than the offset, so the cursor starts over from its seq
    path.write_bytes(b"")
    assert cursor.read(100) == []
    path.write_bytes(whole)
    assert cursor.read(100) == []  # nothing above the last seq it gave out
    # rotated: a new file under the same name, same size
    cursor = AuditCursor(tmp_path, mid)
    assert seqs(cursor.read(100)) == seqs(everything[3:])
    path.rename(tmp_path / "old.jsonl")
    path.write_bytes(whole)
    assert cursor._resume([path]) is None  # another file: not resumed
    assert cursor.read(100) == []


def test_the_cursor_of_an_empty_log(tmp_path: Path) -> None:
    cursor = AuditCursor(tmp_path / "audit", -1)
    assert cursor.read(10) == [] and cursor.path is None


def test_the_cursor_pages_and_filters_like_read_after(tmp_path: Path) -> None:
    with open_writer(tmp_path, clock()) as writer:
        fill(writer, 3, run_id="run_0000abcd")
        fill(writer, 2)
        fill(writer, 2, run_id="run_0000abcd")
    want = read_after(tmp_path, -1, 100, RecordFilter(run_id="run_0000abcd"))
    cursor = AuditCursor(tmp_path, -1)
    got: list[dict[str, object]] = []
    while page := cursor.read(2, RecordFilter(run_id="run_0000abcd")):
        got += page
    assert seqs(got) == seqs(want)
    assert seqs(AuditCursor(tmp_path, -1).read(3)) == seqs(read_after(tmp_path, -1, 3))
