"""Plan and run tools (MCP_INTERFACE §2.5): plan_validate, run_start, run_status, run_list,
run_abort, run_report, run_failures, run_compare."""

from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import Field

from benchwarden.mcp_server.envelope import DataBase, envelope_model
from benchwarden.mcp_server.tools.bounds import CursorStr, DurationStr, IdStr, PathStr
from benchwarden.mcp_server.tools.common import ACT, READ, Adapter

PlanYaml = Annotated[
    str | None, Field(max_length=262144, description="The plan as YAML text (≤ 256 KiB).")
]
PlanFile = Annotated[
    PathStr | None,
    Field(description="A plan file under the bench project's plans/, e.g. plans/smoke.yaml."),
]
Unattended = Annotated[bool, Field(strict=True, description="Run without a human present.")]
Deadline = Annotated[
    DurationStr | None,
    Field(description="Wall-clock budget, e.g. '2h' (≤ the plan's and policy's)."),
]
RunId = Annotated[IdStr, Field(description="A run id, e.g. run_1a2b3c4d.")]
Cursor = Annotated[CursorStr | None, Field(description="next_cursor of a previous page.")]


class ValidateData(DataBase):
    valid: bool | None = None
    plan_hash: str | None = None
    errors: list[dict[str, Any]] | None = None
    warnings: list[Any] | None = None
    expanded: dict[str, Any] | None = None
    estimated_duration_s: float | None = None
    approvals_needed: list[dict[str, Any]] | None = None
    denied_steps: list[dict[str, Any]] | None = None


class StartData(DataBase):
    run_id: str | None = None
    status: str | None = None
    approval_id: str | None = None
    plan_hash: str | None = None


class StatusData(DataBase):
    status: str | None = None
    progress: dict[str, Any] | None = None
    counts: dict[str, Any] | None = None
    safety: dict[str, Any] | None = None
    deadline_at: str | None = None


class ListData(DataBase):
    runs: list[dict[str, Any]] | None = None


class AbortData(DataBase):
    status: str | None = None


class ReportData(DataBase):
    counts: dict[str, Any] | None = None
    duration_s: float | None = None
    failure_groups: list[dict[str, Any]] | None = None
    safety: dict[str, Any] | None = None
    artifact_count: int | None = None
    report_paths: list[str] | None = None
    text: str | None = None


class FailuresData(DataBase):
    groups: list[dict[str, Any]] | None = None
    failures: list[dict[str, Any]] | None = None


class CompareData(DataBase):
    baseline_run_id: str | None = None
    dut_diff: dict[str, Any] | None = None
    new_failures: list[str] | None = None
    fixed: list[str] | None = None
    still_failing: list[str] | None = None
    new_flaky: list[str] | None = None


VALIDATE = (
    "Check a test plan without running it: schema, expansion (matrix x repeat), and a preflight "
    "of every step against the bench policy from the safe state. Returns whether it is valid, "
    "the plan hash, the expanded size, an estimated duration, the steps that need a human plan "
    "approval and any step that would be denied. Pass exactly one of plan_yaml or plan_file."
)
START = (
    "Start a validated plan. The runtime executes it deterministically; you may disconnect. "
    "Runs needing approval wait for a human and then start automatically. The run waits for "
    "the control lock, then runs setup, cases and teardown and puts the bench into its safe "
    "state. Every step is still checked against the policy when it runs; a denied step fails "
    "its case and is never retried by asking a human."
)
STATUS = (
    "Show a run's status and progress (case, step, elapsed time and an estimate of the time "
    "left), its case counts and safety counters (denials, safe-states) and its deadline."
)
LIST = "List recent runs, newest first, optionally only one status; pass next_cursor for more."
ABORT = (
    "Abort a run you started. The current step is interrupted, the teardown runs (bounded) and "
    "the bench is put into its safe state."
)
REPORT = (
    "Get a run's report: a summary (counts, duration, the top failure groups, safety statistics, "
    "artifact count, report paths), or the Markdown or JSON report text a page at a time."
)
FAILURES = (
    "List a run's failures, grouped by failure signature (count, classification, cases, the "
    "first failing step with expected and observed values, artifacts) or one by one."
)
COMPARE = (
    "Compare a run with a baseline run (default: the previous completed run of the same plan): "
    "new failures, fixed, still failing, newly flaky cases and DUT metadata differences."
)


