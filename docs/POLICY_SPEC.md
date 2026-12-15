# BenchWarden: Configuration and Policy Specification (format v1)

This is the normative specification of the four YAML document kinds:

| Kind | Typical file | Owned by | Purpose |
|---|---|---|---|
| `Bench` | `bench.yaml` | Bench owner | What is physically there: devices, connections, safe state, declared actions |
| `DeviceProfile` | packaged `profiles/*.yaml` | Maintainers/community | Instrument model: ratings, command templates, protection capabilities |
| `Policy` | `policy.yaml` | Safety owner / lab lead | What principals may do: limits, interlocks, approvals, modes, windows |
| `Plan` | `plans/*.yaml` | Engineer or agent | A test run: setup, cases, teardown |

The pydantic models in `src/benchwarden/config/` implement this spec. The JSON Schemas under `schemas/` are generated from those models and must not be edited by hand.

---

## 1. Common conventions

- Every document has `kind:` and `version: 1`. Unknown top-level or nested fields are **errors** (`extra="forbid"`).
- **Units are SI:** volts (V), amperes (A), seconds. Field names carry no unit suffix except where noted (`*_ms`, `*_v`, `*_a`).
- **Durations** are strings: `"250ms"`, `"2s"`, `"15m"`, `"1h30m"`, `"14h"`. A bare number is rejected, to avoid unit ambiguity.
- **Identifiers** (device, channel, relay, action, case, step IDs) match `^[A-Za-z][A-Za-z0-9_-]{0,31}$`.
- **CAN IDs** are integers. YAML hex literals (`0x7E0`) and strings (`"0x7E0"`) are both accepted and normalized to int.
- **CAN data** is a hex string with optional spaces (`"02 10 01"`) or a list of ints 0–255. In patterns, `??` is a wildcard byte.
- **Booleans:** YAML 1.1 turns `on/off/yes/no` into booleans. BenchWarden uses real booleans for on/off state (`enabled: true`, `output: true`). The loader **warns** when an unquoted `on/off/yes/no` appears as a mapping key or string-typed value.
- **Errors** report file, YAML path (for example `devices.psu1.psu.set.limits.voltage.max`), line and column when available, and a fix hint.
- Each document has a **hash**: sha256 of its canonical JSON form after defaults are applied. It is recorded in the audit and reports.

## 2. Operation catalogue (canonical)

All layers use these names: policy rules, the executor, plan steps, MCP tools and audit records.

| Op | Device type | Class | Parameters (types) | Result | Energizing? |
|---|---|---|---|---|---|
| `psu.set` | psu | actuation | `channel` str, `voltage` float ≥0, `current_limit` float >0 | — | no (setpoint only) |
| `psu.output` | psu | actuation | `channel` str, `enabled` bool | — | `enabled:true` yes; `false` de-energizing |
| `psu.measure` | psu | read | `channel` str | `voltage`, `current` | — |
| `relay.set` | relay | actuation | `relay` str, `state` `open`/`closed` | — | yes if not the relay's safe position; de-energizing if it is |
| `relay.set_safe` | relay | safe-state only | `relay` str (optional; all if omitted) | — | de-energizing |
| `can.send` | can | actuation | `id` int, `data` hex/list, `extended` bool=false, `fd` bool=false, `brs` bool=false | — | no |
| `can.periodic_start` | can | actuation | `id`, `data`, `period_ms` int, `duration` duration? (auto-stop), `extended`, `fd` | `task_id` | yes |
| `can.periodic_stop` | can | actuation | `task_id` str | — | de-energizing |
| `can.periodic_stop_all` | can | safe-state only | — | — | de-energizing |
| `can.read` | can | read | `duration_ms` int, `max_frames` int, `ids` list of int or `{from,to}` (optional), `save_artifact` bool=false | frames (bounded), artifact? | — |
| `serial.write` | serial | actuation | `data` str, `newline` bool=true | — | no |
| `serial.read` | serial | read | `duration_ms` int, `max_bytes` int, `pattern` str? | `device_text`, matched? | — |
| `dmm.measure` | dmm | read | `point` str (a declared test point), `quantity` `dc_voltage` | `point`, `quantity`, `value` float, `unit` `V` | — (the meter never drives the point) |
| `action.run` | actions | actuation | `name` str, `params` object | exit code, artifact | per action `energizes` |
| `action.cancel_all` | actions | safe-state only | — | — | de-energizing |
| `run.start` | bench | actuation | plan hash, `unattended` bool, `deadline` duration | run id | — |
| `wait` | — | plan/safe-state only | `duration` duration | — | — |

**Plan-only observation steps:** `can.expect`, `can.expect_absent`, `serial.expect`, `assert` (see §8).

**De-energizing commands** (`psu.output enabled:false`, `relay.set` to the safe position, `can.periodic_stop`, and the safe-state-only ops) are **never denied by interlocks or `max_step`**. All other checks still apply, so an observer still cannot run them. Safe-state-only ops cannot be called by agents or plans.

## 3. `Bench` document

