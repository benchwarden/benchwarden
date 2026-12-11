# BenchWarden: Product Requirements Document (PRD)

| Field | Value |
|---|---|
| Product | BenchWarden (working name; free on PyPI as of 2026-10-01, trademark check pending) |
| Version of this document | 1.0, scope for release **v0.1.0** (open-source MVP) |
| Owner | The BenchWarden Authors |
| Status | Ready for build (pending owner review) |
| Related | `ARCHITECTURE.md`, `REQUIREMENTS.md`, `POLICY_SPEC.md`, `MCP_INTERFACE.md`, `TEST_PLAN.md`, `DEMO.md` |

---

## 1. One-liner

**BenchWarden turns existing engineering test benches into autonomous validation workers: AI agents run, recover and triage tests overnight, inside physical limits the agent can't override through BenchWarden's MCP tools.** That holds when the agent cannot run commands or edit files as the server's OS user, as the safety model explains.

Secondary framing for technical buyers: *a firewall between AI agents and your lab equipment.*

## 2. Problem

Hardware validation labs (ECU/embedded, power electronics, electronics labs) share three problems.

1. **Expensive benches sit idle.** A HIL/ECU bench costs €100–200k. Most are used 8–10 hours a day. Nights and weekends are mostly unused, or a nightly script runs, breaks at 23:40, and nobody notices until 08:00.
2. **Failures need a human to unblock them.** When an automated run hits a bad physical state (ECU hangs, instrument times out, relay stuck), the run stops. Triage of the failures happens by hand the next morning.
3. **AI agents can now operate tools, but labs cannot trust them with hardware.** Agents (Claude Code, Copilot, Codex and others, via MCP) can write and run tests. Vendor tools (Vector CANoe, tracetronic ecu.test, dSPACE) now ship agent integrations *inside their own products*. Mixed benches have no vendor-neutral layer that answers these questions:
   - **Who** may command this power supply, relay or CAN bus?
   - **Within which limits**, and under which interlocks?
   - **What happens** when the agent disconnects, hangs or is wrong?
   - **How is it proven** afterwards what the agent did?

A validation team's own Python engineer can wrap instruments with `if voltage > max: reject()`. What they rarely build and maintain is everything else:
- default-deny policies
- interlocks over bench state
- human approvals bound to exact requests
- watchdog-driven safe states
- tamper-evident audit
- deterministic overnight execution with recovery
- reports an agent can triage

That is the product.

## 3. Target users

| Persona | Role | What they want | How BenchWarden serves them |
|---|---|---|---|
| **Validation / test-automation engineer** (primary user) | Writes and runs tests on benches; uses AI coding agents daily | "Let the agent run the regression tonight; give me answers at 08:00." | MCP tools + plans + morning report + triage tools |
| **Lab lead / validation manager** (economic buyer) | Owns bench capacity, budget, deadlines | More validation capacity without buying another bench; no damaged prototypes | Unattended runs, utilisation stats, audit, staged adoption |
| **Bench owner / safety owner** (policy author) | Knows what can damage the DUT and fixture | Hard limits the agent can't override through BenchWarden's MCP tools, enforced outside the model | Policy file, interlocks, approvals, latch, instrument-native protections |
| **AI agent** (machine user) | LLM agent connected over MCP | Clear capabilities, limits up front, structured results, explicit denials | `bench_describe`, `policy_check`, typed tools, bounded outputs |
| **Open-source developer / hobby lab** (adoption funnel) | Tinkers with instruments, CAN and boards | Try "agent controls my bench" safely in 5 minutes | Simulator bench, `benchwarden demo`, examples |

## 4. Jobs to be done

- *When I leave at 18:00*, I want to hand the bench to an agent with a plan, so that I get a complete, triaged result at 08:00 without anyone watching the bench.
- *When an agent asks to do something risky*, I want to approve or deny that exact action, so that I stay in control without babysitting.
- *When something goes wrong at 03:00*, I want the bench to go to a defined safe state and stay there, so that the bench is left in a known state and the failure is explained.
- *When I introduce agents to a new bench*, I want to start read-only and grant more autonomy step by step, so that security, IT and the safety owner can say yes.
- *When an auditor or customer asks* what happened on a bench, I want a verifiable record of every action, so that I can prove it.

## 5. Value proposition and ROI hypothesis

**Main value: bench capacity.** "Get one to two extra days of validation per week from the benches you already own."

Illustrative model for a 4-bench lab (assumptions to validate in interviews):

