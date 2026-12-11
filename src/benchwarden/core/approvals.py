"""ApprovalService: human approvals for commands, persisted in the store (APR-1..3, INV-5).

- `request()` creates a pending command approval bound to the request hash and the requesting
  principal, with a human-readable summary and TTL `approvals.command_ttl`. An identical pending,
  unexpired request (same principal and request hash) is returned instead of a new one.
- `approve()` / `deny()` are for the admin API only (there is no MCP path): the approver must be
  a *human admin* and must not be the requester. Status changes are compare-and-set, so racing
  admins can't decide twice. A decision is kept only if its audit record was written.
- `resolve()` turns an `approval_id` from a command into a `ResolvedApproval` for the policy
  engine, which re-evaluates the full policy at use (the approval only satisfies the approval
  step). `consume()` marks it used (compare-and-set) before the executor dispatches.
- Approvals expire at `expires_at` (pending or approved but unused). Expiry is applied lazily on
  access and by `expire_due()`.

Every state change is audited (kind `approval`, events requested/approved/denied/expired/used).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from typing import Any

from benchwarden.clock import Clock
from benchwarden.core.audit import AuditKind, AuditWriter, redact
from benchwarden.core.commands import Command
from benchwarden.core.policy.context import Principal, ResolvedApproval
from benchwarden.core.policy.decision import Reason
from benchwarden.core.store import ApprovalRow, Store
from benchwarden.errors import BenchWardenError, ReasonCode, StoreConflict
from benchwarden.ids import IdFactory

_ID_ATTEMPTS = 5
_LIVE = ("pending", "approved")


# A request that needs approval uses no rate-limit token, so without a cap an agent could create
# pending approvals (and webhook calls) without end (ADR-0024).
MAX_PENDING_PER_PRINCIPAL = 16


class ApprovalError(BenchWardenError):
    """An approve/deny request that can't be honoured (wrong approver, not pending, unknown)."""

    def __init__(self, code: ReasonCode, message: str, *, hint: str | None = None) -> None:
        super().__init__(code, message, hint=hint)


def summarize(command: Command, principal: str, reasons: Sequence[Reason]) -> dict[str, Any]:
    """What a human needs to decide: op, device, key params (secrets redacted), who, why."""
    target = command.device or "the bench"
    channel = f" {command.channel}" if command.channel else ""
    return {
        "op": command.op,
        "device": command.device,
        "channel": command.channel,
        "params": redact(dict(command.params)),
        "requester": principal,
        "reasons": [r.message for r in reasons],
        "rule_ids": [r.rule_id for r in reasons],
        "text": f"{command.op} on {target}{channel} requested by {principal}",
    }


