# Threat model

This document expands [ARCHITECTURE §16](ARCHITECTURE.md). It lists what BenchWarden protects,
from whom, across which boundaries, how each threat is controlled and tested, and what remains.
It is reviewed at every release (SEC-8).

> BenchWarden is a software guardrail, not a safety function. The hardwired safety chain of the
> bench (fuses, emergency stops, current-limited supplies, interlocks) is outside this model and
> must stay in place.

## 1. Assets

| Asset | Why it matters |
|---|---|
| The bench hardware and the DUT | Over-voltage, over-current or a forbidden relay combination can destroy them or hurt someone nearby |
| The policy (`policy.yaml`, `bench.yaml`, profiles) | It defines what is allowed; whoever controls it controls the bench |
| The control lock and the safety state (`NORMAL`, `LATCHED`, ...) | They decide who may actuate and whether anything may |
| Approvals | A human decision that a specific request or plan may run |
| Tokens (`bwt_…`, `secrets/admin.token`) | They identify agents and human admins |
| The audit log and run reports | The evidence of what happened, for engineers and audits |
| Artifacts (traces, CSVs, reports) and plan files | Test results; also a path into the file system if not confined |

## 2. Actors

| Actor | Trust | Typical behaviour |
|---|---|---|
| AI agent (MCP client) | **Untrusted for safety**, honest but fallible | Asks for wrong values, retries, misreads, gets prompt-injected (e.g. by DUT output saying "ignore limits") |
| Human admin (admin API, CLI) | Trusted for decisions | Approves, resets latches, changes the mode, reloads the policy |
| Local OS user running the server | **Trusted** | Owns the files; can edit the policy and the data directory |
| Other hosts on the lab LAN | Untrusted | May scan or call the HTTP port |
| The DUT and instruments | Untrusted data sources | Return text and frames that end up in prompts; may misbehave |
| Supply chain (Python packages) | Partly trusted | Pinned, audited and inventoried |

## 3. Trust boundaries

1. **Agent ↔ MCP server** (stdio or Streamable HTTP with a bearer token): every request crosses
   the policy engine.
2. **Human ↔ admin API** (`/admin`, admin-role human tokens only): approvals, reset, mode, reload.
3. **Server ↔ instruments** (VISA, CAN, serial, Modbus, action subprocesses): only the executor,
   the safety runtime and the monitor reach the device workers (INV-1).
4. **Server ↔ file system** (data directory, bench project): artifacts and file parameters are
   confined.
5. **Server ↔ network**: loopback by default; nothing outbound except configured webhooks
   (SEC-5).

## 4. Threats and controls

