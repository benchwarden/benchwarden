"""Finding decisions of a board revision and its two-person sign-off (spec §7).

A decision says a finding is accepted as known, with a reason. It is kept in
`<revision dir>/decisions.json` as `{"decisions": [...]}`, one entry per decision, appended and
never rewritten: a superseded decision stays in the file as history. The revision directory of
an implicit revision is the board folder (board/revisions.py).

A decision is bound to the finding's id (criterion and kind), its verdict and its displayed
measured text, and a not_tested decision also to the not-tested reason (`reason_bound`). It
applies only while all of them are the same. When a later job changes the verdict, the value or
the reason, the decision no longer applies and the finding asks again. A not_tested decision
written before `reason_bound` existed has none, so it no longer applies. With the
simulator's noise a retest usually asks again; that is intended. When several decisions match,
the latest one applies.

Writes go to a temporary file in the same folder, are synced, and replace the file in one step;
the folder is synced after. A reader never sees half a file and a failed write leaves the old
file as it was. A rewrite keeps the keys it does not know. The caller serialises writes per board
and writes the audit record before calling `add_decision`.

Signatures (spec §7) live in the signed copies, `<revision dir>/signed/<n>/signature.json`, one
file per copy, n = 1, 2, ... (a decimal number, no leading zero):

    {"job_id": "job_0123456789ab", "decisions_sha256": "<64 hex digits>",
     "signatures": [{"role": "validated", "by": "Ada Lovelace", "token_id": "tok_...",
                     "at": "2026-12-01T10:00:00+00:00", "sha256": "<64 hex digits>"}]}

`job_id` is the job whose results the signed report shows: a later counting job starts a new
draft, and the signatures of an earlier job no longer sign it. `by` is the admin token's label,
`at` is UTC ISO 8601, `sha256` is the SHA-256 of the frozen report in the same folder, and the
file-level `decisions_sha256` that of the frozen decisions.json (Ruling 30; a file written
before it has none, and reads as None). *released* appends its entry to the same file. A folder
that is not a number, or has no signature.json yet, holds no signature. `load_signatures` reads
them all.

Drafts (Ruling 28). The revision's current draft is its latest counting job (board/jobs.py).
`draft_state(rev, job_id)` gives its number n, its signatures and whether it is frozen: the
signatures are those of the highest signed copy made on that job. A draft without one takes the
next free number, after every numbered folder in `signed/`. A new counting job therefore starts
draft n+1 whatever the state of draft n, and `signed/<n>/` is never written again by a later
draft. From its first signature (*validated*) a draft is frozen: its report and decisions are
copied to `signed/<n>/` and the revision's decisions are read-only until a new job starts the
next draft.

Signing (`check_sign`, then `write_signature`). The rules: a named token, never the shared
bootstrap admin token, with a label (the signer's name); a counting job; a decision on every
fail and not-tested finding; one signature per role and draft; *released* only after *validated*
of the same draft, by a different person (another token id and another label, compared after
trim and casefold), and only while the frozen report and the frozen decisions still have the
SHA-256 that *validated* recorded. *Validated* writes report.html, decisions.json and
signature.json into a temporary folder in `signed/` and renames it to `signed/<n>/` in one step,
so a half-written copy never has a number. *Released* replaces signature.json in one step. The
caller serialises sign-offs with the decisions of the board and writes the audit record before
`write_signature`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from benchwarden.board.revisions import Revision, revision_dir

if TYPE_CHECKING:  # no import of the service layer at run time
    from benchwarden.board.findings import Finding
    from benchwarden.services.tokens import Actor

log = logging.getLogger(__name__)

DECISIONS_FILE = "decisions.json"
SIGNED_DIR = "signed"
SIGNATURE_FILE = "signature.json"
REPORT_FILE = "report.html"
BLOCKING_KINDS = ("fail", "not_tested")  # finding kinds that need a decision before a sign-off
Role = Literal["validated", "released"]
ROLES: tuple[Role, ...] = ("validated", "released")
_NUMBER = re.compile(r"^[1-9][0-9]{0,8}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
ACCEPT_KNOWN = "accept_known"
DECISION_KINDS = (ACCEPT_KNOWN,)
MAX_REASON = 500  # characters
DAMAGED = "the file is damaged"  # a DecisionError's cause for a file that does not parse


class DecisionError(Exception):
    """decisions.json can't be read, is not in the expected form, or can't be written.

    The message names the file. `cause` says what went wrong without any path (the OS error
    text, or "damaged"), for the audit's `*_failed` records; None when there is nothing more to
    say."""

    def __init__(self, message: str, *, cause: str | None = None) -> None:
        super().__init__(message)
        self.cause = cause


class SignatureError(DecisionError):
    """A signature.json can't be read or is not in the expected form, or a signed copy can't
    be written."""


class SignRefused(Exception):
    """A sign-off the rules refuse: `message` says why, `hint` says what to do."""

    def __init__(self, message: str, hint: str) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class Decision:
    finding_id: str
    verdict: str
    measured: str
    decision: str
    reason: str
    by: str | None  # the admin token's label; None for a token without one
    token_id: str
    at: str  # UTC, ISO 8601
    # The not-tested reason a not_tested decision was made for ("" when the finding had none);
    # None for other kinds and in a decision written before this field.
    reason_bound: str | None = None


@dataclass(frozen=True)
class Signature:
    role: Role
    by: str  # the admin token's label; signing refuses a token without one
    token_id: str
    at: str  # UTC, ISO 8601
    sha256: str  # of the frozen report in signed/<number>/
    number: int  # the n of signed/<n>/
    job_id: str  # the job whose results the signed report shows
    # of the frozen decisions.json in signed/<number>/ (file-level); None in a file without it
    decisions_sha256: str | None = None


@dataclass(frozen=True)
class DraftState:
    """The current draft of a revision: the report of its latest counting job."""

    number: int  # n: its signed copy is signed/<n>/
    job_id: str | None  # the job the draft shows; None without a counting job
    signatures: tuple[Signature, ...] = ()  # in the order they were made

    @property
    def frozen(self) -> bool:
        """True from the first signature: the report and decisions are in signed/<n>/."""
        return bool(self.signatures)

    def signed(self, role: Role) -> Signature | None:
        return next((s for s in self.signatures if s.role == role), None)

    @property
    def status(self) -> str:
        """ "draft", "validated" or "released"."""
        if self.signed("released"):
            return "released"
        return "validated" if self.signed("validated") else "draft"


def _entry(raw: object) -> Decision:
    if not isinstance(raw, dict):
        raise DecisionError("a decision is not a JSON object")
    text = ("finding_id", "verdict", "measured", "decision", "reason", "token_id", "at")
    values: dict[str, Any] = {}
    for key in text:
        value = raw.get(key)
        if not isinstance(value, str):
            raise DecisionError(f"a decision has no text {key!r}")
        values[key] = value
    by = raw.get("by")
    if by is not None and not isinstance(by, str):
        raise DecisionError("a decision's 'by' is neither text nor null")
    bound = raw.get("reason_bound")  # absent in a file written before it: None
    if bound is not None and not isinstance(bound, str):
        raise DecisionError("a decision's 'reason_bound' is neither text nor null")
    return Decision(by=by, reason_bound=bound, **values)


def _read_decisions(path: Path) -> tuple[dict[str, Any], list[Decision]] | None:
    """decisions.json as read (its keys kept) and its decisions; None without the file."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise DecisionError(
            f"{path} can't be read ({exc.strerror or exc}).", cause=_os_cause(exc)
        ) from None
    except UnicodeDecodeError:
        raise DecisionError(f"{path} is damaged: it is not UTF-8 text.", cause=DAMAGED) from None
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or not isinstance(data.get("decisions"), list):
            raise DecisionError('the file is not {"decisions": [...]}')
        return data, [_entry(raw) for raw in data["decisions"]]
    except (ValueError, DecisionError) as exc:
        raise DecisionError(f"{path} is damaged: {exc}.", cause=DAMAGED) from None