```yaml
kind: Bench
version: 1
name: sim-ecu-bench                  # required, identifier-like
description: Simulated ECU bench     # optional
timezone: Europe/Berlin              # optional; used for display
dut:                                 # optional, free-form metadata shown to agents
  name: Demo ECU (simulated)
  notes: Boots when KL30 is 9–16 V; heartbeat 0x100 every 100 ms
devices:                             # required, map id → device
  <device_id>:
    driver: sim.psu | scpi.psu | sim.relay | modbus.relay | sim.can | can | sim.serial | serial | sim.dmm | sim.ecu | sim.sensor_node
    profile: <profile id>            # required for psu drivers; optional otherwise
    connection: {...}                # driver-specific (see below)
    expect_identity: "<regex>"       # optional; matched against the identity query result
    allow_reads_when_disabled: false
    native_protection:               # psu only
      mode: required | unsupported   # default required
      ovp_margin_v: 0.5              # OVP = policy max voltage + margin
      ocp_margin_a: 0.2
      reverify_interval: 10m
    channels:                        # psu only: map channel id → {label}
      ch1: {label: KL30 supply}
    relays:                          # relay boards only: map relay id → {label, safe, index?}
      K1: {label: KL30 feed, safe: open, index: 0}
    points:                          # dmm only (required): map test point id → {label}
      TP_3V3: {label: +3V3 rail}     # points the meter reaches through its scanner (ADR-0025)
    dbc: path/to/file.dbc            # can only, optional (SHOULD: decoding for reads)
    sim: {...}                       # sim.* drivers only (see §3.2)
actions:                             # optional, map action name → declared action
  <name>:
    description: str
    argv: ["{python}", "-m", "tool", "--image", "{image}"]   # list; never a shell string
    params:                          # declared params; only these placeholders may appear in argv
      <param>: {type: file|string|int|float|enum, ...constraints}
    allowed_executables: ["{python}"]  # argv[0] must resolve to one of these
    env_allowlist: [PATH]            # env vars passed through (default: none + PATH)
    timeout: 120s
    energizes: false                 # if true, a running action counts as energized
connections:                         # optional, descriptive bench graph for agents (not enforced)
  - {from: psu1.ch1, to: relays.K1, note: "PSU feeds ECU KL30 via K1"}   # endpoints: device, device.channel,
  - {from: relays.K1, to: dut, note: "KL30"}                              # device.relay, or the reserved word `dut`
notifications:                       # optional (SHOULD): JSON POST on safety/approval/run events
  webhook_url: null                  # e.g. http://127.0.0.1:8080/hook or an ntfy/Slack-compatible endpoint
  events: [approval_requested, safe_state, latched, safe_state_failed, run_finished]
safe_state:                          # required
  steps:                             # ordered; only safe-state-capable ops (§2)
    - {op: can.periodic_stop_all, device: can0}
    - {op: action.cancel_all}
    - {op: psu.output, device: psu1, channel: ch1, params: {enabled: false}}
    - {op: wait, params: {duration: 200ms}}
    - {op: relay.set_safe, device: relays}      # all relays to their declared safe position
  step_timeout: 2s
  retries: 2
```

### 3.1 Connection fields by driver

| Driver | Connection fields |
|---|---|
| `scpi.psu` | `resource` (VISA string, e.g. `TCPIP0::192.168.1.50::INSTR`), `timeout` (default 2s), `backend` (`@py` default, `@ivi`) |
| `can` | `interface` (`socketcan`, `vector`, `pcan`, `kvaser`, `virtual`, …), `channel`, `bitrate`, `fd` bool, `data_bitrate`, `app_name` (vector) |
| `serial` | `port`, `baudrate`, `timeout` |
| `modbus.relay` | `transport` (`rtu`/`tcp`), `port` or `host`, `unit_id`, `coil_base` |
| `sim.*` | none, or `channel` for `sim.can` (python-can virtual channel name) |

There is no real meter driver yet: the profile format is PSU-only, so a SCPI meter needs a new profile type first (ADR-0025).

### 3.2 Simulator devices (`sim.ecu`)

```yaml
  ecu:
    driver: sim.ecu                  # a "world" device: no operations, not referenced by policy
    sim:
      can: can0
      power: {psu: psu1, channel: ch1, relay: relays.K1}
      serial: dut_console            # optional sim.serial device for boot logs
      boot_delay: 200ms
      heartbeat_id: 0x100
      heartbeat_period: 100ms
      diag_request_id: 0x7E0
      diag_response_id: 0x7E8
      operating_voltage: {min: 9.0, max: 16.0}
      idle_current_a: 0.12
      run_current_a: 0.35
      faults:                        # all optional
        seed: 7                      # RNG seed for the random fault knobs
        brownout_below_v: 9.5        # below this supply voltage, boots can fail...
        brownout_fail_every: 3       # ...deterministically: every Nth power-on below the threshold fails (0 = off)
        brownout_fail_rate: 0.0      # ...or randomly with this probability per power-on (uses seed)
        no_boot: false
        stuck_heartbeat: false
        overcurrent: false           # draws more than the PSU current limit after boot (ARCHITECTURE §11)
```

The simulator's behaviour is fixed by ADR-0016:
- `overcurrent` makes a running ECU demand 1.2 × the PSU current limit.
- A failed (brown-out) boot prints `BROWNOUT RESET` and stays silent until the next power cycle.
- Diagnostics are a minimal UDS subset on `diag_request_id` → `diag_response_id`.

