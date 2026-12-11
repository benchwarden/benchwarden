"""Agent-facing service functions used by the MCP tools (MCP_INTERFACE §2.1 to §2.4, §2.6).

The MCP adapters stay thin (MCP-6): they parse arguments, resolve the principal and call one of
these functions, which return either an `ExecutionResult` (device commands, through the
executor) or a plain `data` dict (discovery, status, artifacts, audit). Every function renews
the caller's lease (MCP_INTERFACE §1.3); a lease that can't be audited fails closed.

Errors a caller can fix (bad path, unknown approval) are raised as `BenchWardenError`
subclasses with a code, one sentence and a hint; the MCP layer turns them into `isError`
results.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any, Literal

from benchwarden.config.bench import PsuDevice
from benchwarden.core.audit import RecordFilter, compact, tail
from benchwarden.core.executor import ExecutionResult
from benchwarden.core.policy.windows import window_active
from benchwarden.errors import ArtifactError, BenchWardenError, ReasonCode
from benchwarden.services.bench import BenchRuntime, ServiceError
from benchwarden.services.traces import DbcDecoder, asc_capture, summarize

MAX_TAIL = 200


class FailedClosed(BenchWardenError):
    """The caller's lease could not be audited; carries the fail-closed result."""

    def __init__(self, result: ExecutionResult) -> None:
        super().__init__(
            ReasonCode.AUDIT_UNAVAILABLE, result.error_message or "The audit is unavailable."
        )
        self.result = result


