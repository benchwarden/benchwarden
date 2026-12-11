"""RT-DIFF-3/4/5: the first divergence, its story, the likely cause and the ranking
(RELEASE_DIFF_SPEC §3 to §5). The cause is always labelled "likely" and lists its evidence;
ambiguous situations give "undetermined" with the reason."""

from __future__ import annotations

import bisect
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field

from benchwarden.engine.diff.align import Alignment
from benchwarden.engine.diff.compare import RULE_ORDER
from benchwarden.engine.model import SEVERITY_ORDER, Event, Finding, Json, Key
from benchwarden.engine.timeline import Timeline

STORY_WINDOW_NS = 10_000_000_000
STORY_MAX = 5
AMBIGUOUS_NS = 50_000_000
FOLLOWS_NS = 1_000_000_000
LATE_START_NS = 1_000_000_000
TOP = 10
MAX_LISTED = 10  # follows and rivals named in a cause
_RANK = {r: i for i, r in enumerate(RULE_ORDER)}


def relevant(f: Finding) -> bool:
    return f.severity in ("error", "warning")


def _rank_key(f: Finding) -> tuple[int, int, int, str]:
    return (
        SEVERITY_ORDER[f.severity],
        f.t_start_ns if f.t_start_ns is not None else 2**63,
        _RANK.get(f.rule, 99),
        f.subject.text(),
    )


def top(differences: Sequence[Finding], n: int = TOP) -> list[Finding]:
    return sorted(differences, key=_rank_key)[:n]


def first_divergence(differences: Sequence[Finding]) -> Finding | None:
    timed = [f for f in differences if relevant(f) and f.t_start_ns is not None]
    if not timed:
        return None
    return min(
        timed,
        key=lambda f: (
            f.t_start_ns,
            SEVERITY_ORDER[f.severity],
            _RANK.get(f.rule, 99),
            f.subject.text(),
        ),
    )


@dataclass(frozen=True, slots=True)
class StoryItem:
    run: str  # "pass", "fail" or "both" (the divergence)
    t_ns: int
    kind: str
    subject: str
    details: dict[str, Json] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Json]:
        return {
            "run": self.run,
            "t_ns": self.t_ns,
            "kind": self.kind,
            "subject": self.subject,
            "details": self.details,
        }


def story(a: Timeline, b: Timeline, al: Alignment, div: Finding) -> list[StoryItem]:
    """Up to 5 events of either run within 10 s before the divergence, then the divergence.
    An event both runs have (same kind, subject and label within 50 ms) is one item, run
    "both", so the story shows what the runs did, not the same thing twice."""
    t = div.t_start_ns or 0
    found: dict[str, list[StoryItem]] = {"pass": [], "fail": []}
    for run, tl, t0 in (("pass", a, al.pass_t0_ns), ("fail", b, al.fail_t0_ns)):
        for e in tl.events:
            at = e.timestamp_ns - t0
            if at >= t or at < t - STORY_WINDOW_NS:
                continue
            if e.kind == "state_change" and e.details.get("initial"):
                continue
            found[run].append(StoryItem(run, at, e.kind, e.subject, _details(e)))
    # Fail events by (kind, subject, label), each list in time order: a pass event looks up its
    # partner with a binary search, not a scan (traces can hold 100k events each).
    index: dict[tuple[str, str, Json], list[StoryItem]] = {}
    for f in found["fail"]:
        index.setdefault((f.kind, f.subject, f.details.get("label")), []).append(f)
    used: set[int] = set()
    items: list[StoryItem] = []
    for p in found["pass"]:
        bucket = index.get((p.kind, p.subject, p.details.get("label")), [])
        times = [f.t_ns for f in bucket]
        match = None
        i = bisect.bisect_left(times, p.t_ns - AMBIGUOUS_NS)
        while i < len(bucket) and bucket[i].t_ns <= p.t_ns + AMBIGUOUS_NS:
            if id(bucket[i]) not in used:
                match = bucket[i]
                break
            i += 1
        if match is None:
            items.append(p)
        else:
            used.add(id(match))
            items.append(StoryItem("both", match.t_ns, p.kind, p.subject, p.details))
    items.extend(f for f in found["fail"] if id(f) not in used)
    items.sort(key=lambda s: (s.t_ns, s.run, s.kind, s.subject))
    chosen = items[-STORY_MAX:]
    chosen.append(
        StoryItem(
            "fail", t, "divergence", div.subject.name(), {"difference": div.id, "rule": div.rule}
        )
    )
    return chosen


def _details(e: Event) -> dict[str, Json]:
    keep = ("gap_ns", "expected_ns", "label", "raw")
    return {k: v for k, v in e.details.items() if k in keep}