class ApprovalService:
    """Command approvals. Thread-safe (the store serializes; status changes are CAS)."""

    def __init__(
        self,
        store: Store,
        audit: AuditWriter,
        clock: Clock,
        ids: IdFactory,
        command_ttl: Callable[[], timedelta],
        plan_ttl: Callable[[], timedelta] | None = None,
    ) -> None:
        self._store = store
        self._audit = audit
        self._clock = clock
        self._ids = ids
        self._ttl = command_ttl
        self._plan_ttl = plan_ttl or command_ttl
        self._request_lock = threading.Lock()  # one creator at a time, so reuse can't race

    # ------------------------------------------------------------------ helpers
    def _record(self, event: str, row: ApprovalRow, principal: str | None, **details: Any) -> None:
        self._audit.append(
            AuditKind.APPROVAL,
            event=event,
            principal=principal,
            session_id=row.session_id,
            approval_id=row.id,
            details={"kind": row.kind, "request_hash": row.request_hash, **details},
        )

    def _expire(self, row: ApprovalRow) -> ApprovalRow:
        """Expire a live approval whose time has passed (audited); return the current row."""
        if row.status not in _LIVE or self._clock.now_utc() < row.expires_at:
            return row
        if self._store.transition_approval(row.id, from_status=row.status, to_status="expired"):
            self._record("expired", row, None, was=row.status)
        current = self._store.get_approval(row.id)
        return current if current is not None else row

    def get(self, approval_id: str) -> ApprovalRow | None:
        """The approval (expired first if its time has passed), or None."""
        row = self._store.get_approval(approval_id)
        return None if row is None else self._expire(row)

    def list(self, *, status: str | None = None) -> list[ApprovalRow]:
        return self._store.list_approvals(status=status)

    def expire_due(self) -> int:
        """Expire every live approval past its time. Returns how many expired."""
        count = 0
        for status in _LIVE:
            for row in self._store.list_approvals(status=status):
                if self._expire(row).status == "expired":
                    count += 1
        return count

    # ------------------------------------------------------------------ requesting
    def request(
        self,
        command: Command,
        principal: str,
        reasons: Sequence[Reason],
        *,
        session_id: str | None = None,
    ) -> ApprovalRow:
        """Create (or reuse) a pending approval for this exact request. Audited.
        Raises ApprovalError (RATE_LIMITED) when the principal already has
        MAX_PENDING_PER_PRINCIPAL live pending approvals."""
        request_hash = command.request_hash()
        with self._request_lock:
            live = 0
            for row in self._store.list_approvals(status="pending"):
                if row.requested_by != principal or self._expire(row).status != "pending":
                    continue
                if row.request_hash == request_hash:
                    return row
                live += 1
            if live >= MAX_PENDING_PER_PRINCIPAL:
                raise ApprovalError(
                    ReasonCode.RATE_LIMITED,
                    f"{principal} already has {live} pending approvals, so this request is refused",
                    hint="Wait until an admin decides the pending ones or they expire",
                )
            now = self._clock.now_utc()
            row = self._add_with_new_id(
                lambda aid: ApprovalRow(
                    id=aid,
                    kind="command",
                    summary=summarize(command, principal, reasons),
                    requested_by=principal,
                    status="pending",
                    created_at=now,
                    expires_at=now + self._ttl(),
                    request_hash=request_hash,
                    session_id=session_id,
                )
            )
            self._audit.append(
                AuditKind.APPROVAL,
                event="requested",
                principal=principal,
                session_id=session_id,
                approval_id=row.id,
                command=command,
                details={"kind": "command", "summary": row.summary["text"]},
            )
            return row

    def request_plan(
        self,
        *,
        plan_hash: str,
        binding_hash: str,
        principal: str,
        summary: Mapping[str, Any],
        session_id: str | None = None,
    ) -> ApprovalRow:
        """Create (or reuse) a pending plan approval (APR-4). It is bound to `binding_hash`
        (plan hash + unattended + deadline, stored as the row's `plan_hash`) and expires after
        `approvals.plan_ttl`. Audited."""
        with self._request_lock:
            for row in self._store.list_approvals(status="pending"):
                same = row.requested_by == principal and row.plan_hash == binding_hash
                if same and row.kind == "plan" and self._expire(row).status == "pending":
                    return row
            now = self._clock.now_utc()
            row = self._add_with_new_id(
                lambda aid: ApprovalRow(
                    id=aid,
                    kind="plan",
                    summary=dict(summary),
                    requested_by=principal,
                    status="pending",
                    created_at=now,
                    expires_at=now + self._plan_ttl(),
                    plan_hash=binding_hash,
                    session_id=session_id,
                )
            )
            self._audit.append(
                AuditKind.APPROVAL,
                event="requested",
                principal=principal,
                session_id=session_id,
                approval_id=row.id,
                details={"kind": "plan", "plan_hash": plan_hash, "summary": summary.get("text")},
            )
            return row

    def _add_with_new_id(self, make: Callable[[str], ApprovalRow]) -> ApprovalRow:
        """Persist a new pending approval `make(id)`, drawing a new id on a (rare) collision."""
        attempts = 0
        while True:
            row = make(self._ids.approval())
            try:
                self._store.add_approval(row)
                return row
            except StoreConflict:
                attempts += 1
                if attempts >= _ID_ATTEMPTS:
                    raise

    # ------------------------------------------------------------------ deciding (admin API)
    def _decide(
        self, approval_id: str, approver: Principal, note: str | None, verdict: str
    ) -> ApprovalRow:
        action = "approve" if verdict == "approved" else "deny"
        if approver.kind != "human" or approver.role != "admin":
            raise ApprovalError(
                ReasonCode.ROLE_FORBIDS,
                f"{approver.name} is not a human admin, so they cannot {action} requests.",
                hint="Approvals come only from human admin principals (INV-5).",
            )
        row = self.get(approval_id)
        if row is None:
            raise ApprovalError(ReasonCode.APPROVAL_INVALID, f"There is no approval {approval_id}.")
        if row.status == "expired":
            raise ApprovalError(
                ReasonCode.APPROVAL_INVALID,
                f"Approval {approval_id} has expired; the agent must request it again.",
            )
        if row.status != "pending":
            raise ApprovalError(
                ReasonCode.APPROVAL_INVALID,
                f"Approval {approval_id} is not pending ({row.status}).",
            )
        if row.requested_by == approver.name:
            raise ApprovalError(
                ReasonCode.APPROVAL_INVALID,
                f"{approver.name} cannot {action} their own request.",
                hint="Another human admin must decide.",
            )
        at = self._clock.now_utc()
        changed = self._store.transition_approval(
            approval_id,
            from_status="pending",
            to_status=verdict,
            decided_by=approver.name,
            decided_at=at,
            reason=note,
        )
        if not changed:
            raise ApprovalError(
                ReasonCode.APPROVAL_INVALID, f"Approval {approval_id} was decided concurrently."
            )
        try:
            self._record(verdict, row, approver.name, note=note)
        except BaseException:
            # A decision without its audit record must not stand (fail closed).
            self._store.transition_approval(
                approval_id,
                from_status=verdict,
                to_status="pending",
                decided_by=None,
                decided_at=None,
                reason=None,
            )
            raise
        current = self._store.get_approval(approval_id)
        assert current is not None  # noqa: S101 - we just changed it
        return current

    def approve(
        self, approval_id: str, approver: Principal, note: str | None = None
    ) -> ApprovalRow:
        """Approve a pending request (admin API only). Raises ApprovalError, AuditUnavailable."""
        return self._decide(approval_id, approver, note, "approved")

    def deny(self, approval_id: str, approver: Principal, note: str | None = None) -> ApprovalRow:
        """Deny a pending request (admin API only). Raises ApprovalError, AuditUnavailable."""
        return self._decide(approval_id, approver, note, "denied")

    # ------------------------------------------------------------------ using (executor)
    def resolve(self, approval_id: str, request_hash: str, principal: str) -> ResolvedApproval:
        """Check an approval supplied with a command. Never raises for a bad approval."""
        row = self.get(approval_id)
        if row is None:
            return ResolvedApproval(approval_id, False, "it does not exist")
        if row.kind != "command":
            return ResolvedApproval(approval_id, False, "it is a plan approval", kind="plan")
        problem = {
            "pending": "it has not been approved yet",
            "denied": "it was denied",
            "expired": "it has expired",
            "used": "it was already used",
        }.get(row.status)
        if problem is None and row.request_hash != request_hash:
            problem = "it was issued for a different request"
        if problem is None and row.requested_by != principal:
            problem = f"it was issued to {row.requested_by}"
        return ResolvedApproval(approval_id, problem is None, problem)

    def consume(self, approval_id: str) -> bool:
        """Mark an approved, unexpired approval used (before dispatch). False if it isn't."""
        row = self.get(approval_id)
        if row is None or row.status != "approved":
            return False
        if not self._store.transition_approval(
            approval_id, from_status="approved", to_status="used", used_at=self._clock.now_utc()
        ):
            return False
        self._record("used", row, row.requested_by)
        return True
