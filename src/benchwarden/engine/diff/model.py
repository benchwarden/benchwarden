"""The diff result and its `diff.json` (schema v1, RELEASE_DIFF_SPEC §7)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from benchwarden import __version__
from benchwarden.engine.diff.align import Alignment
from benchwarden.engine.diff.divergence import LikelyCause, StoryItem, relevant
from benchwarden.engine.diff.plots import Plot
from benchwarden.engine.model import Finding, Json, TraceMeta

SCHEMA = "benchwarden.diff"
SCHEMA_VERSION = 1


@dataclass
class EvidenceSlice:
    difference: str
    dir: str
    window_ns: tuple[int, int]
    pass_frames: int = 0
    fail_frames: int = 0
    pass_sha256: str = ""
    fail_sha256: str = ""

    def to_dict(self) -> dict[str, Json]:
        return {
            "difference": self.difference,
            "dir": self.dir,
            "window_ns": list(self.window_ns),
            "pass_frames": self.pass_frames,
            "fail_frames": self.fail_frames,
        }


@dataclass
class DiffResult:
    pass_meta: TraceMeta
    fail_meta: TraceMeta
    dbcs: list[dict[str, Json]]
    options: dict[str, Json]
    alignment: Alignment
    differences: list[Finding]
    top: list[Finding]
    divergence: Finding | None
    story: list[StoryItem]
    cause: LikelyCause
    findings_pass: list[Finding]
    findings_fail: list[Finding]
    evidence: list[EvidenceSlice] = field(default_factory=list)
    omitted: int = 0
    plots: list[Plot] = field(default_factory=list)  # for the report only, not in diff.json

    @property
    def relevant_count(self) -> int:
        return sum(1 for f in self.differences if relevant(f))

    @property
    def verdict(self) -> str:
        return "differences_found" if self.relevant_count else "no_relevant_difference"

    def counts(self) -> dict[str, int]:
        out = {"error": 0, "warning": 0, "info": 0}
        for f in self.differences:
            out[f.severity] += 1
        return out

    def summary(self) -> dict[str, Json]:
        return {"verdict": self.verdict, "relevant": self.relevant_count, "counts": self.counts()}

    def to_dict(self) -> dict[str, Json]:
        div: Json = None
        if self.divergence is not None:
            div = {
                "t_ns": self.divergence.t_start_ns,
                "difference": self.divergence.id,
                "story": [s.to_dict() for s in self.story],
                "likely_cause": self.cause.to_dict(),
            }
        return {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "tool": {"name": "benchwarden", "version": __version__},
            "inputs": {
                "pass": self.pass_meta.to_dict(full=False),
                "fail": self.fail_meta.to_dict(full=False),
                "dbcs": self.dbcs,
            },
            "options": self.options,
            "alignment": self.alignment.to_dict(),
            "summary": self.summary(),
            "first_divergence": div,
            "likely_cause": self.cause.to_dict(),
            "differences": [f.to_dict() for f in self.differences],
            "top": [f.id for f in self.top],
            "findings": {
                "pass": [f.to_dict() for f in self.findings_pass],
                "fail": [f.to_dict() for f in self.findings_fail],
            },
            "evidence": [e.to_dict() for e in self.evidence],
            "omitted": {"differences": self.omitted},
        }


def by_id(findings: Sequence[Finding]) -> dict[str, Finding]:
    return {f.id: f for f in findings}
