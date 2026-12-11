# Validation report: SN-B Sensor Node, revision B

Generated 2026-11-09 08:00:00 UTC · run `run_test0001` · bench sensor-node-bench · planned by FAKE MODEL

> **FAKE MODEL.** The test basis, the plan and the hypotheses come from canned answers for the SN-B board, not from Claude. The measurements and verdicts are real results from the bench.

## Summary

| Requirements | ✓ PASS | ✕ FAIL | ? NOT TESTED |
|---:|---:|---:|---:|
| 12 | 9 | 2 | 1 |

- Documents: `docs/requirements.md` (sha256:aaaaaaaa…)
- Bench: sensor-node-bench (`examples/sensor-node-bench/bench.yaml`), policy `examples/sensor-node-bench/policy.yaml`
- Plan: `snb-revB-validation` (sha256:bbbbbbbb…)
- Run: `run_test0001` completed in 42.0 s
- Plan approval: `apr_12345678` demo: auto-approved through the admin API

## Requirement traceability

Verdicts are deterministic: each comes from BenchWarden's step results compared with the limits. Evidence: run id · plan steps · audit sequence numbers.

| Requirement | Criterion | Limit | Measured | Verdict | Evidence |
|---|---|---|---|---|---|
| REQ-PWR-01 Input voltage range | REQ-PWR-01a (VIN 9.0 V) | “SN-B boot ok” within 1000 ms | matched after 212 ms | ✓ PASS | run_test0001 · boot_9v, boot_16v · audit #106, #113 |
|  | REQ-PWR-01b (VIN 16.0 V) | “SN-B boot ok” within 1000 ms | matched after 212 ms | ✓ PASS |  |
| | **REQ-PWR-01 overall** | | | **✓ PASS** | |
| REQ-PWR-02 5 V rail at nominal | REQ-PWR-02a (VIN 12.0 V) | 4.85 V to 5.15 V | 5.012 V | ✓ PASS | run_test0001 · v5v0_min, v5v0_max · audit #121 |
| REQ-PWR-03 3.3 V rail at nominal | REQ-PWR-03a (VIN 12.0 V) | 3.20 V to 3.40 V | 3.170 V | ✕ FAIL | run_test0001 · v3v3_min · audit #131 |
| REQ-PWR-04 Idle input current | REQ-PWR-04a (VIN 12.0 V, idle mode) | ≤ 40.0 mA | 31.2 mA | ✓ PASS | run_test0001 · i_idle_max · audit #142 |
| REQ-PWR-05 Active input current | REQ-PWR-05a (VIN 12.0 V, active mode) | ≤ 90.0 mA | 71.8 mA | ✓ PASS | run_test0001 · i_active_max · audit #154 |
| REQ-PWR-06 Rails at minimum input | REQ-PWR-06a (VIN 9.0 V) | 4.85 V to 5.15 V | 0.012 V | ✕ FAIL | run_test0001 · v5v0_9v_min · audit #163 |
|  | REQ-PWR-06b (VIN 9.0 V) | 3.20 V to 3.40 V | — | ? NOT TESTED |  |
|  | REQ-PWR-06c (VIN 9.0 V, active mode, checked after 2 s in active mode) | “SELFTEST PASS” within 1000 ms | — | ? NOT TESTED |  |
| | **REQ-PWR-06 overall** | | | **✕ FAIL** | |
| REQ-PWR-07 Rails at maximum input | REQ-PWR-07a (VIN 16.0 V) | 4.85 V to 5.15 V | 5.012 V | ✓ PASS | run_test0001 · v5v0_16v_min, v5v0_16v_max, v3v3_16v_min, v3v3_16v_max · audit #171, #174 |
|  | REQ-PWR-07b (VIN 16.0 V) | 3.20 V to 3.40 V | 3.297 V | ✓ PASS |  |
| | **REQ-PWR-07 overall** | | | **✓ PASS** | |
| REQ-BOOT-01 Boot message | REQ-BOOT-01a (VIN 12.0 V) | “SN-B boot ok” within 500 ms | matched after 212 ms | ✓ PASS | run_test0001 · boot · audit #183 |
| REQ-SNS-01 Selftest command | REQ-SNS-01a (VIN 12.0 V) | “SELFTEST PASS” within 1000 ms | matched after 212 ms | ✓ PASS | run_test0001 · selftest · audit #192 |
| REQ-SNS-02 Mode commands | REQ-SNS-02a (VIN 12.0 V) | “MODE ACTIVE” within 1000 ms | matched after 212 ms | ✓ PASS | run_test0001 · ack_active, ack_idle · audit #201, #203 |
|  | REQ-SNS-02b (VIN 12.0 V) | “MODE IDLE” within 1000 ms | matched after 212 ms | ✓ PASS |  |
| | **REQ-SNS-02 overall** | | | **✓ PASS** | |
| REQ-FW-01 Firmware release | REQ-FW-01a (VIN 12.0 V) | “SN-B fw 2.1.0” within 1000 ms | matched after 212 ms | ✓ PASS | run_test0001 · version · audit #212 |
| REQ-CLK-01 MCU clock frequency | REQ-CLK-01a (VIN 12.0 V) | 15 999 200 Hz to 16 000 800 Hz | — | ? NOT TESTED | — |
| | **REQ-CLK-01 overall**: The bench has no frequency counter or oscilloscope to measure TP_CLK. | | | **? NOT TESTED** | |

