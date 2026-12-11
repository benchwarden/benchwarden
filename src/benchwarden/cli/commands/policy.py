"""`benchwarden policy check`: offline policy evaluation (CLI-1, POL-15).

The command is evaluated in check mode against the bench's safe-state projection: the state the
bench is in right after its safe-state sequence. Nothing is actuated, nothing is audited, no
rate-limit token is used and no server is needed. `policy reload` (admin API) follows in P6.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn

import typer

from benchwarden.cli.output import ExitCode, echo, finish, print_json, safe, verdict, want_json
from benchwarden.clock import SystemClock
from benchwarden.config.crossval import validate_files
from benchwarden.core.commands import Command, Origin
from benchwarden.core.policy import (
    CompiledPolicy,
    EvalContext,
    EvalMode,
    Evaluation,
    Outcome,
    Principal,
    RunContext,
    evaluate,
)
from benchwarden.core.state import safe_projection

app = typer.Typer(help="Check commands against the policy.", no_args_is_help=True)

# Ops on the pseudo-devices need no --device.
_DEFAULT_DEVICE = {"action.run": "actions", "run.start": "bench"}
_LABELS = {
    Outcome.DENY: "DENIED",
    Outcome.APPROVAL_REQUIRED: "APPROVAL REQUIRED",
}
_KINDS = {Outcome.DENY: "deny", Outcome.APPROVAL_REQUIRED: "pending"}


def _fail(message: str) -> NoReturn:
    echo(f"Error: {message}", err=True)
    finish(ExitCode.ERROR)


def _parse_params(text: str, channel: str | None) -> dict[str, Any]:
    try:
        params = json.loads(text)
    except json.JSONDecodeError as exc:
        _fail(f"--params is not valid JSON ({exc.msg}); use e.g. '{{\"voltage\": 12.0}}'.")
    if not isinstance(params, dict):
        _fail("--params must be a JSON object, e.g. '{\"voltage\": 12.0}'.")
    if channel is not None:
        params["channel"] = channel
    return params


def _parse_at(text: str | None) -> datetime | None:
    if text is None:
        return None
    try:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        _fail(f"--at is not an ISO 8601 date and time: {text!r}; use e.g. 2026-10-01T20:00:00Z.")
    if at.tzinfo is None:
        _fail("--at needs a time zone, e.g. 2026-10-01T20:00:00Z or 2026-10-01T22:00:00+02:00.")
    return at


def _render(result: Evaluation, command: Command, principal: str) -> None:
    decision = result.decision
    if decision.outcome is Outcome.ALLOW:
        echo(f"{verdict('ALLOW', 'allow')} {safe(command.op)} on {safe(command.device)}")
    for reason in decision.reasons:
        label = verdict(_LABELS[decision.outcome], _KINDS[decision.outcome])
        code = "" if decision.outcome is Outcome.APPROVAL_REQUIRED else f" {reason.code.value}"
        echo(f"{label}{code}: {safe(reason.message)} (rule {safe(reason.rule_id)})")
        hint = reason.details.get("hint")
        if hint:
            echo(f"  Hint: {safe(hint)}")
    echo(
        f"Evaluated offline against the safe-state projection as {safe(principal)}; "
        f"policy {decision.policy_hash[:19]}…; no rate-limit tokens used."
    )


def check(
    ctx: typer.Context,
    op: Annotated[str, typer.Option("--op", help="Operation, e.g. psu.set.")],
    bench: Annotated[Path, typer.Option("--bench", help="Bench file.")] = Path("bench.yaml"),
    policy: Annotated[Path, typer.Option("--policy", help="Policy file.")] = Path("policy.yaml"),
    device: Annotated[
        str | None,
        typer.Option("--device", help="Device id (default: actions / bench for those ops)."),
    ] = None,
    channel: Annotated[
        str | None, typer.Option("--channel", help="PSU channel; same as params.channel.")
    ] = None,
    params: Annotated[str, typer.Option("--params", help="Parameters as a JSON object.")] = "{}",
    principal: Annotated[
        str, typer.Option("--principal", help="Principal to evaluate as.")
    ] = "stdio-agent",
    mode: Annotated[
        Literal["observe", "assisted", "autonomous"] | None,
        typer.Option("--mode", help="Evaluate as if an admin had set this mode."),
    ] = None,
    unattended_run: Annotated[
        bool,
        typer.Option("--unattended-run", help="Evaluate as a step of an unattended run."),
    ] = False,
    at: Annotated[
        str | None,
        typer.Option("--at", help="Time for time windows (ISO 8601 with zone; default now)."),
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Print JSON output.")] = False,
) -> None:
    """Evaluate one command offline. Exit 0 if allowed, 3 if denied or approval is needed."""
    parsed = _parse_params(params, channel)
    when = _parse_at(at)
    report = validate_files(bench, policy)
    if not report.ok or report.bench is None or report.policy is None:
        for issue in report.errors:
            echo(safe(issue.format()), err=True)
        io_error = any(i.rule == "io" for i in report.errors)
        finish(ExitCode.ERROR if io_error else ExitCode.VALIDATION_FAILED)
    compiled = CompiledPolicy.compile(report.policy.model, report.bench.model, report.policy.hash)
    clock = SystemClock()
    # An undeclared principal is denied by the engine (ROLE_FORBIDS); kind/role are unused then.
    entry = compiled.policy.principals.get(principal)
    who = (
        Principal(principal, entry.kind, entry.role)
        if entry
        else Principal(principal, "agent", "observer")
    )
    command = Command(
        op,
        device or _DEFAULT_DEVICE.get(op),
        parsed,
        origin=Origin.INTERACTIVE,
        principal=principal,
    )
    context = EvalContext(
        eval_mode=EvalMode.CHECK,
        mode=mode,
        run=RunContext("policy-check", unattended=True) if unattended_run else None,
        at=when,
    )
    state = safe_projection(compiled.layout, clock.now_utc())
    result = evaluate(command, state, compiled, who, context, clock, {})
    code = ExitCode.OK if result.decision.outcome is Outcome.ALLOW else ExitCode.DENIED
    if want_json(ctx, json_out):
        print_json(
            {
                "decision": result.decision.to_dict(),
                "would_need_approval": result.would_need_approval,
                "principal": principal,
                "state": "safe_projection",
                "command": {
                    "op": command.op,
                    "device": command.device,
                    "params": parsed,
                    "request_hash": command.request_hash(),
                },
            }
        )
    else:
        _render(result, command, principal)
    finish(code)


app.command("check")(check)