### 3.2.1 Simulated board (`sim.sensor_node`)

```yaml
  snb:
    driver: sim.sensor_node          # a "world" device: no operations, not referenced by policy
    sim:
      power: {psu: psu1, channel: ch1}   # optional relay: relays.K1
      serial: console                # optional sim.serial device on the board's debug UART
      dmm: dmm1                      # optional sim.dmm whose points probe the board
      seed: 7                        # seed of the small, deterministic measurement noise
      variant: rev-b                 # board revision it behaves as: rev-b (default) or rev-c
```

The board is the SN-B sensor node of `examples/sensor-node-bench`, as assembled. Only its wiring is configured; its behaviour is fixed in `drivers/sim/sensor_node.py` (ADR-0025), so the bench files do not reveal what a validation has to find. It offers the test points `TP_VIN`, `TP_5V0`, `TP_3V3` and `TP_GND` to its meter. A meter point it does not offer is a load-time warning and a `DRIVER_PROTOCOL_ERROR` when read. The UART answers one command per line (`selftest`, `mode active`, `mode idle`); input that arrives while the board is off or booting is lost.

`variant` selects the board revision the model behaves as. The board validator switches it while the bench runs when the revision it validates declares another one in `revisions/<label>/simulator.json` (an audited `admin` record `sim_variant`; refused while a run is busy). `benchwarden serve --sim-variant rev-c` starts the board as that variant without changing the bench file; `benchwarden board run` uses it for its own server.

Tests can change every fault at runtime (`ecu.faults`). They also have per-device knobs (`hang`, `timeout`, `wrong_identity`, `ovp_readback_mismatch`, `protection_off`, `bus_error`) through `SimWorld.set_fault()`.

### 3.3 Reserved ids, references and action parameters

