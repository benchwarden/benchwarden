"""Admin CLI commands over the admin API (CLI-1, APR-5, EXE-9, CFG-8, SEC-1).

`status`, `approvals list|show|approve|deny`, `reset [--force]`, `safe-state`, `mode set`,
`policy reload`, `lock release`, `token create|list|revoke`. The endpoint comes from
`<data_dir>/run/server.json`, the token from `--token` or `<data_dir>/secrets/admin.token`.
`token create` also works without a server (offline, on the data directory; ADR-0018).

Exit codes (ARCHITECTURE §13): 0 ok, 1 error, 3 refused (not allowed / not an admin), 4 server
not reachable. Every command supports `--json`.
"""

from __future__ import annotations

from collections.abc import Callable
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
    want_json,
)
from benchwarden.services.tokens import read_admin_token

JsonOpt = Annotated[bool, typer.Option("--json", help="Print JSON output.")]


def _fail(message: str, code: ExitCode, hint: str | None = None) -> NoReturn:
    # Server messages can echo agent input (ids, notes): print them escaped.
    echo(f"Error: {safe(message)}" + (f" Hint: {safe(hint)}" if hint else ""), err=True)
    finish(code)


def _token(ctx: typer.Context) -> str:
    token = global_options(ctx).token or read_admin_token(data_dir(ctx))
    if not token:
        _fail(
            "No admin token was given.",
            ExitCode.ERROR,
            f"Pass --token, or start the server once to create "
            f"{data_dir(ctx)}/secrets/admin.token.",
        )
    return token


def _call(ctx: typer.Context, fn: Callable[[AdminClient], Any]) -> Any:
    """Run one admin API call; map failures to exit codes."""
    try:
        client = AdminClient.for_data_dir(data_dir(ctx), _token(ctx))
        return fn(client)
    except Unreachable as exc:
        _fail(str(exc), ExitCode.SERVER_UNREACHABLE, "Start it with: benchwarden serve")
    except AdminError as exc:
        code = ExitCode.DENIED if exc.status in (401, 403, 409) else ExitCode.ERROR
        _fail(exc.message, code, exc.hint)


def _out(ctx: typer.Context, json_out: bool, payload: Any, text: str) -> None:
    if want_json(ctx, json_out):
        print_json(payload if isinstance(payload, dict) else {"items": payload})
    else:
        echo(text)


# ------------------------------------------------------------------ status
def status(ctx: typer.Context, json_out: JsonOpt = False) -> None:
    """Show the running bench's safety state, mode, lock and sessions."""
    s = _call(ctx, lambda c: c.status())
    lines = [
        f"bench {safe(s['bench'])}: {safe(s['safety_state'])}"
        + (f" ({safe(s['trigger'])}: {safe(s['reason'])})" if s.get("trigger") else ""),
        f"mode {safe(s['mode'])}, energized {safe(s['energized'])}, "
        f"lock {safe(s['lock_holder'] or 'free')}",
        f"pending approvals: {safe(s['pending_approvals'])}",
    ]
    lines += [
        f"session {safe(x['principal'])} ({safe(x['lease_expires_in_s'])} s left)"
        for x in s["sessions"]
    ]
    lines += [f"disabled: {safe(d)} ({safe(why)})" for d, why in s["disabled_devices"].items()]
    lines += [f"WARNING: {safe(w['message'])}" for w in s.get("warnings", [])]
    _out(ctx, json_out, s, "\n".join(lines))


# ------------------------------------------------------------------ approvals (APR-5)
approvals = typer.Typer(help="List and decide approvals (human admins only).", no_args_is_help=True)


def _approval_line(a: dict[str, Any]) -> str:
    """One approval; its summary carries the agent's request (device names, params)."""
    return (
        f"{safe(a['approval_id'])}  {safe(a['status']):<8} {safe(a['kind']):<7} "
        f"by {safe(a['requested_by'])}  expires {safe(a['expires_at'])}  {safe(a['summary'])}"
    )


@approvals.command("list")
def approvals_list(
    ctx: typer.Context,
    status_: Annotated[
        str | None, typer.Option("--status", help="pending, approved, denied, expired, used.")
    ] = "pending",
    json_out: JsonOpt = False,
) -> None:
    """List approvals (pending by default)."""
    rows = _call(ctx, lambda c: c.approvals(status_))
    _out(ctx, json_out, rows, "\n".join(_approval_line(a) for a in rows) or "No approvals.")


@approvals.command("show")
def approvals_show(ctx: typer.Context, approval_id: str, json_out: JsonOpt = False) -> None:
    """Show one approval with its summary."""
    a = _call(ctx, lambda c: c.approval(approval_id))
    _out(ctx, json_out, a, _approval_line(a))


@approvals.command("approve")
def approvals_approve(
    ctx: typer.Context,
    approval_id: str,
    note: Annotated[str | None, typer.Option("--note", help="A note for the audit.")] = None,
    json_out: JsonOpt = False,
) -> None:
    """Approve a pending request (you must not be the requester)."""
    a = _call(ctx, lambda c: c.approve(approval_id, note))
    _out(
        ctx,
        json_out,
        a,
        f"Approved {safe(approval_id)}. The agent can now retry with approval_id.",
    )


@approvals.command("deny")
def approvals_deny(
    ctx: typer.Context,
    approval_id: str,
    note: Annotated[str | None, typer.Option("--note", help="A note for the audit.")] = None,
    json_out: JsonOpt = False,
) -> None:
    """Deny a pending request."""
    a = _call(ctx, lambda c: c.deny(approval_id, note))
    _out(ctx, json_out, a, f"Denied {safe(approval_id)}.")


