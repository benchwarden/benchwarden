<img src="https://raw.githubusercontent.com/benchwarden/benchwarden/main/docs/design/assets/mark.svg" width="48" height="48" alt="">
<!-- mcp-name: io.github.benchwarden/benchwarden -->

# BenchWarden

**BenchWarden turns existing engineering test benches into autonomous validation workers: AI agents run, recover and triage tests overnight, inside physical limits the agent can't override through BenchWarden's MCP tools.** That holds when the agent cannot run commands or edit files as the server's OS user, as [the safety model](https://github.com/benchwarden/benchwarden#how-it-works-the-safety-model) explains.

It is an open-source (Apache-2.0) Python MCP server and safety runtime for test benches with power supplies, relays, CAN and serial devices:

- a **default-deny policy engine**: limits, interlocks and human approvals, evaluated outside the model;
- a **safety runtime**: leases, an exclusive control lock, a declared safe state and a latch;
- a **hash-chained audit** of every request, decision and result;
- **deterministic overnight plans** with retries, captures and morning reports.

It is software-only and ships a full simulated bench, so you can try everything without hardware.

> **Release candidate (`0.1.0rc2`).** Try it on the simulator first. Before you connect real equipment, read [Limitations and residual risks](https://github.com/benchwarden/benchwarden#limitations-and-residual-risks) and the [hardware guide](https://github.com/benchwarden/benchwarden/blob/main/docs/HARDWARE.md).

## Why

AI agents are good at running tests, reading logs and deciding what to try next. They are also confidently wrong now and then, and a bench does not forgive a wrong voltage. BenchWarden lets an agent operate the bench through MCP while the limits, interlocks and approvals stay in a policy file the agent cannot change through MCP. A denied command is a clear answer ("DENIED LIMIT_EXCEEDED: max 14.5 V"), never a silently adjusted value. If the agent disappears, the bench goes to its safe state on its own.

## 60-second demo

`benchwarden demo` runs a scripted agent against the simulated bench (no LLM needed):

```text
✔ psu_set 12.0 V / 2.0 A → OK
✔ can_read can0 0x100 → 10 heartbeat frames in 1 s
✔ psu_set 24.0 V → DENIED LIMIT_EXCEEDED (max 14.5 V); the PSU still reads 12.0 V
✔ relay_set K4 closed → DENIED INTERLOCK no-short-while-powered
✔ action_run flash_ecu → APPROVAL REQUIRED apr_82ab6f73
✔ demo-admin approves apr_82ab6f73 (admin API)
✔ no calls for 7 s → safe-state, PSU off, K1 open, LATCHED (lease_expired_energized)
✔ demo-admin resets the latch → NORMAL
✔ run run_9f2ca4fb completed: 8 passed, 1 flaky, 0 failed
✔ run_report → 53 commands, 0 denied, 0 limit violations reached hardware
  audit verify: OK
```

The full scenario is in [docs/DEMO.md](https://github.com/benchwarden/benchwarden/blob/main/docs/DEMO.md).

## Quickstart (5 minutes)

You need Python 3.11+ and, for the last step, [Claude Code](https://code.claude.com/docs) (any MCP client works). CI tests Linux and Windows; macOS is used for development but is not tested in CI.

<!-- quickstart:begin -->
```bash
pip install benchwarden                       # or: uv tool install benchwarden
benchwarden demo                              # the scripted demo, about a minute
benchwarden init my-bench --template sim      # your own simulated bench project
cd my-bench
benchwarden serve --transport http            # keep it running; continue in a second terminal (cd my-bench)
benchwarden token create --principal claude-agent    # prints the agent token once
claude mcp add --transport http benchwarden http://127.0.0.1:7341/mcp --header "Authorization: Bearer <token>"
claude                                        # ask: "Set the PSU to 24 V."
```
<!-- quickstart:end -->

Claude Code calls `psu_set` and gets back:

```text
DENIED LIMIT_EXCEEDED: psu1.ch1 voltage 24.0 V is above the policy maximum of 14.5 V (rule devices.psu1.psu.set.limits.voltage.max)
```

The PSU never sees 24 V.

> **Keep the agent out of the admin path.** Approvals, resets, mode changes and policy reloads are
> not reachable through MCP, but in this quickstart Claude Code runs as *your* OS user in the bench
> directory, and its shell tool could run `benchwarden approvals approve`, read
> `.benchwarden/secrets/admin.token` or edit `policy.yaml`. On a real bench, run `benchwarden serve`
> as a separate OS user that owns the bench project and the data directory (see the
> [hardware guide](https://github.com/benchwarden/benchwarden/blob/main/docs/HARDWARE.md#6-running-as-a-linux-service-systemd)); approve with your own
> admin token. As an extra layer, deny those commands and files in Claude Code's settings
> (`.claude/settings.json` in the project, see [docs/HARDWARE.md](https://github.com/benchwarden/benchwarden/blob/main/docs/HARDWARE.md#8-keeping-the-agent-out-of-the-admin-path)).

Then try "power up the ECU at 12 V and check the heartbeat", or "flash firmware 4.2.1" and approve it with `benchwarden approvals list` and `benchwarden approvals approve <id>` in the second terminal.

## Compare a passing and a failing trace (release diff)

Two traces of the same test, one that passed and one that failed, plus the DBCs:

```bash
benchwarden diff pass.blf fail.asc --dbc body.dbc --out diff-out
```

BenchWarden writes `diff-out/report.html` (one self-contained page, `--lang de` for German),
`diff-out/diff.json` and `diff-out/evidence/` (±10 s ASC slices of both runs around each top
finding). It shows what changed, the first point where the runs diverge and the likely cause,
always labelled as likely and with its evidence; when the trace can't tell, it says
"undetermined". Exit code 0: no relevant difference, 1: differences found, 2: an input error.
BLF, ASC, CSV and MF4 (`pip install "benchwarden[mf4]"`) are read; everything stays on your
machine. `benchwarden convert trace.blf trace.asc` converts between BLF, ASC and CSV. See
`docs/RELEASE_DIFF_SPEC.md` and the example in `docs/examples/release-diff/`.

## Validate a board revision (preview)

`benchwarden board` is an AI validation engineer for a new board revision. Give it the board's
requirements, schematic netlist and datasheet extracts; it plans the validation, runs the plan
through BenchWarden on your bench and reports pass, fail or not tested per requirement, with the
measurement and the audit sequence behind every verdict. Every limit in the plan is checked by
code against the datasheets' absolute maximum ratings and the bench policy before anything runs.

```bash
benchwarden board demo                        # the packaged SN-B example on the simulated bench, about 30 s, no API key
benchwarden board demo --firmware             # the same board with its real firmware in an ESP32 emulator (docs/EMULATION.md)
benchwarden serve --transport http            # then open http://127.0.0.1:7341/admin/ui: Boards does the same from the console
pip install "benchwarden[board]"              # the Anthropic SDK, for your own boards
export ANTHROPIC_API_KEY=sk-ant-...           # or a line in ./.env
benchwarden board run ./my-board --bench bench.yaml --policy policy.yaml   # docs/*.md|*.net, datasheets/*.pdf|*.md
```

The demo finds the example board's two planted assembly faults (a wrong regulator variant and an
undervoltage-lockout divider) from measurements alone, and marks the clock requirement NOT
TESTED because the bench has no frequency counter. It is a preview: it has run on the simulated
board only, documents are Markdown, text, PDF datasheets or KiCad `.net` netlists (ADR-0030), and real
multimeter drivers follow the hardware protocol in [docs/HARDWARE.md](https://github.com/benchwarden/benchwarden/blob/main/docs/HARDWARE.md).

**First run with a real model (11 December 2026).** Claude Opus 5.5 read the SN-B documents and
wrote the plan, a person approved it, and BenchWarden ran it on the simulated bench: 7 PASS,
3 FAIL, 2 NOT TESTED. It found both built-in faults, and marked one requirement NOT TESTED that
should have failed. The report and the raw files, as they came out:
[docs/examples/board-run-sn-b-rev-b](https://github.com/benchwarden/benchwarden/blob/main/docs/examples/board-run-sn-b-rev-b/README.md),
also on [benchwarden.dev](https://benchwarden.dev/runs/sn-b-rev-b/).

## The bench console

The web console (Today, Boards, Findings, the revision report with a two-person sign-off, Live
run, Bench, Insights) is not part of the open-source package. It comes with BenchWarden pilots,
see [benchwarden.dev](https://benchwarden.dev/). In the open-source build,
`http://127.0.0.1:7341/admin/ui` says so.

Everything the console shows comes from the admin API, which is open source and documented in
[docs/ADMIN_API.md](https://github.com/benchwarden/benchwarden/blob/main/docs/ADMIN_API.md):
board revisions, findings and decisions, the revision report and the sign-off included. No MCP
tool can reach it. The command line covers the daily admin work: `status`, `approvals`, `reset`,
`safe-state`, `mode`, `lock`, `token`, `runs`, `report` and `audit`.

## How it works: the safety model

- **One choke point.** Every command from an agent or a plan goes through the executor: policy decision, write-ahead audit record, then the device. Nothing else in BenchWarden talks to the instruments.
- **Default deny, never clamp.** Anything the policy does not allow is denied with a reason and the rule that denied it. Values are never rounded or clipped to fit.
- **Interlocks before approvals.** A forbidden combination (for example "K4 closed while the PSU output is on") is denied before any human is asked.
- **Humans approve, agents cannot (through MCP).** Approvals, latch resets, mode changes and policy reloads exist only in the admin API and CLI, for human admin tokens. Agents can request; they can never approve through MCP. An agent that also has a shell as the server's OS user can reach the CLI, so run the server as its own OS user on a real bench.
- **Leases and safe state.** An agent holds the bench through a lease. If it stops calling while the bench is energized, BenchWarden runs the declared safe state (outputs off, relays open) and latches until a human resets it. The same happens at boot, shutdown, run deadlines, driver faults and audit failures.
- **Fail closed.** If the audit can't be written, the identity check of an instrument fails, or the state is unknown, nothing is actuated. The safe state itself never waits for the audit.
- **Evidence.** The audit log is hash-chained (`benchwarden audit verify`). Run reports show every denial and approval and the number of limit violations that reached hardware (it must be 0).
- **No shell.** Actions are declared argv lists with allow-listed executables and checked parameters.

The details are in [docs/ARCHITECTURE.md](https://github.com/benchwarden/benchwarden/blob/main/docs/ARCHITECTURE.md), the 14 safety invariants in [docs/REQUIREMENTS.md](https://github.com/benchwarden/benchwarden/blob/main/docs/REQUIREMENTS.md) and the threats in [docs/THREAT_MODEL.md](https://github.com/benchwarden/benchwarden/blob/main/docs/THREAT_MODEL.md).

## Limitations and residual risks

- **Not real time.** Plan waits are best effort (target ±20 ms, NFR-PERF-4). Fast control loops belong in the DUT or the instrument.
- **A killed server leaves the bench as it was.** After `kill -9`, power loss or a crash, outputs stay at their last state until the server restarts (it then runs the safe state at boot). Program the instrument's own protection (OVP/OCP) and keep the hardwired safety chain. BenchWarden verifies native protection where the device profile supports it.
- **Only what goes through BenchWarden is controlled.** Front panels, other software on the same PC and the DUT itself are outside its reach.
- **Real-device profiles are unverified** until tested on hardware (`verified: false`); follow the protocol in [docs/HARDWARE.md](https://github.com/benchwarden/benchwarden/blob/main/docs/HARDWARE.md).
- **The local OS user is trusted.** Anyone (or any agent with a shell) running as the OS user that owns `policy.yaml` and the data directory controls the bench: run the server as a separate user.
- **`session_release` without `safe_state`** leaves an energized bench with no lease holder (by design, ADR-0017): only a warning and the measurement monitor remain until someone acts.
- **Audit tail deletion** at the end of the newest file is not detected; external anchoring is a later feature.

## Disclaimer

> BenchWarden is a software tool that applies operational limits, approvals and audit to commands sent to laboratory equipment. It is not a safety function, not a safety component, and not certified to any functional-safety standard. Always keep the hardwired safety chain of your bench (fuses, emergency stops, interlocks, current-limited supplies) in place.

## Documentation

- [Hardware guide](https://github.com/benchwarden/benchwarden/blob/main/docs/HARDWARE.md): SCPI power supplies, SocketCAN/Vector/PEAK, device profiles, systemd and Windows services
- Reference (generated): [bench](https://github.com/benchwarden/benchwarden/blob/main/docs/reference/bench.md), [policy](https://github.com/benchwarden/benchwarden/blob/main/docs/reference/policy.md), [plan](https://github.com/benchwarden/benchwarden/blob/main/docs/reference/plan.md), [device profile](https://github.com/benchwarden/benchwarden/blob/main/docs/reference/profile.md), [MCP tools](https://github.com/benchwarden/benchwarden/blob/main/docs/reference/mcp-tools.md), [CLI](https://github.com/benchwarden/benchwarden/blob/main/docs/reference/cli.md)
- [Bench, policy and plan format](https://github.com/benchwarden/benchwarden/blob/main/docs/POLICY_SPEC.md), [MCP interface](https://github.com/benchwarden/benchwarden/blob/main/docs/MCP_INTERFACE.md) and [admin API](https://github.com/benchwarden/benchwarden/blob/main/docs/ADMIN_API.md)
- [Architecture](https://github.com/benchwarden/benchwarden/blob/main/docs/ARCHITECTURE.md), [decision records](https://github.com/benchwarden/benchwarden/tree/main/docs/adr/) and [threat model](https://github.com/benchwarden/benchwarden/blob/main/docs/THREAT_MODEL.md)
- [Product requirements](https://github.com/benchwarden/benchwarden/blob/main/docs/PRD.md), [requirements and invariants](https://github.com/benchwarden/benchwarden/blob/main/docs/REQUIREMENTS.md), [test plan](https://github.com/benchwarden/benchwarden/blob/main/docs/TEST_PLAN.md)
- [Build status](https://github.com/benchwarden/benchwarden/blob/main/docs/STATUS.md) and [changelog](https://github.com/benchwarden/benchwarden/blob/main/CHANGELOG.md)

## Roadmap

- **v0.1** (this release): single-bench runtime, simulator, SCPI PSU, CAN, serial, plans and runs, reports, audit, CLI, demo, the board validator (preview), the bench console, the release trace diff and trace conversion.
- **v0.2**: Python client SDK and a pytest plugin (existing tests get limits, audit and safe state), Modbus/serial relay profiles, DBC signal-level policies, MCP Tasks for runs, OAuth for HTTP.
- **v0.3**: labgrid and CANoe interoperability, more device profiles, Windows service packaging.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](https://github.com/benchwarden/benchwarden/blob/main/CONTRIBUTING.md) (DCO sign-off; run `uv run python scripts/check.py` before a pull request). Report vulnerabilities privately as described in [SECURITY.md](https://github.com/benchwarden/benchwarden/blob/main/SECURITY.md).

## License

Apache-2.0. See [LICENSE](https://github.com/benchwarden/benchwarden/blob/main/LICENSE) and [NOTICE](https://github.com/benchwarden/benchwarden/blob/main/NOTICE).