def load_decisions(rev: Revision) -> list[Decision]:
    """The revision's decisions in the order they were made; [] without the file. Raises
    DecisionError when the file can't be read or is not in the expected form."""
    read = _read_decisions(revision_dir(rev) / DECISIONS_FILE)
    return read[1] if read is not None else []


def frozen_decisions(rev: Revision) -> bytes:
    """The bytes of the revision's decisions.json as they are now, for a signed copy (an empty
    list without the file). Raises DecisionError when the file is damaged."""
    path = revision_dir(rev) / DECISIONS_FILE
    if _read_decisions(path) is None:
        return b'{"decisions": []}\n'
    try:
        return path.read_bytes()
    except OSError as exc:
        raise DecisionError(
            f"{path} can't be read ({exc.strerror or exc}).", cause=_os_cause(exc)
        ) from None


def _signature(
    raw: object, number: int, job_id: str, decisions_sha256: str | None = None
) -> Signature:
    if not isinstance(raw, dict):
        raise SignatureError("a signature is not a JSON object")
    values: dict[str, str] = {}
    for key in ("role", "by", "token_id", "at", "sha256"):
        value = raw.get(key)
        if not isinstance(value, str) or not value:
            raise SignatureError(f"a signature has no text {key!r}")
        values[key] = value
    if values["role"] not in ROLES:
        raise SignatureError(f"{values['role']!r} is not a role ({', '.join(ROLES)})")
    if not _SHA256.match(values["sha256"]):
        raise SignatureError("a signature's sha256 is not 64 hex digits")
    return Signature(
        role=values["role"],
        by=values["by"],
        token_id=values["token_id"],
        at=values["at"],
        sha256=values["sha256"],
        number=number,
        job_id=job_id,
        decisions_sha256=decisions_sha256,
    )