| Lever | Assumption | Annual value |
|---|---|---|
| Extra unattended bench hours | +20–40% effective utilisation on €120k/yr bench depreciation | €24–48k, or deferral of a €150k bench purchase |
| Engineer time on plumbing and triage | 5% of 12,800 engineer-hours at €60/h | ~€38k |
| Avoided DUT/fixture damage | 2 incidents/yr at €5–10k | €10–20k |
| Audit/tool-qualification evidence | 40 h/yr | ~€2.4k |

The product must make this value **visible in the product itself**. `benchwarden stats` reports unattended hours, completed runs and nights used.

## 6. Product principles (non-negotiable)

1. **Enforcement lives outside the model.** The LLM is never trusted to respect limits. The policy is enforced in the runtime, and approvals are impossible through MCP.
2. **Default deny.** Anything not explicitly allowed is denied.
3. **Deny, never clamp.** An out-of-limit request is rejected with a reason. It is never silently adjusted, so the agent's model of the bench never diverges from reality.
4. **Fail closed.** If the audit cannot be written, a device cannot be verified, or a state is unknown, actuation is denied.
5. **Deterministic execution, intelligent authoring.** Agents write plans and triage results. Long-running execution is done by deterministic software, not by an LLM looping all night.
6. **Complement, don't replace.** BenchWarden works next to CANoe, ecu.test, pytest and labgrid. It is not a test management system.
7. **Local-first.** Runs on the lab PC, on-prem, with no cloud and no telemetry.
8. **Honest safety claims.** BenchWarden is an *operational guardrail* on top of the lab's hardwired safety chain. It is **not** a safety function, is not SIL-rated and is not a safety component under the EU Machinery Regulation.
9. **LLM-friendly by design.** Limits are visible up front, outputs are structured and bounded, every denial has a human-readable reason and a rule ID.
10. **Open core.** Everything needed to run a single bench is open source (Apache-2.0).

## 7. Scope of v0.1.0

### 7.1 In scope

- **Software only.** No custom hardware; runs on Linux and Windows lab PCs.
- **MCP server** (stdio and Streamable HTTP) built on the official MCP Python SDK v2.
- **Policy engine:** default deny, numeric limits, max step, rate limits, interlocks over bench state, modes (observe / assisted / autonomous), time windows, approvals, roles.
- **Safety runtime:**
  - single command choke point
  - write-ahead audit
  - session lease watchdog
  - control lock
  - safe-state sequences
  - latch with human reset
  - safe-on-boot
  - instrument identity pinning
  - instrument-native OVP/OCP programming with read-back
- **Plans and runs:**
  - declarative YAML plans
  - static expansion
  - preflight against policy
  - plan-level approval
  - unattended execution with deadlines
  - retries, recovery and teardown
  - CAN and PSU captures
  - deterministic failure classification and grouping
- **Reports:** Markdown, HTML and JSON morning report, with safety statistics.
- **Drivers:**
  - simulator (PSU, relay board, CAN bus, ECU, serial console)
  - SCPI power supply (PyVISA)
  - CAN (python-can: SocketCAN, Vector, PEAK, Kvaser, virtual)
  - serial (SHOULD)
  - Modbus relay board (SHOULD)
  - declared custom actions (for example flashing via an external tool)
- **Audit:** hash-chained JSONL with `verify` and `export`.
- **CLI:**
  - `init`, `validate`, `serve`, `demo`, `status`, `doctor`
  - approvals, `reset`, `safe-state`
  - tokens, audit, runs, `report`, `stats`
- **Admin API** and minimal approval web page (SHOULD).
- **`benchwarden demo`:** a scripted end-to-end scenario on the simulator, with no LLM required.
- **Docs:** quickstart (5 minutes to first denied command with Claude Code), references, threat model, ADRs.

### 7.2 Out of scope for v0.1.0 (non-goals)

- Custom hardware, an STM32 envelope node, or reference gateways
- Functional safety claims, SIL, ISO 26262/IEC 61508 certification
- A competing protocol or standard. BenchWarden *uses* MCP.
- Test management, requirements traceability, test case authoring UI
- Replacing CANoe, ecu.test, dSPACE or labgrid. Connectors come in a later release.
- Multi-bench control plane, SSO, signed evidence packs. These are the paid Lab Console, later.
- Cloud/SaaS hosting, telemetry
- Running an LLM inside BenchWarden. Agents connect from outside.
- Generic Modbus/OPC UA MCP bridges, smart home, consumer IoT, robotics
- Signal-level (DBC) write policies. Raw-frame write policy is in v0.1; DBC *decoding* for reads is a SHOULD.

## 8. Key user flows

