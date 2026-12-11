"""BenchWarden CLI entry point (`benchwarden`)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from benchwarden import __version__
from benchwarden.cli.commands import (
    admin,
    audit,
    board,
    demo,
    diff,
    doctor,
    init,
    policy,
    runs,
    schema,
    serve,
    validate,
)
from benchwarden.cli.output import GlobalOptions

app = typer.Typer(
    name="benchwarden",
    help="BenchWarden: guardrails for AI agents operating engineering test benches.",
    no_args_is_help=True,
    add_completion=False,
)
app.command("validate")(validate.validate)
app.command("init")(init.init)
app.command("doctor")(doctor.doctor_cmd)
app.add_typer(schema.app, name="schema")
app.add_typer(policy.app, name="policy")
app.add_typer(audit.app, name="audit")
app.command("serve")(serve.serve)
app.command("status")(admin.status)
app.add_typer(admin.approvals, name="approvals")
app.command("reset")(admin.reset)
app.command("safe-state")(admin.safe_state)
app.add_typer(admin.mode, name="mode")
app.add_typer(admin.lock, name="lock")
app.add_typer(admin.token, name="token")
policy.app.command("reload")(admin.policy_reload)
app.add_typer(runs.app, name="runs")
app.command("report")(runs.report)
app.command("stats")(runs.stats)
app.command("demo", short_help=demo.SHORT_HELP)(demo.demo)
app.add_typer(board.app, name="board")
app.command("diff", short_help=diff.SHORT_HELP)(diff.diff)
app.command("convert")(diff.convert)


def _version_callback(value: bool) -> None:
    """Print the version and exit when --version is given."""
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show the BenchWarden version and exit.",
        ),
    ] = False,
    data_dir: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            envvar="BENCHWARDEN_DATA_DIR",
            help="Data directory (default: ./.benchwarden).",
        ),
    ] = None,
    json_out: Annotated[
        bool, typer.Option("--json", help="Print machine-readable JSON output.")
    ] = False,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Admin API token (default: <data_dir>/secrets/admin.token)."),
    ] = None,
) -> None:
    """BenchWarden: guardrails for AI agents operating engineering test benches."""
    ctx.obj = GlobalOptions(data_dir=data_dir, json=json_out, token=token)