@dataclass(frozen=True, slots=True)
class LikelyCause:
    status: str  # "likely" or "undetermined"
    statement: str
    evidence: list[dict[str, Json]]
    follows: list[dict[str, Json]]
    reason: str = ""  # undetermined: "no_divergence", "alignment" or "ambiguous"
    data: dict[str, Json] = field(default_factory=dict)  # what the report needs to word it

    def to_dict(self) -> dict[str, Json]:
        return {
            "status": self.status,
            "statement": self.statement,
            "evidence": self.evidence,
            "follows": self.follows,
            "reason": self.reason or None,
        }


def _sender(tl: Timeline, f: Finding) -> str | None:
    key: Key = (f.subject.channel, f.subject.id or 0, f.subject.extended)
    info = tl.infos.get(key)
    return info.sender if info is not None else None


def _late_start(a: Timeline, b: Timeline, al: Alignment) -> int | None:
    shared = {k for k in set(a.keys) & set(b.keys) if a.keys[k].ns and b.keys[k].ns}
    if al.mode != "first_frame" or not shared:
        return None
    shifts = [(b.keys[k].ns[0] - al.fail_t0_ns) - (a.keys[k].ns[0] - al.pass_t0_ns) for k in shared]
    shift = int(statistics.median(shifts))
    return shift if shift > LATE_START_NS else None


def likely_cause(
    a: Timeline, b: Timeline, al: Alignment, differences: Sequence[Finding], div: Finding | None
) -> LikelyCause:
    if div is None:
        return LikelyCause(
            "undetermined",
            "No relevant difference with a time was found, so there is no first divergence.",
            [],
            [],
            "no_divergence",
        )
    shift = _late_start(a, b, al)
    if shift is not None:
        return LikelyCause(
            "undetermined",
            f"The failing run's messages start {shift / 1e9:.3f} s later than the passing "
            "run's after aligning on the first frame, so the alignment itself is in doubt. "
            "Rerun with --anchor on an id or signal edge both runs share.",
            [{"fact": "median start shift of shared ids", "shift_ns": shift}],
            [],
            "alignment",
            {"shift_ns": shift},
        )
    t = div.t_start_ns or 0
    rivals = [
        f
        for f in differences
        if f is not div
        and relevant(f)
        and f.t_start_ns is not None
        and abs(f.t_start_ns - t) <= AMBIGUOUS_NS
        and f.rule != div.rule
        and f.subject.id != div.subject.id
    ]
    if rivals:
        names = ", ".join(sorted({f.subject.name() for f in rivals})[:3])
        return LikelyCause(
            "undetermined",
            f"Two different changes start within 50 ms of each other ({div.subject.name()} "
            f"and {names}); the trace can't tell which came first causally.",
            [
                {"difference": f.id, "t_ns": f.t_start_ns, "fact": f.message}
                for f in [div, *rivals[:MAX_LISTED]]
            ],
            [],
            "ambiguous",
            {"names": [div.subject.name(), *sorted({f.subject.name() for f in rivals})[:3]]},
        )
    evidence: list[dict[str, Json]] = [
        {"difference": div.id, "t_ns": t, "run": "fail", "fact": div.message}
    ]
    for k, v in sorted(div.evidence.items()):
        evidence.append({"fact": k, "value": v})
    sender = _sender(b, div)
    follows: list[dict[str, Json]] = []
    for f in differences:
        if (
            f is div
            or not relevant(f)
            or f.t_start_ns is None
            or not 0 <= f.t_start_ns - t <= FOLLOWS_NS
        ):
            continue
        same_message = f.subject.id is not None and (f.subject.id, f.subject.extended) == (
            div.subject.id,
            div.subject.extended,
        )
        same_node = sender is not None and _sender(b, f) == sender
        if same_message or same_node:
            follows.append({"difference": f.id, "t_ns": f.t_start_ns, "fact": f.message})
    statement = f"Likely cause: {div.message}"
    data: dict[str, Json] = {"sender": sender, "node_silent": None}
    if div.rule == "diff.message_dropout" and sender is not None:
        node_drops = [
            f
            for f in differences
            if f.rule == "diff.message_dropout"
            and f is not div
            and _sender(b, f) == sender
            and f.t_start_ns is not None
            and abs(f.t_start_ns - t) <= FOLLOWS_NS
        ]
        if node_drops:
            statement += (
                f" The other messages of {sender} stopped too, so the whole node {sender} "
                "likely went silent."
            )
            evidence.append(
                {"fact": f"messages of {sender} that stopped", "value": len(node_drops) + 1}
            )
            data["node_silent"] = True
        else:
            data["node_silent"] = False
            statement += (
                f" The other messages of {sender} kept coming, so only this message stopped."
            )
    follows.sort(key=lambda x: (int(x["t_ns"]), str(x["difference"])))
    if len(follows) > MAX_LISTED:
        data["follows_omitted"] = len(follows) - MAX_LISTED
        follows = follows[:MAX_LISTED]
    return LikelyCause("likely", statement, evidence, follows, "", data)