### Flow A: First five minutes (simulator)
1. `pip install benchwarden` (or `uv tool install benchwarden`)
2. `benchwarden demo`: runs the simulated bench and a scripted agent, and writes a report
3. `benchwarden init my-bench --template sim`, then connect Claude Code with `claude mcp add`
4. Ask the agent "set the PSU to 24 V". It receives **DENIED LIMIT_EXCEEDED (max 14.5 V)**.

### Flow B: Interactive session
1. The agent calls `bench_describe` and learns the devices, limits and safe state.
2. It powers the DUT within limits and reads CAN.
3. A risky action (flash) returns `approval_required`. The human approves via the CLI or web page, and the agent re-issues the call with the `approval_id`.
4. The agent's session lease expires while the bench is energized. The bench goes to a safe state and **latches**, and a human resets it.

### Flow C: Overnight run (the core value)
1. At 18:00 the engineer says: "Run the startup regression on firmware 4.2.1 at 9, 12 and 14 V, 3 cycles each, retry once on failure, capture CAN, restore the bench."
2. The agent writes a plan and calls `plan_validate`. The preflight shows the expanded steps, the risky steps and the approvals needed.
3. The agent calls `run_start` with `unattended: true`. In assisted mode this returns plan-level `approval_required`; the engineer approves the whole plan once.
4. The runtime executes deterministically. The agent may disconnect, and the run continues under the run deadline and policy.
5. At 08:00 the agent calls `run_report`, `run_failures` and `run_compare`, then writes a triage summary. Example: "3 cases flaky at 9.0 V, all the same signature: heartbeat missing within 500 ms after power-on; passed on retry. Likely a brown-out margin issue."

### Flow D: Staged adoption
`observe` (read-only) → `assisted` (actuation within limits, approvals for plans and risky ops) → `autonomous` (approved-in-advance unattended runs inside time windows). The mode is changed only by an admin (`benchwarden mode set`), and each change is audited.

## 9. User stories (v0.1)

| ID | Story | Acceptance (summary) | Requirements |
|---|---|---|---|
| US-1 | As an engineer, I can try BenchWarden on a simulated bench in 5 minutes | `benchwarden demo` completes and prints the report path; quickstart verified on Linux and Windows | CLI-4, DOC-1, NFR-USE-1 |
| US-2 | As a safety owner, I can define limits, interlocks and approvals in a YAML policy and validate it | `benchwarden validate` catches errors with file/path and a hint; limits above device ratings are rejected | CFG-*, POL-* |
| US-3 | As an agent, I can discover the bench and its limits before acting | `bench_describe` returns devices, connections, effective limits, mode and safe state | MCP-2 |
| US-4 | As an agent, I get a clear denial with a reason when I exceed a limit | Denial carries `LIMIT_EXCEEDED`, the rule ID, the limit and the requested value; the device is unchanged | POL-3, MCP-4 |
| US-5 | As a lab lead, I approve a risky action once and only that exact action | Approval is bound to the request hash, single-use, expiring, re-evaluated; agents cannot approve | APR-* |
| US-6 | As a safety owner, I am sure the bench goes safe if the agent disappears | Lease expiry while energized starts safe-state within ≤ 1 s and latches | SES-*, EXE-3/4 |
| US-7 | As an engineer, I hand over an overnight plan and get a triaged report | Plan validates, runs unattended, recovers, captures, classifies and reports | RUN-*, RPT-* |
| US-8 | As an auditor, I can verify nothing was tampered with | `benchwarden audit verify` detects any modification or deletion | AUD-* |
| US-9 | As a lab lead, I see how much extra bench time we gained | `benchwarden stats` shows unattended hours, nights used and runs per week | RPT-3 |
| US-10 | As IT/security, I can confirm the server cannot be reached or abused from the network by default | Binds 127.0.0.1; tokens required; no shell execution; LAN exposure needs TLS or an explicit flag | SEC-*, MCP-8 |

## 10. Success metrics

**Product quality (release gates for v0.1.0)**
- Zero safety-invariant violations in the property-based suite and a 12-hour simulator soak test with fault injection.
- Policy decision p99 ≤ 5 ms; lease-expiry-to-safe-state start ≤ 1 s.
- New user reaches the first denied command (Claude Code + simulator) in ≤ 5 minutes.

**Adoption (90 days after public release)**
- 300+ GitHub stars, 3+ external contributors, 5+ community device profiles.
- 10+ issues from real labs (a signal of real usage).

**Commercial validation (parallel 90-day plan)**
- 12 problem interviews; 5 design partners running the simulator, then one real bench.
- ≥ 2 paid pilots (€5–10k) by day 90.

