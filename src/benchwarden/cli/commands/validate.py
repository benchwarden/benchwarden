"""`benchwarden validate --bench --policy [--plan ...]` (CFG-1/2/3, CLI-5)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from benchwarden.cli.output import ExitCode, echo, finish, print_json, safe, verdict, want_json
from benchwarden.config.crossval import ValidationReport, validate_files


def _documents(report: ValidationReport) -> list[dict[str, Any]]:
    out = []
    for doc in report.documents():
        out.append(
            {
                "kind": doc.model.kind,
                "name": getattr(doc.model, "name", None),
                "file": doc.file,
                "hash": doc.hash,
            }
        )
    return out


def exit_code(report: ValidationReport) -> ExitCode:
    """0 ok (warnings allowed), 1 if a file could not be read, 2 if validation failed."""
    if report.ok:
        return ExitCode.OK
    if any(i.rule == "io" for i in report.errors):
        return ExitCode.ERROR
    return ExitCode.VALIDATION_FAILED


def validate(
    ctx: typer.Context,
    bench: Annotated[Path, typer.Option("--bench", help="Bench file.")] = Path("bench.yaml"),
    policy: Annotated[Path, typer.Option("--policy", help="Policy file.")] = Path("policy.yaml"),
    plan: Annotated[
        list[Path] | None,
        typer.Option("--plan", help="Plan file to check against the bench (repeatable)."),
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Print JSON output.")] = False,
) -> None:
    """Validate a bench, its policy and optional plans, including cross-document rules."""
    report = validate_files(bench, policy, plan or [])
    code = exit_code(report)
    if want_json(ctx, json_out):
        print_json(
            {
                "ok": report.ok,
                "documents": _documents(report),
                "errors": [i.to_dict() for i in report.errors],
                "warnings": [i.to_dict() for i in report.warnings],
            }
        )
        finish(code)
    for doc in _documents(report):
        echo(f"{safe(doc['file'])}: {safe(doc['kind'])} {safe(doc['name'])} ({doc['hash'][:19]}…)")
    for issue in report.issues:
        echo(safe(issue.format()))
    errors, warnings = len(report.errors), len(report.warnings)
    outcome = verdict("OK", "allow") if report.ok else verdict("FAILED", "deny")
    echo(f"Validation {outcome}: {errors} error(s), {warnings} warning(s).")
    finish(code)
