"""Admin-only service functions: approvals, reset, manual safe-state, mode, lock (EXE-9, INV-5).

Only the admin API (P6) and the CLI admin commands call these; there is no MCP path (INV-5).
Every function first resolves the caller against the policy and requires a *human admin*
principal, then audits the operation with that principal.
"""

from __future__ import annotations

from typing import Any

from benchwarden.core.approvals import ApprovalError
from benchwarden.core.audit import AuditKind
from benchwarden.core.policy import Principal
from benchwarden.core.safety import Trigger
from benchwarden.core.store import ApprovalRow
from benchwarden.errors import ReasonCode
from benchwarden.services.bench import MODES, SAFE_STATE_WAIT_S, BenchRuntime, ServiceError
from benchwarden.services.tokens import TokenError


def _row(row: ApprovalRow) -> dict[str, Any]:
    return {
        "approval_id": row.id,
        "kind": row.kind,
        "status": row.status,
        "summary": dict(row.summary),
        "request_hash": row.request_hash,
        "requested_by": row.requested_by,
        "created_at": row.created_at.isoformat(),
        "expires_at": row.expires_at.isoformat(),
        "decided_by": row.decided_by,
        "decision_note": row.reason,
    }


class AdminService:
    """Admin operations on a running bench."""

    def __init__(self, runtime: BenchRuntime) -> None:
        self._rt = runtime

    def _admin(self, name: str) -> Principal:
        principal = self._rt.principal(name)
        if principal.kind != "human" or principal.role != "admin":
            raise ServiceError(
                ReasonCode.ROLE_FORBIDS,
                f"{name} is not a human admin, so they cannot use admin operations.",
                hint="Admin operations need a principal with kind: human and role: admin.",
            )
        return principal

    # ------------------------------------------------------------------ approvals
    def require_admin(self, name: str) -> None:
        """Raise unless `name` is a human admin principal (other services reuse the check)."""
        self._admin(name)

    def list_approvals(self, admin: str, status: str | None = None) -> list[dict[str, Any]]:
        self._admin(admin)
        self._rt.approvals.expire_due()
        return [_row(r) for r in self._rt.approvals.list(status=status)]

    def show_approval(self, admin: str, approval_id: str) -> dict[str, Any]:
        self._admin(admin)
        row = self._rt.approvals.get(approval_id)
        if row is None:
            raise ServiceError(ReasonCode.APPROVAL_INVALID, f"There is no approval {approval_id}.")
        return _row(row)

    def approve(self, admin: str, approval_id: str, note: str | None = None) -> dict[str, Any]:
        """Approve a pending request. A plan approval queues its run automatically (APR-4).
        Raises ServiceError / ApprovalError / AuditUnavailable."""
        row = self._rt.approvals.approve(approval_id, self._admin(admin), note)
        self._rt.runs.on_approval(row)
        return _row(row)

    def deny(self, admin: str, approval_id: str, note: str | None = None) -> dict[str, Any]:
        row = self._rt.approvals.deny(approval_id, self._admin(admin), note)
        self._rt.runs.on_approval(row)
        return _row(row)

    # ------------------------------------------------------------------ safety
    def reset(self, admin: str, *, force: bool = False) -> dict[str, Any]:
        """Clear a latch (LATCHED, or SAFE_STATE_FAILED with force). Re-enables devices that
        were disabled by a failed check; they are verified again before their next use."""
        self._admin(admin)
        state = self._rt.safety.reset(admin, force=force)
        self._rt.executor.reenable()
        return {"safety_state": state.value}

    def safe_state(self, admin: str, reason: str) -> dict[str, Any]:
        """Manual safe-state from the admin API (trigger manual_admin, non-latching)."""
        self._admin(admin)
        handle = self._rt.safety.trigger(Trigger.MANUAL_ADMIN, reason, principal=admin)
        outcome = handle.wait(SAFE_STATE_WAIT_S)
        if outcome is None:
            return {"safety_state": self._rt.safety.state.value, "confirmed": False, "steps": []}
        return outcome.to_dict()

    def mode_set(self, admin: str, mode: str) -> dict[str, Any]:
        """Change the runtime mode (persisted across restarts, ADR-0017). Audited first."""
        self._admin(admin)
        if mode not in MODES:
            raise ServiceError(
                ReasonCode.INVALID_PARAMS,
                f"{mode!r} is not a mode.",
                hint="Use observe, assisted or autonomous.",
            )
        previous = self._rt.mode
        self._rt.audit.append(
            AuditKind.MODE_CHANGE,
            principal=admin,
            sync=True,
            details={"from": previous, "to": mode},
        )
        self._rt._set_mode(mode)
        return {"mode": mode, "previous": previous}

    def lock_release(self, admin: str) -> dict[str, Any]:
        """Force-release the control lock (audited with the previous holder)."""
        self._admin(admin)
        holder = self._rt.lock.holder
        self._rt.audit.append(  # audited first: a failed audit releases nothing
            AuditKind.LOCK,
            event="force_released",
            principal=admin,
            sync=True,
            details={"holder": holder},
        )
        previous = self._rt.lock.force_release()
        return {
            "released": previous is not None,
            "previous_holder": previous,
            "warnings": self._rt.warnings(),
        }

    def status(self, admin: str) -> dict[str, Any]:
        self._admin(admin)
        return self._rt.status()

    def policy_reload(self, admin: str) -> dict[str, Any]:
        """Reload policy.yaml (CFG-8): validated, swapped atomically, audited."""
        self._admin(admin)
        return self._rt.reload_policy(admin)

    # ------------------------------------------------------------------ tokens (SEC-1)
    def token_create(self, admin: str, principal: str, label: str | None = None) -> dict[str, Any]:
        """Issue a token for a policy principal. The value is in the result only; it is never
        stored or logged. Admin-role tokens are for the admin API only (rejected on /mcp)."""
        self._admin(admin)
        self._rt.principal(principal)  # must be declared in the policy
        issued = self._rt.tokens.create(principal, label=label, by=admin)
        return {
            "token_id": issued.id,
            "principal": issued.principal,
            "label": issued.label,
            "token": issued.value,
        }

    def token_list(self, admin: str, include_revoked: bool = False) -> list[dict[str, Any]]:
        self._admin(admin)
        return self._rt.tokens.list(include_revoked=include_revoked)

    def token_revoke(self, admin: str, token_id: str) -> dict[str, Any]:
        self._admin(admin)
        try:
            revoked = self._rt.tokens.revoke(token_id, by=admin)
        except TokenError as exc:
            raise ServiceError(ReasonCode.INVALID_PARAMS, exc.message, hint=exc.hint) from None
        return {"token_id": token_id, "revoked": revoked}

    def runs(self, admin: str, status: str | None = None) -> list[dict[str, Any]]:
        """Recent runs, newest first."""
        self._admin(admin)
        listed: list[dict[str, Any]] = self._rt.runs.list_runs(status=status, limit=100)["runs"]
        return listed

    def run_status(self, admin: str, run_id: str) -> dict[str, Any]:
        """`run_status` plus, for the console, the run's test cases in plan order and its audit
        range. Setup and teardown rows are phases, not cases, and are left out (as
        `run_compare` does). `audit_seq_last` is None until the run ends; `audit_head` is the
        seq of the last record in the whole log, so a reader can start near the run's end."""
        self._admin(admin)
        detail = dict(self._rt.runs.status(run_id))
        row = self._rt.store.get_run(run_id)
        detail["audit_seq_first"] = row.audit_seq_first if row else None
        detail["audit_seq_last"] = row.audit_seq_last if row else None
        detail["audit_head"] = self._rt.audit.head[0]
        detail["cases"] = [
            {
                "idx": c.idx,
                "name": c.name,
                "status": c.status,
                "classification": c.classification,
                "attempts": c.attempts,
            }
            for c in self._rt.store.list_cases(run_id)
            if c.data.get("phase") is None
        ]
        return detail

    def abort_run(
        self, admin: str, run_id: str, reason: str = "aborted by an admin"
    ) -> dict[str, Any]:
        """Abort any run (EXE-9): teardown and safe-state follow."""
        self._admin(admin)
        return dict(self._rt.runs.abort(admin, run_id, reason, admin=True))

    def report(self, admin: str, run_id: str) -> dict[str, Any]:
        """Regenerate a run's report files and return the JSON (RPT-1)."""
        self._admin(admin)
        return dict(self._rt.runs.write_report(run_id))


__all__ = ["AdminService", "ApprovalError"]