class AgentService:
    """The operations behind the MCP tools, for one runtime."""

    def __init__(self, runtime: BenchRuntime, *, kind: Literal["stdio", "http"] = "stdio") -> None:
        self._rt = runtime
        self._kind = kind
        dbc = {d: getattr(dev, "dbc", None) for d, dev in runtime.bench.devices.items()}
        self._decoder = DbcDecoder(runtime.bench_dir, dbc) if any(dbc.values()) else None

    def _touch(self, who: str) -> None:
        failed = self._rt.touch(who, self._kind)
        if failed is not None:
            raise FailedClosed(failed)

    # ------------------------------------------------------------------ discovery and status
    def describe(self, who: str) -> dict[str, Any]:
        """`bench_describe` data: the bench, its devices and the exact rules that apply."""
        self._touch(who)
        rt = self._rt
        principal = rt.principal(who)
        disabled = rt.executor.disabled_devices()
        devices = []
        for device_id, device in rt.bench.devices.items():
            entry: dict[str, Any] = {
                "id": device_id,
                "type": getattr(device.device_type, "value", None),
                "driver": device.driver,
                "disabled": device_id in disabled,
                "disabled_reason": disabled.get(device_id),
            }
            if isinstance(device, PsuDevice):
                profile = rt.profiles.get(device.profile)
                health = rt.executor.health(device_id)
                entry.update(
                    profile=device.profile,
                    profile_verified=bool(profile and profile.verified),
                    channels=list(device.channels),
                    identity_verified=health.verified if device.expect_identity else None,
                    native_protection={
                        "mode": device.native_protection.mode,
                        "verified": health.verified,
                        "ovp_v": {ch: health.details.get(f"{ch}.ovp") for ch in device.channels},
                        "ocp_a": {ch: health.details.get(f"{ch}.ocp") for ch in device.channels},
                    },
                )
            relays = getattr(device, "relays", None)
            if relays:
                entry["relays"] = {
                    r: {"label": spec.label, "safe": spec.safe} for r, spec in relays.items()
                }
            points = getattr(device, "points", None)
            if points:
                entry["points"] = {p: {"label": spec.label} for p, spec in points.items()}
            devices.append(entry)
        compiled = rt.compiled
        now = rt.clock.now_utc()
        return {
            "bench": {
                "name": rt.bench.name,
                "description": rt.bench.description,
                "dut": dict(rt.bench.dut),
            },
            "mode": rt.mode,
            "safety_state": rt.safety.state.value,
            "you": {"principal": principal.name, "role": principal.role},
            "devices": devices,
            "connections": [
                {"from": c.from_, "to": c.to, "note": c.note} for c in rt.bench.connections
            ],
            "effective_rules": {
                dev: rules.model_dump(mode="json", exclude_none=True, by_alias=True)
                for dev, rules in rt.policy.devices.items()
            },
            "interlocks": [
                {"id": i.id, "description": i.description} for i in rt.policy.interlocks
            ],
            "safe_state": {
                "steps": [
                    s.model_dump(mode="json", exclude_none=True, by_alias=True)
                    for s in rt.bench.safe_state.steps
                ]
            },
            "session": {"lease_ttl_s": rt.policy.session.lease_ttl.seconds},
            "runs": rt.policy.runs.model_dump(mode="json", exclude_none=True, by_alias=True),
            "time_windows": [
                {
                    "name": name,
                    "active_now": bool(compiled.tz and window_active(spans, compiled.tz, now)),
                }
                for name, spans in compiled.windows.items()
            ],
        }

    def status(self, who: str) -> dict[str, Any]:
        """`bench_status` data: safety state, latch, lock, state keys, your session."""
        self._touch(who)
        rt = self._rt
        state = rt.state.get()
        latched = rt.safety.state.value in ("LATCHED", "SAFE_STATE_FAILED")
        latch = rt.store.get_latch() if latched else None
        session = rt.sessions.get(who)
        remaining = rt.sessions.remaining(who)
        mine = [a for a in rt.approvals.list(status="pending") if a.requested_by == who]
        return {
            "safety_state": rt.safety.state.value,
            "latch": (
                {
                    "trigger": latch.trigger if latch else rt.safety.gate.trigger,
                    "at": latch.at.isoformat() if latch else None,
                    "reason": latch.reason if latch else rt.safety.gate.reason,
                }
                if latched
                else None
            ),
            "energized": state.energized_state(),
            "control_lock": {"holder": rt.lock.holder},
            "state": state.snapshot(),
            "active_runs": [],
            "your_session": (
                {"id": session.id, "lease_expires_in_s": round(remaining or 0.0, 3)}
                if session is not None
                else None
            ),
            "your_pending_approvals": [
                {
                    "approval_id": a.id,
                    "summary": dict(a.summary),
                    "expires_at": a.expires_at.isoformat(),
                }
                for a in mine
            ],
            "warnings": rt.warnings(),
        }

    def policy_check(
        self,
        who: str,
        op: str,
        device: str | None,
        params: Mapping[str, Any],
        channel: str | None = None,
    ) -> ExecutionResult:
        merged = dict(params)
        if channel is not None:
            merged["channel"] = channel
        return self._rt.policy_check(who, op, device, merged)

    # ------------------------------------------------------------------ PSU, relays, serial
    def psu_measure(self, who: str, device: str, channel: str) -> ExecutionResult:
        result = self._rt.call(who, "psu.measure", device, {"channel": channel}, kind=self._kind)
        if not result.ok:
            return result
        data = {
            "voltage": result.data.get("voltage"),
            "current": result.data.get("current"),
            "ts": self._rt.clock.now_utc().isoformat(),
        }
        return _with_data(result, data)

    def dmm_measure(self, who: str, device: str, point: str, quantity: str) -> ExecutionResult:
        """`dmm_measure`: one meter reading at a declared test point (a read; audited)."""
        params = {"point": point, "quantity": quantity}
        result = self._rt.call(who, "dmm.measure", device, params, kind=self._kind)
        if not result.ok:
            return result
        data = {k: result.data.get(k) for k in ("point", "quantity", "value", "unit")}
        return _with_data(result, data)

    def psu_set(
        self,
        who: str,
        device: str,
        channel: str,
        voltage: float,
        current_limit: float,
        approval_id: str | None = None,
    ) -> ExecutionResult:
        params = {"channel": channel, "voltage": voltage, "current_limit": current_limit}
        result = self._rt.call(
            who, "psu.set", device, params, approval_id=approval_id, kind=self._kind
        )
        if not result.ok:
            return result
        return _with_data(result, {"applied": {"voltage": voltage, "current_limit": current_limit}})

    def psu_output(
        self, who: str, device: str, channel: str, enabled: bool, approval_id: str | None = None
    ) -> ExecutionResult:
        params = {"channel": channel, "enabled": enabled}
        result = self._rt.call(
            who, "psu.output", device, params, approval_id=approval_id, kind=self._kind
        )
        return _with_data(result, {"output": enabled}) if result.ok else result

    def relay_set(
        self, who: str, device: str, relay: str, state: str, approval_id: str | None = None
    ) -> ExecutionResult:
        params = {"relay": relay, "state": state}
        result = self._rt.call(
            who, "relay.set", device, params, approval_id=approval_id, kind=self._kind
        )
        if not result.ok:
            return result
        return _with_data(result, {"state": result.data.get("read_back", state)})

    def can_send(
        self, who: str, bus: str, approval_id: str | None = None, **params: Any
    ) -> ExecutionResult:
        result = self._rt.call(
            who, "can.send", bus, params, approval_id=approval_id, kind=self._kind
        )
        if not result.ok:
            return result
        return _with_data(result, {"sent_at": self._rt.clock.now_utc().isoformat()})

    def serial_write(
        self,
        who: str,
        port: str,
        data: str,
        newline: bool = True,
        approval_id: str | None = None,
    ) -> ExecutionResult:
        params = {"data": data, "newline": newline}
        result = self._rt.call(
            who, "serial.write", port, params, approval_id=approval_id, kind=self._kind
        )
        if not result.ok:
            return result
        written = len((data + ("\n" if newline else "")).encode("utf-8"))
        return _with_data(result, {"bytes_written": written})

    def serial_read(
        self,
        who: str,
        port: str,
        *,
        duration_ms: int = 1000,
        max_bytes: int = 4096,
        pattern: str | None = None,
    ) -> ExecutionResult:
        params: dict[str, Any] = {"duration_ms": duration_ms, "max_bytes": max_bytes}
        if pattern is not None:
            params["pattern"] = pattern
        result = self._rt.call(who, "serial.read", port, params, kind=self._kind)
        if not result.ok:
            return result
        text = str(result.data.get("device_text", ""))
        data = {
            "device_text": text,
            "bytes": len(text.encode("utf-8")),
            "matched": result.data.get("matched"),
        }
        return _with_data(result, data)

    # ------------------------------------------------------------------ actions
    def action_run(
        self,
        who: str,
        name: str,
        params: Mapping[str, Any] | None = None,
        wait_s: float = 30.0,
        approval_id: str | None = None,
    ) -> ExecutionResult:
        result = self._rt.call(
            who,
            "action.run",
            "actions",
            {"name": name, "params": dict(params or {})},
            approval_id=approval_id,
            wait_s=wait_s,
            kind=self._kind,
        )
        if not result.data:
            return result
        return _with_data(result, {**result.data, "output_artifact": None})

    def action_status(self, who: str, action_id: str) -> dict[str, Any]:
        self._touch(who)
        try:
            data = self._rt.action_status(who, action_id)
        except BenchWardenError:
            raise
        except Exception as exc:  # the driver's own error for an unknown id
            raise ServiceError(
                ReasonCode.INVALID_PARAMS, f"There is no action {action_id}."
            ) from exc
        return {**data, "output_artifact": None}

    # ------------------------------------------------------------------ session and safety
    def session_heartbeat(self, who: str) -> dict[str, Any]:
        self._touch(who)
        return {"lease_expires_in_s": round(self._rt.sessions.remaining(who) or 0.0, 3)}

    def session_release(self, who: str, safe_state: bool = False) -> dict[str, Any]:
        return self._rt.session_release(who, safe_state=safe_state)

    def bench_safe_state(self, who: str, reason: str) -> dict[str, Any]:
        """The e-stop: any principal (ADR-0011). Not blocked by a failing lease audit."""
        result = self._rt.bench_safe_state(who, reason)
        return {
            "safety_state": result.get("safety_state"),
            "steps": [
                {k: v for k, v in s.items() if k in ("op", "device", "ok", "error")}
                for s in result.get("steps", [])
            ],
            "confirmed": result.get("confirmed"),
        }

    # ------------------------------------------------------------------ CAN
    def can_read(
        self,
        who: str,
        bus: str,
        *,
        duration_ms: int = 1000,
        max_frames: int = 50,
        ids: list[Any] | None = None,
        save_artifact: bool = False,
    ) -> ExecutionResult:
        """Read frames; with `save_artifact` the frames are also saved as an ASC capture."""
        params: dict[str, Any] = {"duration_ms": duration_ms, "max_frames": max_frames}
        if ids is not None:
            params["ids"] = ids
        if save_artifact:
            params["save_artifact"] = True
        result = self._rt.call(who, "can.read", bus, params, kind=self._kind)
        if result.ok and self._decoder is not None and result.data.get("frames"):
            decoded = self._decoder.decode(bus, list(result.data["frames"]))
            result = _with_data(result, {**result.data, "frames": decoded})
        if not (result.ok and save_artifact):
            return result
        stamp = self._rt.clock.now_utc().strftime("%Y%m%dT%H%M%S%fZ")
        row = self._rt.artifacts.write(
            f"captures/{who}/{bus}-{stamp}.asc", asc_capture(result.data.get("frames", []))
        )
        data = {
            **result.data,
            "artifact": {"path": row.path, "sha256": row.sha256, "size": row.size},
        }
        return _with_data(result, data)

    def can_periodic_start(
        self, who: str, bus: str, approval_id: str | None = None, **params: Any
    ) -> ExecutionResult:
        return self._rt.call(
            who, "can.periodic_start", bus, params, approval_id=approval_id, kind=self._kind
        )

    def can_periodic_stop(
        self, who: str, bus: str, task_id: str, approval_id: str | None = None
    ) -> ExecutionResult:
        return self._rt.call(
            who,
            "can.periodic_stop",
            bus,
            {"task_id": task_id},
            approval_id=approval_id,
            kind=self._kind,
        )

    # ------------------------------------------------------------------ artifacts and audit
    def artifact_list(
        self, who: str, run_id: str | None = None, cursor: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        self._touch(who)
        page = self._rt.artifacts.list(run_id=run_id, cursor=cursor, limit=limit)
        return {
            "items": [
                {
                    "path": r.path,
                    "size": r.size,
                    "sha256": r.sha256,
                    "media_type": r.media_type,
                    "created_at": r.created_at.isoformat(),
                }
                for r in page.items
            ],
            "next_cursor": page.next_cursor,
        }

    def artifact_read(
        self,
        who: str,
        path: str,
        offset: int = 0,
        length: int = 16384,
        mode: Literal["text", "hex"] = "text",
    ) -> dict[str, Any]:
        """A bounded chunk of an artifact under runs/ or captures/ (ADR-0015)."""
        self._touch(who)
        chunk = self._rt.artifacts.read(path, offset=offset, length=length)
        out: dict[str, Any] = {"eof": chunk.eof, "next_offset": chunk.next_offset}
        if mode == "hex":
            out["hex"] = chunk.data.hex()
        else:
            out["device_text"] = chunk.data.decode("utf-8", errors="replace")
        return out

    def can_trace_summary(self, who: str, path: str) -> dict[str, Any]:
        self._touch(who)
        real = self._rt.artifacts.resolve(path)
        if not real.is_file():
            raise ArtifactError(f"artifact {path!r} does not exist.")
        if real.suffix.lower() not in (".asc", ".blf"):  # the tool's contract (MCP_INTERFACE)
            raise ArtifactError(
                f"{real.name} is not a CAN trace (.asc or .blf).",
                hint="Pass a .asc or .blf trace artifact.",
            )
        try:
            return summarize(real)
        except ValueError as exc:
            raise ArtifactError(str(exc), hint="Pass a .asc or .blf trace artifact.") from None

    def audit_tail(
        self,
        who: str,
        n: int = 20,
        scope: Literal["mine", "all"] = "mine",
        kind: str | None = None,
        outcome: str | None = None,
    ) -> dict[str, Any]:
        """The last `n` (≤ 200) audit records in compact form (secrets are never recorded)."""
        self._touch(who)
        if not 1 <= n <= MAX_TAIL:
            raise ServiceError(ReasonCode.INVALID_PARAMS, f"n must be between 1 and {MAX_TAIL}.")
        self._rt.audit.flush()
        filt = RecordFilter(kind=kind, outcome=outcome, principal=who if scope == "mine" else None)
        records = []
        for rec in tail(self._rt.data_dir / "audit", n, filt):
            c = compact(rec)
            records.append(
                {
                    "seq": c["seq"],
                    "ts": c["ts"],
                    "kind": c["kind"],
                    "principal": c["principal"],
                    "op": c["op"],
                    "device": c["device"],
                    "outcome": c["outcome"],
                    "codes": [x for x in (c["codes"] or "").split(";") if x],
                }
            )
        return {"records": records}

    # ------------------------------------------------------------------ plans and runs (§2.5)
    def plan_validate(
        self,
        who: str,
        plan_yaml: str | None = None,
        plan_file: str | None = None,
        unattended: bool = True,
        deadline: str | None = None,
    ) -> dict[str, Any]:
        self._touch(who)
        return dict(
            self._rt.runs.validate(
                who,
                plan_yaml=plan_yaml,
                plan_file=plan_file,
                unattended=unattended,
                deadline=deadline,
            )
        )

    def run_start(
        self,
        who: str,
        plan_yaml: str | None = None,
        plan_file: str | None = None,
        unattended: bool = True,
        deadline: str | None = None,
    ) -> dict[str, Any]:
        self._touch(who)
        session = self._rt.sessions.get(who)
        return dict(
            self._rt.runs.start(
                who,
                plan_yaml=plan_yaml,
                plan_file=plan_file,
                unattended=unattended,
                deadline=deadline,
                session_id=session.id if session else None,
            )
        )

    def run_status(self, who: str, run_id: str) -> dict[str, Any]:
        self._touch(who)
        return dict(self._rt.runs.status(run_id))

    def run_list(
        self, who: str, status: str | None = None, limit: int = 20, cursor: str | None = None
    ) -> dict[str, Any]:
        self._touch(who)
        return dict(self._rt.runs.list_runs(status=status, limit=limit, cursor=cursor))

    def run_abort(self, who: str, run_id: str, reason: str) -> dict[str, Any]:
        """Operators may abort only runs they started (admins use the admin API)."""
        self._touch(who)
        return dict(self._rt.runs.abort(who, run_id, reason))

    def run_report(
        self, who: str, run_id: str, fmt: str = "summary", cursor: str | None = None
    ) -> dict[str, Any]:
        self._touch(who)
        return dict(self._rt.runs.report(run_id, fmt, cursor))

    def run_failures(
        self, who: str, run_id: str, group: bool = True, cursor: str | None = None
    ) -> dict[str, Any]:
        self._touch(who)
        return dict(self._rt.runs.failures(run_id, group=group, cursor=cursor))

    def run_compare(
        self, who: str, run_id: str, baseline_run_id: str | None = None
    ) -> dict[str, Any]:
        self._touch(who)
        return dict(self._rt.runs.compare(run_id, baseline_run_id))

    def run_report_text(self, run_id: str) -> str:
        """`benchwarden://runs/{run_id}/report` (Markdown)."""
        from benchwarden.core.reports.render import render_markdown

        return render_markdown(self._rt.runs.report_data(run_id))

    def run_artifact(self, run_id: str, path: str, max_bytes: int) -> bytes:
        """`benchwarden://runs/{run_id}/artifacts/{path}`, size-capped, confined (ADR-0015)."""
        rel = f"runs/{run_id}/artifacts/{path}"
        info = self._rt.artifacts.info(rel)
        if info is None:
            raise ArtifactError(f"artifact {rel!r} does not exist.")
        if info.size > max_bytes:
            raise ArtifactError(
                f"artifact {rel!r} is {info.size} bytes; resources are capped at {max_bytes}.",
                hint="Use artifact_read with offset and length.",
            )
        out = b""
        offset = 0
        while True:
            chunk = self._rt.artifacts.read(rel, offset=offset, length=32 * 1024)
            out += chunk.data
            if chunk.next_offset is None:
                return out
            offset = chunk.next_offset

    # ------------------------------------------------------------------ approvals
    def approval_status(self, who: str, approval_id: str) -> dict[str, Any]:
        self._touch(who)
        return self._rt.approval_status(who, approval_id)

    def approval_expiry(self, approval_id: str) -> datetime | None:
        """When an approval expires (for the APPROVAL REQUIRED text line)."""
        row = self._rt.approvals.get(approval_id)
        return row.expires_at if row is not None else None


def _with_data(result: ExecutionResult, data: Mapping[str, Any]) -> ExecutionResult:
    return replace(result, data=data)


__all__ = ["AgentService", "ExecutionResult", "FailedClosed"]
