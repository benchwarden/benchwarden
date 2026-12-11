"""The MCPServer application (MCP-1): tools, resources and prompts over the service layer.

`build_server(runtime, principal_of=...)` registers the 32 tools of MCP_INTERFACE §2, the
resources of §4 and the prompts of §5.

The principal of a call comes from `principal_of(ctx)`: on stdio it is the fixed
`serve --principal`; on HTTP it is what the bearer middleware put into the request state.
Transport wiring (stdio, Streamable HTTP with the admin API, TLS, the LAN guard) lives in
`benchwarden.serve`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from benchwarden import __version__
from benchwarden.errors import ReasonCode
from benchwarden.mcp_server import prompts, resources
from benchwarden.mcp_server.auth import CURRENT_PRINCIPAL
from benchwarden.mcp_server.tools import actuation, artifacts, discovery, reads, runs, session
from benchwarden.mcp_server.tools.common import Adapter, NoPrincipal
from benchwarden.services.agent import AgentService
from benchwarden.services.bench import BenchRuntime

INSTRUCTIONS = (
    "BenchWarden runs a physical test bench for you inside enforced limits. Call bench_describe "
    "first. Every command is checked against the bench policy; denials come back as tool "
    "results with the reason and rule, values are never clamped, and some commands need a "
    "human approval. Use bench_safe_state if anything looks wrong."
)


def stdio_principal(name: str) -> Callable[[Context], str]:
    """The fixed principal of a stdio server."""
    return lambda ctx: name


def http_principal(ctx: Context) -> str:
    """The principal the bearer middleware authenticated for this request."""
    request = ctx.request_context.request
    principal = getattr(getattr(request, "state", None), "principal", None)
    if principal is None:
        principal = CURRENT_PRINCIPAL.get()
    if not isinstance(principal, str):
        raise NoPrincipal(ReasonCode.ROLE_FORBIDS, "The request is not authenticated.")
    return principal


def build_server(
    runtime: BenchRuntime,
    *,
    principal_of: Callable[[Context], str],
    kind: Literal["stdio", "http"],
    default_principal: str | None = None,
) -> MCPServer:
    """An MCPServer with every Phase 6 tool, resource and prompt, bound to `runtime`."""
    server = MCPServer(name="benchwarden", instructions=INSTRUCTIONS, version=__version__)
    agent = AgentService(runtime, kind=kind)
    adapter = Adapter(runtime, agent, principal_of)
    for module in (discovery, reads, actuation, session, runs, artifacts):
        module.register(server, adapter)
    resources.register(server, agent, lambda: CURRENT_PRINCIPAL.get() or default_principal)
    prompts.register(server)
    return server
