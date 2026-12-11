"""`benchwarden schema export [--out DIR] [--check]` (CFG-5)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from benchwarden.cli.output import ExitCode, echo, finish, print_json, want_json
from benchwarden.config.schema import check_schemas, export_schemas

app = typer.Typer(
    help="JSON Schemas of the bench, profile, policy and plan formats.", no_args_is_help=True
)


@app.command("export")
def export(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option("--out", help="Output directory.")] = Path("schemas"),
    check: Annotated[
        bool,
        typer.Option("--check", help="Do not write; exit 2 if the files are missing or stale."),
    ] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Print JSON output.")] = False,
) -> None:
    """Write the JSON Schemas generated from the models, or check that they are up to date."""
    as_json = want_json(ctx, json_out)
    if check:
        problems = check_schemas(out)
        if as_json:
            print_json({"ok": not problems, "problems": problems, "dir": str(out)})
        elif problems:
            for p in problems:
                echo(p, err=True)
            echo("Schemas are out of date. Run: benchwarden schema export", err=True)
        else:
            echo(f"Schemas in {out} are up to date.")
        finish(ExitCode.VALIDATION_FAILED if problems else ExitCode.OK)
    written = export_schemas(out)
    if as_json:
        print_json({"ok": True, "written": [str(p) for p in written]})
    else:
        for path in written:
            echo(f"wrote {path}")
    finish(ExitCode.OK)