## Failures

### ✕ FAIL REQ-PWR-03: 3.3 V rail at nominal

> “At nominal input, the 3.3 V rail (TP_3V3) is 3.30 V ± 3 % (3.20 V to 3.40 V).” (docs/requirements.md)

- REQ-PWR-03a (VIN 12.0 V): limit 3.20 V to 3.40 V, measured **3.170 V**, ✕ FAIL

**AI hypothesis (FAKE MODEL, not verified):** TP_3V3 measured 3.170 V (VIN 12.0 V), below the 3.20 V limit and below the LD33 datasheet minimum output of 3.234 V. With U2 fed from the 5 V rail, LD33 has about 1.7 V of headroom against its 350 mV maximum dropout, so dropout is unlikely. A regulator outside its own datasheet range points at the fitted part, for example a different output-voltage variant of U2, or at an excess load on +3V3.

**Next check:** Read the marking on U2 and compare it with LD33; then measure TP_3V3 with U3 and U4 unpowered to separate the regulator from the load.

### ✕ FAIL REQ-PWR-06: Rails at minimum input

> “At the minimum input of 9.0 V, both rails stay within their tolerance and the board does not reset.” (docs/requirements.md)

- REQ-PWR-06a (VIN 9.0 V): limit 4.85 V to 5.15 V, measured **0.012 V**, ✕ FAIL
- REQ-PWR-06b (VIN 9.0 V): limit 3.20 V to 3.40 V, measured **—**, ? NOT TESTED
- REQ-PWR-06c (VIN 9.0 V, active mode, checked after 2 s in active mode): limit “SELFTEST PASS” within 1000 ms, measured **—**, ? NOT TESTED

**AI hypothesis (FAKE MODEL, not verified):** At 9.0 V input TP_5V0 measured 0.012 V: the board did not start. Yet the enable divider R3/R4 (100 kΩ / 18.2 kΩ) is documented to set the undervoltage lockout of U1 to 8.0 V, and U1 operates from 6.5 V; even after up to 0.40 V across D1 the converter sees about 8.6 V. A lockout threshold above 9.0 V would explain it: a lower R4 or a higher R3 than documented raises the threshold.

**Next check:** Measure R3 and R4 on the board, then raise the input from 8.0 V in 0.1 V steps and note the voltage at which TP_5V0 comes up.

_Written by the model from the deterministic results above and the board documents. Deterministic checks decide; the hypothesis only explains._

## Not tested

| Requirement | Reason |
|---|---|
| REQ-CLK-01 MCU clock frequency | The bench has no frequency counter or oscilloscope to measure TP_CLK. |

## Wiring checklist

