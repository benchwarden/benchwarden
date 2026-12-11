"""`benchwarden doctor`: read-only health check of a bench project (CLI-3).

Checks Python and packages, the configuration, every device (driver availability, connection,
identity pin, profile verification, native protection capability and current levels), the
declared actions' executables, data-dir permissions and the audit chain. Nothing is actuated.
Exit 0 when nothing failed (warnings allowed), 1 if a check failed, 2 if the config is invalid.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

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
from benchwarden.services.bench import DoctorReport, doctor

_LABEL = {"ok": "ok", "warn": "WARN", "fail": "FAIL", "skip": "skip"}
_KIND = {"ok": "allow", "warn": "warn", "fail": "deny"}


def _render(report: DoctorReport) -> None:
    area = None
    for check in report.checks:
        if check.area != area:
            area = check.area
            echo(f"{area}:")
        label = _LABEL[check.status]
        shown = verdict(label, _KIND.get(check.status)) + " " * (4 - len(label))
        # Device identity strings and config values are untrusted: print them escaped.
        echo(f"  [{shown}] {safe(check.name)}: {safe(check.message)}")
        if check.hint and check.status in ("warn", "fail"):
            echo(f"         Hint: {safe(check.hint)}")
    echo(
        f"doctor: {report.count('ok')} ok, {report.count('warn')} warning(s), "
        f"{report.count('fail')} failure(s), {report.count('skip')} skipped. Nothing was actuated."
    )


def doctor_cmd(
    ctx: typer.Context,
    bench: Annotated[Path, typer.Option("--bench", help="Bench file.")] = Path("bench.yaml"),
    policy: Annotated[Path, typer.Option("--policy", help="Policy file.")] = Path("policy.yaml"),
    no_devices: Annotated[
        bool, typer.Option("--no-devices", help="Skip connecting to devices.")
    ] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Print JSON output.")] = False,
) -> None:
    """Check the bench, its devices and the data directory without actuating anything."""
    report = doctor(bench, policy, data_dir(ctx), probe_devices=not no_devices)
    if want_json(ctx, json_out):
        print_json({"ok": report.ok, "checks": [c.to_dict() for c in report.checks]})
    else:
        _render(report)
    if not report.config_ok:
        finish(ExitCode.VALIDATION_FAILED)
    finish(ExitCode.OK if report.ok else ExitCode.ERROR)
