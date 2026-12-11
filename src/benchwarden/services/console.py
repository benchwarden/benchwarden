"""Console reads for the admin API: the bench as the console shows it (admin API only, INV-5).

`ConsoleService.bench` reuses what `bench_describe` uses: the devices of the bench file, the
effective rules of the running policy and the native protection levels the executor programmed.
It computes no limit of its own. Every call needs a human admin; nothing here changes state.

`ConsoleService.overview` is the Today screen: counts for a window (default: since 18:00 UTC the
day before) from the runs store and the audit log, the "Needs you" queue and the boards in
validation. The limit violations that reached hardware are each run's report number
(`safety_statistics` over the run's audit range), summed over the runs in the window.

`ConsoleService.insights` is the Insights screen: bench use by hour of the week from the runs
store, days per board revision from the boards' jobs and sign-offs, and the denied commands of
the audit log per reason code and rule, for the last 1 to 365 days.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool

from benchwarden.api_version import API_VERSION
from benchwarden.config.bench import PsuDevice
from benchwarden.config.policy import ActionRunRule, CanSendRule, RelaySetRule
from benchwarden.core.audit import (
    AuditCursor,
    RecordFilter,
    iter_records,
    read_after,
    redact,
)
from benchwarden.core.policy.decision import format_utc
from benchwarden.core.reports.render import safety_statistics
from benchwarden.core.runs.model import FINAL_RUN_STATES
from benchwarden.core.safety import LATCH_STATES
from benchwarden.errors import AuditUnavailable, ReasonCode
from benchwarden.services.bench import ServiceError
from benchwarden.services.boards import BoardsService
from benchwarden.services.runs import RunError

if TYPE_CHECKING:
    from benchwarden.core.store import RunRow
    from benchwarden.services.admin import AdminService
    from benchwarden.services.bench import BenchRuntime
    from benchwarden.services.tokens import Actor

log = logging.getLogger(__name__)

MAX_AUDIT_LIMIT = 500
TICK_S = 1.0
PING_S = 15.0
EVENT_BATCH = 200
WINDOW_START_HOUR = 18  # the default window starts at 18:00 UTC the day before
_OUTCOME_KEYS = {"allow": "allowed", "deny": "denied", "approval_required": "approval_required"}
MAX_WINDOW_DAYS = 31  # a longer window is refused: the overview reads the audit log of it
NEEDS_ORDER = ("latched", "approval", "fail", "near_limit", "flaky", "not_tested")
_FINAL = frozenset(s.value for s in FINAL_RUN_STATES)
_NO_VALUE = ("", "\u2014", "\u2013")  # a criterion with no measured value shows a dash
DEFAULT_INSIGHT_DAYS = 28
MAX_INSIGHT_DAYS = 365  # the insights read the audit log of the whole window
NIGHT_FROM, NIGHT_UNTIL = 18, 7  # night is 18:00 to 07:00 UTC
SATURDAY = 5  # datetime.weekday(): Saturday and Sunday are 5 and 6

__all__ = [
    "AGENT_CANNOT",
    "API_VERSION",
    "DEFAULT_INSIGHT_DAYS",
    "MAX_INSIGHT_DAYS",
    "ConsoleService",
    "default_since",
    "parse_days",
    "parse_since",
]

AGENT_CANNOT = [
    "Edit the policy or raise a limit.",
    "Reset a latch.",
    "Change the mode.",
    "Switch off the watchdog or the e-stop.",
]


class ConsoleService:
    """Read-only views for the console."""

    def __init__(
        self, runtime: BenchRuntime, admin: AdminService, boards: BoardsService | None = None
    ) -> None:
        self._rt = runtime
        self._admin = admin
        self._boards = boards or BoardsService(runtime, admin)

    def bench(self, who: str) -> dict[str, Any]:
        """The bench, its devices with limits and protection, and who needs whose approval.
        A simulated SN-B board (sim.sensor_node) carries the variant it behaves as now
        (`sim_variant`). `model_available` says whether a validation can use the real model
        (BoardsService.model_available); nothing of the key is returned. Raises ServiceError
        unless `who` is a human admin."""
        self._admin.require_admin(who)
        rt = self._rt
        boards = rt.world.boards if rt.world is not None else {}
        devices: list[dict[str, Any]] = []
        for device_id, device in rt.bench.devices.items():
            entry: dict[str, Any] = {
                "id": device_id,
                "driver": device.driver,
                "type": getattr(device.device_type, "value", None),
            }
            if device_id in boards:
                entry["sim_variant"] = boards[device_id].variant
            if isinstance(device, PsuDevice):
                rules = rt.policy.devices.get(device_id)
                rule = rules.psu_set if rules else None
                limits = rule.limits if rule else {}
                health = rt.executor.health(device_id)
                voltage, current = limits.get("voltage"), limits.get("current_limit")
                entry["channels"] = [
                    {
                        "id": ch,
                        "limits": {
                            "voltage_min": voltage.min if voltage else None,
                            "voltage_max": voltage.max if voltage else None,
                            "current_min": current.min if current else None,
                            "current_max": current.max if current else None,
                        },
                        "protection": {
                            "ovp": health.details.get(f"{ch}.ovp"),
                            "ocp": health.details.get(f"{ch}.ocp"),
                        },
                    }
                    for ch in device.channels
                    if rule is None or rule.channels is None or ch in rule.channels
                ]
            devices.append(entry)
        approval_rules: list[dict[str, str]] = []
        agent_can: list[str] = []
        for device_id, rules in rt.policy.devices.items():
            for op, rule in rules.rules().items():
                if rule.allow:
                    agent_can.append(f"{op} on {device_id}")
                if rule.approval == "always":
                    approval_rules.append({"rule": op, "op": op, "device": device_id})
                subs = (
                    rule.actions
                    if isinstance(rule, ActionRunRule)
                    else rule.relays
                    if isinstance(rule, RelaySetRule)
                    else None
                )
                for name, sub in (subs or {}).items():
                    if sub.approval == "always":
                        approval_rules.append({"rule": name, "op": op, "device": device_id})
                if isinstance(rule, CanSendRule):
                    for p in rule.payload_rules:
                        if p.approval == "always":
                            name = f"{p.id:#x} {p.data_prefix}"
                            approval_rules.append({"rule": name, "op": op, "device": device_id})
        return {
            "bench": rt.bench.name,
            "devices": devices,
            "approval_rules": approval_rules,
            "agent_can": agent_can,
            "agent_cannot": list(AGENT_CANNOT),
            "model_available": self._boards.model_available(),
        }

    def audit(
        self, who: str, after: int = 0, limit: int = 200, run_id: str | None = None
    ) -> dict[str, Any]:
        """Full audit records with `seq > after`, oldest first, redacted again on the way out.

        `last_seq` is where the next call starts. With `limit` records it is the seq of the
        last one. With fewer, everything up to the log's head was scanned, so it is that head
        (at least `after`), even when the records past the last one returned do not match the
        run filter: a reader never scans them again. Raises ServiceError unless `who` is a
        human admin, `after` is 0 or more and `limit` is 1 to 500."""
        self._admin.require_admin(who)
        if after < 0:
            raise ServiceError(ReasonCode.INVALID_PARAMS, "after must be 0 or more.")
        if not 1 <= limit <= MAX_AUDIT_LIMIT:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS, f"limit must be between 1 and {MAX_AUDIT_LIMIT}."
            )
        rt = self._rt
        head = rt.audit.head[0]  # before the flush: every record up to it is then on disk
        rt.audit.flush()
        filt = RecordFilter(run_id=run_id) if run_id else None
        secrets = rt.audit.secrets
        records = [
            redact(rec, secrets) for rec in read_after(rt.data_dir / "audit", after, limit, filt)
        ]
        last = records[-1]["seq"] if records else after
        if len(records) < limit:
            last = max(last, head, after)
        return {"records": records, "last_seq": last}

    # ------------------------------------------------------------------ overview (Today)
    def overview(self, who: str, since: datetime | None = None) -> dict[str, Any]:
        """The Today screen for the window `since` (default: 18:00 UTC the day before) to now.

        Counts come from stored data, each clipped to the window: runs started and finished in
        it (a run that never started is not counted), steps started in it, policy decisions
        written in it, the limit violations that reached hardware in it, and bench hours busy
        from run start and end times. `commands.requested` is `allowed + denied +
        approval_required`, one per decision record; a command called again after its approval
        is a second request. The limit violations are the run reports' rule
        (`safety_statistics` over each run's audit range) applied to the records written in the
        window: a run wholly inside the window counts exactly its report's figure.
        `needs_you` is ordered latched, approval, fail (new first), near_limit, flaky,
        not_tested. Blocking (it reads the audit log and every board's results): the admin API
        calls it on a worker thread. Raises ServiceError unless `who` is a human admin, for a
        `since` later than now, or for a window longer than MAX_WINDOW_DAYS."""
        self._admin.require_admin(who)
        rt = self._rt
        until = rt.clock.now_utc().astimezone(UTC)
        start = _utc(since) if since is not None else default_since(until)
        if start > until:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                "since is later than now.",
                hint="Pass a time in the past, or leave since out for 18:00 UTC yesterday.",
            )
        if until - start > timedelta(days=MAX_WINDOW_DAYS):
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"The window is longer than {MAX_WINDOW_DAYS} days.",
                hint=f"Pass a since within the last {MAX_WINDOW_DAYS} days.",
            )
        runs = rt.store.runs_overlapping(start, until)
        commands, violations = self._window_audit(runs, start, until)
        boards, findings = self._board_findings(who, start, until)
        return {
            "since": _iso(start),
            "until": _iso(until),
            "runs_started": sum(
                1 for r in runs if r.started_at is not None and start <= r.started_at <= until
            ),
            "runs_finished": sum(
                1 for r in runs if r.finished_at is not None and start <= r.finished_at <= until
            ),
            "steps": sum(
                1
                for r in runs
                for s in rt.store.list_steps(r.id)
                if s.started_at is not None and start <= s.started_at <= until
            ),
            "commands": commands,
            "limit_violations_reaching_hardware": violations,
            "bench_hours_busy": _busy_hours(runs, start, until),
            "needs_you": [*self._latched(), *self._approvals(who), *findings],
            "boards": boards,
        }

    def _window_audit(
        self, runs: list[RunRow], since: datetime, until: datetime
    ) -> tuple[dict[str, int], int]:
        """Decisions written in the window, and the limit violations that reached hardware in it.

        One pass over the audit log, from the day before the earliest run start (or `since`,
        whichever is earlier, but never more than MAX_WINDOW_DAYS before `since`). Per run:
        the report's count over the run's records written up to `until`, minus the same count
        over its records written before `since`, never below 0. Both lists start at the run's
        first record, so an execution in the window still sees the allow decision written
        before it. Both are seq prefixes: they stop at the first record past the bound, so a
        record stamped earlier after a backward clock step stays on its side of the cut."""
        rt = self._rt
        with contextlib.suppress(AuditUnavailable):  # read what is on disk
            rt.audit.flush()
        earliest = min([since, *(r.started_at for r in runs if r.started_at is not None)])
        earliest = max(earliest, since - timedelta(days=MAX_WINDOW_DAYS))
        ranges = {r.id: (r.audit_seq_first, r.audit_seq_last) for r in runs}
        per_run: dict[str, list[dict[str, Any]]] = {r.id: [] for r in runs}
        low, high = format_utc(since), format_utc(until)
        counts = {"requested": 0, "allowed": 0, "denied": 0, "approval_required": 0}
        audit_dir = rt.data_dir / "audit"
        for rec in iter_records(audit_dir, from_date=(earliest - timedelta(days=1)).date()):
            seq = rec["seq"]
            for run_id, (first, last) in ranges.items():
                if first is not None and seq >= first and (last is None or seq <= last):
                    per_run[run_id].append(rec)
            if rec.get("kind") != "decision" or not low <= str(rec.get("ts") or "") <= high:
                continue
            if (rec.get("command") or {}).get("op") == "run.start":
                continue  # not a bench command (the run report leaves it out too)
            outcome = str((rec.get("decision") or {}).get("outcome"))
            key = _OUTCOME_KEYS.get(outcome)
            if key is None:  # not a decision outcome: no count can say what it was
                log.warning("audit record %s has no known decision outcome", rec["seq"])
                continue
            counts["requested"] += 1
            counts[key] += 1

        def reached(records: list[dict[str, Any]], run: RunRow) -> int:
            stats = safety_statistics(records, run.id, plan_approval_id=run.approval_id)
            return int(stats["limit_violations_reaching_hardware"])

        def prefix(records: list[dict[str, Any]], keep: Callable[[str], bool]) -> list[Any]:
            # A seq prefix: the log is in seq order and its ts may step back (audit.py).
            return list(itertools.takewhile(lambda r: keep(str(r.get("ts") or "")), records))

        violations = 0
        for run in runs:
            records = per_run[run.id]
            upto = prefix(records, lambda ts: ts <= high)
            before = prefix(records, lambda ts: ts < low)
            violations += max(0, reached(upto, run) - reached(before, run))
        return counts, violations

    def _latched(self) -> list[dict[str, Any]]:
        safety = self._rt.safety
        if safety.state not in LATCH_STATES:
            return []
        failed = safety.state.value == "SAFE_STATE_FAILED"
        why = ": ".join(x for x in (safety.gate.trigger, safety.gate.reason) if x)
        title = (
            "The safe-state pass failed and the bench is latched."
            if failed
            else "The bench is latched in its safe state."
        )
        detail = (why.rstrip(". ") + ". " if why else "") + (
            "Outputs stay off until an admin inspects the bench and resets the latch."
        )
        return [_item("latched", title, detail, "#bench")]

    def _approvals(self, who: str) -> list[dict[str, Any]]:
        rows = sorted(self._admin.list_approvals(who, "pending"), key=lambda a: a["expires_at"])
        out = []
        for row in rows:
            summary = row.get("summary") or {}
            what = "A plan run" if row["kind"] == "plan" else "A command"
            asked = row.get("requested_by") or summary.get("requester") or "an unknown principal"
            detail = f"{what} requested by {asked}. It expires at {_when(row['expires_at'])}."
            title = str(summary.get("text") or row["approval_id"])
            target = f"#today/approval/{quote(row['approval_id'], safe='')}"
            item = _item("approval", title, detail, target)
            item["approval"] = row
            out.append(item)
        return out

    def _board_findings(
        self, who: str, since: datetime, until: datetime
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Per registered board: its latest revision with criterion counts, and queue items.

        Fails come from every revision whose latest counting job finished in the window (its
        start time when the job has no end), latest revision first; a latest-revision job with
        no readable time still counts. Near limit, flaky and not tested are the latest
        revision's findings whatever their time. A finding with a decision that applies
        (board/signoff.py) is left out, whatever its kind: it needs no one now. It is back when
        a later job changes its verdict or measured value (Ruling 26). A board that cannot be
        read is listed with its error and adds no items. An earlier revision that cannot be read
        (a damaged decisions.json, say) adds no fails and sets the board's error, so its fails
        are not dropped silently."""
        boards: list[dict[str, Any]] = []
        found: dict[str, list[dict[str, Any]]] = {k: [] for k in NEEDS_ORDER[2:]}
        for info in self._boards.list(who):
            board_id = info["id"]
            entry: dict[str, Any] = {
                "board_id": board_id,
                "name": info["name"],
                "revision": None,
                "job_id": None,
                "finished_at": None,
                "counts": None,
                "error": None,
                "target": f"#boards/{quote(board_id, safe='')}",
            }
            boards.append(entry)
            try:
                grid = self._boards.revisions(who, board_id)
                data = self._boards.findings(who, board_id, None)
            except ServiceError as exc:
                entry["error"] = exc.message
                continue
            label = data["revision"]
            entry["revision"] = label
            labels = [r["label"] for r in grid["revisions"]]
            column = labels.index(label) if label in labels else None
            job_id = grid["revisions"][column]["job_id"] if column is not None else None
            jobs = {str(j.get("id")): j for j in info["jobs"]}
            job_time = _job_times(jobs)
            if column is not None and job_id is not None:
                near = sum(1 for f in data["findings"] if f["kind"] == "near_limit")
                entry.update(
                    job_id=job_id,
                    finished_at=_iso_or_none(job_time.get(job_id)),
                    counts=_criterion_counts(grid["rows"], column, near),
                )
            for f in data["findings"]:
                if f["kind"] != "fail" and f.get("decision") is None:
                    found[f["kind"]].append(_finding_item(f, board_id, label))
            for rev in reversed(grid["revisions"]):
                rev_label, rev_job = rev["label"], rev["job_id"]
                when = job_time.get(rev_job) if rev_job is not None else None
                if rev_label == label:
                    fails = data["findings"]
                    if when is not None and not since <= when <= until:
                        continue
                else:
                    if when is None or not since <= when <= until:
                        continue
                    try:
                        fails = self._boards.findings(who, board_id, rev_label)["findings"]
                    except ServiceError as exc:
                        log.warning("board %s %s: findings unreadable", board_id, rev_label)
                        entry["error"] = entry["error"] or f"Revision {rev_label}: {exc.message}"
                        continue
                for f in fails:
                    if f["kind"] == "fail" and f.get("decision") is None:
                        found["fail"].append(_finding_item(f, board_id, rev_label))
        found["fail"].sort(key=lambda i: not i["new"])  # stable: new first, then as derived
        return boards, [item for kind in NEEDS_ORDER[2:] for item in found[kind]]

    # ------------------------------------------------------------------ insights
    def insights(self, who: str, days: int = DEFAULT_INSIGHT_DAYS) -> dict[str, Any]:
        """The Insights screen for the last `days` days (1 to 365) up to now.

        `hour_of_week[d][h]` (Monday first, UTC) is the share of hour h of weekday d inside the
        window during which at least one run was in progress: the union of the runs' start to
        end (now for a run still going, nothing for a final run without an end), clipped to the
        window, so overlapping runs count once. An hour that the window never holds is None.
        `bench_hours_per_week` is the busy hours over the window in weeks.
        `night_or_weekend_share` is the share of the busy time from 18:00 to 07:00 UTC or on a
        Saturday or Sunday; None when nothing was busy. `days_per_revision`: each revision with
        a finished job, from the earliest start of any of its stored jobs (finished or failed)
        to its released signature (`ended: "released"`) or, while its current draft is not
        released, its last finished job's end (`ended: "last_job"`), when that span touches the
        window. `denied_by_rule`: the deny decisions written in the window per reason code and
        rule id (None without a rule id), most first; a decision with two reasons counts under
        both, `denied` counts each decision once. A denied `run.start` is not a bench command
        and is left out, as in the overview.

        Blocking (it reads the audit log of the window and the boards' jobs): the admin API
        calls it on a worker thread. Raises ServiceError unless `who` is a human admin or for
        `days` outside 1 to 365."""
        self._admin.require_admin(who)
        _check_days(days)
        until = self._rt.clock.now_utc().astimezone(UTC)
        since = until - timedelta(days=days)
        spans = _busy_spans(self._rt.store.runs_overlapping(since, until), since, until)
        busy = [[0.0] * 24 for _ in range(7)]
        held = [[0.0] * 24 for _ in range(7)]
        night = 0.0
        for start, end in spans:
            for weekday, hour, seconds in _hour_slices(start, end):
                busy[weekday][hour] += seconds
                if weekday >= SATURDAY or hour >= NIGHT_FROM or hour < NIGHT_UNTIL:
                    night += seconds
        for weekday, hour, seconds in _hour_slices(since, until):
            held[weekday][hour] += seconds
        busy_s = sum(map(sum, busy))
        denied, by_rule = self._denials(since, until)
        return {
            "since": _iso(since),
            "until": _iso(until),
            "days": days,
            "hour_of_week": [
                [round(b / h, 4) if h else None for b, h in zip(brow, hrow, strict=True)]
                for brow, hrow in zip(busy, held, strict=True)
            ],
            "bench_hours_per_week": round(busy_s / 3600 / (days / 7), 2),
            "night_or_weekend_share": round(night / busy_s, 4) if busy_s > 0 else None,
            "days_per_revision": self._days_per_revision(who, since, until),
            "denied": denied,
            "denied_by_rule": by_rule,
        }

    def _days_per_revision(
        self, who: str, since: datetime, until: datetime
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for span in self._boards.revision_spans(who):
            start: datetime = span["started"]
            released: datetime | None = span["released_at"]
            end: datetime = released if released is not None else span["last_end"]
            if end < since or start > until:
                continue  # the span does not touch the window
            out.append(
                {
                    "board_id": span["board_id"],
                    "revision": span["revision"],
                    "days": round(max(0.0, (end - start).total_seconds()) / 86400, 2),
                    "ended": "released" if released is not None else "last_job",
                }
            )
        return out

    def _denials(self, since: datetime, until: datetime) -> tuple[int, list[dict[str, Any]]]:
        """Deny decisions written in the window: their number, and per reason code and rule id.
        One pass over the audit files of the window (from the day before `since`), keeping
        counters only, so the read stays bounded by the window (at most MAX_INSIGHT_DAYS)."""
        rt = self._rt
        with contextlib.suppress(AuditUnavailable):  # read what is on disk
            rt.audit.flush()
        low, high = format_utc(since), format_utc(until)
        denied = 0
        groups: dict[tuple[str | None, str | None], int] = {}
        audit_dir = rt.data_dir / "audit"
        for rec in iter_records(audit_dir, from_date=(since - timedelta(days=1)).date()):
            if rec.get("kind") != "decision" or not low <= str(rec.get("ts") or "") <= high:
                continue
            if (rec.get("command") or {}).get("op") == "run.start":
                continue
            decision = rec.get("decision") or {}
            if decision.get("outcome") != "deny":
                continue
            denied += 1
            reasons = [r for r in decision.get("reasons") or [] if isinstance(r, dict)]
            keys = {(_text(r.get("code")), _text(r.get("rule_id"))) for r in reasons}
            for key in keys or {(None, None)}:
                groups[key] = groups.get(key, 0) + 1
        rows = sorted(groups.items(), key=lambda kv: (-kv[1], kv[0][0] or "", kv[0][1] or ""))
        return denied, [{"code": c, "rule": r, "count": n} for (c, r), n in rows]

    async def events(
        self,
        actor: Actor,
        token: str | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> AsyncIterator[str]:
        """The console's server-sent stream: `status` on change, new `audit` records, `approval`
        and `run` updates derived from those records, and a `: ping` comment every 15 s.

        Every tick (1 s) the token is checked again, with its raw value when given (else by its
        record), and the stream ends when it no longer verifies. Blocking reads run on worker
        threads. The stream keeps an AuditCursor (core/audit.py): each tick reads only the
        audit bytes written since the last one. `sleep` is injectable so tests can drive the
        runtime's clock."""
        pause = sleep or asyncio.sleep
        rt = self._rt
        cursor = AuditCursor(rt.data_dir / "audit", rt.audit.head[0])
        last_status: str | None = None
        last_ping = rt.clock.monotonic()
        while True:
            try:
                if not await run_in_threadpool(self._still_valid, actor, token):
                    return
                frames, last_status = await run_in_threadpool(
                    self._tick, actor.principal, cursor, last_status
                )
            except ServiceError as exc:  # expected: the token's principal is no admin any more
                log.info("the console event stream ended: %s", exc.message)
                yield _frame("error", json.dumps({"message": "The event stream stopped."}))
                return
            except Exception:
                log.exception("the console event stream failed")
                yield _frame("error", json.dumps({"message": "The event stream stopped."}))
                return
            for frame in frames:
                yield frame
            if rt.clock.monotonic() - last_ping >= PING_S:
                last_ping = rt.clock.monotonic()
                yield ": ping\n\n"
            await pause(TICK_S)

    def _still_valid(self, actor: Actor, token: str | None) -> bool:
        if token is not None:
            now = self._rt.tokens.lookup(token, touch=False)
            return now is not None and now.token_id == actor.token_id
        row = self._rt.store.get_token(actor.token_id)
        return row is not None and row.revoked_at is None

    def _tick(
        self, who: str, cursor: AuditCursor, last_status: str | None
    ) -> tuple[list[str], str | None]:
        frames: list[str] = []
        status = json.dumps(self._admin.status(who), sort_keys=True, default=str)
        if status != last_status:
            frames.append(_frame("status", status))
            last_status = status
        approvals: dict[str, None] = {}
        runs: dict[str, None] = {}
        self._admin.require_admin(who)
        self._rt.audit.flush()
        secrets = self._rt.audit.secrets
        while True:
            records = [redact(rec, secrets) for rec in cursor.read(EVENT_BATCH)]
            if not records:
                break
            frames.append(_frame("audit", json.dumps({"records": records}, default=str)))
            for rec in records:
                if rec["kind"] == "approval" and rec.get("approval_id"):
                    approvals[rec["approval_id"]] = None
                elif rec["kind"] == "run" and rec.get("run_id"):
                    runs[rec["run_id"]] = None
            if len(records) < EVENT_BATCH:
                break
        for approval_id in approvals:
            row = self._rt.approvals.get(approval_id)
            payload = {"id": approval_id, "status": row.status if row else "unknown"}
            frames.append(_frame("approval", json.dumps(payload)))
        for run_id in runs:
            try:
                run = self._rt.runs.status(run_id)
            except RunError:  # a run the store does not know is skipped
                log.debug("no run %s for the event stream", run_id)
                continue
            run_payload = {
                "id": run_id,
                "status": run["status"],
                "counters": {**run["counts"], **run["safety"]},
            }
            frames.append(_frame("run", json.dumps(run_payload)))
        return frames, last_status


def _frame(name: str, data: str) -> str:
    return f"event: {name}\ndata: {data}\n\n"


# ---------------------------------------------------------------------- overview helpers
def _utc(value: datetime) -> datetime:
    """A naive time is read as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def default_since(now: datetime) -> datetime:
    """18:00 UTC of the day before `now` (in UTC)."""
    day = _utc(now) - timedelta(days=1)
    return day.replace(hour=WINDOW_START_HOUR, minute=0, second=0, microsecond=0)


def parse_since(text: str | None) -> datetime | None:
    """The `since` query parameter: None when missing or empty, else an ISO 8601 time (a time
    without a zone is UTC). Raises ServiceError (INVALID_PARAMS) for anything else."""
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        raise ServiceError(
            ReasonCode.INVALID_PARAMS,
            f"since must be an ISO 8601 time, not {text[:40]!r}.",
            hint="For example 2026-11-27T18:00:00Z.",
        ) from None
    return _utc(value)


def _check_days(days: object) -> int:
    """`days` when it is a whole number from 1 to MAX_INSIGHT_DAYS; raises ServiceError."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_INSIGHT_DAYS:
        raise ServiceError(
            ReasonCode.INVALID_PARAMS,
            f"days must be a whole number from 1 to {MAX_INSIGHT_DAYS}, not {str(days)[:40]!r}.",
            hint=f"Pass days=7 for a week, or leave it out for {DEFAULT_INSIGHT_DAYS} days.",
        )
    return days


def parse_days(text: str | None) -> int:
    """The `days` query parameter: DEFAULT_INSIGHT_DAYS when missing or empty, else a whole
    number from 1 to MAX_INSIGHT_DAYS. Raises ServiceError (INVALID_PARAMS) for anything else."""
    if not text:
        return DEFAULT_INSIGHT_DAYS
    whole = text.isascii() and text.isdigit() and len(text) <= len(str(MAX_INSIGHT_DAYS))
    return _check_days(int(text) if whole else text)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def _iso_or_none(value: datetime | None) -> str | None:
    return _iso(value) if value is not None else None


def _when(text: str) -> str:
    """`2026-10-02 12:15:00 UTC`; the text as it was when it is not a time."""
    try:
        return _utc(datetime.fromisoformat(text)).strftime("%Y-%m-%d %H:%M:%S UTC")
    except ValueError:
        return text


def _busy_hours(runs: list[RunRow], since: datetime, until: datetime) -> float:
    """Hours the runs held the bench inside the window: start to end (now for a run still
    going), clipped to the window. A finished run without an end time adds nothing."""
    seconds = 0.0
    for run in runs:
        if run.started_at is None:
            continue
        end = run.finished_at
        if end is None:
            if run.status in _FINAL:
                continue
            end = until
        seconds += max(0.0, (min(end, until) - max(run.started_at, since)).total_seconds())
    return round(seconds / 3600, 2)


def _busy_spans(
    runs: list[RunRow], since: datetime, until: datetime
) -> list[tuple[datetime, datetime]]:
    """The time at least one run was in progress, clipped to the window, as sorted disjoint
    spans: each run from start to end (now for a run still going; a final run without an end
    adds nothing), overlaps merged so no time counts twice."""
    spans: list[tuple[datetime, datetime]] = []
    for run in runs:
        if run.started_at is None:
            continue
        end = run.finished_at
        if end is None:
            if run.status in _FINAL:
                continue
            end = until
        start, end = max(run.started_at, since), min(end, until)
        if end > start:
            spans.append((start, end))
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _hour_slices(start: datetime, end: datetime) -> Iterator[tuple[int, int, float]]:
    """`start` to `end` cut at each full UTC hour: (weekday, hour, seconds) per piece."""
    at = start.astimezone(UTC)
    end = end.astimezone(UTC)
    while at < end:
        nxt = min(end, at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
        yield at.weekday(), at.hour, (nxt - at).total_seconds()
        at = nxt


def _text(value: object) -> str | None:
    """A non-empty string, else None."""
    return value if isinstance(value, str) and value else None


def _job_times(jobs: dict[str, dict[str, Any]]) -> dict[str, datetime]:
    """Each job's end time (its start when it has none), where it reads as a time."""
    out: dict[str, datetime] = {}
    for job_id, job in jobs.items():
        text = job.get("finished_at") or job.get("started_at")
        if not isinstance(text, str):
            continue
        with contextlib.suppress(ValueError):
            out[job_id] = _utc(datetime.fromisoformat(text))
    return out


def _criterion_counts(rows: list[dict[str, Any]], column: int, near: int) -> dict[str, int]:
    """The criteria of one revision column: pass, near limit (passes near a limit, not also
    counted as pass), fail and not tested. A criterion missing from the column is left out."""
    verdicts = [
        cell["verdict"]
        for row in rows
        for crit in row["criteria"]
        if (cell := crit["cells"][column]) is not None
    ]
    passed = verdicts.count("PASS")
    return {
        "pass": passed - min(near, passed),
        "near_limit": min(near, passed),
        "fail": verdicts.count("FAIL"),
        "not_tested": verdicts.count("NOT TESTED"),
    }


def _item(
    kind: str,
    title: str,
    detail: str,
    target: str,
    *,
    new: bool = False,
    board_id: str | None = None,
    revision: str | None = None,
) -> dict[str, Any]:
    return {
        "type": kind,
        "new": new,
        "title": title,
        "detail": detail,
        "board_id": board_id,
        "revision": revision,
        "target": target,
    }


def _value(text: Any) -> str | None:
    value = str(text).strip() if text is not None else ""
    return None if value in _NO_VALUE else value


_NEAR_RULES = {
    "max": "within 10 % below the maximum",
    "min": "within 10 % above the minimum",
    "band": "within 10 % of the band from an edge",
}


def _near_rule(kind: object) -> str:
    """The near-limit rule (board/findings.py `near_limit`) of the finding's `limit_kind`,
    which the finding takes from its criterion (a text criterion's time limit is a maximum).
    Never parsed from the limits text."""
    return _NEAR_RULES.get(kind, "near its limit") if isinstance(kind, str) else "near its limit"


def _measured_against(measured: str | None, limits: str | None) -> str | None:
    """`42.8 mA against ≤ 40.0 mA`, or the part that is known, or None."""
    if measured and limits:
        return f"{measured} against {limits}"
    return measured or (f"against {limits}" if limits else None)


def _finding_item(f: dict[str, Any], board_id: str, revision: str) -> dict[str, Any]:
    kind = f["kind"]
    measured, limits = _value(f.get("measured")), _value(f.get("limits"))
    against = _measured_against(measured, limits)
    if kind == "fail":
        detail = f"Measured {against}." if measured else "Failed."
        if not measured and limits:
            detail = f"Failed {against}."
        if f["new"]:
            detail += " It passed before."
    elif kind == "near_limit":
        rule = _near_rule(f.get("limit_kind"))
        if measured:
            detail = f"Passed at {against}: {rule}."
        else:
            detail = f"Passed {against}: {rule}." if limits else f"Passed {rule}."
    elif kind == "flaky":
        detail = "Passed and failed in this revision, or passed only on a retry."
        if measured:
            detail += f" Last measured {against}."
    else:
        reason = _value(f.get("reason"))
        detail = f"Not tested. {reason.rstrip('.')}." if reason else "Not tested. No reason given."
    target = "#findings/" + "/".join(quote(p, safe="") for p in (board_id, revision, f["id"]))
    item = _item(
        kind,
        f"{f['requirement_id']} {f['title']}",
        detail,
        target,
        new=bool(f["new"]) if kind == "fail" else False,
        board_id=board_id,
        revision=revision,
    )
    item.update(
        finding_id=f["id"],
        requirement_id=f["requirement_id"],
        criterion_id=f["criterion_id"],
        job_id=f["job_id"],
    )
    return item
