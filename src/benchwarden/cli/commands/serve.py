"""`benchwarden serve`: run the MCP server (stdio or HTTP) with the admin API (MCP-1, MCP-8).

Logs are JSON on stderr; on stdio nothing but MCP JSON-RPC is written to stdout (NFR-OBS-1).
The startup banner (with the disclaimer, CLI-6) goes to stderr as well.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import typer

from benchwarden.cli.output import ExitCode, data_dir, echo, finish, safe


def serve(
    ctx: typer.Context,
    transport: Annotated[
        Literal["stdio", "http"], typer.Option("--transport", help="stdio or http.")
    ] = "stdio",
    bench: Annotated[Path, typer.Option("--bench", help="Bench file.")] = Path("bench.yaml"),
    policy: Annotated[Path, typer.Option("--policy", help="Policy file.")] = Path("policy.yaml"),
    host: Annotated[str, typer.Option("--host", help="HTTP bind address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="HTTP port (stdio: admin API).")] = 7341,
    principal: Annotated[
        str, typer.Option("--principal", help="The stdio principal (from policy.yaml).")
    ] = "stdio-agent",
    tls_cert: Annotated[Path | None, typer.Option("--tls-cert", help="TLS certificate.")] = None,
    tls_key: Annotated[Path | None, typer.Option("--tls-key", help="TLS private key.")] = None,
    insecure_lan: Annotated[
        bool,
        typer.Option("--insecure-lan", help="Allow plain HTTP on a non-loopback address."),
    ] = False,
    log_level: Annotated[
        str, typer.Option("--log-level", help="debug, info, warning or error.")
    ] = "info",
    sim_variant: Annotated[
        str | None,
        typer.Option(
            "--sim-variant",
            hidden=True,  # for `benchwarden board run`; docs/POLICY_SPEC.md §3.2.1
            help="Start every simulated SN-B board as this revision (rev-b or rev-c) instead of "
            "the bench file's. The bench file is not changed.",
        ),
    ] = None,
) -> None:
    """Serve the bench to AI agents over MCP (stdio or Streamable HTTP)."""
    from benchwarden.serve import configure_logging, serve_http, serve_stdio
    from benchwarden.services.bench import BenchRuntime, StartupError

    configure_logging(log_level)
    try:
        runtime = BenchRuntime.start(bench, policy, data_dir(ctx), sim_variant=sim_variant)
    except StartupError as exc:
        echo(
            f"Error: {safe(exc.message)}" + (f" Hint: {safe(exc.hint)}" if exc.hint else ""),
            err=True,
        )
        finish(ExitCode.VALIDATION_FAILED if "invalid" in exc.message else ExitCode.ERROR)
    if sim_variant is not None and not runtime.sim_variant_devices:
        echo(
            f"Warning: --sim-variant {safe(sim_variant)} set no board: the bench has no "
            "simulated SN-B board (sim.sensor_node).",
            err=True,
        )
    try:
        if transport == "stdio":
            serve_stdio(runtime, principal, admin_port=port)
        else:
            serve_http(
                runtime,
                host=host,
                port=port,
                tls_cert=tls_cert,
                tls_key=tls_key,
                insecure_lan=insecure_lan,
            )
    except StartupError as exc:
        runtime.shutdown("startup failed")
        echo(
            f"Error: {safe(exc.message)}" + (f" Hint: {safe(exc.hint)}" if exc.hint else ""),
            err=True,
        )
        finish(ExitCode.ERROR)
    except Exception:
        runtime.shutdown("crashed")
        raise
    finish(ExitCode.OK)