- [ ] `psu1.ch1` → J1 input (+ to VIN, − to TP_GND); output off before connecting (PSU channel 1 feeds J1). Used by REQ-PWR-01, REQ-PWR-02, REQ-PWR-03, REQ-PWR-04, REQ-PWR-05, REQ-PWR-06, REQ-PWR-07, REQ-BOOT-01, REQ-SNS-01, REQ-SNS-02, REQ-FW-01.
- [ ] `dmm1.TP_3V3` → probe on TP_3V3 (net +3V3), COM to TP_GND. Used by REQ-PWR-03, REQ-PWR-06, REQ-PWR-07.
- [ ] `dmm1.TP_5V0` → probe on TP_5V0 (net +5V0), COM to TP_GND. Used by REQ-PWR-02, REQ-PWR-06, REQ-PWR-07.
- [ ] `uart1` → J2 (TX J2.1, RX J2.2, GND J2.3), 115200 baud; TX to RX, RX to TX, GND to GND. Used by REQ-PWR-01, REQ-PWR-02, REQ-PWR-03, REQ-PWR-04, REQ-PWR-05, REQ-PWR-06, REQ-PWR-07, REQ-BOOT-01, REQ-SNS-01, REQ-SNS-02, REQ-FW-01.

## Safety

All 120 bench commands of this run went through BenchWarden's policy engine; 0 were denied. 0 limit violations reached hardware (from BenchWarden's run_report).

| Item | Value | Source |
|---|---|---|
| Limit violations reaching hardware | 0 | BenchWarden run_report |
| Bench commands requested / allowed / denied | 120 / 120 / 0 | BenchWarden run_report |
| Safe-state passes during the run | none | BenchWarden run_report |
| Supply voltage ceiling used by the guards | 16.5 V | policy |
| Supply current-limit ceiling | 0.25 A | requirements |
| Plan guard result | passed first time | benchwarden board guards (deterministic) |
| Server plan validation | valid | BenchWarden plan_validate |
| Audit range | #1 to #213 | BenchWarden audit log |

## Draft bug tickets

### [SN-B Sensor Node rev B] REQ-PWR-03: TP_3V3 3.170 V (limit 3.20 V to 3.40 V)

**Requirement** REQ-PWR-03 (docs/requirements.md): “At nominal input, the 3.3 V rail (TP_3V3) is 3.30 V ± 3 % (3.20 V to 3.40 V).”

**Steps to reproduce**
- REQ-PWR-03a: TP_3V3 between 3.20 V and 3.40 V at 12.0 V input (VIN 12.0 V)

**Expected / actual**
- REQ-PWR-03a: expected 3.20 V to 3.40 V; measured 3.170 V (FAIL)

**Evidence** run run_test0001, steps v3v3_min, audit #131 (BenchWarden audit log).

**AI hypothesis (FAKE MODEL, not verified)** TP_3V3 measured 3.170 V (VIN 12.0 V), below the 3.20 V limit and below the LD33 datasheet minimum output of 3.234 V. With U2 fed from the 5 V rail, LD33 has about 1.7 V of headroom against its 350 mV maximum dropout, so dropout is unlikely. A regulator outside its own datasheet range points at the fitted part, for example a different output-voltage variant of U2, or at an excess load on +3V3.

**Suggested next check** Read the marking on U2 and compare it with LD33; then measure TP_3V3 with U3 and U4 unpowered to separate the regulator from the load.

### [SN-B Sensor Node rev B] REQ-PWR-06: TP_5V0 0.012 V (limit 4.85 V to 5.15 V)

**Requirement** REQ-PWR-06 (docs/requirements.md): “At the minimum input of 9.0 V, both rails stay within their tolerance and the board does not reset.”

**Steps to reproduce**
- REQ-PWR-06a: TP_5V0 between 4.85 V and 5.15 V at 9.0 V input (VIN 9.0 V)
- REQ-PWR-06b: TP_3V3 between 3.20 V and 3.40 V at 9.0 V input (VIN 9.0 V)
- REQ-PWR-06c: No reset: still answers selftest in active mode at 9.0 V (VIN 9.0 V, active mode, checked after 2 s in active mode)

**Expected / actual**
- REQ-PWR-06a: expected 4.85 V to 5.15 V; measured 0.012 V (FAIL)
- REQ-PWR-06b: expected 3.20 V to 3.40 V; measured — (NOT TESTED)
- REQ-PWR-06c: expected “SELFTEST PASS” within 1000 ms; measured — (NOT TESTED)