- Device ids `actions`, `bench` and `dut` are **reserved**. They name the declared-actions pseudo-device (policy), the derived state key `bench.energized`, and the DUT endpoint in `connections`.
- `connections` endpoints must exist: a device, `device.channel`, `device.relay`, `device.point` (a meter's test point), or `dut`.
- PSU channels declared in the bench must exist in the device profile. Relay `index` values are unique per board.
- Declared action parameter types and their constraints (ADR-0013):

  | `type` | Constraints |
  |---|---|
  | `file` | `allowed_dirs` (required, relative to the bench dir), `extensions` (optional), `must_exist` (default false) |
  | `string` | `pattern` (optional regex, ≤ 200 chars, full match), `max_length` (default 256), `allow_leading_dash` (default false) |
  | `int`, `float` | `min`, `max` (optional, inclusive); a `float` value must be finite (no NaN or infinity) |
  | `enum` | `values` (required, list of strings) |

  Every param also takes `description` (optional) and `required` (default true). `argv[0]` must appear literally in `allowed_executables`.

  **Option injection.** A param value lands in argv as an element of its own, so a value such as `--output=/etc/passwd` would reach the tool as an option. A `string` value that starts with `-` is therefore refused (`INVALID_PARAMS`, by the policy engine and again by the action runner) unless the param declares `allow_leading_dash: true`; only set it for a tool that cannot be steered by an extra option (for example one that takes `--` before the value). Numbers can be negative (`-5`) only if the param has no `min` or a negative one; cross-validation rule 9 warns about those, so set `min: 0` or call a wrapper script that passes the value safely.

### 3.4 Built-in placeholders for actions

`{python}` (current interpreter), `{data_dir}`, `{bench_dir}`. Declared params are substituted as **whole argv elements only**: `"--image={image}"` is not allowed; use `["--image", "{image}"]`. File params are resolved to absolute paths after they pass the `allowed_dirs` and `extensions` checks.

## 4. `DeviceProfile` document

```yaml
kind: DeviceProfile
version: 1
id: generic_scpi_psu
type: psu
vendor: Generic
model: SCPI-99 power supply
verified: false                      # true only after a maintainer tested on real hardware
ratings: {voltage_max: 30.0, current_max: 3.0}
channels: [ch1]                      # channel ids; index = position (1-based in templates)
identity: {query: "*IDN?"}
scpi:
  select_channel: null               # e.g. "INST:NSEL {index}"; sent before channel ops if set
  set_voltage: "VOLT {value:.4f}"
  get_voltage_setpoint: "VOLT?"
  set_current: "CURR {value:.4f}"
  get_current_setpoint: "CURR?"
  output_on: "OUTP ON"
  output_off: "OUTP OFF"
  get_output: "OUTP?"                # must return 1/0 or ON/OFF
  measure_voltage: "MEAS:VOLT?"
  measure_current: "MEAS:CURR?"
  set_ovp: "VOLT:PROT {value:.4f}"
  get_ovp: "VOLT:PROT?"
  enable_ovp: "VOLT:PROT:STAT ON"    # switches OVP on; sent after the level (ADR-0039)
  get_ovp_enabled: "VOLT:PROT:STAT?" # must return 1/0 or ON/OFF
  set_ocp: null
  get_ocp: null
  enable_ocp: null
  get_ocp_enabled: null
  get_protection_tripped: null       # e.g. "VOLT:PROT:TRIP?"
native_protection:
  ovp: true
  ocp: false
  ovp_always_on: false               # true only if the manual says OVP cannot be switched off
  ocp_always_on: false
  readback_tolerance_v: 0.05
  readback_tolerance_a: 0.02
```

Rules:
- `scpi` is required when the profile is used with the `scpi.psu` driver and may be `null` for simulator profiles. `verified: true` is allowed only for simulator profiles or after the hardware protocol in `TEST_PLAN.md` §7.
- Policy limits must not exceed `ratings` (load-time error).
- A level does not switch a protection on. With `ovp: true`, a profile with `scpi` templates needs `enable_ovp` and `get_ovp_enabled`, or `ovp_always_on: true`; giving both, or neither, is a load-time error. The same holds for OCP. `enable_*` templates must not contain `{value}` (ADR-0039).
- If the bench sets `native_protection.mode: required` but the profile lacks `ovp: true` → load-time error.
- Templates use Python `str.format` with only `{value}` and `{index}`. Any other field is a load error.

## 5. Bench state keys

These keys are used by interlocks, `bench_status` and the audit.

| Key pattern | Type | Source |
|---|---|---|
| `<psu>.<ch>.output` | bool | commanded, read back |
| `<psu>.<ch>.voltage` | float (setpoint) | commanded, read back |
| `<psu>.<ch>.current_limit` | float | commanded, read back |
| `<psu>.<ch>.voltage_meas` / `.current_meas` | float | last measurement |
| `<relay_dev>.<relay>` | `open`/`closed` | commanded (read back where supported) |
| `<can>.periodic_tasks` | int | runtime |
| `actions.running` | int | runtime |
| `actions.energizing` | int | runtime: running actions whose declaration has `energizes: true` (ADR-0014) |
| `bench.energized` | bool | derived |

Meters (`dmm`) have no state keys: a reading is returned, audited and saved in plan variables, never kept (ADR-0025).

Every key may be **unknown**: at start before read-back, after a driver error, or after reconnect. The runtime counters (`<can>.periodic_tasks`, `actions.*`) are owned by the server process, so they start at a known 0. `bench.energized` is three-valued: true if anything is definitely energized, false if everything is definitely safe, otherwise unknown. Where a yes/no answer is needed (lease expiry), unknown counts as energized.

## 6. `Policy` document

```yaml
kind: Policy
version: 1
name: sim-bench-policy
mode: assisted                       # observe | assisted | autonomous   (changeable by admin at runtime)

principals:                          # every principal that can authenticate
  stdio-agent:  {kind: agent, role: operator}
  claude-agent: {kind: agent, role: operator}
  lab-admin:    {kind: human, role: admin}

session:
  lease_ttl: 120s
  latch_on: [lease_expired_energized, run_deadline, manual_agent]
  # driver_fault, audit_unavailable, monitor_violation ALWAYS latch (not configurable)

approvals:
  command_ttl: 15m                   # approval must be used within this time
  plan_ttl: 60m                      # plan approval must be used (run started) within this time

time_windows:
  timezone: Europe/Berlin
  windows:
    nights_and_weekends:
      - {days: [mon, tue, wed, thu, fri], from: "18:00", to: "07:00"}   # wraps midnight
      - {days: [sat, sun], from: "00:00", to: "24:00"}
    lab_hours:
      - {days: [mon, tue, wed, thu, fri], from: "08:00", to: "18:00"}

runs:
  allow: true
  max_duration: 14h
  unattended: allow                  # allow | deny
  approval: auto                     # auto | always   (see §7.4)
  windows: []                        # empty = any time; else window names where unattended runs may start
  cap_deadline_to_window_end: false
  on_infrastructure_error: abort     # abort | continue

monitor:                             # SHOULD (measurement monitor)
  enabled: true
  interval: 1s
  voltage_tolerance: 0.3             # V above the policy max before a violation

limits:                              # global safety/usability limits
  max_tool_output_bytes: 32768
  max_plan_steps: 20000
  max_cases: 2000
  max_read_duration: 10s             # can.read / serial.read

devices:                             # device id → op → rule.  Anything absent is DENIED.
  psu1:
    psu.measure: {allow: true}
    psu.set:
      allow: true
      channels: [ch1]                # optional; default: all channels
      limits:
        voltage: {min: 0.0, max: 14.5}
        current_limit: {min: 0.05, max: 3.0}
      max_step: {voltage: 6.0}       # max |new - current commanded| per command while output is on
      rate_limit: {max: 60, per: 60s}
    psu.output:
      allow: true
      rate_limit: {max: 60, per: 60s}
  relays:
    relay.set:
      allow: true
      relays:                        # per-relay rules; relays absent here are DENIED
        K1: {allow: true}
        K2: {allow: true}
        K3: {allow: false}
        K4: {allow: true, approval: always, unattended: deny}
  can0:
    can.read: {allow: true}
    can.send:
      allow: true
      ids: [{from: 0x7E0, to: 0x7E7}, {from: 0x200, to: 0x2FF}]
      extended: false
      fd: false
      max_dlc: 8
      rate_limit: {max: 50, per: 1s}
      payload_rules:                 # first match wins; matched on id + data prefix
        - {id: 0x7E0, data_prefix: "02 10 02", allow: false, note: "No programming session"}
        - {id: 0x7E0, data_prefix: "02 11", approval: always, note: "ECU reset needs approval"}
    can.periodic_start:
      allow: true
      ids: [{from: 0x200, to: 0x2FF}]
      min_period_ms: 10
      max_tasks: 4
    can.periodic_stop: {allow: true}
  dmm1:
    dmm.measure:
      allow: true
      points: [TP_VIN, TP_3V3]       # optional; default: every point declared on the bench
  actions:                           # the reserved device id for declared actions
    action.run:
      allow: true
      actions:
        flash_ecu: {allow: true, approval: always}

interlocks:
  - id: no-short-while-powered
    description: The load-short fixture relay K4 must never be closed while PSU output is on
    forbid:
      all:
        - {state: relays.K4, eq: closed}
        - {state: psu1.ch1.output, eq: true}
  - id: ignition-needs-battery
    description: KL15 (K2) may only be closed when KL30 (K1) is closed
    require:
      when: [{state: relays.K2, eq: closed}]
      then: [{state: relays.K1, eq: closed}]
```

### 6.1 Rule fields (any op rule)

| Field | Type | Default | Meaning |
|---|---|---|---|
| `allow` | bool | false | Explicit permission (default deny) |
| `limits` | map param → `{min,max}` | — | Inclusive numeric bounds; out of range → `LIMIT_EXCEEDED` (never clamped) |
| `max_step` | map param → float | — | Max absolute change versus the current commanded value, enforced **only while the channel output is on** (setpoint changes with output off are free within `limits`); unknown current value or unknown output state → `UNKNOWN_STATE` |
| `rate_limit` | `{max: int, per: duration}` | none | Token bucket per (principal, device, op) |
| `approval` | `never` / `always` | `never` | `always` → `approval_required` unless a valid approval (command or covering plan) is supplied |
| `unattended` | `allow` / `deny` | `allow` | May this op run inside an unattended run? |
| `windows` | list of window names | [] (any time) | Op only allowed inside these windows |
| `channels` | list | all | psu: allowed channels |
| `relays` | map relay → `{allow, approval, unattended}` | — | relay: per-relay rules; absent relays denied |
| `points` | list | all | dmm.measure: allowed test points. A point the meter does not declare is `UNKNOWN_DEVICE` (`bench.devices.<dmm>.points.<point>`); a declared point outside the list is `NOT_ALLOWED` (`devices.<dmm>.dmm.measure.points`) |
| `ids` | list of int or `{from,to}` | — | can: allowed arbitration ids (inclusive) |
| `extended`, `fd` | bool | false | can: whether extended ids / CAN FD frames are allowed |
| `max_dlc` | int | 8 (64 if fd) | can: max payload length |
| `payload_rules` | list | [] | can: `{id, data_prefix, allow?, approval?, note}`; first match (by id and data prefix) wins. `allow: false` denies the frame; `approval` replaces the base rule's approval in either direction. A payload rule cannot widen the base rule: the frame must still pass `allow`, `ids`, the flags and `max_dlc` (ADR-0014) |
| `min_period_ms`, `max_tasks` | int | 10, 4 | can.periodic_start |
| `actions` | map action → `{allow, approval, unattended}` | — | action.run: per-action rules; absent actions denied |

Applicability (ADR-0013):
- `allow`, `approval`, `unattended`, `windows` and `rate_limit` apply to every op.
- `limits` keys must be numeric parameters of the op.
- `max_step` is only valid on `psu.set`.
- The fields marked psu/relay/can/dmm.measure/action.run above are only valid on those ops.

A rule that can allow nothing is loaded with a warning: `relay.set` without `relays`, `can.send`/`can.periodic_start` without `ids`, or `action.run` without `actions`. Policy op keys are the agent-callable ops of §2 (not `run.start`, `wait` or safe-state-only ops), and each must match the device type.

### 6.2 Roles

| Role | May |
|---|---|
| `observer` | Read ops, `bench_describe`, `bench_status`, `policy_check`, `plan_validate`, run/report reads, `bench_safe_state` (the e-stop is never gated by role; ADR-0011) |
| `operator` | Everything `observer` may + actuation ops + `run.start` + `run_abort` of own runs + `session_release` |
| `admin` | Admin API: approve/deny, reset latch, mode change, policy reload, force lock release, abort any run, tokens. Read ops are allowed; actuation and `run.start` are denied `ROLE_FORBIDS` (separation of duties, ADR-0014) |

Validation: a principal with `kind: agent` must not have `role: admin` (load error). A principal not declared in the policy is denied every operation. The engine takes the role from the current policy, so a change takes effect at the next command.

### 6.3 Interlocks

- **`forbid: {all: [conditions]}`:** the projected state must not satisfy all conditions at once.
- **`require: {when: [conditions], then: [conditions]}`:** whenever every `when` condition holds, every `then` condition must hold.
- **Condition:** `{state: <key>, <op>: <value>}` with op ∈ `eq, ne, lt, le, gt, ge, in`.
- **Three-valued logic (true / false / unknown).** A condition on an unknown key is *unknown*.
  - `forbid` is **violated** unless `all` is definitely false.
  - `require` is **violated** if `when` is true or unknown **and** `then` is false or unknown.
  - Violation with only unknowns involved → `UNKNOWN_STATE`; otherwise `INTERLOCK`.
- Interlocks are evaluated on the **projected** state (current state with the command applied) and only for **energizing or neutral** actuation commands. De-energizing commands are exempt (§2).
- Every interlock is evaluated, not only those that mention keys the command changes. Every violated interlock is reported. So a neutral command such as `can.send` is denied `UNKNOWN_STATE` while an interlock it would leave in force depends on an unknown key. The reason names the unknown keys. A comparison whose value types do not fit is also unknown, never a silent pass.
- Load-time validation: every key referenced must exist for the bench (device, channel, relay), and value types must match the key type.

### 6.4 Time windows

- A window is a list of entries `{days, from, to}`. `from`/`to` are `HH:MM` local time in `time_windows.timezone`; `to: "24:00"` means end of day.
- If `from > to`, the entry wraps midnight and `days` names the day the interval **starts**.
- Intervals are half-open: `from` is inside, `to` is outside.
- DST: intervals are evaluated in local wall time with `zoneinfo`. Non-existent local times are skipped: a boundary inside a DST gap moves to the first time that exists after the gap. Ambiguous times use the first occurrence (`fold=0`), for both `from` and `to`.
- A window referenced without `time_windows.timezone` is never active (fail closed).

### 6.5 Defaults

Where this spec shows only an example value, these defaults apply (conservative, per default deny; ADR-0013):

| Field | Default |
|---|---|
| `mode`, `principals` | required (no default) |
| `session.lease_ttl` / `session.latch_on` | `120s` / `[lease_expired_energized, run_deadline, manual_agent]` |
| `approvals.command_ttl` / `plan_ttl` | `15m` / `60m` |
| `time_windows` | none; `timezone` is required whenever windows are defined |
| `runs.allow` | `false` |
| `runs.max_duration` | `14h` |
| `runs.unattended` | `deny` |
| `runs.approval` | `always` |
| `runs.windows` | `[]` |
| `runs.cap_deadline_to_window_end` | `false` |
| `runs.on_infrastructure_error` | `abort` |
| `monitor` | `enabled: true`, `interval: 1s`, `voltage_tolerance: 0.3` |
| `limits` | `max_tool_output_bytes: 32768`, `max_plan_steps: 20000`, `max_cases: 2000`, `max_read_duration: 10s` |
| Bench `actions.*.timeout` | `120s` |
| Bench `actions.*.env_allowlist` | `[PATH]` |
| Bench `actions.*.energizes` | `false` |
| Plan `unattended` | `false` |
| Plan `deadline` | none: `run_start` uses its own `deadline`, or else `runs.max_duration` |
| Plan `defaults.step_timeout` | `5s` |
| Plan case `repeat` | `1` |
| Plan `on_failure.retry` | `0` |

All documents are validated **strictly**: there is no implicit type coercion (a quoted `"12"` is not a number, `yes` is not `1`). Duplicate mapping keys are an error. Plans may not use YAML anchors/aliases, and a plan file is at most 256 KiB.

## 7. Evaluation semantics

### 7.1 Order

As specified in `ARCHITECTURE.md` §7: bench gates → control lock → role → mode → rule lookup → params → limits/max_step → op-specific → rate limit → windows → unattended → interlocks → approval → allow. The first deny ends evaluation. Within one step, reasons accumulate: for example, two exceeded limits give two reasons.

Details of each step (ADR-0014):
- **Gates and lock:** `LATCHED`, `SAFE_STATE_FAILED`, `SAFING` and `BOOTING` block actuation only; reads pass. A disabled device also blocks reads unless the bench sets `allow_reads_when_disabled`; a valid de-energizing command (output off, a relay to its safe position, stopping periodic frames) stays allowed on a disabled device (ADR-0017). The control lock applies to actuation only, and a free lock passes.
- **Rule lookup and params:** channel, relay and action checks run right after parameter validation. CAN frame sanity is `INVALID_PARAMS`: a standard id above 0x7FF without `extended`, `brs` without `fd`, more than 8 bytes in a classic frame, an invalid CAN FD length. So is `serial.write` data over 4 KiB.
- **`max_step`:** applies to increases and decreases, and is checked against the output state before the command.

**Eval modes:**
- `execute` (a command about to run): takes a rate-limit token. The new bucket is returned only for an allow, and the executor commits it.
- `check` (`policy_check`): the same checks, no token.
- `preflight`: also skips the bench gates, the control lock and rate limits, and evaluates windows at the planned start. Starting the run (`run.start`) meets all of them.

### 7.2 Decision object

```json
{
  "outcome": "deny",
  "reasons": [
    {
      "code": "LIMIT_EXCEEDED",
      "message": "psu1.ch1 voltage 24.0 V is above the policy maximum of 14.5 V",
      "rule_id": "devices.psu1.psu.set.limits.voltage.max",
      "details": {"param": "voltage", "requested": 24.0, "max": 14.5}
    }
  ],
  "policy_hash": "sha256:…",
  "evaluated_at": "2026-10-01T18:02:11.204512Z"
}
```

`rule_id` is a dotted path into `policy.yaml` (ADR-0010); list indexes are path segments (`devices.can0.can.send.payload_rules.0`). Reasons that no policy rule caused use reserved prefixes (ADR-0014): `runtime.*` (latch, safing, disabled device, control lock, approval, state), `bench.*` (devices, channels, relays and actions that are not on the bench, action params) and `catalogue.*` (unknown ops, safe-state-only ops, parameter schemas). `details` may carry a `hint`.

### 7.3 Modes

| Mode | Read ops | Actuation ops | `run.start` |
|---|---|---|---|
| `observe` | allowed (per rules) | **denied** `MODE_FORBIDS` | **denied** (`plan_validate` still works) |
| `assisted` | allowed | allowed per rules; `approval: always` ops need approval | **always needs plan approval** |
| `autonomous` | allowed | allowed per rules; `approval: always` ops need approval | allowed without approval if preflight passes and no step needs approval (else plan approval) |

In every mode:
- `runs.allow: false` denies `run.start` (`NOT_ALLOWED`).
- `runs.unattended: deny` denies unattended runs.
- A non-empty `runs.windows` lets an **unattended** run start only inside those windows (`OUTSIDE_TIME_WINDOW`). The windows are not re-checked per step. Attended runs ignore them (ADR-0014).
- A `deadline` above `runs.max_duration` is `LIMIT_EXCEEDED`.
- `runs.approval: always` always needs plan approval.

Only an admin can change the mode at runtime (`benchwarden mode set`). The change is audited and does not persist across restarts unless written to `policy.yaml`.

### 7.4 Approvals

- **Command approval:** requested when a command evaluates to `approval_required`. It is bound to `request_hash` and the requesting principal. The agent re-issues the identical call with `approval_id`. At that point the executor checks that the approval is approved, unused, unexpired, and matches the hash and principal. The full policy is then re-evaluated (the approval satisfies only the approval step). The approval is marked used **before** dispatch.
- **Plan approval:** requested at `run.start` when needed (mode `assisted`, or `runs.approval: always`, or any expanded step with `approval: always`). The run is created in status `pending_approval`. The approval is bound to `plan_hash` plus `unattended` plus `deadline`, and it covers every step of that expanded plan. When a human approves, the pending run is **re-validated (preflight) and queued automatically**; the agent does not need to stay connected. If it is not approved within `approvals.plan_ttl`, the run becomes `rejected`.
- **Approval sources:** the op rule, a relay or action sub-rule, and a matching CAN payload rule (which replaces the op rule's setting). A supplied approval reference that is invalid (expired, used, mismatched, denied) is `APPROVAL_INVALID`, even for a command that would not need approval.
- **Rules:** approve/deny only via the admin API. The approver must be a human admin principal and must not be the requester. Expired approvals become `expired`. Every state change is audited.

### 7.5 Rate limits

Token bucket per (principal, device, op): capacity `max`, refill `max/per`. Runs use the principal `run:<run_id>`. `policy_check` and preflight do not consume tokens, but preflight **warns** when the plan's estimated command rate (from its waits and timeouts) would exceed a rule's rate limit, because the step would then be denied `RATE_LIMITED` at execution.

## 8. `Plan` document

```yaml
kind: Plan
version: 1
name: ecu-startup-regression
description: Power-cycle the ECU at three supply voltages and verify heartbeat
dut: {firmware: "4.2.1"}             # free metadata; used by reports and run_compare
unattended: true
deadline: 2h
defaults: {step_timeout: 5s}
capture:
  can: [can0]                        # CAN trace per case instance (BLF and/or ASC)
  psu: [{device: psu1, channel: ch1, interval: 200ms}]   # CSV sampling per case instance
on_infrastructure_error: abort       # overrides policy.runs default if stricter
setup:
  - id: flash
    action.run: {name: flash_ecu, params: {image: firmware/fw-4.2.1.hex}}
    timeout: 120s
  - relay.set: {device: relays, relay: K1, state: closed}
cases:
  - id: startup
    description: Power on, expect heartbeat within 500 ms, check idle current
    matrix: {voltage: [9.0, 12.0, 14.0]}
    repeat: 3
    steps:
      - psu.set: {device: psu1, channel: ch1, voltage: "{voltage}", current_limit: 2.0}
      - id: power_on
        psu.output: {device: psu1, channel: ch1, enabled: true}
      - id: heartbeat
        can.expect: {bus: can0, id: 0x100, within: 500ms, save_as: hb}
      - wait: {duration: 1s}
      - psu.measure: {device: psu1, channel: ch1, save_as: idle}
      - assert: {var: idle.current, lt: 0.5, message: Idle current too high}
      - psu.output: {device: psu1, channel: ch1, enabled: false}
      - wait: {duration: 500ms}
    on_failure:
      retry: 1
      recover:
        - psu.output: {device: psu1, channel: ch1, enabled: false}
        - wait: {duration: 2s}
teardown:
  - psu.output: {device: psu1, channel: ch1, enabled: false}
  - relay.set: {device: relays, relay: K1, state: open}
```

### 8.1 Step syntax

A step is a mapping with **exactly one op key** plus optional `id`, `timeout`, `name`. Op keys:
- any actuation or read op from §2, with params as in the table plus `device`, or `bus`/`port` for can/serial (alias of `device`)
- or the plan-only observation steps:

| Step | Params | Semantics |
|---|---|---|
| `wait` | `duration` | Sleep (best-effort timing) |
| `psu.measure` | `device`, `channel`, `save_as`? | Saves `<save_as>.voltage`, `<save_as>.current` |
| `dmm.measure` | `device`, `point`, `quantity` (`dc_voltage`), `save_as`? | Saves `<save_as>.value`; without `save_as`, `<id>.value` under the step's own `id` (ADR-0025) |
| `can.expect` | `bus`, `id`, `within`, `data` pattern?, `min_count`=1, `save_as`? | Pass if matching frame(s) arrive within the window; saves `.count`, `.latency_ms`, `.data` |
| `can.expect_absent` | `bus`, `id`, `during` | Fails if any matching frame arrives |
| `serial.expect` | `port`, `pattern` (regex ≤ 200 chars), `within`, `save_as`? | Pass on match; input bounded to 64 KiB; saves `.match` (matched text, untrusted device text) and `.latency_ms` |
| `assert` | `var`, one of `eq,ne,lt,le,gt,ge,in`, `message`? | Compares a saved variable; no expressions |

- In a plan, `can.periodic_stop.task_id` names the `id` of an earlier `can.periodic_start` step in the same scope (ADR-0013).
- **Variable scopes:**
  - `setup`
  - each case (its `steps` plus `on_failure.recover`)
  - `teardown`

  `save_as` names and step ids are unique within a scope; the step id a `dmm.measure` step saves under counts as a `save_as` name. `assert.var` (`<save_as>.<field>`) refers to a variable saved earlier in the same scope.

### 8.2 Templating and expansion

- Only `"{var}"` placeholders whose names are matrix variables, substituted as whole values. No arithmetic, no expressions.
- Expansion: cartesian product of matrix values × `repeat`. Order: matrix combinations in declaration order (the first variable varies slowest), each combination repeated `repeat` times consecutively. Case instance name: `startup[voltage=9.0]#2`.
- Limits come from `policy.limits.max_plan_steps` / `max_cases`.

### 8.3 Results and classification

| Status | Meaning |
|---|---|
| `passed` | All steps ok |
| `failed` | An assertion or expectation failed (likely DUT behaviour) |
| `flaky` | Failed, then passed on retry |
| `error` + `infrastructure` | Driver/device error, recovery failure |
| `error` + `timeout` | A step exceeded its timeout |
| `error` + `policy_denied` | Step denied at execution |
| `skipped` | Not executed (run aborted / deadline) |
| `aborted` | Interrupted by abort or deadline |

## 9. Cross-validation rules (load time)

1. Policy references only existing devices, channels, relays, meter points and actions. Simulated world devices (`sim.ecu`, `sim.sensor_node`) cannot be referenced.
2. Policy numeric limits ≤ profile ratings; `min ≤ max`; `max_step > 0`; an allowed `psu.set` must set `limits.voltage.max` and `limits.current_limit.max` (an error since ADR-0022: the engine never falls back to the rating). Warning when a `native_protection: required` channel's OVP/OCP target (max, or the rating if no max, plus the margin) is above the rating (ADR-0016).
3. Every relay declares `safe: open|closed`.
4. `safe_state.steps` contains only safe-state-capable ops and references existing devices; every PSU channel and every relay device is covered (warning if not).
5. `native_protection.mode: required` requires profile `ovp: true`.
6. Agent principals cannot be admin; at least one human admin must exist (warning if none).
7. Interlock keys exist and value types match.
8. Window names referenced in `runs.windows` and op rules exist.
9. Action argv placeholders ⊆ declared params ∪ built-ins; `allowed_executables` non-empty; no `.bat`/`.cmd` executables (cmd.exe would parse the parameters; also refused at run time when the resolved executable is one, ADR-0022). Warning when an `int`/`float` param used in argv has no `min` or a negative `min`: a negative number is its own argv element and can be read as a command-line option (§3.3).
10. Plans:
    - ops and devices exist, and each op matches its device type; a `dmm.measure` point is declared on the meter
    - matrix variables used are declared
    - `save_as` names are unique per scope
    - `assert.var` refers to a previously saved var
    - action params match the declared action
    - the plan `deadline` is ≤ `runs.max_duration`
    - the number of case instances is ≤ `limits.max_cases`
11. A `sim.sensor_node` is wired to an existing PSU channel (and relay), `sim.serial` and `sim.dmm`; a point of its meter that the board does not offer is a warning (ADR-0025).
12. `expect_identity` only on devices whose driver can report an identity: `sim.psu`, and `scpi.psu` with an identity query in its profile (ADR-0016).

The additional checks of §3.3 and §6.1 are also run at load time.

## 10. Versioning

`version: 1` is this document. Breaking changes bump the version, and the loader supports N and N-1 with a migration hint. Until v1.0 of BenchWarden, the format may change with a CHANGELOG entry.
