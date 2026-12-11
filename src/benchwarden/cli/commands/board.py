"""`benchwarden board run|demo`: the AI validation engineer for a board revision (ADR-0027).

`run` reads a board directory (docs/ and datasheets/), plans the validation with Claude, checks
the plan with deterministic guards, runs it through a local BenchWarden server on the given
bench and writes the report against the requirements. `demo` does the same for the packaged SN-B
example on the simulated bench, with canned model answers and no API key.

With `--json` the console is silent and one JSON summary (exit code, verdict counts, report
paths) is printed instead (CLI-5).
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Annotated, Any

import typer

from benchwarden.cli.output import print_json, want_json

app = typer.Typer(
    help="Validate a board revision from its documents: plan, run on the bench, report.",
    no_args_is_help=True,
)

JsonOption = Annotated[bool, typer.Option("--json", help="Print a JSON summary only.")]


def _summary(code: int, out_dir: Path) -> dict[str, Any]:
    """The JSON summary of a run: the exit code, the verdict counts and the report paths."""
    counts: dict[str, int] = {}
    results = out_dir / "results.json"
    if results.is_file():
        try:
            rows = json.loads(results.read_text(encoding="utf-8"))
        except ValueError:
            rows = []
        for row in rows if isinstance(rows, list) else []:
            verdict = str(row.get("verdict", "")) if isinstance(row, dict) else ""
            counts[verdict] = counts.get(verdict, 0) + 1
    paths = {
        name: str(out_dir / file)
        for name, file in (
            ("report_html", "report.html"),
            ("report_md", "report.md"),
            ("results_json", "results.json"),
        )
        if (out_dir / file).is_file()
    }
    return {
        "ok": code == 0,
        "exit_code": code,
        "verdicts": counts,
        "out_dir": str(out_dir),
        **paths,
    }


@app.command("run")
def run(
    ctx: typer.Context,
    board_dir: Annotated[
        Path,
        typer.Argument(
            help="Board directory: docs/ (requirements, netlist) and datasheets/, or one such "
            "pair per revision in revisions/<label>/."
        ),
    ],
    bench: Annotated[Path, typer.Option("--bench", help="BenchWarden bench.yaml.")],
    policy: Annotated[Path, typer.Option("--policy", help="BenchWarden policy.yaml.")],
    out: Annotated[
        Path | None,
        typer.Option(
            "--out", help="Output directory (default: benchwarden-board-out/<board>-<time>)."
        ),
    ] = None,
    data_dir: Annotated[
        Path | None,
        typer.Option("--data-dir", help="Bench data directory (default: <out>/benchwarden-data)."),
    ] = None,
    fake: Annotated[
        bool,
        typer.Option(
            "--fake",
            help="Canned SN-B answers instead of Claude (no API key; labelled FAKE MODEL).",
        ),
    ] = False,
    auto_approve: Annotated[
        bool,
        typer.Option(
            "--auto-approve",
            help="DEMO ONLY: approve the plan through the admin API with the bench's admin token.",
        ),
    ] = False,
    revision: Annotated[
        str | None,
        typer.Option(
            "--revision",
            help="The revision to validate, a folder name under revisions/ (default: the latest).",
        ),
    ] = None,
    json_out: JsonOption = False,
) -> None:
    """Read the board's documents, plan the validation, run it on the bench and report.

    Needs ANTHROPIC_API_KEY (environment or ./.env) and the `board` extra, unless --fake.
    Exit codes: 0 all requirements pass, 1 a requirement fails, 2 bad input, 3 stopped before
    the run (plan guards), 4 bench or server problem.
    """
    from benchwarden.board.console import Console
    from benchwarden.board.run import default_out, run_board

    as_json = want_json(ctx, json_out)
    out_dir = (out or default_out(board_dir)).resolve()
    console = Console(io.StringIO(), color=False) if as_json else None
    code = run_board(
        board_dir,
        bench,
        policy,
        out=out_dir,
        data_dir=data_dir,
        fake=fake,
        auto_approve=auto_approve,
        console=console,
        revision=revision,
    )
    if as_json:
        print_json(_summary(code, out_dir))
    raise typer.Exit(code)


@app.command(
    "demo",
    short_help="Validate the packaged SN-B example board on the simulated bench (about 30 s, "
    "no hardware, no API key).",
)
def demo(
    ctx: typer.Context,
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Work directory (default: ./benchwarden-board-demo)."),
    ] = None,
    firmware: Annotated[
        bool,
        typer.Option(
            "--firmware",
            help="Run the real SN-B firmware in an ESP32 emulator on the bench (needs "
            "qemu-system-xtensa on PATH, see docs/EMULATION.md).",
        ),
    ] = False,
    json_out: JsonOption = False,
) -> None:
    """Validate the packaged SN-B example board on the simulated bench (about 30 s, no hardware,
    no API key). With --firmware the board's microcontroller is an emulator running the real
    firmware. The board copy stays in the work directory: edit its documents and run
    `benchwarden board run` on it."""
    from benchwarden.board.console import Console
    from benchwarden.board.run import DEMO_DIR, demo_board

    as_json = want_json(ctx, json_out)
    work = (out or DEMO_DIR).resolve()
    console = Console(io.StringIO(), color=False) if as_json else None
    code = demo_board(work, firmware=firmware, console=console)
    if as_json:
        print_json(_summary(code, work / "out"))
    raise typer.Exit(code)
