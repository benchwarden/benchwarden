"""verify(): tamper detection, each kind in its own test (AUD-4, TEST_PLAN §4 "Audit")."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from benchwarden.core.audit import (
    GENESIS_PREV_HASH,
    AuditKind,
    IssueKind,
    audit_files,
    verify,
)

from .helpers import clock, edit_lines, encode, fill, only_file, open_writer, rehashed


def make_log(audit_dir: Path, n: int = 9) -> Path:
    """A one-file log: genesis + n system records (seq 0..n)."""
    with open_writer(audit_dir, clock()) as writer:
        fill(writer, n)
    return only_file(audit_dir)


def make_days(audit_dir: Path, days: int = 3, per_day: int = 3) -> list[Path]:
    fake = clock(datetime(2026, 10, 1, 8, 0, tzinfo=UTC))
    with open_writer(audit_dir, fake) as writer:
        for day in range(days):
            if day:
                fake.advance(timedelta(days=1))
            fill(writer, per_day)
    return [p for _, p in audit_files(audit_dir)]


def kinds(report: object) -> list[IssueKind]:
    return [i.kind for i in report.issues]  # type: ignore[attr-defined]


def test_intact_log_verifies(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    report = verify(tmp_path)
    assert report.ok
    assert report.records == 10
    assert (report.first_seq, report.last_seq) == (0, 9)
    assert report.first_bad_seq is None
    assert report.head_hash == json.loads(path.read_bytes().splitlines()[-1])["hash"]
    assert report.to_dict()["ok"] is True


def test_edit_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: [x.replace(b'"event":"e4"', b'"event":"eX"') for x in ls])
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.MODIFIED]
    assert report.first_bad_seq == 5
    issue = report.issues[0]
    assert (issue.file, issue.line) == (path.name, 6)
    assert "does not match its hash" in issue.message


def test_edit_with_recomputed_hash_breaks_the_next_link(tmp_path: Path) -> None:
    path = make_log(tmp_path)

    def tamper(ls: list[bytes]) -> list[bytes]:
        rec = json.loads(ls[5])
        rec["event"] = "forged"
        ls[5] = encode(rehashed(rec))
        return ls

    edit_lines(path, tamper)
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.CHAIN_BROKEN]
    assert report.first_bad_seq == 6
    assert "prev_hash does not match the hash of seq 5" in report.issues[0].message


def test_delete_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: ls[:4] + ls[5:])  # drop seq 4
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.MISSING]
    assert report.first_bad_seq == 5
    assert report.issues[0].message == "seq 4 missing before seq 5"


def test_delete_of_a_range_is_reported_as_one_span(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: ls[:3] + ls[7:])
    report = verify(tmp_path)
    assert [i.message for i in report.issues] == ["seq 3..6 missing before seq 7"]


def test_insert_of_a_copied_record_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: [*ls[:6], ls[3], *ls[6:]])
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.DUPLICATE]
    assert report.first_bad_seq == 3


def test_insert_of_a_forged_record_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)

    def forge(ls: list[bytes]) -> list[bytes]:
        before = json.loads(ls[4])
        fake = dict(json.loads(ls[5]))
        fake.update(event="forged", prev_hash=before["hash"])
        return [*ls[:5], encode(rehashed(fake)), *ls[5:]]

    edit_lines(path, forge)
    report = verify(tmp_path)
    # The forged seq 5 links correctly to seq 4; the real seq 5 then appears twice, and seq 6
    # doesn't link to the seq 5 that verify saw first.
    assert kinds(report) == [IssueKind.DUPLICATE, IssueKind.CHAIN_BROKEN]
    assert report.first_bad_seq == 5


def test_insert_of_a_forged_record_with_a_new_seq_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)

    def forge(ls: list[bytes]) -> list[bytes]:
        last = json.loads(ls[-1])
        fake = dict(last)
        fake.update(seq=10, event="forged", prev_hash="f" * 64)
        return [*ls, encode(rehashed(fake))]

    edit_lines(path, forge)
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.CHAIN_BROKEN]
    assert report.first_bad_seq == 10


def test_reorder_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: [*ls[:4], ls[5], ls[4], *ls[6:]])
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.REORDERED, IssueKind.REORDERED]
    assert report.first_bad_seq == 5
    assert report.issues[0].message == "seq 5 comes before seq 4"
    assert report.issues[1].message == "seq 4 comes after seq 5"


def test_reorder_across_files_is_detected(tmp_path: Path) -> None:
    files = make_days(tmp_path)
    first, second = files[0].read_bytes(), files[1].read_bytes()
    files[0].write_bytes(second)
    files[1].write_bytes(first)
    report = verify(tmp_path)
    assert not report.ok
    assert IssueKind.BAD_GENESIS in kinds(report)


def test_unreadable_line_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: [*ls[:3], b"{not json", *ls[3:]])
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.UNREADABLE]
    assert report.issues[0].seq is None
    assert report.issues[0].line == 4


def test_record_with_wrong_fields_is_unreadable(tmp_path: Path) -> None:
    path = make_log(tmp_path)

    def strip(ls: list[bytes]) -> list[bytes]:
        rec = json.loads(ls[3])
        del rec["details"]
        ls[3] = encode(rec)
        return ls

    edit_lines(path, strip)
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.UNREADABLE]
    assert report.first_bad_seq == 3
    assert "audit record fields" in report.issues[0].message


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("seq", "3", "seq is not a non-negative integer"),
        ("seq", True, "seq is not a non-negative integer"),
        ("seq", -1, "seq is not a non-negative integer"),
        ("hash", 5, "hash is not a string"),
        ("ts", None, "ts is not a string"),
    ],
)
def test_record_with_wrong_types_is_unreadable(
    tmp_path: Path, field: str, value: object, message: str
) -> None:
    path = make_log(tmp_path)

    def bad(ls: list[bytes]) -> list[bytes]:
        rec = json.loads(ls[3])
        rec[field] = value
        ls[3] = encode(rec)
        return ls

    edit_lines(path, bad)
    report = verify(tmp_path)
    # A record whose seq can't be trusted also leaves its seq missing from the chain.
    expected = [IssueKind.UNREADABLE] + ([IssueKind.MISSING] if field == "seq" else [])
    assert kinds(report) == expected
    assert message in report.issues[0].message


def test_non_utf8_line_is_unreadable(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: [*ls, b"\xff\xfe"])
    assert kinds(verify(tmp_path)) == [IssueKind.UNREADABLE]


def test_torn_last_line_is_reported(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    with path.open("ab") as fh:
        fh.write(b'{"seq":10')
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.UNREADABLE]
    assert report.issues[0].line == 11


def test_unreadable_line_without_seq_then_a_gap(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: [*ls[:4], b"garbage", *ls[5:]])  # seq 4 overwritten
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.UNREADABLE, IssueKind.MISSING]


def test_unreadable_line_with_a_seq_keeps_the_sequence(tmp_path: Path) -> None:
    path = make_log(tmp_path)

    def bad(ls: list[bytes]) -> list[bytes]:
        rec = json.loads(ls[4])
        rec["hash"] = None
        ls[4] = encode(rec)
        return ls

    edit_lines(path, bad)
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.UNREADABLE]
    assert report.first_bad_seq == 4


def test_missing_genesis_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: ls[1:])
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.BAD_GENESIS]
    assert report.first_bad_seq == 1


def test_genesis_with_wrong_prev_hash_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)

    def bad(ls: list[bytes]) -> list[bytes]:
        rec = json.loads(ls[0])
        assert rec["prev_hash"] == GENESIS_PREV_HASH
        rec["prev_hash"] = "1" * 64
        ls[0] = encode(rehashed(rec))
        return ls

    edit_lines(path, bad)
    report = verify(tmp_path)
    assert kinds(report)[0] is IssueKind.BAD_GENESIS


def test_second_genesis_is_detected(tmp_path: Path) -> None:
    path = make_log(tmp_path)

    def bad(ls: list[bytes]) -> list[bytes]:
        rec = json.loads(ls[5])
        rec["kind"] = AuditKind.GENESIS.value
        ls[5] = encode(rehashed(rec))
        return ls

    edit_lines(path, bad)
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.BAD_GENESIS, IssueKind.CHAIN_BROKEN]
    assert report.first_bad_seq == 5


def test_deleted_day_file_is_detected(tmp_path: Path) -> None:
    files = make_days(tmp_path)
    files[1].unlink()
    report = verify(tmp_path)
    assert kinds(report) == [IssueKind.MISSING]
    assert report.issues[0].message == "seq 4..6 missing before seq 7"


def test_multi_day_log_verifies(tmp_path: Path) -> None:
    files = make_days(tmp_path)
    report = verify(tmp_path)
    assert report.ok
    assert report.files == tuple(p.name for p in files)
    assert report.records == 10


def test_from_date_anchors_on_the_previous_file(tmp_path: Path) -> None:
    make_days(tmp_path)
    report = verify(tmp_path, from_date=date(2026, 10, 2))
    assert report.ok
    assert report.anchor_seq == 3
    assert report.files == ("audit-2026-10-02.jsonl", "audit-2026-10-03.jsonl")
    assert (report.first_seq, report.last_seq) == (4, 9)


def test_to_date_limits_the_range(tmp_path: Path) -> None:
    make_days(tmp_path)
    report = verify(tmp_path, to_date=date(2026, 10, 1))
    assert report.ok
    assert report.last_seq == 3


def test_from_date_detects_a_break_at_the_file_boundary(tmp_path: Path) -> None:
    files = make_days(tmp_path)
    edit_lines(files[0], lambda ls: ls[:-1])  # drop seq 3, the anchor becomes seq 2
    report = verify(tmp_path, from_date=date(2026, 10, 2))
    assert report.anchor_seq == 2
    assert kinds(report) == [IssueKind.MISSING]


def test_from_date_skips_damaged_lines_for_the_anchor(tmp_path: Path) -> None:
    files = make_days(tmp_path)
    with files[0].open("ab") as fh:
        fh.write(b"junk\n")
    report = verify(tmp_path, from_date=date(2026, 10, 2))
    assert report.anchor_seq == 3
    assert report.ok


def test_from_date_without_earlier_files_expects_genesis(tmp_path: Path) -> None:
    make_days(tmp_path)
    report = verify(tmp_path, from_date=date(2026, 9, 1))
    assert report.ok
    assert report.anchor_seq is None


def test_empty_range_is_not_ok(tmp_path: Path) -> None:
    make_days(tmp_path)
    report = verify(tmp_path, from_date=date(2027, 1, 1))
    assert kinds(report) == [IssueKind.NO_RECORDS]
    assert report.last_seq is None


def test_missing_audit_dir_is_not_ok(tmp_path: Path) -> None:
    report = verify(tmp_path / "nothing")
    assert kinds(report) == [IssueKind.NO_RECORDS]
    assert report.first_bad_seq is None


def test_issue_list_is_capped(tmp_path: Path) -> None:
    path = make_log(tmp_path, n=30)
    edit_lines(path, lambda ls: [x.replace(b'"event":"e', b'"event":"X') for x in ls])
    report = verify(tmp_path, max_issues=5)
    assert len(report.issues) == 5
    assert report.truncated
    assert report.to_dict()["issues_truncated"] is True


def test_report_dict_shape(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: ls[:4] + ls[5:])
    data = verify(tmp_path).to_dict()
    assert data["ok"] is False
    assert data["first_bad_seq"] == 5
    assert data["issues"] == [
        {
            "kind": "missing",
            "seq": 5,
            "file": path.name,
            "line": 5,
            "message": "seq 4 missing before seq 5",
        }
    ]


def test_verify_never_modifies_the_log(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    with path.open("ab") as fh:
        fh.write(b"torn")
    before = path.read_bytes()
    verify(tmp_path)
    assert path.read_bytes() == before


def test_a_far_reorder_is_still_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import benchwarden.core.audit as audit

    monkeypatch.setattr(audit, "_LINK_WINDOW", 2)
    path = make_log(tmp_path, n=12)
    edit_lines(path, lambda ls: [*ls[:2], *ls[3:10], ls[2], *ls[10:]])
    report = verify(tmp_path)
    assert IssueKind.REORDERED in kinds(report)


def test_garbage_first_line_still_expects_genesis_next(tmp_path: Path) -> None:
    path = make_log(tmp_path)
    edit_lines(path, lambda ls: [b"garbage", *ls])
    assert kinds(verify(tmp_path)) == [IssueKind.UNREADABLE]


def test_anchor_falls_back_to_an_older_file(tmp_path: Path) -> None:
    files = make_days(tmp_path)
    files[1].write_bytes(b"junk\n")
    report = verify(tmp_path, from_date=date(2026, 10, 3))
    assert report.anchor_seq == 3
    assert kinds(report) == [IssueKind.MISSING]
