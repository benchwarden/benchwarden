"""`benchwarden demo [--out DIR] [--keep]` (CLI-4, DEMO.md §3): the scripted sim-bench demo."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer

from benchwarden.cli.output import ExitCode, echo, finish, print_json, safe, verdicts_in, want_json

SHORT_HELP = (
    "Run the scripted demo on the simulated bench (no LLM, about a minute): power-up, two "
    "denials, an approval, the agent going away, a latch reset and an overnight plan."
)


def demo(
    ctx: typer.Context,
    out: Annotated[
        Path | None, typer.Option("--out", help="Work directory to use and keep.")
    ] = None,
    keep: Annotated[bool, typer.Option("--keep", help="Keep the temp work directory.")] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Print a JSON summary only.")] = False,
) -> None:
    """Run the scripted demo on the simulated bench (no LLM, about a minute): power-up, two
    denials, an approval, the agent going away, a latch reset and an overnight plan."""
    from benchwarden.demo.scenario import DemoFailed, run_demo

    as_json = want_json(ctx, json_out)
    lines: list[str] = []

    def say(line: str) -> None:
        if as_json:
            lines.append(line)
        else:
            echo(verdicts_in(safe(line)))  # escape the data first, then colour our words

    say("BenchWarden demo: the sim bench driven through MCP (DEMO.md). No LLM involved.")
    try:
        result = run_demo(
            say, out=out, keep=keep, encoding=None if as_json else sys.stdout.encoding
        )
    except DemoFailed as exc:
        if as_json:
            print_json({"ok": False, "error": str(exc), "steps": lines})
        else:
            echo(f"Error: the demo failed: {safe(exc)}", err=True)
        finish(ExitCode.ERROR)
    if as_json:
        print_json(
            {
                "ok": True,
                "steps": lines,
                "seconds": round(result.seconds, 1),
                "run_id": result.run_id,
                "report_paths": [str(p) for p in result.report_paths],
                "workdir": str(result.workdir) if (out is not None or keep) else None,
            }
        )
        return
    echo(f"Done: {result.steps} steps in {result.seconds:.0f} s.")