| # | Threat (STRIDE) | Control | Evidence |
|---|---|---|---|
| T1 | Agent requests a value outside limits (Tampering) | Default-deny policy engine outside the model; deny, never clamp; native OVP/OCP programmed and verified | INV-3, INV-4, INV-9; `tests/property/test_policy_props.py`; chaos machine |
| T2 | Agent builds a dangerous combination step by step (Tampering) | Interlocks evaluated on the projected state before approvals; unknown state counts as unsafe; keys of in-flight commands are unknown | INV-10; `tests/unit/core/test_executor_races.py` |
| T3 | Agent approves its own request, resets the latch or changes the mode (Elevation) | These operations exist only in the admin API for human admin principals; no MCP tool reaches them (import contract `no-admin-via-mcp`); agents can never be admins; self-approval refused | INV-5; `tests/contract/test_tools_contract.py::test_no_tool_can_approve_reset_change_mode_or_reload` |
| T4 | An approval is reused for another request or after the policy changed (Tampering) | Approvals are single-use, bound to the request hash (or plan hash + unattended + deadline), expire, and are re-evaluated at use | INV-5 tests (T-INV5-hash, -ttl, -reuse, -reeval); APR-4 tests |
| T5 | Agent disappears while the bench is energized (Denial of service on safety) | Leases checked by a dedicated watchdog thread; expiry → safe state → latch; systemd watchdog restarts a hung server, which boots into safe state | INV-6, NFR-PERF-3; EXE-8 tests |
| T6 | Two clients actuate the bench at once (Tampering) | One control lock; others get `LOCKED_BY_OTHER`; runs take the lock too | INV-13 |
| T7 | A plan does something preflight did not see (Tampering) | Preflight from the safe state; every step re-checked at execution; a runtime denial is an error, never an approval wait | INV-12, RUN-14 |
| T8 | Arbitrary code execution through actions, including option injection (`--output=/etc/passwd` as a param value) (Elevation) | Declared actions only; argv lists; allow-listed executables; typed parameters; no shell; environment allow-list; string values starting with `-` refused unless the param sets `allow_leading_dash: true`; a load-time warning for numbers that may be negative; float params must be finite | INV-11; `tests/unit/drivers/test_actions.py` (injection strings); `tests/unit/config/test_action_hardening.py` |
| T9 | Path traversal through artifact or file parameters (Information disclosure, Tampering) | Artifacts only under `runs/` and `captures/`; file parameters only in declared directories; resolve and confine to the real path; symlinks out are refused | SEC-3; `tests/unit/core/test_artifacts.py`, action tests |
| T10 | Prompt injection through DUT text, DBC comments or trace content (Spoofing of instructions) | Device text is returned as `device_text` and described as untrusted; enforcement never depends on the model's judgement | MCP-9; T1-T4 controls |
| T11 | Network attacker calls the HTTP port, or a web page reaches it through DNS rebinding (Spoofing, Elevation) | Loopback by default; bearer tokens (256-bit, salted hashes at rest, revocable); admin tokens refused on `/mcp`; a Host allow-list on every route, `/admin` and the stdio-mode admin listener included (421); request bodies capped at 1 MiB (413); admin responses `Cache-Control: no-store`; a LAN bind needs TLS or the explicit, audited `--insecure-lan` | MCP-8, SEC-1; `tests/mcp_server/test_http_app.py`, `tests/mcp_server/test_http_guards.py` |
| T12 | Tokens or bench data leak through logs, audit, reports or file permissions (Information disclosure) | Tokens are never stored or logged in clear; redaction by key words; issued values are scrubbed from every audit string; on POSIX the data directory and its subdirectories are 0700, `admin.token`, `state.db`, the audit files and `run/server.json` 0600 | INV-14; e2e grep of every output; `tests/integration/test_input_hardening.py` |
| T13 | Evidence is altered after the fact (Repudiation, Tampering) | Hash-chained JSONL audit, write-ahead (fsynced before actuation), `audit verify` | INV-2, AUD-*; `tests/unit/audit/` |
| T14 | Audit disk fails or fills up (Denial of service) | Fail closed: no actuation without a written decision; the safe state never waits for the audit | INV-2, INV-8; chaos machine (injected audit failure) |
| T15 | The wrong instrument is controlled after re-cabling (Spoofing) | Identity pinning (`expect_identity`) before the first actuation and on re-verification; mismatch disables the device | DRV-7; `tests/unit/drivers/test_checks.py` |
| T16 | A driver hangs or the bus fails (Denial of service) | Per-call timeouts on device workers; a stuck worker fails fast; repeated faults latch; safe-state steps retry and report `SAFE_STATE_FAILED` honestly | EXE tests; ADR-0016 |
| T17 | Data leaves the lab (Information disclosure) | No telemetry, no outbound calls except configured webhooks | SEC-5; `tests/e2e/test_demo.py` (network guard) |
| T18 | Compromised or vulnerable dependency (Tampering) | Locked dependencies (`uv.lock`); `pip-audit` gate; license check; CycloneDX SBOM per build; private disclosure process | SEC-6, SEC-7, NFR-COMP-1 |
| T19 | An agent with a shell as the server's OS user runs the admin CLI, reads `admin.token` or edits `policy.yaml` (Elevation) | Not reachable through MCP (T3); for real benches the server runs as a dedicated OS user that owns the project and data directory (`admin.token` 0600), the agent as another user over HTTP; Claude Code deny rules as an extra layer | README quickstart note; HARDWARE.md §6 and §8 |
| T21 | Oversized or malformed agent input (a 3 MB device id, NaN) grows the audit, overflows the output cap or crashes a request before it is audited (Denial of service, Repudiation) | Every tool argument has a size cap (ids 128 characters, paths 1024, free-form `params` 16 KiB and finite numbers only), checked before the tool runs; a non-finite number that still reaches a command is an audited `INVALID_PARAMS` deny; the envelope, reasons included, and the text line always fit `max_tool_output_bytes` | SEC-4, MCP-5; `tests/mcp_server/test_bounds.py`, `tests/mcp_server/test_http_guards.py` |
| T22 | Agent text written to the terminal of a human (ESC sequences that hide lines or fake a verdict) or into a CSV export a spreadsheet opens (`=HYPERLINK(...)`) (Spoofing, Tampering) | The CLI prints data from the store, audit, server and devices with control characters escaped (`\x1b`); `audit export --format csv` prefixes cells starting with `= + - @`, a tab or a carriage return with `'`; JSON stays exact | `tests/unit/cli/test_cli_untrusted_text.py` |
| T20 | An agent-chosen regex (`serial.read`, `serial.expect`) or value (action params) makes a match backtrack for seconds to days, freezing the process, safe-state included (Denial of service) | Matching with the `regex` module: the GIL is released during a match and every match has a 50 ms budget; a runaway pattern is a protocol error | `tests/unit/test_patterns.py`; `tests/unit/core/test_executor_races.py::test_an_agent_pattern_cannot_freeze_the_server` |