def register(server: MCPServer, a: Adapter) -> None:
    async def plan_validate(
        ctx: Context,
        plan_yaml: PlanYaml = None,
        plan_file: PlanFile = None,
        unattended: Unattended = True,
        deadline: Deadline = None,
    ) -> Annotated[CallToolResult, envelope_model("plan_validate", ValidateData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.plan_validate(who, plan_yaml, plan_file, unattended, deadline),
            lambda d: (
                f"plan {'valid' if d['valid'] else 'invalid'}: {d['expanded']['cases']} cases, "
                f"{d['expanded']['steps']} steps"
            ),
        )

    async def run_start(
        ctx: Context,
        plan_yaml: PlanYaml = None,
        plan_file: PlanFile = None,
        unattended: Unattended = True,
        deadline: Deadline = None,
    ) -> Annotated[CallToolResult, envelope_model("run_start", StartData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.run_start(who, plan_yaml, plan_file, unattended, deadline),
            lambda d: (
                f"run {d.get('run_id')} {d.get('status')}"
                + (f", approval {d['approval_id']}" if d.get("approval_id") else "")
            ),
        )

    async def run_status(
        run_id: RunId, ctx: Context
    ) -> Annotated[CallToolResult, envelope_model("run_status", StatusData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.run_status(who, run_id),
            lambda d: f"run {run_id} {d['status']}",
        )

    async def run_list(
        ctx: Context,
        status: Annotated[IdStr | None, Field(description="Only runs in this status.")] = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 20,
        cursor: Cursor = None,
    ) -> Annotated[CallToolResult, envelope_model("run_list", ListData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.run_list(who, status, limit, cursor),
            lambda d: f"{len(d['runs'])} runs",
            cursor_key="next_cursor",
        )

    async def run_abort(
        run_id: RunId,
        reason: Annotated[str, Field(max_length=500, description="Why you abort it.")],
        ctx: Context,
    ) -> Annotated[CallToolResult, envelope_model("run_abort", AbortData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.run_abort(who, run_id, reason),
            lambda d: f"run {run_id} {d['status']}",
        )

    async def run_report(
        run_id: RunId,
        ctx: Context,
        format: Literal["summary", "markdown", "json"] = "summary",
        cursor: Cursor = None,
    ) -> Annotated[CallToolResult, envelope_model("run_report", ReportData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.run_report(who, run_id, format, cursor),
            lambda d: f"report of {run_id} ({format})",
            cursor_key="next_cursor",
        )

    async def run_failures(
        run_id: RunId,
        ctx: Context,
        group: Annotated[bool, Field(strict=True)] = True,
        cursor: Cursor = None,
    ) -> Annotated[CallToolResult, envelope_model("run_failures", FailuresData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.run_failures(who, run_id, group, cursor),
            lambda d: f"failures of {run_id}",
            cursor_key="next_cursor",
        )

    async def run_compare(
        run_id: RunId,
        ctx: Context,
        baseline_run_id: Annotated[
            IdStr | None, Field(description="The run to compare with.")
        ] = None,
    ) -> Annotated[CallToolResult, envelope_model("run_compare", CompareData)]:
        return await a.data(
            ctx,
            lambda who: a.agent.run_compare(who, run_id, baseline_run_id),
            lambda d: (
                f"{run_id} vs {d['baseline_run_id']}: {len(d['new_failures'])} new failures, "
                f"{len(d['fixed'])} fixed"
            ),
        )

    tools: list[tuple[Any, str, Any]] = [
        (plan_validate, VALIDATE, READ),
        (run_start, START, ACT),
        (run_status, STATUS, READ),
        (run_list, LIST, READ),
        (run_abort, ABORT, ACT),
        (run_report, REPORT, READ),
        (run_failures, FAILURES, READ),
        (run_compare, COMPARE, READ),
    ]
    for fn, description, annotations in tools:
        server.add_tool(
            fn, description=description, annotations=annotations, structured_output=True
        )