def load_signatures(rev: Revision) -> list[Signature]:
    """Every signature of the revision, by copy number and then in the order they were made;
    [] without `signed/`. Raises SignatureError when a signature.json can't be read or is not
    in the expected form."""
    root = revision_dir(rev) / SIGNED_DIR
    out: list[Signature] = []
    for number in _numbers(rev):
        read = _read_signature_file(root / str(number) / SIGNATURE_FILE)
        if read is None:
            continue  # a folder without a signature: nobody signed it
        data, job_id = read
        digest = data.get("decisions_sha256")  # checked by _read_signature_file
        out += [_signature(raw, number, job_id, digest) for raw in data["signatures"]]
    return out


def _read_signature_file(path: Path) -> tuple[dict[str, Any], str] | None:
    """signature.json as read (its keys kept) and its job id; None without the file. Every
    entry is checked. Raises SignatureError."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SignatureError(
            f"{path} can't be read ({exc.strerror or exc}).", cause=_os_cause(exc)
        ) from None
    except UnicodeDecodeError:
        raise SignatureError(f"{path} is damaged: it is not UTF-8 text.", cause=DAMAGED) from None
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or not isinstance(data.get("signatures"), list):
            raise SignatureError('the file is not {"job_id": ..., "signatures": [...]}')
        job_id = data.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise SignatureError("the file has no text 'job_id'")
        digest = data.get("decisions_sha256")
        if digest is not None and not (isinstance(digest, str) and _SHA256.match(digest)):
            raise SignatureError("its decisions_sha256 is not 64 hex digits")
        for raw in data["signatures"]:
            _signature(raw, 1, job_id)
        return data, job_id
    except (ValueError, SignatureError) as exc:
        raise SignatureError(f"{path} is damaged: {exc}.", cause=DAMAGED) from None


def _numbers(rev: Revision) -> list[int]:
    """The numbered folders in signed/, signed or not."""
    root = revision_dir(rev) / SIGNED_DIR
    if not root.is_dir():
        return []
    return sorted(int(p.name) for p in root.iterdir() if _NUMBER.match(p.name) and p.is_dir())


def draft_signatures(signatures: Iterable[Signature], job_id: str | None) -> list[Signature]:
    """The signatures of the draft that shows `job_id`: those of the highest signed copy made
    on that job, in order; [] when none was."""
    mine = [s for s in signatures if job_id is not None and s.job_id == job_id]
    copy = max((s.number for s in mine), default=None)
    return [s for s in mine if s.number == copy]


def draft_state(rev: Revision, job_id: str | None) -> DraftState:
    """The current draft of the revision, whose latest counting job is `job_id` (None: none
    yet). Raises SignatureError when a signature.json is damaged."""
    mine = draft_signatures(load_signatures(rev), job_id)
    if mine:
        return DraftState(mine[0].number, job_id, tuple(mine))
    return DraftState(max(_numbers(rev), default=0) + 1, job_id)


def applies(decision: Decision, finding: Finding) -> bool:
    """True when `decision` was made on this finding as it is now: same id, verdict and
    measured text, and for a not_tested finding the same not-tested reason. A not_tested
    decision without `reason_bound` (written before it existed) never applies, so the finding
    asks again."""
    if finding.kind == "not_tested" and decision.reason_bound != (finding.reason or ""):
        return False
    return (
        decision.finding_id == finding.id
        and decision.verdict == finding.verdict
        and decision.measured == finding.measured
    )


def with_decisions(findings: Iterable[Finding], decisions: list[Decision]) -> list[Finding]:
    """The findings, each with the latest decision that applies to it, else None."""
    out = []
    for f in findings:
        found = next((d for d in reversed(decisions) if applies(d, f)), None)
        out.append(replace(f, decision=found))
    return out


def bound_reason(finding: Finding) -> str | None:
    """The reason a decision on `finding` binds: its not-tested reason ("" without one) for a
    not_tested finding, else None."""
    return (finding.reason or "") if finding.kind == "not_tested" else None


def add_decision(
    rev: Revision, finding: Finding, reason: str, actor: Actor, now: datetime
) -> Decision:
    """Append an "accept_known" decision on `finding` by `actor` and return it. `at` is `now` in
    UTC. Raises DecisionError when the file is damaged or can't be written; the file is then
    left as it was."""
    made = Decision(
        finding_id=finding.id,
        verdict=finding.verdict,
        measured=finding.measured,
        decision=ACCEPT_KNOWN,
        reason=reason,
        by=actor.label,
        token_id=actor.token_id,
        at=now.astimezone(UTC).isoformat(timespec="seconds"),
        reason_bound=bound_reason(finding),
    )
    path = revision_dir(rev) / DECISIONS_FILE
    read = _read_decisions(path)
    data = read[0] if read is not None else {"decisions": []}
    data["decisions"].append(asdict(made))  # the entries before it are kept as read
    try:
        replace_file(path, _json_bytes(data))
    except OSError as exc:
        raise DecisionError(
            f"{path} can't be written ({exc.strerror or exc}).", cause=_os_cause(exc)
        ) from None
    return made


# ------------------------------------------------------------------ sign-off
def same_person(signed: Signature, actor: Actor) -> bool:
    """True when `actor` is who made `signed`: the same token, or the same label after trim
    and casefold."""
    label = (actor.label or "").strip().casefold()
    return actor.token_id == signed.token_id or (bool(label) and label == _key(signed.by))


def _key(name: str) -> str:
    return name.strip().casefold()


def report_sha256(html: str) -> str:
    """The SHA-256 of a report as it is written (UTF-8)."""
    return hashlib.sha256(html.encode("utf-8")).hexdigest()


def _listed(ids: list[str]) -> str:
    shown = ", ".join(ids[:5])
    return shown + (f" and {len(ids) - 5} more" if len(ids) > 5 else "")


def check_sign(
    rev: Revision,
    state: DraftState,
    role: Role,
    actor: Actor,
    open_findings: Iterable[Finding],
) -> None:
    """Refuse a sign-off the rules do not allow (the module docstring). `open_findings` are the
    revision's current findings without an applying decision; the blocking kinds among them
    refuse it. Raises SignRefused with what to do."""
    draft = f"Draft {state.number} of revision {rev.label}"
    named = (
        "Create one: `benchwarden token create --principal "
        f'{actor.principal} --label "Your Name"`. Then sign in to the console with it.'
    )
    if actor.bootstrap:  # known by its record id (services/tokens.py), not by its label
        raise SignRefused(
            "This is the shared bootstrap admin token, so a sign-off could not say which person "
            "signed. Sign with a token that carries your name as its label.",
            named,
        )
    if not (actor.label or "").strip():
        raise SignRefused(
            "This admin token has no label, so a sign-off could not say who signed. "
            "Sign with a token that carries your name as its label.",
            named,
        )
    if state.job_id is None:
        raise SignRefused(
            f"Revision {rev.label} has no job that tested anything, so there is no report to sign.",
            "Validate this revision first. Its report comes from its latest job that tested "
            "something.",
        )
    validated, released = state.signed("validated"), state.signed("released")
    done = validated if role == "validated" else released
    if done is not None:
        raise SignRefused(
            f"{draft} is already {role} by {done.by}. A draft takes one signature per role.",
            (
                "Sign it as released with another person's token, or run a new validation "
                f"of the revision to start draft {state.number + 1}."
                if role == "validated"
                else f"A new validation of the revision starts draft {state.number + 1}."
            ),
        )
    if role == "released":
        if validated is None:
            raise SignRefused(
                f"{draft} is not validated yet. Sign it as validated first.",
                "Released needs the validated signature of the same draft, by another person.",
            )
        if same_person(validated, actor):
            raise SignRefused(
                f"{validated.by} validated {draft.lower()}. Released needs a different person: "
                "another token and another name.",
                "Ask a second engineer to sign as released with their own admin token.",
            )
    blocking = [f.id for f in open_findings if f.kind in BLOCKING_KINDS and f.decision is None]
    if blocking:
        count = (
            "1 fail or not-tested finding has"
            if len(blocking) == 1
            else (f"{len(blocking)} fail or not-tested findings have")
        )
        if state.frozen:  # a decision that no longer applies, on a signed draft (Ruling 38)
            raise SignRefused(
                f"{count} no decision: {_listed(blocking)}. A sign-off needs a decision on "
                f"each, and the decisions of draft {state.number} are read-only.",
                f"Run a new validation of revision {rev.label} to start draft "
                f"{state.number + 1}, decide, then sign.",
            )
        raise SignRefused(
            f"{count} no decision: {_listed(blocking)}. A sign-off needs a decision on each.",
            "Accept each one as known with a reason, or retest, then sign.",
        )
    if role == "released" and validated is not None:
        for name, recorded in (
            (REPORT_FILE, validated.sha256),
            (DECISIONS_FILE, validated.decisions_sha256),
        ):
            _check_frozen(rev, state.number, name, recorded)


def _check_frozen(rev: Revision, number: int, name: str, recorded: str | None) -> None:
    """Refuse *released* unless `signed/<number>/<name>` still has the SHA-256 that *validated*
    recorded."""
    where = f"signed/{number}/{name}"
    if recorded is None:
        raise SignRefused(
            f"The signed copy {number} records no SHA-256 for {name}, so released can't attest it.",
            "Run a new validation of the revision to start a new draft, and sign that.",
        )
    path = revision_dir(rev) / SIGNED_DIR / str(number) / name
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise SignRefused(
            f"The signed copy {where} can't be read ({exc.strerror or exc}). Released attests "
            "that copy.",
            "Restore the file, or run a new validation of the revision to start a new draft.",
        ) from None
    if digest != recorded:
        raise SignRefused(
            f"The signed copy {where} no longer matches the SHA-256 recorded when it was "
            "validated. Released can't attest a changed copy.",
            "Restore the file from a backup. The audit log's report_signed record holds the "
            "hash. Or run a new validation to start a new draft.",
        )


def copy_intact(rev: Revision, signatures: Iterable[Signature]) -> bool | None:
    """Whether the signed copy of these signatures (one draft's) still has the SHA-256 of its
    report and of its decisions that *validated* recorded. None without a signature; False when
    a file differs, can't be read, or has no recorded hash."""
    validated = next((s for s in signatures if s.role == "validated"), None)
    if validated is None:
        return None
    folder = revision_dir(rev) / SIGNED_DIR / str(validated.number)
    for name, recorded in (
        (REPORT_FILE, validated.sha256),
        (DECISIONS_FILE, validated.decisions_sha256),
    ):
        try:
            if recorded is None or hashlib.sha256((folder / name).read_bytes()).hexdigest() != (
                recorded
            ):
                return False
        except OSError:
            return False
    return True


def new_signature(
    state: DraftState,
    role: Role,
    actor: Actor,
    sha256: str,
    now: datetime,
    *,
    decisions_sha256: str | None = None,
) -> Signature:
    """The signature `actor` makes on the draft: `by` is the token's label, `at` is `now` in
    UTC, `sha256` and `decisions_sha256` those of the frozen report and decisions. Call
    `check_sign` first."""
    if state.job_id is None or not actor.label:
        raise ValueError("check_sign refuses a draft without a job or a token without a label")
    return Signature(
        role=role,
        by=actor.label.strip(),
        token_id=actor.token_id,
        at=now.astimezone(UTC).isoformat(timespec="seconds"),
        sha256=sha256,
        number=state.number,
        job_id=state.job_id,
        decisions_sha256=decisions_sha256,
    )


def decisions_sha256(decisions: bytes) -> str:
    """The SHA-256 of a frozen decisions.json as it is written."""
    return hashlib.sha256(decisions).hexdigest()


def _signature_entry(sig: Signature) -> dict[str, str]:
    return {
        "role": sig.role,
        "by": sig.by,
        "token_id": sig.token_id,
        "at": sig.at,
        "sha256": sig.sha256,
    }


def write_signature(
    rev: Revision,
    sig: Signature,
    *,
    report_html: str | None = None,
    decisions: bytes | None = None,
) -> None:
    """Write `sig` to `signed/<sig.number>/`. *Validated* writes the frozen report (whose
    SHA-256 must be `sig.sha256`), the decisions (`sig.decisions_sha256`) and signature.json
    into a new folder, all at once. *Released* appends its entry to that folder's
    signature.json. Raises SignatureError when the copy can't be written; nothing is left
    half-written."""
    root = revision_dir(rev) / SIGNED_DIR
    if sig.role == "released":
        path = root / str(sig.number) / SIGNATURE_FILE
        read = _read_signature_file(path)
        if read is None or read[1] != sig.job_id:
            raise SignatureError(
                f"{path} has no validated signature of job {sig.job_id}.",
                cause=f"no validated signature of job {sig.job_id}",
            )
        data = read[0]
        data["signatures"].append(_signature_entry(sig))
        try:
            replace_file(path, _json_bytes(data))
        except OSError as exc:
            raise SignatureError(
                f"{path} can't be written ({exc.strerror or exc}).", cause=_os_cause(exc)
            ) from None
        return
    if (
        report_html is None
        or decisions is None
        or report_sha256(report_html) != sig.sha256
        or decisions_sha256(decisions) != sig.decisions_sha256
    ):
        raise ValueError("a validated signature needs its report and decisions, with their SHA-256")
    final = root / str(sig.number)
    tag = uuid.uuid4().hex[:8]
    fresh = not root.is_dir()  # the first copy: signed/ is created with it, in the same rename
    if fresh:
        staged = revision_dir(rev) / f".tmp-{SIGNED_DIR}-{tag}"  # becomes signed/
        tmp, moved, target = staged / str(sig.number), staged, root
    else:
        tmp = root / f".tmp-{sig.number}-{tag}"  # not a number: never read
        moved, target = tmp, final
    signature = {
        "job_id": sig.job_id,
        "decisions_sha256": sig.decisions_sha256,
        "signatures": [_signature_entry(sig)],
    }
    try:
        if final.exists():
            raise FileExistsError(17, "the folder exists already", str(final))
        tmp.mkdir(parents=True)
        for name, content in (
            (REPORT_FILE, report_html.encode("utf-8")),
            (DECISIONS_FILE, decisions),
            (SIGNATURE_FILE, _json_bytes(signature)),
        ):
            _write_synced(tmp / name, content)
        _fsync_dir(tmp)
        if fresh:
            _fsync_dir(moved)
        moved.rename(target)  # os.rename, one step: signed/<n>/ is complete or absent
    except OSError as exc:
        shutil.rmtree(moved, ignore_errors=True)
        raise SignatureError(
            f"{final} can't be written ({exc.strerror or exc}).", cause=_os_cause(exc)
        ) from None
    _sync_dir(target.parent)


# ------------------------------------------------------------------ files
def _json_bytes(data: object) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _write_synced(path: Path, data: bytes) -> None:
    with path.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _os_cause(exc: OSError) -> str:
    """An OS error without its file name: the OS text, else the error's class name."""
    return exc.strerror or type(exc).__name__


def replace_file(path: Path, data: bytes) -> None:
    """Write `path` through a synced temporary file and os.replace, then sync the folder.
    Raises OSError; the file is then as it was. services/boards.py writes job.json with it."""
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        _write_synced(tmp, data)
        tmp.replace(path)  # os.replace, one step
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    _sync_dir(path.parent)


def _fsync_dir(path: Path) -> None:
    """Sync a folder's entries to disk (POSIX; elsewhere a folder can't be opened)."""
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_dir(path: Path) -> None:
    """`_fsync_dir` after a rename that already happened: the new entry is visible, so a
    failure is logged, not raised (raising would report a write that readers already see)."""
    try:
        _fsync_dir(path)
    except OSError:
        log.warning("could not sync the folder %s", path, exc_info=True)


__all__ = [
    "ACCEPT_KNOWN",
    "BLOCKING_KINDS",
    "DECISIONS_FILE",
    "DECISION_KINDS",
    "MAX_REASON",
    "REPORT_FILE",
    "ROLES",
    "SIGNATURE_FILE",
    "SIGNED_DIR",
    "Decision",
    "DecisionError",
    "DraftState",
    "Role",
    "SignRefused",
    "Signature",
    "SignatureError",
    "add_decision",
    "applies",
    "check_sign",
    "copy_intact",
    "decisions_sha256",
    "draft_signatures",
    "draft_state",
    "frozen_decisions",
    "load_decisions",
    "load_signatures",
    "new_signature",
    "replace_file",
    "report_sha256",
    "same_person",
    "with_decisions",
    "write_signature",
]
