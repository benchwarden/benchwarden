"""Run commands (CLI-1, RPT-1, RPT-3): `runs list|show|abort`, `report <run_id>`, `stats`.

`runs list`, `runs show`, `report` and `stats` read the data directory directly, so they work
with or without a server (SQLite allows readers next to the running server); `report` asks a
running server to regenerate the files, else regenerates them itself. `runs abort` needs the
server (it interrupts the running run).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from benchwarden.admin.client import AdminClient, AdminError, Unreachable
from benchwarden.cli.output import (
    ExitCode,
    data_dir,
    echo,
    finish,
    global_options,
    print_json,
    safe,
    status_verdict,
    want_json,
)
from benchwarden.services.tokens import read_admin_token

app = typer.Typer(help="Overnight runs: list, show, abort.", no_args_is_help=True)
JsonOpt = Annotated[bool, typer.Option("--json", help="Print JSON output.")]


def _fail(message: str, code: ExitCode = ExitCode.ERROR, hint: str | None = None) -> NoReturn:
    # Messages can echo a run id or other agent input: print them escaped.
    echo(f"Error: {safe(message)}" + (f" Hint: {safe(hint)}" if hint else ""), err=True)
    finish(code)


def _offline(ctx: typer.Context) -> Any:
    from benchwarden.services.runs import Offline, RunError

    try:
        return Offline(data_dir(ctx))
    except RunError as exc:
        _fail(exc.message)


def _client(ctx: typer.Context) -> AdminClient | None:
    token = global_options(ctx).token or read_admin_token(data_dir(ctx))
    try:
        return AdminClient.for_data_dir(data_dir(ctx), token or "")
    except Unreachable:
        return None


def _counts(c: dict[str, Any]) -> str:
    return " ".join(f"{safe(k)}={safe(v)}" for k, v in c.items())


@app.command("list")
def runs_list(
    ctx: typer.Context,
    status: Annotated[str | None, typer.Option("--status", help="Only this status.")] = None,
    limit: Annotated[int, typer.Option("--limit", help="How many.")] = 20,
    json_out: JsonOpt = False,
) -> None:
    """List recent runs, newest first."""
    off = _offline(ctx)
    try:
        rows = off.list(status, limit)
    finally:
        off.close()
    if want_json(ctx, json_out):
        print_json({"runs": rows})
        return
    for r in rows:
        status = status_verdict(safe(r["status"]), 17)
        plan = safe(r["plan_name"] or "")
        echo(f"{safe(r['run_id'])}  {status} {plan:<24} {_counts(r['counts'])}")
    if not rows:
        echo("No runs.")


@app.command("show")
def runs_show(ctx: typer.Context, run_id: str, json_out: JsonOpt = False) -> None:
    """Show one run and its cases."""
    from benchwarden.services.runs import RunError

    off = _offline(ctx)
    try:
        data = off.show(run_id)
    except RunError as exc:
        _fail(exc.message)
    finally:
        off.close()
    if want_json(ctx, json_out):
        print_json(data)
        return
    r = data["run"]
    echo(
        f"{safe(r['run_id'])}  {safe(r['plan_name'])}  {status_verdict(safe(r['status']))}  "
        f"{safe(r['error_code'] or '')}"
    )
    for c in data["cases"]:
        extra = f" ({safe(c['classification'])})" if c["classification"] else ""
        status = status_verdict(safe(c["status"]))
        name = safe(c["name"])
        echo(f"  {c['idx']:>3} {name:<40} {status}{extra}  attempts={safe(c['attempts'])}")


@app.command("abort")
def runs_abort(
    ctx: typer.Context,
    run_id: str,
    reason: Annotated[str, typer.Option("--reason", help="Why.")] = "aborted from the CLI",
    json_out: JsonOpt = False,
) -> None:
    """Abort a run (human admins; teardown and safe-state follow)."""
    client = _client(ctx)
    if client is None:
        _fail("No server is running.", ExitCode.SERVER_UNREACHABLE, "Start it: benchwarden serve")
    try:
        r = client.abort_run(run_id, reason)
    except AdminError as exc:
        code = ExitCode.DENIED if exc.status in (401, 403, 409) else ExitCode.ERROR
        _fail(exc.message, code, exc.hint)
    except Unreachable as exc:
        _fail(str(exc), ExitCode.SERVER_UNREACHABLE)
    if want_json(ctx, json_out):
        print_json(r)
    else:
        echo(f"Run {safe(run_id)}: {safe(r['status'])}.")


def report(
    ctx: typer.Context,
    run_id: str,
    bench: Annotated[Path, typer.Option("--bench", help="Bench file (offline).")] = Path(
        "bench.yaml"
    ),
    json_out: JsonOpt = False,
) -> None:
    """Regenerate a run's report (runs/<id>/report.json, .md, .html) and print its summary."""
    from benchwarden.core.reports.render import summary
    from benchwarden.services.runs import RunError

    client = _client(ctx)
    report_data: dict[str, Any] | None = None
    if client is not None:
        try:
            report_data = client.report(run_id)
        except (AdminError, Unreachable):
            report_data = None
    if report_data is None:
        off = _offline(ctx)
        try:
            report_data = off.report(run_id, _bench_name(bench))
        except RunError as exc:
            _fail(exc.message)
        finally:
            off.close()
    s = summary(report_data)
    if want_json(ctx, json_out):
        print_json(s)
        return
    c = s["counts"]
    echo(f"{safe(run_id)}: {safe(s['status'])}, {safe(c['cases_total'])} cases: {_counts(c)}")
    violations = s["safety"]["limit_violations_reaching_hardware"]
    echo(f"limit violations reaching hardware: {safe(violations)}")
    for path in s["report_paths"]:
        echo(f"  {safe(data_dir(ctx) / path)}")


def _bench_name(bench: Path) -> str:
    from benchwarden.config.bench import Bench
    from benchwarden.config.issues import ConfigError
    from benchwarden.config.loader import load_file

    try:
        return str(load_file(bench, Bench).model.name)
    except ConfigError:
        return bench.parent.name or "bench"


def stats(
    ctx: typer.Context,
    week: Annotated[bool, typer.Option("--week", help="Only the last 7 days.")] = False,
    policy: Annotated[Path, typer.Option("--policy", help="Policy file (time windows).")] = Path(
        "policy.yaml"
    ),
    json_out: JsonOpt = False,
) -> None:
    """Bench usage: run hours, unattended hours, hours per time window, denials by code."""
    from benchwarden.config.issues import ConfigError
    from benchwarden.config.loader import load_file
    from benchwarden.config.policy import Policy

    try:
        pol = load_file(policy, Policy).model
    except ConfigError as exc:
        _fail(f"The policy {policy} can't be loaded ({exc}).", ExitCode.VALIDATION_FAILED)
    since = datetime.now(UTC) - timedelta(days=7) if week else None
    off = _offline(ctx)
    try:
        data = off.stats(pol, since=since)
    finally:
        off.close()
    if want_json(ctx, json_out):
        print_json(data)
        return
    echo(f"run hours {data['run_hours']}, unattended hours {data['unattended_hours']}")
    for name, hours in data["window_hours"].items():
        echo(f"  in {safe(name)}: {hours} h")
    echo(f"runs: {_counts(data['runs_by_status'])} (completed {data['runs_completed']})")
    for code, n in data["denials_by_code"].items():
        echo(f"  denied {safe(code)}: {n}")
