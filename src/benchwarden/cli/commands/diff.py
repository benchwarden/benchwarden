"""`benchwarden diff` (RELEASE_DIFF_SPEC §9) and `benchwarden convert` (ENGINE_SPEC §7).

Exit codes of `diff`: 0 no relevant difference, 1 relevant differences found, 2 input error
or any internal error (a crash is never read as "differences found").
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import typer

from benchwarden.analysis.errors import AnalysisError
from benchwarden.cli.output import echo, print_json, safe, want_json
from benchwarden.engine.model import Frame

DIFF_OK, DIFF_FOUND, DIFF_INPUT = 0, 1, 2
OUTPUTS = ("report.html", "diff.json", "evidence")


def _fail(message: str, hint: str | None = None) -> typer.Exit:
    echo(f"error: {safe(message)}" + (f" Hint: {safe(hint)}" if hint else ""), err=True)
    return typer.Exit(DIFF_INPUT)


def _prepare_out(out: Path, force: bool) -> None:
    if out.exists() and not out.is_dir():
        raise _fail(f"{out} exists and is not a directory.", "Pick a new directory for --out.")
    if out.is_dir() and any(out.iterdir()):
        if not force:
            raise _fail(
                f"The output directory {out} is not empty.",
                "Use an empty directory, or --force to replace report.html, diff.json and "
                "evidence/.",
            )
        for name in OUTPUTS:
            target = out / name
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
    out.mkdir(parents=True, exist_ok=True)


SHORT_HELP = (
    "Compare a passing and a failing trace: what changed, the first divergence, the likely cause."
)


def diff(
    ctx: typer.Context,
    pass_trace: Annotated[
        Path,
        typer.Argument(
            metavar="PASS", help="Trace of the run that passed (.blf, .asc, .mf4, .csv)."
        ),
    ],
    fail_trace: Annotated[
        Path, typer.Argument(metavar="FAIL", help="Trace of the run that failed.")
    ],
    out: Annotated[Path, typer.Option("--out", help="Output directory (empty or new).")],
    dbc: Annotated[
        list[Path] | None,
        typer.Option("--dbc", help="DBC file (repeatable; the first that defines an id wins)."),
    ] = None,
    anchor: Annotated[
        str | None,
        typer.Option(
            "--anchor",
            help="Align on id:0x123 or signal:Message.Signal>=value instead of the first frame.",
        ),
    ] = None,
    lang: Annotated[str, typer.Option("--lang", help="Report language: en or de.")] = "en",
    force: Annotated[
        bool, typer.Option("--force", help="Replace report.html, diff.json and evidence/ in --out.")
    ] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Print the summary as JSON.")] = False,
) -> None:
    """Compare a passing and a failing trace: what changed, the first divergence, the likely
    cause."""
    if lang not in ("en", "de"):
        raise _fail(f"The language {lang!r} is not supported.", "Use --lang en or --lang de.")
    if not dbc:
        raise _fail("At least one DBC is needed.", "Add --dbc path/to/bus.dbc.")
    try:
        from benchwarden.engine.diff import diff_files, write_diff
        from benchwarden.engine.report import render_html

        result = diff_files(pass_trace, fail_trace, dbc, anchor=anchor, lang=lang)
        _prepare_out(out, force)
        write_diff(result, out, pass_trace, fail_trace)
        (out / "report.html").write_text(render_html(result, lang), encoding="utf-8")
    except typer.Exit:
        raise
    except AnalysisError as exc:
        raise _fail(exc.message, exc.hint) from None
    except OSError as exc:
        raise _fail(
            f"A file can't be written or read ({exc.strerror or exc}).",
            "Check the paths and permissions.",
        ) from None
    except Exception as exc:  # any other failure: exit 2, never 1
        raise _fail(
            f"Internal error ({type(exc).__name__}: {exc}).",
            "Please report it with the command line you used.",
        ) from None
    summary = result.summary()
    div = result.divergence
    if want_json(ctx, json_out):
        print_json(
            {
                **summary,
                "first_divergence": None
                if div is None
                else {"t_ns": div.t_start_ns, "difference": div.id, "message": div.message},
                "likely_cause": result.cause.to_dict(),
                "out": str(out),
            }
        )
    else:
        counts = summary["counts"]
        word = (
            "DIFFERENCES FOUND"
            if result.verdict == "differences_found"
            else "NO RELEVANT DIFFERENCE"
        )
        echo(
            f"{word}: {counts['error']} errors, {counts['warning']} warnings, {counts['info']} info"
        )
        if div is not None:
            echo(f"first divergence at {(div.t_start_ns or 0) / 1e9:.3f} s: {safe(div.message)}")
        status = "likely" if result.cause.status == "likely" else "undetermined"
        echo(f"cause ({status}): {safe(result.cause.statement)}")
        echo(f"report: {out / 'report.html'}")
    sys.stdout.flush()
    raise typer.Exit(DIFF_FOUND if result.verdict == "differences_found" else DIFF_OK)


def convert(
    ctx: typer.Context,
    source: Annotated[Path, typer.Argument(help="Trace to read (.blf, .asc, .mf4, .csv).")],
    target: Annotated[Path, typer.Argument(help="File to write (.blf, .asc or .csv).")],
    dbc: Annotated[
        list[Path] | None, typer.Option("--dbc", help="With a .csv target: write decoded signals.")
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Replace the target if it exists.")
    ] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
) -> None:
    """Convert a trace between BLF, ASC and CSV (MF4 is read only). Exit 0, or 2 on an error."""
    tmp: Path | None = None
    count = 0
    try:
        from benchwarden.engine import (
            DbcSet,
            csv_lines,
            decoded_csv_lines,
            open_frames,
            write_asc,
            write_blf,
            write_lines,
        )
        from benchwarden.engine.readers import detect_format

        fmt = detect_format(target)
        if fmt == "mf4":
            raise _fail("Writing MF4 is not supported.", "Write .blf, .asc or .csv.")
        if dbc and fmt != "csv":
            raise _fail("--dbc decodes signals into a CSV.", "Use a .csv target with --dbc.")
        if target.exists() and not force:
            raise _fail(f"{target} exists.", "Use --force to replace it.")
        if target.resolve() == source.resolve():
            raise _fail("The source and the target are the same file.", "Pick another target.")
        dbcs = DbcSet.from_files(dbc) if dbc else None
        # A new file only this run can know (O_EXCL, no symlink followed), next to the target.
        fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
        tmp = Path(name)
        # The file object owns fd from here, so it is closed before `finally` removes tmp even
        # when the source can't be opened (Windows can't delete an open file).
        with os.fdopen(fd, "wb") as fh, open_frames(source) as source_frames:

            def counted() -> Iterator[Frame]:
                nonlocal count
                for frame in source_frames:
                    count += 1
                    yield frame

            frames = counted()
            if fmt == "blf":
                write_blf(frames, fh)
            elif fmt == "asc":
                write_asc(frames, fh)
            elif dbcs is not None:
                write_lines(decoded_csv_lines(frames, dbcs), fh)
            else:
                write_lines(csv_lines(frames), fh)
        tmp.replace(target)
        tmp = None
    except typer.Exit:
        raise
    except AnalysisError as exc:
        raise _fail(exc.message, exc.hint) from None
    except OSError as exc:
        raise _fail(
            f"A file can't be written or read ({exc.strerror or exc}).",
            "Check the paths and permissions.",
        ) from None
    except Exception as exc:  # any other failure: exit 2 with one sentence, never a traceback
        raise _fail(
            f"Internal error ({type(exc).__name__}: {exc}).",
            "Please report it with the command line you used.",
        ) from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)  # a failed conversion leaves no partial file
    if want_json(ctx, json_out):
        print_json({"source": str(source), "target": str(target), "frames": count})
    else:
        echo(f"wrote {target} ({count} frames)")
