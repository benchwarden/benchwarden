"""Finding decisions (board/signoff.py): stored per revision in decisions.json, appended and
never rewritten, and applying to a finding only while its verdict and measured text are the
ones the decision was made on (spec §7, Ruling 25)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from benchwarden.board import signoff
from benchwarden.board.findings import Finding
from benchwarden.board.revisions import Revision, find_revision
from benchwarden.services.tokens import Actor

NOW = datetime(2026, 12, 1, 9, 30, 0, tzinfo=UTC)
ACTOR = Actor("lab-admin", "tok_0000000a", "Ada Lovelace")


def _finding(
    measured: str = "42.8 mA", verdict: str = "FAIL", kind: str = "fail", reason: str | None = None
) -> Finding:
    return Finding(
        id=f"REQ-PWR-04a:{kind}",
        kind=kind,  # type: ignore[arg-type]
        requirement_id="REQ-PWR-04",
        criterion_id="REQ-PWR-04a",
        title="Idle current",
        quote="The idle current shall not exceed 40 mA.",
        limits="≤ 40 mA",
        measured=measured,
        verdict=verdict,
        new=True,
        reason=reason,
        hypothesis=None,
        next_check=None,
        job_id="job_00000000000c",
        evidence_steps=["i_idle_max"],
        audit_seqs=[12],
    )


def _rev(board: Path, label: str = "rev-c") -> Revision:
    (board / "revisions" / label / "docs").mkdir(parents=True, exist_ok=True)
    return find_revision(board, label)


def test_no_file_means_no_decisions(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    assert signoff.load_decisions(rev) == []
    assert signoff.draft_state(rev, "job_00000000000c").frozen is False


def test_a_decision_is_stored_with_who_and_when(tmp_path: Path) -> None:
    board = tmp_path / "board"
    rev = _rev(board)
    made = signoff.add_decision(rev, _finding(), "Known: the rev C regulator.", ACTOR, NOW)
    assert made == signoff.Decision(
        finding_id="REQ-PWR-04a:fail",
        verdict="FAIL",
        measured="42.8 mA",
        decision="accept_known",
        reason="Known: the rev C regulator.",
        by="Ada Lovelace",
        token_id=ACTOR.token_id,
        at="2026-12-01T09:30:00+00:00",
        reason_bound=None,
    )
    path = board / "revisions" / "rev-c" / "decisions.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {
        "decisions": [
            {
                "finding_id": "REQ-PWR-04a:fail",
                "verdict": "FAIL",
                "measured": "42.8 mA",
                "decision": "accept_known",
                "reason": "Known: the rev C regulator.",
                "by": "Ada Lovelace",
                "token_id": "tok_0000000a",
                "at": "2026-12-01T09:30:00+00:00",
                "reason_bound": None,
            }
        ]
    }
    assert signoff.load_decisions(rev) == [made]
    assert [p.name for p in path.parent.iterdir() if p.name.startswith(".")] == []  # no tmp


def test_at_is_utc_whatever_the_zone_of_now(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    tirane = timezone(timedelta(hours=1))
    made = signoff.add_decision(rev, _finding(), "r", ACTOR, NOW.astimezone(tirane))
    assert made.at == "2026-12-01T09:30:00+00:00"


def test_a_token_without_a_label_keeps_its_id(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    unlabelled = Actor("lab-admin", "tok_0000000b", None)
    made = signoff.add_decision(rev, _finding(), "r", unlabelled, NOW)
    assert made.by is None and made.token_id == unlabelled.token_id
    assert signoff.load_decisions(rev)[0].by is None


def test_decisions_are_appended_never_rewritten(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    first = signoff.add_decision(rev, _finding("42.8 mA"), "first", ACTOR, NOW)
    second = signoff.add_decision(
        rev, _finding("43.1 mA"), "second", ACTOR, NOW + timedelta(hours=1)
    )
    assert signoff.load_decisions(rev) == [first, second]


def test_a_decision_applies_only_to_the_same_verdict_and_measured(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    made = signoff.add_decision(rev, _finding("42.8 mA"), "known", ACTOR, NOW)
    decisions = signoff.load_decisions(rev)
    same, moved, other_verdict = signoff.with_decisions(
        [_finding("42.8 mA"), _finding("43.1 mA"), _finding("42.8 mA", verdict="PASS")],
        decisions,
    )
    assert same.decision == made
    assert moved.decision is None  # a later job changed the value: the finding asks again
    assert other_verdict.decision is None


def test_the_latest_matching_decision_applies(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    signoff.add_decision(rev, _finding("42.8 mA"), "old", ACTOR, NOW)
    signoff.add_decision(rev, _finding("43.1 mA"), "other value", ACTOR, NOW)
    later = signoff.add_decision(rev, _finding("42.8 mA"), "again", ACTOR, NOW)
    [found] = signoff.with_decisions([_finding("42.8 mA")], signoff.load_decisions(rev))
    assert found.decision == later


def test_any_kind_may_be_decided(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    near = _finding("36.3 mA", verdict="PASS", kind="near_limit")
    made = signoff.add_decision(rev, near, "within the margin we accept", ACTOR, NOW)
    [found] = signoff.with_decisions([near], signoff.load_decisions(rev))
    assert found.decision == made and made.finding_id == "REQ-PWR-04a:near_limit"


def test_an_implicit_revision_keeps_them_in_the_board_folder(tmp_path: Path) -> None:
    board = tmp_path / "old-board"
    (board / "docs").mkdir(parents=True)
    rev = find_revision(board, None)
    assert rev.implicit
    signoff.add_decision(rev, _finding(), "r", ACTOR, NOW)
    assert (board / "decisions.json").is_file()


def test_a_damaged_file_is_refused_not_overwritten(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    path = tmp_path / "board" / "revisions" / "rev-c" / "decisions.json"
    entry = json.dumps(asdict(signoff.add_decision(rev, _finding(), "r", ACTOR, NOW)))
    for bad in (
        "{not json",
        "[]",
        '{"decisions": {}}',
        '{"decisions": [1]}',
        '{"decisions": [{"finding_id": 1}]}',
        '{"decisions": [' + entry.replace('"by": "Ada Lovelace"', '"by": 3') + "]}",
    ):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(signoff.DecisionError):
            signoff.load_decisions(rev)
        with pytest.raises(signoff.DecisionError):
            signoff.add_decision(rev, _finding(), "r", ACTOR, NOW)
        assert path.read_text(encoding="utf-8") == bad


def test_a_failed_write_leaves_the_file_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rev = _rev(tmp_path / "board")
    signoff.add_decision(rev, _finding(), "kept", ACTOR, NOW)
    path = tmp_path / "board" / "revisions" / "rev-c" / "decisions.json"
    before = path.read_bytes()

    def broken(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(signoff.DecisionError):
        signoff.add_decision(rev, _finding(), "lost", ACTOR, NOW)
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["decisions.json", "docs"]


def test_a_signed_folder_without_a_signature_does_not_freeze(tmp_path: Path) -> None:
    """Ruling 28: frozen means the current draft has a signature, not that signed/ exists."""
    board = tmp_path / "board"
    rev = _rev(board)
    (board / "revisions" / "rev-c" / "signed" / "1").mkdir(parents=True)
    state = signoff.draft_state(rev, "job_00000000000c")
    assert state.frozen is False and state.number == 2
    assert signoff.draft_state(_rev(board, "rev-b"), "job_00000000000c").number == 1


def test_a_rewrite_keeps_keys_it_does_not_know(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    path = tmp_path / "board" / "revisions" / "rev-c" / "decisions.json"
    first = asdict(signoff.add_decision(rev, _finding(), "first", ACTOR, NOW))
    path.write_text(
        json.dumps({"decisions": [{**first, "ticket": "BW-12"}], "note": "kept"}), "utf-8"
    )
    signoff.add_decision(rev, _finding("43.1 mA"), "second", ACTOR, NOW)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["note"] == "kept"
    assert stored["decisions"][0] == {**first, "ticket": "BW-12"}
    assert stored["decisions"][1]["reason"] == "second"


def test_the_folder_is_synced_after_the_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rev = _rev(tmp_path / "board")
    order: list[str] = []
    replace_ = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        order.append("replace")
        replace_(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(signoff, "_sync_dir", lambda path: order.append(f"sync {path.name}"))
    signoff.add_decision(rev, _finding(), "r", ACTOR, NOW)
    assert order == ["replace", "sync rev-c"]


def test_a_decided_finding_is_plain_json(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    made = signoff.add_decision(rev, _finding(), "r", ACTOR, NOW)
    data = asdict(replace(_finding(), decision=made))
    assert data["decision"]["by"] == "Ada Lovelace"
    json.dumps(data)


NOT_TESTED = {"measured": "\u2014", "verdict": "NOT TESTED", "kind": "not_tested"}


def test_a_not_tested_decision_binds_its_reason(tmp_path: Path) -> None:
    """A not-tested finding is decided for its reason. When a later job leaves it not tested
    for another reason, the decision no longer applies and the finding asks again."""
    rev = _rev(tmp_path / "board")
    why = "The bench has no UART on J4."
    made = signoff.add_decision(rev, _finding(**NOT_TESTED, reason=why), "known", ACTOR, NOW)
    assert made.reason_bound == why
    stored = json.loads((tmp_path / "board/revisions/rev-c/decisions.json").read_text("utf-8"))
    assert stored["decisions"][0]["reason_bound"] == why
    decisions = signoff.load_decisions(rev)
    same, other, none = signoff.with_decisions(
        [
            _finding(**NOT_TESTED, reason=why),
            _finding(**NOT_TESTED, reason="The plan was denied."),
            _finding(**NOT_TESTED, reason=None),
        ],
        decisions,
    )
    assert same.decision == made
    assert other.decision is None and none.decision is None


def test_a_not_tested_finding_without_a_reason_binds_the_empty_reason(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    made = signoff.add_decision(rev, _finding(**NOT_TESTED), "known", ACTOR, NOW)
    assert made.reason_bound == ""
    [found] = signoff.with_decisions([_finding(**NOT_TESTED)], signoff.load_decisions(rev))
    assert found.decision == made


def test_an_old_decision_without_reason_bound_asks_again_for_not_tested(tmp_path: Path) -> None:
    """A file written before reason_bound still reads. Its not-tested decisions no longer
    apply, since they do not say which reason they accepted. Other kinds still apply."""
    rev = _rev(tmp_path / "board")
    path = tmp_path / "board" / "revisions" / "rev-c" / "decisions.json"
    old = {
        "verdict": "NOT TESTED",
        "measured": "\u2014",
        "decision": "accept_known",
        "reason": "known",
        "by": "Ada Lovelace",
        "token_id": "tok_0000000a",
        "at": "2026-12-01T09:30:00+00:00",
    }
    fail = {**old, "finding_id": "REQ-PWR-04a:fail", "verdict": "FAIL", "measured": "42.8 mA"}
    path.write_text(
        json.dumps({"decisions": [{**old, "finding_id": "REQ-PWR-04a:not_tested"}, fail]}),
        "utf-8",
    )
    decisions = signoff.load_decisions(rev)
    assert [d.reason_bound for d in decisions] == [None, None]
    not_tested, failed = signoff.with_decisions(
        [_finding(**NOT_TESTED, reason="any"), _finding()], decisions
    )
    assert not_tested.decision is None
    assert failed.decision == decisions[1]
    signoff.add_decision(rev, _finding("43.1 mA"), "second", ACTOR, NOW)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "reason_bound" not in stored["decisions"][0]  # the old entry is kept as it was


def test_a_reason_bound_that_is_not_text_is_damage(tmp_path: Path) -> None:
    rev = _rev(tmp_path / "board")
    first = asdict(signoff.add_decision(rev, _finding(), "first", ACTOR, NOW))
    path = tmp_path / "board" / "revisions" / "rev-c" / "decisions.json"
    path.write_text(json.dumps({"decisions": [{**first, "reason_bound": 4}]}), "utf-8")
    with pytest.raises(signoff.DecisionError, match="reason_bound"):
        signoff.load_decisions(rev)
