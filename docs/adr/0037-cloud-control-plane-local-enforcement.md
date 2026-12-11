# ADR-0037: Cloud control plane, local enforcement

- **Status:** Accepted (direction); the open points below are settled by the spike in decision 7
- **Date:** 2026-11-27
- **Deciders:** owner ("an online tool like a SaaS that would take control of an ESP32 just like
  Claude does with Claude Code ... activate MCP with benchwarden CLI so that we can control from
  the web the actual hardware", and "yes" to this write-up, 27 Nov 2026)
- **Builds on:** ADR-0018 (MCP transports, tokens, admin API), ADR-0009 (watchdog), ADR-0036
  (the AI validation engineer is the main line)

## Context

The original idea behind BenchWarden is a web product: a user creates a project on
benchwarden.dev, links the bench in their lab with one CLI command, and an AI agent then works on
the real hardware (an ESP32 dev board first) the way Claude Code works on a computer, while the
user watches, chats and approves from the browser.

What exists on 27 Nov 2026 is the local half:

- `benchwarden serve` exposes a bench as an MCP server over stdio or Streamable HTTP with bearer
  tokens (ADR-0018). Every tool call crosses the policy engine; limits deny and never clamp
  (ADR-0004); risky steps wait for a human approval through the admin API, which no MCP tool can
  reach (INV-5, THREAT_MODEL T3).
- Drivers: SCPI power supply, serial port, CAN, Modbus relay, and declared actions (argv only, no
  shell, ADR-0007). Flashing an ESP32 fits as a declared action that runs `esptool` with an
  approval rule; the demo already does this with a simulated flasher (`flash_ecu`). It has not
  run on a real ESP32.
- The watchdog and agent leases put the bench in its safe state when the agent goes away
  (ADR-0009, ADR-0017).
- The network boundary is "loopback by default; nothing outbound except configured webhooks"
  (THREAT_MODEL §3.5, SEC-5). The landing page and the IT/security message rely on it.

Missing: the web application (accounts, projects, the agent's chat, approvals, live log,
reports, history) and a link between it and the bench that a company network allows.

## Decision

1. **Two parts with a hard line between them.** The *control plane* (benchwarden.dev) holds
   projects, the agent loop, the chat, the live view and the reports. The *bench* (the customer's
   lab PC, running `benchwarden serve`) holds the policy, the limits, the instruments, the audit,
   the watchdog and the e-stop. The control plane can only ask; the bench decides.
2. **The bench dials out.** `benchwarden connect` opens one outbound TLS connection (WebSocket)
   from the bench to the control plane and carries MCP messages over it to the local server.
   Nothing on the lab network is opened; no inbound port, no VPN. The local server sees the
   control plane as one ordinary agent principal with its own token and policy rules, so the
   existing tools, policy and tests apply unchanged.
3. **Pairing needs both sides.** The web shows a one-time pairing code; `benchwarden connect
   --project <code>` exchanges it for a bench credential stored like the existing tokens (salted
   hash, revocable). The bench PC shows the control plane's fingerprint and the principal it will
   act as, and a local user confirms. Revoking on either side ends the link.
4. **What the cloud can never do.** Edit or reload the policy, raise a limit, reset a latch,
   change the mode, or switch off the watchdog or the e-stop. These stay local operations of a
   local admin (INV-5 holds as it is). A taken-over web account can at most request actions the
   bench already allows, and those requests are denied, approved or audited exactly as a local
   agent's would be.
5. **Approvals from the web are a scoped, opt-in local setting.** By default approvals stay
   local (console or CLI). A bench may grant a separate `remote_approver` principal that can only
   approve or deny pending requests, never the operations in decision 4, and never requests of
   its own session. Residual risk: whoever controls the control plane can approve within the
   policy; the limits still hold. A later step makes approvals signed by the approver's passkey
   and verified on the bench, so the control plane alone cannot approve.
6. **Link loss is agent loss.** When the connection drops or stalls past the lease, the session
   ends and the existing watchdog takes the bench to its safe state. No new mechanism.
7. **Local-only stays the default.** Cloud mode is opt-in per bench. The local product (console,
   CLI, MCP to a local agent with the customer's own key) keeps working with no account and
   nothing outbound. The control plane is hosted in the EU (Frankfurt), and the docs list exactly
   what leaves the lab in cloud mode: tool calls and results, the audit records of linked
   sessions, run reports, and any documents the user uploads for the agent to read.
8. **Order.** The cloud link comes after the core claim is proven locally: first the real-model
   run on SN-B and the first real-bench run (ADR-0036). Then a spike with the smallest useful
   cloud: `benchwarden connect`, one web page with the live log, the agent's chat and
   approve/deny, one ESP32 dev board (flash, serial, power cycle). Accounts, teams, billing and
   history follow only after the spike works.

## Open points, settled by the spike

- Hosting of the relay and of long agent runs (an overnight run outlives a normal function
  call): Vercel Functions with WebSockets, a Vercel Daemon, or a small EU VM.
- Whose model key pays in cloud mode (ours, metered, or the customer's).
- Message framing over the link (Streamable HTTP request/response pairs inside the WebSocket is
  the default), backpressure, and the maximum offline buffer.
- Whether `connect` is a flag of `serve` or a separate process talking to it over loopback.

## Consequences

- When the connector lands, THREAT_MODEL gets a new actor (the control plane: untrusted for
  safety, like the agent) and a new boundary (bench ↔ control plane, outbound only, off by
  default), with tests that no message over the link reaches the operations in decision 4. SEC-5
  gains the connector as the second permitted outbound connection.
- Public wording: "your limits and your e-stop stay on your bench; the web can only ask". The
  "localhost by default, no telemetry" line stays true and gains "cloud mode is opt-in".
- Business: the control plane is where a subscription lives (per linked bench, team access,
  report history). The pilot offer does not change.
- STATUS: the cloud-link spike is step 5 of the focus list, after the first real-bench run and
  before the first Renode sensor model (the cloud link delivers the main line; device models are
  the gated second workflow of ADR-0036).

## Alternatives

- **Expose the local MCP server to the internet** (port forward, public URL). Rejected: needs an
  inbound opening that lab IT will refuse, and puts the bench's HTTP port in front of every
  scanner.
- **Run the whole runtime in the cloud** and drive instruments remotely (a VISA or serial proxy
  on the lab PC). Rejected: the limits and the watchdog would sit on the far side of a network
  link, so a dropped link or a compromised cloud could leave an instrument energised with nobody
  enforcing anything.
- **A VPN or tunnel product** (Tailscale, Cloudflare Tunnel) as a prerequisite. Rejected as a
  requirement: one more tool for lab IT to approve. It stays possible for customers who prefer
  it, since the local server already speaks Streamable HTTP.
- **Cloud first, before the real-bench run.** Rejected: it would sell remote control of an agent
  that has never run with the real model on real hardware.