**In-pilot outcome metrics**
- Unattended bench hours per week
- Share of runs that completed without human intervention
- False-deny rate after policy tuning (< 5%)
- Morning time-to-triage

## 11. Open-core boundary

**Open source (this repository, Apache-2.0):** everything in §7.1.

**Commercial (future, separate repository, not part of v0.1):**
- Lab Console: multi-bench control plane, scheduling across benches, fleet view
- SSO/RBAC, central signed policy bundles
- Signed audit checkpoints and evidence packs (CRA documentation support)
- Hardware-verified device profiles
- Vector CANoe, ecu.test and labgrid connectors with support
- Integration services and support contracts

v0.1 must provide **extension points**, not paid code: `AuditSink`, `ApprovalChannel`, `Notifier`, `PolicySource`, `ReportRenderer`.

## 12. Release plan

| Release | Content |
|---|---|
| **v0.1.0** (this PRD) | Single-bench open-source runtime, simulator, SCPI PSU, CAN, plans/runs, reports, audit, CLI, demo |
| v0.2 | Python client SDK + **pytest plugin** (existing Python tests get limits, audit and safe-state); Modbus/serial relay profiles; DBC signal-level policies; triage hook (optional headless agent invocation on failure); MCP Tasks for runs; OAuth for HTTP |
| v0.3 | labgrid and CANoe interop connectors; more device profiles; Windows service packaging |
| v1.0 | Hardened API/policy schema v1 freeze; first commercial Lab Console release (separate) |

## 13. Risks and mitigations

| Risk | Mitigation in product |
|---|---|
| Incumbents (Vector, dSPACE, tracetronic) add agent permissioning inside their tools | Stay vendor-neutral across mixed benches; integrate with them, not against them; pytest plugin in v0.2 |
| "Our Python engineer can do this" | Ship what they won't maintain: the policy language, interlocks, approvals, latch, audit chain, profiles, deterministic runner, reports. Make adoption cheaper than building. |
| Labs won't trust an agent with a €150k bench | Observe mode first, simulator dry runs, approvals, instrument-native limits, honest documentation |
| Liability / regulatory creep | Never market as a safety function; disclaimer in README and CLI banner; recommend hardwired interlocks |
| CRA obligations (vulnerability handling, SBOM) | `SECURITY.md`, SBOM in releases, pip-audit in CI |
| LLM cost/latency or hallucination | Deterministic runner; agent only authors and triages; denials explain themselves |
| Founder bandwidth | Strict v0.1 scope; build with Claude Code in 9 phases; simulator-first |

## 14. Assumptions to validate

1. Labs have meaningful idle bench time at night and weekends, or nightly runs that break without recovery.
2. Fear of damage or loss of control is a real blocker to agent use on benches.
3. A buyer will pay €5–10k for a one-bench pilot.
4. SCPI PSU + CAN + relays cover enough of a typical ECU bench for a credible pilot.

## 15. Regulatory positioning (to appear in README)

> BenchWarden is a software tool that applies operational limits, approvals and audit to commands sent to laboratory equipment. It is not a safety function, not a safety component, and not certified to any functional-safety standard. Always keep the hardwired safety chain of your bench (fuses, emergency stops, interlocks, current-limited supplies) in place.

## 16. Glossary

| Term | Meaning |
|---|---|
| Bench | A set of devices (PSU, relays, CAN interfaces, serial ports) around a DUT |
| DUT | Device under test (for example an ECU) |
| Device profile | Model description: ratings, command templates, native protection capabilities |
| Policy | What principals may do: limits, interlocks, approvals, modes, time windows |
| Principal | An authenticated identity (agent or human) with a role |
| Command | One atomic operation on one device, for example `psu.set` |
| Plan | Declarative YAML test definition: setup, cases (matrix × repeat), teardown |
| Run | One execution of a plan |
| Case / Step | A test case instance and its atomic steps |
| Interlock | A rule over bench state that forbids combinations or requires preconditions |
| Lease | Time-limited liveness of an interactive session; expires without activity |
| Control lock | Exclusive right to actuate the bench (held by a session or a run) |
| Safe state | Ordered de-energizing sequence declared in `bench.yaml` |
| Latch | Post-fault state in which actuation is denied until a human resets |
| Energized | Any PSU output on, any relay not in its safe position, periodic CAN active, or an action running |
| Approval | Human decision bound to an exact request (or plan) hash; single-use, expiring |
| Artifact | A file produced by a run (CAN trace, CSV, action output) with a sha256 hash |
