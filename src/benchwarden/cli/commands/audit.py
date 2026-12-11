"""`benchwarden audit verify|tail|export`: offline tools over the audit log (AUD-4, AUD-7).

They read `<data_dir>/audit/` directly, need no server and never write to the log, so they work
while the server runs (the files are append-only) and after it has stopped.
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn

import typer

from benchwarden.cli.output import (
    ExitCode,
    data_dir,
    echo,
    finish,
    print_json,
    safe,
    verdict,
    want_json,
)
from benchwarden.core.audit import RecordFilter, VerifyReport, compact, export, tail, verify

app = typer.Typer(help="Verify, tail and export the hash-chained audit log.", no_args_is_help=True)

AUDIT_SUBDIR = "audit"

FromOpt = Annotated[
    str | None, typer.Option("--from", help="First UTC day to include (YYYY-MM-DD).")
]
ToOpt = Annotated[str | None, typer.Option("--to", help="Last UTC day to include (YYYY-MM-DD).")]
JsonOpt = Annotated[bool, typer.Option("--json", help="Print JSON output.")]


def _fail(message: str) -> NoReturn:
    echo(f"Error: {message}", err=True)
    finish(ExitCode.ERROR)


def _day(text: str | None, flag: str) -> date | None:
    if text is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        _fail(f"{flag} is not a date: {text!r}; use YYYY-MM-DD, e.g. 2026-10-02.")


def _range(from_text: str | None, to_text: str | None) -> tuple[date | None, date | None]:
    start, end = _day(from_text, "--from"), _day(to_text, "--to")
    if start and end and start > end:
        _fail(f"--from {start} is after --to {end}; swap them.")
    return start, end


def _audit_dir(ctx: typer.Context) -> Path:
    return data_dir(ctx) / AUDIT_SUBDIR


def _render_verify(report: VerifyReport, audit_dir: Path) -> None:
    if report.ok:
        head = (report.head_hash or "")[:16]
        anchor = f", anchored at seq {report.anchor_seq}" if report.anchor_seq is not None else ""
        echo(
            f"Audit chain {verdict('OK', 'allow')}: {report.records} records "
            f"(seq {report.first_seq}-{report.last_seq}) "
            f"in {len(report.files)} file(s){anchor}; head {head}..."
        )
        return
    first = report.issues[0]
    if first.seq is None and first.file is None:
        echo(
            f"Audit chain {verdict('NOT VERIFIED', 'warn')}: {safe(first.message)} "
            f"in {safe(audit_dir)}."
        )
        echo("  Hint: check --data-dir; the audit log is <data_dir>/audit/.")
        return
    where = f" ({safe(first.file)}:{first.line})" if first.file else ""
    at = f" at seq {report.first_bad_seq}" if report.first_bad_seq is not None else ""
    message = first.message.removeprefix(f"seq {first.seq}: ")  # the headline names the seq
    echo(f"Audit chain {verdict('BROKEN', 'deny')}{at}: {safe(message)}{where}.")
    for issue in report.issues[1:]:
        loc = f" ({safe(issue.file)}:{issue.line})" if issue.file else ""
        echo(f"  - {issue.kind.value}: {safe(issue.message)}{loc}")
    if report.truncated:
        echo("  - ... more problems not shown")
    echo(f"Checked {report.records} records in {len(report.files)} file(s).")


@app.command("verify")
def verify_cmd(
    ctx: typer.Context,
    from_day: FromOpt = None,
    to_day: ToOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Recompute the hash chain. Exit 0 if intact, 1 if any record is modified, missing,
    inserted or out of order."""
    start, end = _range(from_day, to_day)
    audit_dir = _audit_dir(ctx)
    report = verify(audit_dir, from_date=start, to_date=end)
    if want_json(ctx, json_out):
        print_json({**report.to_dict(), "audit_dir": str(audit_dir)})
    else:
        _render_verify(report, audit_dir)
    finish(ExitCode.OK if report.ok else ExitCode.ERROR)


def _line(row: dict[str, Any]) -> str:
    """One compact record line; every field is untrusted (agent text reaches the audit)."""
    kind = f"{row['kind']}" + (f".{row['event']}" if row["event"] else "")
    parts = [f"#{row['seq']}", str(row["ts"]), kind]
    parts += [str(row[k]) for k in ("principal", "op", "device", "outcome") if row[k]]
    if row["codes"]:
        parts.append(row["codes"])
    if row["ok"] is not None:
        parts.append("ok" if row["ok"] else f"failed {row['error_code'] or ''}".rstrip())
    return " ".join(safe(p) for p in parts)


@app.command("tail")
def tail_cmd(
    ctx: typer.Context,
    n: Annotated[int, typer.Option("-n", "--lines", min=1, max=10_000, help="Records.")] = 20,
    kind: Annotated[str | None, typer.Option("--kind", help="Only this record kind.")] = None,
    outcome: Annotated[
        str | None, typer.Option("--outcome", help="Only decisions with this outcome (deny...).")
    ] = None,
    principal: Annotated[
        str | None, typer.Option("--principal", help="Only this principal.")
    ] = None,
    run: Annotated[str | None, typer.Option("--run", help="Only this run id.")] = None,
    json_out: JsonOpt = False,
) -> None:
    """Show the last records (oldest first), optionally filtered."""
    filt = RecordFilter(kind=kind, outcome=outcome, principal=principal, run_id=run)
    records = tail(_audit_dir(ctx), n, filt)
    if want_json(ctx, json_out):
        print_json({"records": [compact(r) for r in records]})
    elif not records:
        echo("No matching audit records.")
    else:
        for record in records:
            echo(_line(compact(record)))
    finish(ExitCode.OK)


@app.command("export")
def export_cmd(
    ctx: typer.Context,
    from_day: FromOpt = None,
    to_day: ToOpt = None,
    run: Annotated[str | None, typer.Option("--run", help="Only this run id.")] = None,
    kind: Annotated[str | None, typer.Option("--kind", help="Only this record kind.")] = None,
    outcome: Annotated[
        str | None, typer.Option("--outcome", help="Only decisions with this outcome.")
    ] = None,
    fmt: Annotated[
        Literal["json", "csv"],
        typer.Option(
            "--format",
            help="json (full, exact records) or csv (cells starting with = + - @, a tab or a "
            "carriage return get a leading ' so spreadsheets don't run them as formulas).",
        ),
    ] = "json",
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Write to a file instead of stdout.")
    ] = None,
) -> None:
    """Export records as JSON (full records) or CSV (one compact row per record).

    JSON is exact. CSV neutralises formula-like cells with a leading ' (CSV injection)."""
    start, end = _range(from_day, to_day)
    filt = RecordFilter(kind=kind, outcome=outcome, run_id=run)
    audit_dir = _audit_dir(ctx)
    if output is None:
        export(audit_dir, sys.stdout, fmt=fmt, from_date=start, to_date=end, filt=filt)
        finish(ExitCode.OK)
    try:
        with output.open("w", encoding="utf-8", newline="") as out:
            count = export(audit_dir, out, fmt=fmt, from_date=start, to_date=end, filt=filt)
    except OSError as exc:
        _fail(f"cannot write {output} ({exc.strerror or exc}).")
    echo(f"Exported {count} records to {output}.", err=True)
    finish(ExitCode.OK)
