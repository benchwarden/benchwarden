# Architecture decision records

| ADR | Title |
|---|---|
| [0001](0001-python.md) | Implement BenchWarden in Python |
| [0002](0002-one-process-per-bench.md) | One server process per bench; admin API always on localhost |
| [0003](0003-sessions-keyed-by-principal.md) | Own sessions and leases keyed by principal, not MCP transport sessions |
| [0004](0004-deny-never-clamp.md) | Deny, never clamp |
| [0005](0005-deterministic-plan-execution.md) | Plans are executed deterministically by the runtime; the LLM authors and triages |
| [0006](0006-jsonl-audit-and-sqlite.md) | JSONL hash chain for audit + SQLite for operational state |
| [0007](0007-declared-actions-no-shell.md) | Declared actions only, never a shell |
| [0008](0008-software-only-native-protection.md) | Software-only; hardware-backed limits via instrument-native OVP/OCP |
| [0009](0009-watchdog-thread.md) | Lease watchdog in a dedicated OS thread |
| [0010](0010-rule-id-format.md) | Canonical `rule_id` format |
| [0011](0011-estop-for-every-principal.md) | `bench_safe_state` (e-stop) is allowed for every authenticated principal |
| [0012](0012-persistent-latch.md) | The latch persists across server restarts |
| [0013](0013-config-strictness-and-defaults.md) | Configuration strictness, defaults and format gaps |
| [0014](0014-policy-engine-semantics.md) | Policy engine semantics |
| [0015](0015-audit-store-artifacts.md) | Audit records, writer failure modes, the state store and artifact roots |
| [0016](0016-drivers-workers-simulator.md) | Device workers, tickets, the simulator model, actions and doctor |
| [0017](0017-executor-safety-sessions-approvals.md) | Executor, safety runtime, sessions and approvals |
| [0018](0018-mcp-transports-auth-admin.md) | MCP server, transports, authentication, tokens and the admin API |
| [0019](0019-overnight-runs.md) | Overnight runs, captures, plan approvals and reports |
| [0020](0020-pure-analysis-package.md) | A pure `benchwarden.analysis` package for CAN traces and DBCs |
| [0021](0021-release-candidate.md) | Shipping 0.1.0rc1: demo, docs, systemd, soak, mutation testing, SBOM |
| [0022](0022-phase8-audit-hardening.md) | Hardening after the Phase 8 audit |
| [0023](0023-design-system.md) | Design system adoption |
| [0024](0024-pre-tools-audit.md) | Fixes from the pre-tools audit |
| [0025](0025-multimeter-and-sensor-node-example.md) | Multimeter (`dmm`) and the simulated sensor-node example |
| [0026](0026-one-design-master.md) | One master for the design system across every surface |
| [0027](0027-board-validator-in-core.md) | The board validator ships inside the core package (`benchwarden board`) |
| [0028](0028-results-commit-in-device-order.md) | Command results commit in device order, not in thread order |
| [0029](0029-emulated-firmware.md) | Real firmware in an emulator is the digital half of a simulated board |
| [0030](0030-board-document-readers.md) | The board validator reads PDF datasheets and KiCad netlists, bounded |
| [0031](0031-boards-in-the-console.md) | The board validator runs from the console |
| [0032](0032-release-track-first.md) | Release track first; the MCP-server phases are paused |
| [0033](0033-release-track-resolutions.md) | Release track: how the run file meets the existing ADRs |
| [0034](0034-converter-runs-the-engine-in-the-browser.md) | The free trace converter runs the engine in the browser |
| [0035](0035-one-domain-for-site-and-tools.md) | One domain for the landing page and the free tools |
| [0036](0036-validation-engineer-first-device-models-gated.md) | Focus back on the AI validation engineer; device models as a gated second workflow |
| [0037](0037-cloud-control-plane-local-enforcement.md) | Cloud control plane, local enforcement: the web can only ask, the bench decides |
| [0038](0038-console-v2.md) | Bench console v2 on the bench API v1: revisions, findings, decisions and a two-person sign-off |
| [0039](0039-protection-level-and-switch.md) | A protection level is not protection: verify that OVP/OCP is switched on |
