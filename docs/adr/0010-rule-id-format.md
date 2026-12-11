# ADR-0010: Canonical `rule_id` format

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner

## Context

Every denial reason carries a `rule_id`, a dotted path into `policy.yaml`. The spec gave it in two forms:

- ARCHITECTURE §15: `devices.psu1.operations.psu.set.limits.voltage.max`
- POLICY_SPEC §1 and §7.2, MCP_INTERFACE §1.2 and §7, TEST_PLAN §6 and DEMO: `devices.psu1.psu.set.limits.voltage.max`

`policy.yaml` has no `operations` key. Device rules map op names directly (`devices.psu1."psu.set"`).

## Decision

The canonical form mirrors the YAML structure and has no `operations` segment:
`devices.<device_id>.<op>.<field>[.<subfield>…]`, for example `devices.psu1.psu.set.limits.voltage.max`.
Other examples:
- `devices.relays.relay.set.relays.K4.approval`
- `interlocks.no-short-while-powered`
- `mode`

ARCHITECTURE §15 is corrected.

## Consequences

- One form everywhere: in messages, the audit, the MCP contract snapshot and the docs.
- Op names contain a dot (`psu.set`), so a `rule_id` can't be split on dots without knowing the op
  catalogue. It is a human-readable locator, not a machine key. Code that needs the parts carries
  them in `details` rather than parsing `rule_id`.