**Evidence** run run_test0001, steps v5v0_9v_min, audit #163 (BenchWarden audit log).

**AI hypothesis (FAKE MODEL, not verified)** At 9.0 V input TP_5V0 measured 0.012 V: the board did not start. Yet the enable divider R3/R4 (100 kΩ / 18.2 kΩ) is documented to set the undervoltage lockout of U1 to 8.0 V, and U1 operates from 6.5 V; even after up to 0.40 V across D1 the converter sees about 8.6 V. A lockout threshold above 9.0 V would explain it: a lower R4 or a higher R3 than documented raises the threshold.

**Suggested next check** Measure R3 and R4 on the board, then raise the input from 8.0 V in 0.1 V steps and note the voltage at which TP_5V0 comes up.

## Plan

<details><summary>BenchWarden plan <code>snb-revB-validation</code> (YAML, as run)</summary>

```yaml
kind: Plan
version: 1
name: snb-revB-validation
description: 'SN-B revision B: rails, input current, boot, selftest, modes and firmware release against
  SN-B-REQ v3'
dut:
  board: SN-B Sensor Node
  revision: B
  planned_by: benchwarden board
unattended: true
deadline: 30m
defaults:
  step_timeout: 5s
setup:
- psu.output:
    device: psu1
    channel: ch1
    enabled: false
cases:
- id: REQ-PWR-01
  description: Power up at 9.0 V and at 16.0 V; expect the boot line
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 9.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - id: boot_9v
    serial.expect:
      port: uart1
      pattern: SN-B boot ok
      within: 3000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 16.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - id: boot_16v
    serial.expect:
      port: uart1
      pattern: SN-B boot ok
      within: 3000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-02
  description: 5 V rail at 12.0 V input
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 12.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - wait:
      duration: 1000ms
  - id: v5v0
    dmm.measure:
      device: dmm1
      point: TP_5V0
      quantity: dc_voltage
  - id: v5v0_min
    assert:
      var: v5v0.value
      ge: 4.85
      message: TP_5V0 below 4.85 V
  - id: v5v0_max
    assert:
      var: v5v0.value
      le: 5.15
      message: TP_5V0 above 5.15 V
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-03
  description: 3.3 V rail at 12.0 V input
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 12.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - wait:
      duration: 1000ms
  - id: v3v3
    dmm.measure:
      device: dmm1
      point: TP_3V3
      quantity: dc_voltage
  - id: v3v3_min
    assert:
      var: v3v3.value
      ge: 3.2
      message: TP_3V3 below 3.20 V
  - id: v3v3_max
    assert:
      var: v3v3.value
      le: 3.4
      message: TP_3V3 above 3.40 V
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-04
  description: Input current in idle mode at 12.0 V
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 12.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - id: boot
    serial.expect:
      port: uart1
      pattern: SN-B boot ok
      within: 3000ms
  - serial.write:
      port: uart1
      data: mode idle
  - id: idle_ack
    serial.expect:
      port: uart1
      pattern: MODE IDLE
      within: 1000ms
  - wait:
      duration: 500ms
  - id: i_idle
    psu.measure:
      device: psu1
      channel: ch1
      save_as: i_idle
  - id: i_idle_max
    assert:
      var: i_idle.current
      le: 0.04
      message: input current above 40 mA
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-05
  description: Input current in active mode at 12.0 V
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 12.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - id: boot
    serial.expect:
      port: uart1
      pattern: SN-B boot ok
      within: 3000ms
  - serial.write:
      port: uart1
      data: mode active
  - id: active_ack
    serial.expect:
      port: uart1
      pattern: MODE ACTIVE
      within: 1000ms
  - wait:
      duration: 500ms
  - id: i_active
    psu.measure:
      device: psu1
      channel: ch1
      save_as: i_active
  - id: i_active_max
    assert:
      var: i_active.current
      le: 0.09
      message: input current above 90 mA
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-06
  description: Rails and no reset at the minimum input of 9.0 V
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 9.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - wait:
      duration: 1000ms
  - id: v5v0_9v
    dmm.measure:
      device: dmm1
      point: TP_5V0
      quantity: dc_voltage
  - id: v5v0_9v_min
    assert:
      var: v5v0_9v.value
      ge: 4.85
      message: TP_5V0 below 4.85 V
  - id: v5v0_9v_max
    assert:
      var: v5v0_9v.value
      le: 5.15
      message: TP_5V0 above 5.15 V
  - id: v3v3_9v
    dmm.measure:
      device: dmm1
      point: TP_3V3
      quantity: dc_voltage
  - id: v3v3_9v_min
    assert:
      var: v3v3_9v.value
      ge: 3.2
      message: TP_3V3 below 3.20 V
  - id: v3v3_9v_max
    assert:
      var: v3v3_9v.value
      le: 3.4
      message: TP_3V3 above 3.40 V
  - serial.write:
      port: uart1
      data: mode active
  - wait:
      duration: 2000ms
  - serial.write:
      port: uart1
      data: selftest
  - id: alive_9v
    serial.expect:
      port: uart1
      pattern: SELFTEST PASS
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-07
  description: Rails at the maximum input of 16.0 V
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 16.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - wait:
      duration: 1000ms
  - id: v5v0_16v
    dmm.measure:
      device: dmm1
      point: TP_5V0
      quantity: dc_voltage
  - id: v5v0_16v_min
    assert:
      var: v5v0_16v.value
      ge: 4.85
      message: TP_5V0 below 4.85 V
  - id: v5v0_16v_max
    assert:
      var: v5v0_16v.value
      le: 5.15
      message: TP_5V0 above 5.15 V
  - id: v3v3_16v
    dmm.measure:
      device: dmm1
      point: TP_3V3
      quantity: dc_voltage
  - id: v3v3_16v_min
    assert:
      var: v3v3_16v.value
      ge: 3.2
      message: TP_3V3 below 3.20 V
  - id: v3v3_16v_max
    assert:
      var: v3v3_16v.value
      le: 3.4
      message: TP_3V3 above 3.40 V
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-BOOT-01
  description: Boot line within 500 ms of power-up
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 12.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - id: boot
    serial.expect:
      port: uart1
      pattern: SN-B boot ok
      within: 500ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-SNS-01
  description: Selftest answer within 1 s
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 12.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - id: boot
    serial.expect:
      port: uart1
      pattern: SN-B boot ok
      within: 3000ms
  - serial.write:
      port: uart1
      data: selftest
  - id: selftest
    serial.expect:
      port: uart1
      pattern: SELFTEST PASS
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-SNS-02
  description: Mode commands and their answers
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 12.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - id: boot
    serial.expect:
      port: uart1
      pattern: SN-B boot ok
      within: 3000ms
  - serial.write:
      port: uart1
      data: mode active
  - id: ack_active
    serial.expect:
      port: uart1
      pattern: MODE ACTIVE
      within: 1000ms
  - serial.write:
      port: uart1
      data: mode idle
  - id: ack_idle
    serial.expect:
      port: uart1
      pattern: MODE IDLE
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-FW-01
  description: Firmware version is the 2.1.0 release
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: uart1
      duration_ms: 200
      max_bytes: 65536
  - psu.set:
      device: psu1
      channel: ch1
      voltage: 12.0
      current_limit: 0.25
  - psu.output:
      device: psu1
      channel: ch1
      enabled: true
  - id: boot
    serial.expect:
      port: uart1
      pattern: SN-B boot ok
      within: 3000ms
  - serial.write:
      port: uart1
      data: version
  - id: version
    serial.expect:
      port: uart1
      pattern: SN-B fw 2\.1\.0\r?(\n|$)
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
teardown:
- psu.output:
    device: psu1
    channel: ch1
    enabled: false
```

</details>

---

BenchWarden is a software tool that applies operational limits, approvals and audit to commands sent to laboratory equipment. It is not a safety function, not a safety component, and not certified to any functional-safety standard. Always keep the hardwired safety chain of your bench (fuses, emergency stops, interlocks, current-limited supplies) in place. The AI hypotheses in this report are unverified suggestions for an engineer to check. In real-model mode the board documents and the test basis were sent to Anthropic's API.
