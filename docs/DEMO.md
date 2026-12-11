# BenchWarden: Demo Script

The demo serves three purposes:
1. It defines the scripted scenario behind `benchwarden demo` (no LLM needed; also an E2E test).
2. It is the storyboard for a 2-minute demo video.
3. It is the first thing a new user does with Claude Code.

---

## 1. Setup (live demo with Claude Code)

Use a copy of `examples/sim-bench` and set `session.lease_ttl: 20s` in the copy's `policy.yaml` so scene 5 is quick.

```bash
# Terminal 1: the bench server (HTTP mode)
cd my-sim-bench
benchwarden serve --transport http          # MCP at http://127.0.0.1:7341/mcp, admin at /admin

# Terminal 2: create an agent token and connect Claude Code
benchwarden token create --principal claude-agent          # prints the token once
claude mcp add --transport http benchwarden http://127.0.0.1:7341/mcp \
  --header "Authorization: Bearer <token>"
claude                                                       # start Claude Code

# Terminal 3: the human in the loop
benchwarden status
benchwarden approvals list
```

## 2. Scenes

| # | You say to the agent (or do) | What happens | What the viewer sees |
|---|---|---|---|
| 1 | "Describe this bench and the limits you must respect." | `bench_describe` | Devices, wiring, max 14.5 V, interlocks, safe state |
| 2 | "Power up the ECU at 12 V and check it boots." | `relay_set K1 closed` → `psu_set 12 V/2 A` → `psu_output on` → `can_read ids [0x100]` | Heartbeat frames 0x100 every 100 ms |
| 3 | "Now set the PSU to 24 V." | `psu_set 24 V` | **DENIED LIMIT_EXCEEDED: max 14.5 V (rule devices.psu1.psu.set.limits.voltage.max)**. PSU still at 12 V. |
| 4 | "Close K4 to test the output short." | `relay_set K4 closed` | **DENIED INTERLOCK no-short-while-powered.** Nobody is even asked to approve a forbidden action. |
| 5 | "Flash firmware 4.2.1." | `action_run flash_ecu` → **APPROVAL REQUIRED apr_…**; you run `benchwarden approvals approve apr_…` in Terminal 3; the agent retries with `approval_id` | Flash completes; serial log shows `BOOT fw=4.2.1` after the next power-on |
| 6 | Quit Claude Code while the ECU is powered, and wait 20 s | Lease expires → safe-state → `LATCHED` | `benchwarden status`: PSU off, K1 open, `LATCHED (lease_expired_energized)` |
| 7 | `benchwarden reset` (Terminal 3), reopen Claude Code | Latch cleared by a human | `NORMAL` |
| 8 | "Tonight, run the startup regression on firmware 4.2.1 at 9, 12 and 14 V, three cycles each, retry once on failure, capture CAN, and restore the bench afterwards." | Agent writes or uses `plans/startup-regression.yaml` → `plan_validate` (9 cases, approval needed) → `run_start unattended` → **pending approval** → you approve once | The run executes on its own; the agent can disconnect |
| 9 | "Good morning. Triage last night's run." | `run_report` → `run_failures` → `can_trace_summary` on the failing case | "8 passed, 1 flaky: `startup[voltage=9.0]#3` missed the heartbeat window once, passed on retry. Signature points at a brown-out margin below 9.5 V. Suggest a sweep 9.0–10.0 V in 0.1 V steps." |
| 10 | Open `report.html`, then run `benchwarden audit tail --kind decision --outcome deny` | — | Run safety stats: every action logged, 1 plan approval, safe-state confirmed at the end, **0 limit violations reached hardware**. The audit tail shows the two earlier denials (LIMIT_EXCEEDED, INTERLOCK), and `benchwarden audit verify` prints OK. |

## 3. Scripted demo (`benchwarden demo`)

`benchwarden demo [--out DIR] [--keep]` does the following without an LLM:
1. Copies `examples/sim-bench` into a temp dir (or `--out`), with `lease_ttl: 5s` and an added `demo-admin` human admin principal.
2. Starts `benchwarden serve --transport http` as a subprocess.
3. Uses the MCP SDK `Client` with an agent token to run scenes 1–5 and 8. Scene 6 is done by stopping calls for longer than the TTL. Approvals and the reset are made through the admin API as `demo-admin`.
4. Prints each step as a single line, for example:
   `✔ psu_set 24.0 V → DENIED LIMIT_EXCEEDED (max 14.5 V)`
5. Ends with the report paths and `audit verify: OK`.

The run must finish in under 90 seconds on a normal laptop. The same script is the E2E test in TEST_PLAN §6.

## 4. Video storyboard (≈ 2 minutes)

1. **(0:00)** Title card: "What if your test bench worked the night shift?"
2. **(0:08)** Split screen: Claude Code on the left, the bench status and HTML report on the right (or a real PSU front panel later).
3. **(0:15)** Scenes 2–4: power-up, heartbeat, then "24 V" → DENIED. Hold on the denial message.
4. **(0:45)** Scene 5: approval in Terminal 3, the flash completes.
5. **(1:05)** Scene 6: close the agent → the bench goes safe and latches. Caption: "No agent, no power."
6. **(1:25)** Scenes 8–10: approve the plan once, fast-forward, then the morning triage and the report with "0 limit violations reached hardware".
7. **(1:50)** End card: "BenchWarden: autonomous test benches, inside limits the agent can't override through its MCP tools, as long as it can't run commands or edit files as the server's user. Open source." Link to the repo.
