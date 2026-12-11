"""ApprovalService: persistence, binding, single use, TTL, approver rules (APR-1..3, INV-5)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from benchwarden.clock import FakeClock
from benchwarden.core.approvals import ApprovalError, ApprovalService
from benchwarden.core.audit import AuditWriter, audit_files
from benchwarden.core.commands import Command
from benchwarden.core.policy import Principal
from benchwarden.core.policy.decision import Reason
from benchwarden.core.store import Store, state_db_path
from benchwarden.errors import AuditUnavailable, ReasonCode
from benchwarden.ids import IdFactory, IdKind, is_id

T0 = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)
ADMIN = Principal("lab-admin", "human", "admin")
OTHER_ADMIN = Principal("second-admin", "human", "admin")
AGENT = "stdio-agent"
FLASH = Command(
    "action.run",
    "actions",
    {"name": "flash_ecu", "params": {"image": "firmware/fw-4.2.1.hex", "token": "s3cr3t"}},
    principal=AGENT,
)
REASON = Reason(
    ReasonCode.APPROVAL_REQUIRED,
    "Action flash_ecu needs a human approval",
    "devices.actions.action.run.actions.flash_ecu.approval",
)


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.clock = FakeClock(T0)
        self.store = Store.open(state_db_path(tmp_path))
        self.audit = AuditWriter.open(tmp_path / "audit", self.clock, bench_name="b", version="0")
        self.svc = ApprovalService(
            self.store, self.audit, self.clock, IdFactory(), lambda: timedelta(minutes=15)
        )
        self.tmp = tmp_path

    def records(self) -> list[dict[str, object]]:
        self.audit.flush()
        out = []
        for _, path in audit_files(self.tmp / "audit"):
            out += [json.loads(x) for x in path.read_bytes().split(b"\n") if x]
        return [r for r in out if r["kind"] == "approval"]

    def close(self) -> None:
        self.audit.close()
        self.store.close()


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    yield e
    e.close()


def requested(env: Env, command: Command = FLASH, principal: str = AGENT) -> str:
    return env.svc.request(command, principal, [REASON], session_id="ses_00000001").id


# ---------------------------------------------------------------- APR-1
def test_request_persists_a_pending_approval_with_a_summary(env: Env) -> None:
    row = env.svc.request(FLASH, AGENT, [REASON], session_id="ses_00000001")
    assert is_id(IdKind.APPROVAL, row.id)
    assert (row.kind, row.status, row.requested_by) == ("command", "pending", AGENT)
    assert row.request_hash == FLASH.request_hash()
    assert row.expires_at == T0 + timedelta(minutes=15)
    assert env.store.get_approval(row.id) == row
    summary = dict(row.summary)
    assert summary["op"] == "action.run" and summary["device"] == "actions"
    assert summary["requester"] == AGENT
    assert summary["params"]["params"]["token"] == "[REDACTED]"  # noqa: S105
    assert summary["reasons"] == ["Action flash_ecu needs a human approval"]
    assert "action.run on actions requested by stdio-agent" in summary["text"]
    [rec] = env.records()
    assert (rec["event"], rec["approval_id"], rec["principal"]) == ("requested", row.id, AGENT)
    assert "s3cr3t" not in json.dumps(rec)


def test_pending_approvals_per_principal_are_capped(env: Env) -> None:
    """ADR-0024: requests that need approval cost no rate token, so an agent could flood the
    admins (and the webhook) with distinct requests; the pending ones per principal are capped."""
    from benchwarden.core.approvals import MAX_PENDING_PER_PRINCIPAL

    def flash(n: int) -> Command:
        return Command(
            "action.run", "actions", {"name": "flash_ecu", "params": {"image": f"fw-{n}.hex"}}
        )

    for n in range(MAX_PENDING_PER_PRINCIPAL):
        requested(env, flash(n))
    assert requested(env, flash(0))  # an identical pending request is still reused
    with pytest.raises(ApprovalError, match="pending approvals") as err:
        requested(env, flash(MAX_PENDING_PER_PRINCIPAL))
    assert err.value.code is ReasonCode.RATE_LIMITED and err.value.hint
    assert requested(env, flash(99), principal="claude-agent")  # other principals unaffected
    env.clock.advance(timedelta(minutes=16))  # expired ones no longer count
    assert requested(env, flash(MAX_PENDING_PER_PRINCIPAL))


def test_identical_pending_request_is_reused(env: Env) -> None:
    first = requested(env)
    assert requested(env) == first
    other = Command("action.run", "actions", {"name": "flash_ecu", "params": {"image": "x.hex"}})
    assert requested(env, other) != first
    assert requested(env, principal="claude-agent") != first
    env.clock.advance(timedelta(minutes=16))  # the pending one expired: a new one is created
    assert requested(env) != first


def test_id_collisions_are_retried(env: Env) -> None:
    values = iter([b"\x00\x00\x00\x01", b"\x00\x00\x00\x01", b"\x00\x00\x00\x02"])
    env.svc = ApprovalService(
        env.store,
        env.audit,
        env.clock,
        IdFactory(lambda n: next(values)),
        lambda: timedelta(minutes=15),
    )
    a = env.svc.request(FLASH, AGENT, [REASON])
    b = env.svc.request(FLASH, "claude-agent", [REASON])
    assert (a.id, b.id) == ("apr_00000001", "apr_00000002")


# ---------------------------------------------------------------- APR-2 approver rules
def test_approve_by_a_human_admin(env: Env) -> None:
    aid = requested(env)
    env.clock.advance(60)
    row = env.svc.approve(aid, ADMIN, "checked the image")
    assert (row.status, row.decided_by, row.reason) == (
        "approved",
        "lab-admin",
        "checked the image",
    )
    assert row.decided_at == T0 + timedelta(seconds=60)
    assert [r["event"] for r in env.records()] == ["requested", "approved"]


@pytest.mark.parametrize(
    "who",
    [
        Principal("stdio-agent-2", "agent", "operator"),
        Principal("claude-agent", "agent", "admin"),  # agents are never admins (and never approve)
        Principal("tech", "human", "operator"),
        Principal("viewer", "human", "observer"),
    ],
)
def test_only_human_admins_approve(env: Env, who: Principal) -> None:
    aid = requested(env)
    with pytest.raises(ApprovalError) as err:
        env.svc.approve(aid, who)
    assert err.value.code is ReasonCode.ROLE_FORBIDS
    assert env.store.get_approval(aid).status == "pending"  # type: ignore[union-attr]


def test_self_approval_is_refused(env: Env) -> None:
    aid = env.svc.request(FLASH, "lab-admin", [REASON]).id
    with pytest.raises(ApprovalError, match="cannot approve their own request") as err:
        env.svc.approve(aid, ADMIN)
    assert err.value.code is ReasonCode.APPROVAL_INVALID
    env.svc.approve(aid, OTHER_ADMIN)


def test_deny(env: Env) -> None:
    aid = requested(env)
    row = env.svc.deny(aid, ADMIN, "wrong image")
    assert (row.status, row.reason) == ("denied", "wrong image")
    with pytest.raises(ApprovalError, match="not pending"):
        env.svc.approve(aid, ADMIN)
    with pytest.raises(ApprovalError, match="cannot deny their own request"):
        env.svc.deny(env.svc.request(FLASH, "lab-admin", [REASON]).id, ADMIN)


def test_unknown_approval(env: Env) -> None:
    with pytest.raises(ApprovalError, match="no approval apr_ffffffff"):
        env.svc.approve("apr_ffffffff", ADMIN)


def test_expired_approval_cannot_be_approved(env: Env) -> None:
    aid = requested(env)
    env.clock.advance(timedelta(minutes=15))
    with pytest.raises(ApprovalError, match="has expired"):
        env.svc.approve(aid, ADMIN)
    assert env.store.get_approval(aid).status == "expired"  # type: ignore[union-attr]
    assert [r["event"] for r in env.records()] == ["requested", "expired"]


def test_racing_approvals_succeed_once(env: Env) -> None:
    aid = requested(env)
    outcomes: list[str] = []
    barrier = threading.Barrier(4)

    def approve() -> None:
        barrier.wait()
        try:
            env.svc.approve(aid, ADMIN)
            outcomes.append("ok")
        except ApprovalError:
            outcomes.append("refused")

    threads = [threading.Thread(target=approve) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("ok") == 1


def test_approval_is_not_kept_when_its_audit_fails(env: Env) -> None:
    aid = requested(env)
    env.audit.close()
    with pytest.raises(AuditUnavailable):
        env.svc.approve(aid, ADMIN)
    assert env.store.get_approval(aid).status == "pending"  # type: ignore[union-attr]


# ---------------------------------------------------------------- APR-3 resolve and use
def approved(env: Env) -> str:
    aid = requested(env)
    env.svc.approve(aid, ADMIN)
    return aid


def test_resolve_a_valid_approval(env: Env) -> None:
    aid = approved(env)
    got = env.svc.resolve(aid, FLASH.request_hash(), AGENT)
    assert (got.approval_id, got.valid, got.problem, got.kind) == (aid, True, None, "command")


@pytest.mark.parametrize(
    ("setup", "problem"),
    [
        ("missing", "it does not exist"),
        ("pending", "it has not been approved yet"),
        ("denied", "it was denied"),
        ("expired", "it has expired"),
        ("used", "it was already used"),
        ("other_hash", "it was issued for a different request"),
        ("other_principal", "it was issued to stdio-agent"),
    ],
)
def test_resolve_failure_modes(env: Env, setup: str, problem: str) -> None:
    request_hash, principal = FLASH.request_hash(), AGENT
    aid = "apr_ffffffff"
    if setup == "pending":
        aid = requested(env)
    elif setup == "denied":
        aid = requested(env)
        env.svc.deny(aid, ADMIN)
    elif setup == "expired":
        aid = approved(env)
        env.clock.advance(timedelta(minutes=15))
    elif setup == "used":
        aid = approved(env)
        assert env.svc.consume(aid)
    elif setup == "other_hash":
        aid = approved(env)
        request_hash = "sha256:" + "00" * 32
    elif setup == "other_principal":
        aid = approved(env)
        principal = "claude-agent"
    got = env.svc.resolve(aid, request_hash, principal)
    assert not got.valid
    assert got.problem == problem


def test_plan_approvals_do_not_resolve_for_commands(env: Env) -> None:
    from benchwarden.core.store import ApprovalRow

    env.store.add_approval(
        ApprovalRow(
            "apr_0000beef",
            "plan",
            {},
            AGENT,
            "approved",
            T0,
            T0 + timedelta(hours=1),
            plan_hash="sha256:p",
        )
    )
    got = env.svc.resolve("apr_0000beef", FLASH.request_hash(), AGENT)
    assert (got.valid, got.problem, got.kind) == (False, "it is a plan approval", "plan")


def test_consume_is_single_use_and_audited(env: Env) -> None:
    aid = approved(env)
    env.clock.advance(5)
    assert env.svc.consume(aid)
    assert not env.svc.consume(aid)
    row = env.store.get_approval(aid)
    assert row is not None and (row.status, row.used_at) == ("used", T0 + timedelta(seconds=5))
    assert [r["event"] for r in env.records()] == ["requested", "approved", "used"]


def test_consume_of_a_pending_or_expired_approval(env: Env) -> None:
    assert not env.svc.consume(requested(env))
    aid = approved(env)
    env.clock.advance(timedelta(minutes=20))
    assert not env.svc.consume(aid)


def test_racing_consumers_succeed_once(env: Env) -> None:
    aid = approved(env)
    results: list[bool] = []
    barrier = threading.Barrier(6)

    def use() -> None:
        barrier.wait()
        results.append(env.svc.consume(aid))

    threads = [threading.Thread(target=use) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1


# ---------------------------------------------------------------- expiry and listing
def test_expire_due_sweeps_pending_and_approved(env: Env) -> None:
    a = requested(env)
    b = requested(env, principal="claude-agent")
    env.svc.approve(b, ADMIN)
    c = requested(env, principal="other-agent")
    env.clock.advance(timedelta(minutes=10))
    d = requested(env, principal="late-agent")
    env.clock.advance(timedelta(minutes=6))
    assert env.svc.expire_due() == 3
    assert {r.id for r in env.svc.list(status="expired")} == {a, b, c}
    assert env.svc.get(d).status == "pending"  # type: ignore[union-attr]
    assert env.svc.expire_due() == 0


def test_get_expires_lazily(env: Env) -> None:
    aid = requested(env)
    env.clock.advance(timedelta(minutes=15))
    row = env.svc.get(aid)
    assert row is not None and row.status == "expired"
    assert env.svc.get("apr_ffffffff") is None
    assert [r.id for r in env.svc.list()] == [aid]


def test_id_collisions_give_up_after_five_attempts(env: Env) -> None:
    from benchwarden.errors import StoreConflict

    env.svc.request(FLASH, AGENT, [REASON])  # takes the only id the factory below makes
    stuck = env.store.list_approvals()[0].id
    env.svc = ApprovalService(
        env.store,
        env.audit,
        env.clock,
        IdFactory(lambda n: bytes.fromhex(stuck[4:])),
        lambda: timedelta(minutes=15),
    )
    with pytest.raises(StoreConflict):
        env.svc.request(FLASH, "claude-agent", [REASON])


def test_expiry_that_loses_a_race_is_not_audited(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    aid = requested(env)
    env.clock.advance(timedelta(minutes=20))
    monkeypatch.setattr(env.store, "transition_approval", lambda *a, **k: False)
    row = env.svc.get(aid)
    assert row is not None and row.status == "pending"  # someone else changed it first
    assert [r["event"] for r in env.records()] == ["requested"]


# ------------------------------------------------------------------ plan approvals (APR-4)
def plan_request(env: Env, binding: str = "b" * 64, who: str = AGENT) -> str:
    row = env.svc.request_plan(
        plan_hash="sha256:" + "1" * 64,
        binding_hash=binding,
        principal=who,
        summary={"text": "Run plan x"},
        session_id="ses_00000001",
    )
    return row.id


def test_plan_requests_are_bound_and_reused(env: Env) -> None:
    env.svc = ApprovalService(
        env.store,
        env.audit,
        env.clock,
        IdFactory(),
        lambda: timedelta(minutes=15),
        plan_ttl=lambda: timedelta(hours=1),
    )
    a = plan_request(env)
    row = env.store.get_approval(a)
    assert row is not None and row.kind == "plan" and row.request_hash is None
    assert row.plan_hash == "b" * 64 and row.session_id == "ses_00000001"
    assert row.expires_at == T0 + timedelta(hours=1)  # plan_ttl, not the command ttl
    assert plan_request(env) == a  # identical pending request: reused
    assert plan_request(env, binding="c" * 64) != a  # other binding: new
    assert plan_request(env, who="claude-agent") != a  # other principal: new
    events = [(r["event"], r["details"]["kind"]) for r in env.records()]
    assert events == [("requested", "plan")] * 3
    env.clock.advance(timedelta(hours=2))
    assert plan_request(env) != a  # the old one expired


def test_plan_ttl_defaults_to_the_command_ttl(env: Env) -> None:
    row = env.store.get_approval(plan_request(env))
    assert row is not None and row.expires_at == T0 + timedelta(minutes=15)


def test_plan_request_id_collisions_give_up(env: Env) -> None:
    from benchwarden.errors import StoreConflict

    stuck = plan_request(env)
    env.svc = ApprovalService(
        env.store,
        env.audit,
        env.clock,
        IdFactory(lambda n: bytes.fromhex(stuck[4:])),
        lambda: timedelta(minutes=15),
    )
    with pytest.raises(StoreConflict):
        plan_request(env, binding="d" * 64)