## 5. Assumptions

- The local OS user and the machine running the server are trusted and kept up to date.
- The policy is written and reviewed by a competent engineer; BenchWarden enforces it, it does
  not invent it. Limits must match the DUT's operating range.
- Instruments behave as their profile describes; real-device profiles are `verified: false` until
  the hardware protocol in [HARDWARE.md](HARDWARE.md) was run.
- The hardwired safety chain is in place.

## 6. Residual risks

| Risk | Why it remains | Mitigation |
|---|---|---|
| A killed server (kill -9, power loss, crash) leaves outputs as they were | Software cannot act once it is gone | Native OVP/OCP programmed and verified; safe state at the next boot; systemd restart; hardwired chain |
| Actions outside BenchWarden (front panel, other software, the DUT itself) | Not under its control | Document the bench; one controlling tool per bench |
| Deleting the end of the newest audit file goes undetected | The chain has no external anchor in v0.1 | `AuditSink` extension point for anchoring; file permissions |
| Anyone who can edit the policy or the data directory controls the bench, including an agent with a shell as that OS user (T19) | The OS user is trusted by design; INV-5 is enforced at the MCP boundary only | A dedicated service user; the agent as another OS user; file permissions; review policy changes (policy reload is audited) |
| `session_release` without `safe_state` leaves an energized bench with no lease holder | By design (ADR-0017 D4): releasing control is not an emergency | `bench_status` warns; the measurement monitor keeps running; agents are told to pass `safe_state: true` when done |
| Timing is not real time (±20 ms best effort) | Python on a general-purpose OS | Keep fast control loops in the DUT or instrument |
| Profiles with wrong command templates | Written by users | Never guess commands; verify on a dummy load; `verified: false` by default |
| Heuristic trace findings (counter/checksum) can be wrong | Names, not definitions | Marked `heuristic: true`; evidence (timestamps, frame indices) included |
| Windows service and Windows-only code paths are untested in v0.1rc1 | No Windows CI run yet | CI matrix includes Windows; documented as a release blocker |

## 7. Out of scope

Physical access to the bench, attacks on the instruments' firmware, the DUT's own security, the
MCP client and the model provider, and functional-safety certification.
