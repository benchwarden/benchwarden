"""`benchwarden init <dir> --template sim|scpi-can` (CLI-2): scaffold a bench project."""

from __future__ import annotations

from enum import StrEnum
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Annotated

import typer

from benchwarden.cli.output import ExitCode, echo, finish, print_json, want_json
from benchwarden.config.crossval import validate_files

GITIGNORE = (
    "# BenchWarden data directory (audit log, state, secrets, run artifacts)\n.benchwarden/\n"
    "# API keys (benchwarden board reads ./.env)\n.env\n"
)
_SKIP = {"__init__.py", "__pycache__"}


class Template(StrEnum):
    sim = "sim"
    scpi_can = "scpi-can"


def _copy_tree(src: Traversable, dest: Path, written: list[Path]) -> None:
    for entry in sorted(src.iterdir(), key=lambda e: e.name):
        if entry.name in _SKIP:
            continue
        target = dest / entry.name
        if entry.is_dir():
            target.mkdir(exist_ok=True)
            _copy_tree(entry, target, written)
        else:
            target.write_bytes(entry.read_bytes())
            written.append(target)


def scaffold(directory: Path, template: Template) -> list[Path]:
    """Create a bench project from a packaged template. Side effect: writes files.

    Raise FileExistsError if `directory` exists and is not empty.
    """
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise FileExistsError(str(directory))
    directory.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    _copy_tree(
        resources.files("benchwarden.templates").joinpath(template.value), directory, written
    )
    for sub in ("plans", "firmware"):
        (directory / sub).mkdir(exist_ok=True)
    gitignore = directory / ".gitignore"
    gitignore.write_text(GITIGNORE, encoding="utf-8", newline="\n")
    written.append(gitignore)
    return written


def init(
    ctx: typer.Context,
    directory: Annotated[
        Path, typer.Argument(help="New project directory (must be empty or absent).")
    ],
    template: Annotated[
        Template,
        typer.Option("--template", help="sim: simulated bench; scpi-can: real bench template."),
    ] = Template.sim,
    json_out: Annotated[bool, typer.Option("--json", help="Print JSON output.")] = False,
) -> None:
    """Create a bench project (bench.yaml, policy.yaml, plans/, firmware/, .gitignore)."""
    as_json = want_json(ctx, json_out)
    try:
        written = scaffold(directory, template)
    except FileExistsError:
        message = f"{directory} already exists and is not empty; choose a new directory."
        if as_json:
            print_json({"ok": False, "error": message})
        else:
            echo(message, err=True)
        finish(ExitCode.ERROR)
    report = validate_files(directory / "bench.yaml", directory / "policy.yaml")
    files = sorted(str(p.relative_to(directory).as_posix()) for p in written)
    if as_json:
        print_json(
            {
                "ok": report.ok,
                "dir": str(directory),
                "template": template.value,
                "files": files,
                "issues": [i.to_dict() for i in report.issues],
            }
        )
    else:
        echo(f"Created {template.value} bench project in {directory}:")
        for name in files:
            echo(f"  {name}")
        mode = report.policy.model.mode if report.policy is not None else "?"
        echo(f"Policy mode: {mode}.")
        echo("Next steps:")
        echo(f"  cd {directory}")
        echo("  benchwarden validate")
        if template is Template.scpi_can:
            echo("  edit every value marked CHANGE in bench.yaml and policy.yaml first")
    finish(ExitCode.OK if report.ok else ExitCode.VALIDATION_FAILED)
