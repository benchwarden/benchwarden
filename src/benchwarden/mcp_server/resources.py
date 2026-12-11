"""MCP resources (MCP_INTERFACE §4).

- `benchwarden://bench` and `benchwarden://policy/effective` (JSON). The effective policy never
  contains tokens or principal secrets: only rules, interlocks, time windows and the mode.
- `benchwarden://runs/{run_id}/report`: the run's Markdown report.
- `benchwarden://runs/{run_id}/artifacts/{path}`: an artifact of the run, size-capped (1 MiB)
  and confined like `artifact_read`. `path` is relative to `runs/<run_id>/artifacts/` and
  URL-encoded (`/` as `%2F`), e.g. `startup_voltage_9.0_3%2Fattempt-1%2Fcan0.asc`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import unquote

from mcp.server import MCPServer

from benchwarden.services.agent import AgentService


def register(server: MCPServer, agent: AgentService, principal: Callable[[], str | None]) -> None:
    def _describe() -> dict[str, object]:
        who = principal()
        if who is None:
            raise PermissionError("The request is not authenticated.")
        return agent.describe(who)

    @server.resource(
        "benchwarden://bench",
        name="bench",
        description="The bench_describe data of this bench (JSON).",
        mime_type="application/json",
    )
    def bench() -> str:
        return json.dumps(_describe(), indent=2, default=str)

    @server.resource(
        "benchwarden://policy/effective",
        name="policy",
        description="The effective rules, interlocks and time windows of this bench (JSON).",
        mime_type="application/json",
    )
    def policy() -> str:
        data = _describe()
        effective = {
            "mode": data["mode"],
            "effective_rules": data["effective_rules"],
            "interlocks": data["interlocks"],
            "time_windows": data["time_windows"],
            "session": data["session"],
            "runs": data["runs"],
        }
        return json.dumps(effective, indent=2, default=str)

    @server.resource(
        "benchwarden://runs/{run_id}/report",
        name="run_report",
        description="The Markdown report of a run.",
        mime_type="text/markdown",
    )
    def run_report(run_id: str) -> str:
        if principal() is None:
            raise PermissionError("The request is not authenticated.")
        return agent.run_report_text(run_id)

    @server.resource(
        "benchwarden://runs/{run_id}/artifacts/{path}",
        name="run_artifact",
        description="An artifact of a run (path URL-encoded, relative to its artifacts/).",
        mime_type="application/octet-stream",
    )
    def run_artifact(run_id: str, path: str) -> bytes | str:
        if principal() is None:
            raise PermissionError("The request is not authenticated.")
        data = agent.run_artifact(run_id, unquote(path), MAX_RESOURCE_BYTES)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data


MAX_RESOURCE_BYTES = 1024 * 1024
