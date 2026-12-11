# ADR-0013: Configuration strictness, defaults and format gaps

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (Phase 1 plan approval)

## Context

Phase 1 implements the four document kinds. POLICY_SPEC shows many fields only as example values,
and leaves a few semantics open:
- how a plan stops a periodic CAN task it started
- what `serial.expect` saves
- action parameter constraints beyond `file`

ARCHITECTURE §11 also lists an `overcurrent` sim fault that POLICY_SPEC §3.2 did not. And default
pydantic/YAML behaviour would silently coerce values (`"12"` → 12.0, `yes` → 1) and keep the last
of two duplicate keys.

## Decision

1. **Strict validation.**
   - Models use `extra="forbid"`, `strict=True` and are frozen, so there is no implicit coercion.
   - Duplicate YAML mapping keys are an error.
   - Plans (untrusted agent input) may not use anchors/aliases and are capped at 256 KiB.
   - YAML 1.1 values that are probably mistakes get an error with a "quote it" hint: sexagesimal
     integers such as `18:00`, and dates.
   - Unquoted `on/off/yes/no` outside boolean fields produce a warning (CFG-9).
2. **Conservative defaults** where the spec shows only examples (POLICY_SPEC §6.5). For example,
   `runs.allow: false`, `runs.approval: always`, `runs.unattended: deny`, and `mode`/`principals`
   are required.
3. **Format gaps closed:**
   - In plans, `can.periodic_stop.task_id` refers to the step `id` of an earlier
     `can.periodic_start`.
   - `serial.expect` saves `.match` and `.latency_ms`.
   - Plans have variable scopes: setup / each case incl. recover / teardown.
   - Action param constraints are specified per type (POLICY_SPEC §3.3).
   - Rule fields apply only to their ops (POLICY_SPEC §6.1).
   - Device ids `actions`, `bench` and `dut` are reserved.
   - `overcurrent` is a sim ECU fault knob.
4. **Extra load-time checks:**
   - bench channels exist in the profile
   - relay indexes are unique
   - `connections` endpoints exist
   - `argv[0]` is in `allowed_executables`
   - plan deadline ≤ `runs.max_duration`
   - case instances ≤ `limits.max_cases`
5. **Layout additions:**
   - `config/types.py`, `ops.py`, `issues.py` and `canonical.py`
   - packaged `templates/`, kept byte-identical to `examples/` by a test

## Consequences

- Mistakes surface at load time with a path, line:col and hint, never as silently changed values.
  This is in the spirit of "deny, never clamp" (ADR-0004).
- Policies that omit `runs:` cannot start runs. The packaged examples set it explicitly.
- `tzdata` becomes a runtime dependency, so time zones resolve on Windows and DST rules match on
  every platform.