# ------------------------------------------------------------------ safety and mode
def reset(
    ctx: typer.Context,
    force: Annotated[
        bool, typer.Option("--force", help="Also reset SAFE_STATE_FAILED (check physically!).")
    ] = False,
    json_out: JsonOpt = False,
) -> None:
    """Clear a latch (LATCHED; SAFE_STATE_FAILED needs --force after a physical check)."""
    r = _call(ctx, lambda c: c.reset(force))
    _out(ctx, json_out, r, f"The bench is {safe(r['safety_state'])}.")


def safe_state(
    ctx: typer.Context,
    reason: Annotated[str, typer.Option("--reason", help="Why.")] = "manual safe-state (CLI)",
    json_out: JsonOpt = False,
) -> None:
    """Put the bench into its safe state now (not latching)."""
    r = _call(ctx, lambda c: c.safe_state(reason))
    text = f"Safe state {'confirmed' if r.get('confirmed') else 'NOT CONFIRMED'}: "
    _out(ctx, json_out, r, text + safe(r.get("safety_state")))
    if not r.get("confirmed"):
        finish(ExitCode.ERROR)


mode = typer.Typer(help="Change the runtime mode (human admins only).", no_args_is_help=True)


@mode.command("set")
def mode_set(ctx: typer.Context, new_mode: str, json_out: JsonOpt = False) -> None:
    """Set the mode: observe, assisted or autonomous (persisted)."""
    r = _call(ctx, lambda c: c.mode_set(new_mode))
    _out(ctx, json_out, r, f"Mode {safe(r['previous'])} -> {safe(r['mode'])}.")


def policy_reload(ctx: typer.Context, json_out: JsonOpt = False) -> None:
    """Validate policy.yaml again and swap it in (the old policy stays if it is invalid)."""
    r = _call(ctx, lambda c: c.policy_reload())
    text = (
        f"Policy reloaded: {safe(r['old_hash'])} -> {safe(r['policy_hash'])}."
        if r["changed"]
        else "The policy is unchanged."
    )
    _out(ctx, json_out, r, text)


lock = typer.Typer(help="The bench control lock (human admins only).", no_args_is_help=True)


@lock.command("release")
def lock_release(ctx: typer.Context, json_out: JsonOpt = False) -> None:
    """Force-release the control lock."""
    r = _call(ctx, lambda c: c.lock_release())
    text = (
        f"Released the lock held by {safe(r['previous_holder'])}."
        if r["released"]
        else "The lock was free."
    )
    text += "".join(f"\nWARNING: {safe(w['message'])}" for w in r.get("warnings", []))
    _out(ctx, json_out, r, text)


# ------------------------------------------------------------------ tokens (SEC-1)
token = typer.Typer(help="Bearer tokens for HTTP principals.", no_args_is_help=True)


@token.command("create")
def token_create(
    ctx: typer.Context,
    principal: Annotated[str, typer.Option("--principal", help="A principal of policy.yaml.")],
    label: Annotated[str | None, typer.Option("--label", help="A note, e.g. laptop.")] = None,
    policy: Annotated[Path, typer.Option("--policy", help="Policy file (offline only).")] = Path(
        "policy.yaml"
    ),
    json_out: JsonOpt = False,
) -> None:
    """Create a token. It is shown once: store it now. Works with or without a server."""
    try:
        AdminClient.for_data_dir(data_dir(ctx), "")
        online = True
    except Unreachable:
        online = False
    if online:
        r = _call(ctx, lambda c: c.token_create(principal, label))
    else:
        r = _offline_create(ctx, policy, principal, label)
    text = (
        f"Token for {safe(r['principal'])} ({safe(r['token_id'])}). It is shown only now:\n"
        f"{safe(r['token'])}"
    )
    _out(ctx, json_out, r, text)


def _offline_create(
    ctx: typer.Context, policy: Path, principal: str, label: str | None
) -> dict[str, Any]:
    from benchwarden.clock import SystemClock
    from benchwarden.errors import AuditUnavailable, StoreError
    from benchwarden.services.tokens import TokenError, create_offline

    try:
        issued = create_offline(data_dir(ctx), policy, principal, label, SystemClock())
    except TokenError as exc:
        _fail(exc.message, ExitCode.ERROR, exc.hint)
    except (AuditUnavailable, StoreError) as exc:
        _fail(f"The token could not be created ({exc}).", ExitCode.ERROR)
    return {
        "token_id": issued.id,
        "principal": issued.principal,
        "label": issued.label,
        "token": issued.value,
    }


@token.command("list")
def token_list(
    ctx: typer.Context,
    all_: Annotated[bool, typer.Option("--all", help="Include revoked tokens.")] = False,
    json_out: JsonOpt = False,
) -> None:
    """List tokens (never their values)."""
    rows = _call(ctx, lambda c: c.tokens(all_))
    text = "\n".join(
        f"{safe(t['token_id'])}  {safe(t['principal']):<16} {safe(t['label'] or ''):<20} "
        f"{'REVOKED' if t['revoked_at'] else 'active'}  "
        f"last used {safe(t['last_used_at'] or 'never')}"
        for t in rows
    )
    _out(ctx, json_out, rows, text or "No tokens.")


@token.command("revoke")
def token_revoke(ctx: typer.Context, token_id: str, json_out: JsonOpt = False) -> None:
    """Revoke a token at once."""
    r = _call(ctx, lambda c: c.token_revoke(token_id))
    done = f"Revoked {safe(token_id)}." if r["revoked"] else "It was already revoked."
    _out(ctx, json_out, r, done)
