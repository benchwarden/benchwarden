"""The release diff (RELEASE_DIFF_SPEC): run A passed, run B failed; what changed, the first
divergence, the likely cause (labelled) and the evidence."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from benchwarden.engine.canonical import dumps
from benchwarden.engine.checks import CheckConfig, run_checks
from benchwarden.engine.decode import DbcSet
from benchwarden.engine.diff.align import Alignment, Anchor, DiffInputError, align, parse_anchor
from benchwarden.engine.diff.compare import RULE_ORDER, DiffOptions, compare
from benchwarden.engine.diff.divergence import first_divergence, likely_cause, relevant, story, top
from benchwarden.engine.diff.evidence import write_evidence
from benchwarden.engine.diff.model import SCHEMA_VERSION, DiffResult
from benchwarden.engine.diff.plots import plots
from benchwarden.engine.timeline import Timeline, timeline_of_file

MAX_DIFFERENCES = 2000


def diff_timelines(
    a: Timeline,
    b: Timeline,
    *,
    anchor: Anchor | None = None,
    checks: CheckConfig | None = None,
    options: DiffOptions | None = None,
    lang: str = "en",
) -> DiffResult:
    """Compare two timelines (pure). Raises DiffInputError for an anchor missing in a run."""
    cfg = checks or CheckConfig()
    opts = options or DiffOptions()
    al = align(a, b, anchor)
    fa, fb = run_checks(a, cfg), run_checks(b, cfg)
    differences = compare(a, b, al, fa, fb, opts)
    omitted = max(0, len(differences) - MAX_DIFFERENCES)
    differences = differences[:MAX_DIFFERENCES]
    div = first_divergence(differences)
    ranked = top(differences)
    return DiffResult(
        pass_meta=a.meta,
        fail_meta=b.meta,
        dbcs=b.dbcs.to_list(),
        options={
            "anchor": anchor.spec if anchor else None,
            "lang": lang,
            "checks": cfg.to_dict(),
            "diff": opts.to_dict(),
        },
        alignment=al,
        differences=differences,
        top=ranked,
        divergence=div,
        story=story(a, b, al, div) if div is not None else [],
        cause=likely_cause(a, b, al, differences, div),
        findings_pass=fa,
        findings_fail=fb,
        omitted=omitted,
        plots=plots(a, b, al, div, ranked),
    )


def diff_files(
    pass_path: Path,
    fail_path: Path,
    dbc_paths: Sequence[Path],
    *,
    anchor: str | None = None,
    lang: str = "en",
) -> DiffResult:
    """Read both traces (one streaming pass each) and compare them."""
    dbcs = DbcSet.from_files(dbc_paths)
    parsed = parse_anchor(anchor) if anchor else None
    a = timeline_of_file(pass_path, dbcs)
    b = timeline_of_file(fail_path, dbcs)
    return diff_timelines(a, b, anchor=parsed, lang=lang)


def write_diff(result: DiffResult, out_dir: Path, pass_path: Path, fail_path: Path) -> None:
    """Write `evidence/` and `diff.json` (the report is written by `engine.report`)."""
    write_evidence(result, out_dir, pass_path, fail_path, result.alignment)
    (out_dir / "diff.json").write_text(dumps(result.to_dict()), encoding="utf-8")


__all__ = [
    "RULE_ORDER",
    "SCHEMA_VERSION",
    "Alignment",
    "Anchor",
    "DiffInputError",
    "DiffOptions",
    "DiffResult",
    "diff_files",
    "diff_timelines",
    "parse_anchor",
    "relevant",
    "write_diff",
]
