"""Smoke tests: the package imports, the version is right and the CLI answers --version."""

from __future__ import annotations

import importlib
import pkgutil
import re

from typer.testing import CliRunner

import benchwarden
from benchwarden.cli.main import app

EXPECTED_VERSION = "0.1.0rc2"

# The package layout of ARCHITECTURE §4. Keeping this list explicit makes a missing or
# renamed module a test failure (the import-linter contracts depend on these names).
EXPECTED_MODULES = [
    "benchwarden.clock",
    "benchwarden.ids",
    "benchwarden.errors",
    "benchwarden.patterns",
    "benchwarden.api_version",
    "benchwarden.private_fs",
    "benchwarden.disclaimer",
    "benchwarden.config",
    "benchwarden.config.bench",
    "benchwarden.config.policy",
    "benchwarden.config.plan",
    "benchwarden.config.profile",
    "benchwarden.config.loader",
    "benchwarden.config.crossval",
    "benchwarden.config.schema",
    "benchwarden.config.types",
    "benchwarden.config.canonical",
    "benchwarden.config.ops",
    "benchwarden.config.issues",
    "benchwarden.core",
    "benchwarden.core.commands",
    "benchwarden.core.state",
    "benchwarden.core.policy",
    "benchwarden.core.policy.engine",
    "benchwarden.core.policy.decision",
    "benchwarden.core.policy.limits",
    "benchwarden.core.policy.ratelimit",
    "benchwarden.core.policy.interlocks",
    "benchwarden.core.policy.windows",
    "benchwarden.core.policy.modes",
    "benchwarden.core.policy.context",
    "benchwarden.core.policy.compiled",
    "benchwarden.core.policy.rules",
    "benchwarden.core.audit",
    "benchwarden.core.approvals",
    "benchwarden.core.sessions",
    "benchwarden.core.safety",
    "benchwarden.core.executor",
    "benchwarden.core.monitor",
    "benchwarden.core.artifacts",
    "benchwarden.core.store",
    "benchwarden.core.runs",
    "benchwarden.core.runs.model",
    "benchwarden.core.runs.expand",
    "benchwarden.core.runs.preflight",
    "benchwarden.core.runs.runner",
    "benchwarden.core.runs.classify",
    "benchwarden.core.runs.compare",
    "benchwarden.core.reports",
    "benchwarden.analysis",
    "benchwarden.analysis.errors",
    "benchwarden.analysis.model",
    "benchwarden.analysis.load",
    "benchwarden.analysis.dbc",
    "benchwarden.analysis.summary",
    "benchwarden.analysis.triage",
    "benchwarden.analysis.asc",
    "benchwarden.analysis.blf",
    "benchwarden.analysis.collect",
    "benchwarden.analysis.limits",
    "benchwarden.analysis.timing",
    "benchwarden.analysis.testlog",
    "benchwarden.analysis.signals",
    "benchwarden.analysis.sample",
    "benchwarden.analysis.report",
    "benchwarden.analysis.events",
    "benchwarden.analysis.sigchecks",
    "benchwarden.analysis.failure",
    "benchwarden.analysis.ask",
    "benchwarden.engine",
    "benchwarden.engine.canonical",
    "benchwarden.engine.decode",
    "benchwarden.engine.j1939",
    "benchwarden.engine.mf4",
    "benchwarden.engine.model",
    "benchwarden.engine.readers",
    "benchwarden.engine.timeline",
    "benchwarden.engine.writers",
    "benchwarden.engine.checks",
    "benchwarden.engine.checks.config",
    "benchwarden.engine.checks.cycle_time",
    "benchwarden.engine.checks.error_frames",
    "benchwarden.engine.checks.signal_range",
    "benchwarden.engine.diff",
    "benchwarden.engine.diff.align",
    "benchwarden.engine.diff.compare",
    "benchwarden.engine.diff.divergence",
    "benchwarden.engine.diff.evidence",
    "benchwarden.engine.diff.model",
    "benchwarden.engine.diff.plots",
    "benchwarden.engine.report",
    "benchwarden.core.reports.render",
    "benchwarden.core.reports.badges",
    "benchwarden.core.reports.stats",
    "benchwarden.drivers",
    "benchwarden.drivers.base",
    "benchwarden.drivers.checks",
    "benchwarden.drivers.worker",
    "benchwarden.drivers.registry",
    "benchwarden.drivers.sim",
    "benchwarden.drivers.sim.world",
    "benchwarden.drivers.sim.psu",
    "benchwarden.drivers.sim.relay",
    "benchwarden.drivers.sim.can",
    "benchwarden.drivers.sim.ecu",
    "benchwarden.drivers.sim.serial",
    "benchwarden.drivers.sim.flasher",
    "benchwarden.drivers.sim.dmm",
    "benchwarden.drivers.sim.emulator",
    "benchwarden.drivers.sim.sensor_node",
    "benchwarden.drivers.scpi_psu",
    "benchwarden.drivers.can_bus",
    "benchwarden.drivers.serial_port",
    "benchwarden.drivers.modbus_relay",
    "benchwarden.drivers.actions",
    "benchwarden.profiles",
    "benchwarden.templates",
    "benchwarden.services",
    "benchwarden.services.bench",
    "benchwarden.services.boards",
    "benchwarden.services.runs",
    "benchwarden.services.admin",
    "benchwarden.services.console",
    "benchwarden.services.agent",
    "benchwarden.services.tokens",
    "benchwarden.services.notify",
    "benchwarden.services.traces",
    "benchwarden.services.sdnotify",
    "benchwarden.demo.scenario",
    "benchwarden.cli.commands.demo",
    "benchwarden.board",
    "benchwarden.board.analyse",
    "benchwarden.board.bench",
    "benchwarden.board.console",
    "benchwarden.board.documents",
    "benchwarden.board.evidence",
    "benchwarden.board.fake",
    "benchwarden.board.findings",
    "benchwarden.board.guards",
    "benchwarden.board.jobs",
    "benchwarden.board.llm",
    "benchwarden.board.models",
    "benchwarden.board.netlist",
    "benchwarden.board.pipeline",
    "benchwarden.board.planyaml",
    "benchwarden.board.prompts",
    "benchwarden.board.report",
    "benchwarden.board.revisions",
    "benchwarden.board.run",
    "benchwarden.board.server",
    "benchwarden.board.signoff",
    "benchwarden.board.wiring",
    "benchwarden.cli.commands.board",
    "benchwarden.cli.commands.diff",
    "benchwarden.serve",
    "benchwarden.http_guards",
    "benchwarden.mcp_server",
    "benchwarden.mcp_server.server",
    "benchwarden.mcp_server.envelope",
    "benchwarden.mcp_server.tools",
    "benchwarden.mcp_server.tools.common",
    "benchwarden.mcp_server.tools.bounds",
    "benchwarden.mcp_server.tools.discovery",
    "benchwarden.mcp_server.tools.reads",
    "benchwarden.mcp_server.tools.actuation",
    "benchwarden.mcp_server.tools.session",
    "benchwarden.mcp_server.tools.artifacts",
    "benchwarden.mcp_server.tools.runs",
    "benchwarden.mcp_server.resources",
    "benchwarden.mcp_server.prompts",
    "benchwarden.mcp_server.auth",
    "benchwarden.admin",
    "benchwarden.admin.api",
    "benchwarden.admin.assets",
    "benchwarden.admin.client",
    "benchwarden.cli",
    "benchwarden.cli.main",
    "benchwarden.cli.commands",
    "benchwarden.cli.commands.schema",
    "benchwarden.cli.commands.validate",
    "benchwarden.cli.commands.init",
    "benchwarden.cli.commands.policy",
    "benchwarden.cli.commands.audit",
    "benchwarden.cli.commands.doctor",
    "benchwarden.cli.commands.serve",
    "benchwarden.cli.commands.admin",
    "benchwarden.cli.commands.runs",
    "benchwarden.cli.output",
    "benchwarden.__main__",
    "benchwarden.demo",
]


def test_version() -> None:
    assert benchwarden.__version__ == EXPECTED_VERSION


def test_cli_version() -> None:
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == EXPECTED_VERSION


def test_cli_without_args_shows_help() -> None:
    result = CliRunner().invoke(app, [])
    # Typer's rich help forces colour when GITHUB_ACTIONS is set, so strip the ANSI codes.
    assert "--version" in re.sub(r"\x1b\[[0-9;]*m", "", result.output)


def test_skeleton_modules_import() -> None:
    for name in EXPECTED_MODULES:
        module = importlib.import_module(name)
        assert module.__doc__, f"{name} has no module docstring"


def test_no_unexpected_modules() -> None:
    """Every module in the package is listed above, so the layout stays deliberate."""
    found = {
        info.name for info in pkgutil.walk_packages(benchwarden.__path__, prefix="benchwarden.")
    }
    assert found == set(EXPECTED_MODULES)
