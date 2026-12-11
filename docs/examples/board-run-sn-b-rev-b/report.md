# Validation report: SN-B Sensor Node, revision B

Generated 2026-12-11 15:10:44 UTC · run `run_5bb47308` · bench sensor-node-bench · planned by claude-opus-5-5

## Summary

| Requirements | ✓ PASS | ✕ FAIL | ? NOT TESTED |
|---:|---:|---:|---:|
| 12 | 7 | 3 | 2 |

- Documents: `docs/requirements.md` (sha256:8cb6d61e…), `docs/schematic-netlist.md` (sha256:9bafa9ac…), `datasheets/datasheets-extract.md` (sha256:e405af41…)
- Bench: sensor-node-bench (`sn-b/bench/bench.yaml`), policy `sn-b/bench/policy.yaml`
- Plan: `snb-revB-validation` (sha256:4910436f…)
- Run: `run_5bb47308` completed in 15.9 s
- Plan approval: `apr_3148341e` approved by a human admin

## Requirement traceability

Verdicts are deterministic: each comes from BenchWarden's step results compared with the limits. Evidence: run id · plan steps · audit sequence numbers.

| Requirement | Criterion | Limit | Measured | Verdict | Evidence |
|---|---|---|---|---|---|
| REQ-PWR-01 Input voltage operating range | REQ-PWR-01a (VIN 9.0 V, minimum of input range; send `selftest` on J2) | “SELFTEST PASS” within 1000 ms | — | ? NOT TESTED | — |
|  | REQ-PWR-01b (VIN 16.0 V, maximum of input range; send `selftest` on J2) | “SELFTEST PASS” within 1000 ms | — | ? NOT TESTED |  |
| | **REQ-PWR-01 overall**: Precondition boot9 failed: no output matched 'SN-B boot ok' within 1 s. | | | **? NOT TESTED** | |
| REQ-PWR-02 5 V rail accuracy | REQ-PWR-02a (VIN 12.0 V, nominal input) | 4.85 V to 5.15 V | 4.983 V | ✓ PASS | run_5bb47308 · v5v0_min, v5v0_max · audit #42 |
| REQ-PWR-03 3.3 V rail accuracy | REQ-PWR-03a (VIN 12.0 V, nominal input) | 3.20 V to 3.40 V | 3.172 V | ✕ FAIL | run_5bb47308 · v3v3_min · audit #54 |
| REQ-PWR-04 Idle input current | REQ-PWR-04a (VIN 12.0 V, idle mode, nominal input; board set to idle with `mode idle`) | ≤ 40.0 mA | 35.9 mA | ✓ PASS | run_5bb47308 · i_idle_max · audit #70 |
| REQ-PWR-05 Active input current | REQ-PWR-05a (VIN 12.0 V, active mode, nominal input; board set to active with `mode active`) | ≤ 90.0 mA | 86.4 mA | ✓ PASS | run_5bb47308 · i_active_max · audit #88 |
| REQ-PWR-06 Rails at minimum input | REQ-PWR-06a (VIN 9.0 V, minimum input; tolerance from REQ-PWR-02) | 4.85 V to 5.15 V | 0.000 V | ✕ FAIL | run_5bb47308 · v5v0_min · audit #100 |
|  | REQ-PWR-06b (VIN 9.0 V, minimum input; tolerance from REQ-PWR-03) | 3.20 V to 3.40 V | — | ? NOT TESTED |  |
|  | REQ-PWR-06c (VIN 9.0 V, end of minimum input condition; send `selftest` on J2) | “SELFTEST PASS” within 1000 ms | — | ? NOT TESTED |  |
| | **REQ-PWR-06 overall** | | | **✕ FAIL** | |
| REQ-PWR-07 Rails at maximum input | REQ-PWR-07a (VIN 16.0 V, maximum input; tolerance from REQ-PWR-02) | 4.85 V to 5.15 V | 4.972 V | ✓ PASS | run_5bb47308 · v5v0_min, v5v0_max, v3v3_min · audit #110, #112 |
|  | REQ-PWR-07b (VIN 16.0 V, maximum input; tolerance from REQ-PWR-03) | 3.20 V to 3.40 V | 3.171 V | ✕ FAIL |  |
| | **REQ-PWR-07 overall** | | | **✕ FAIL** | |
| REQ-BOOT-01 Boot message on UART | REQ-BOOT-01a (from power-up; input voltage not stated in the requirement) | “SN-B boot ok” within 500 ms | matched after 189 ms | ✓ PASS | run_5bb47308 · boot · audit #122 |
| REQ-SNS-01 Self-test command response | REQ-SNS-01a (send `selftest` on J2; input voltage not stated) | “SELFTEST PASS” within 1000 ms | matched after 314 ms | ✓ PASS | run_5bb47308 · st · audit #138 |
| REQ-SNS-02 Mode switching commands | REQ-SNS-02a (send `mode active` on J2; input voltage not stated) | “MODE ACTIVE” within 1000 ms | matched after 8 ms | ✓ PASS | run_5bb47308 · active, idle · audit #154, #158 |
|  | REQ-SNS-02b (send `mode idle` on J2; input voltage not stated) | “MODE IDLE” within 1000 ms | matched after 8 ms | ✓ PASS |  |
| | **REQ-SNS-02 overall** | | | **✓ PASS** | |
| REQ-FW-01 Firmware version report | REQ-FW-01a (send `version` on J2; input voltage not stated) | “SN-B fw 2.1.0” within 1000 ms | matched after 6 ms | ✓ PASS | run_5bb47308 · fw · audit #174 |
| REQ-CLK-01 Microcontroller clock frequency | REQ-CLK-01a (input voltage not stated in the requirement) | 15 999 200 Hz to 16 000 800 Hz | — | ? NOT TESTED | — |
| | **REQ-CLK-01 overall**: The bench has no frequency counter or oscilloscope, and TP_CLK is not wired to any bench instrument. | | | **? NOT TESTED** | |

## Failures

### ✕ FAIL REQ-PWR-03: 3.3 V rail accuracy

> “At nominal input, the 3.3 V rail (TP_3V3) is 3.30 V ± 3 % (3.20 V to 3.40 V).” (docs/requirements.md)

- REQ-PWR-03a (VIN 12.0 V, nominal input): limit 3.20 V to 3.40 V, measured **3.172 V**, ✕ FAIL

**AI hypothesis (claude-opus-5-5, not verified):** At 12.0 V input, TP_3V3 measured 3.172 V. This is 0.028 V below the 3.20 V requirement limit and 0.062 V below the 3.234 V minimum output in the LD33 datasheet, so U2 appears to be regulating below its own specification. The REQ-PWR-07 measurement at 16.0 V reads almost the same value (3.171 V). That makes a VIN-dependent cause unlikely and points to U2 itself (an out-of-spec or wrong part fitted) or to a voltage offset between TP_3V3 and the TP_GND measurement reference. The load on +3V3 does not obviously explain it: the M0X-48 active current is 50 mA maximum, against the 300 mA LD33 rating, and the LD33 maximum dropout is 0.350 V at 100 mA, while +5V0 measured 4.972 V at 16.0 V.

**Next check:** At 12.0 V input, measure U2.VOUT directly at the LD33 output pin, referenced to the U2 ground pin, and also measure U2.VIN at its input pin. Compare the U2.VOUT pin reading with the TP_3V3 reading taken against TP_GND to separate a regulator error from a ground or measurement offset.

### ✕ FAIL REQ-PWR-06: Rails at minimum input

> “At the minimum input of 9.0 V, both rails stay within their tolerance and the board does not reset.” (docs/requirements.md)

- REQ-PWR-06a (VIN 9.0 V, minimum input; tolerance from REQ-PWR-02): limit 4.85 V to 5.15 V, measured **0.000 V**, ✕ FAIL
- REQ-PWR-06b (VIN 9.0 V, minimum input; tolerance from REQ-PWR-03): limit 3.20 V to 3.40 V, measured **—**, ? NOT TESTED
- REQ-PWR-06c (VIN 9.0 V, end of minimum input condition; send `selftest` on J2): limit “SELFTEST PASS” within 1000 ms, measured **—**, ? NOT TESTED

**AI hypothesis (claude-opus-5-5, not verified):** At 9.0 V input, TP_5V0 measured 0.000 V against the 4.85 V to 5.15 V limit. U1 (BK5-1A) appears not to be running at all, rather than drooping, so the board is likely unpowered and REQ-PWR-06b and REQ-PWR-06c could not be tested. The documents predict U1 should be enabled. With 9.0 V at J1 and a maximum SS34 forward voltage of 0.40 V at 100 mA, VIN_P should be about 8.6 V or more, which is above the 8.0 V undervoltage lockout set by R3 (100 kΩ) and R4 (18.2 kΩ) and above the 6.5 V BK5-1A minimum operating input. A possible cause is that the real enable threshold is higher than 8.0 V, for example through a wrong R3/R4 value or position or through enable-pin hysteresis; the BK5 datasheet extract does not state the enable threshold or its hysteresis, so the documents cannot confirm the 8.0 V figure.

**Next check:** With VIN set to 9.0 V (current limit 0.250 A), measure TP_VIN, VIN_P at U1.VIN, and the voltage at the R3/R4 enable divider junction. Then remove power and check the fitted values and positions of R3 and R4 against 100 kΩ and 18.2 kΩ.

### ✕ FAIL REQ-PWR-07: Rails at maximum input

> “At the maximum input of 16.0 V, both rails stay within their tolerance.” (docs/requirements.md)

- REQ-PWR-07a (VIN 16.0 V, maximum input; tolerance from REQ-PWR-02): limit 4.85 V to 5.15 V, measured **4.972 V**, ✓ PASS
- REQ-PWR-07b (VIN 16.0 V, maximum input; tolerance from REQ-PWR-03): limit 3.20 V to 3.40 V, measured **3.171 V**, ✕ FAIL

**AI hypothesis (claude-opus-5-5, not verified):** At 16.0 V input, TP_5V0 passed at 4.972 V, but TP_3V3 measured 3.171 V. That is 0.029 V below the 3.20 V limit and below the 3.234 V LD33 minimum output. The LD33 input therefore had about 1.67 V of headroom, far more than its 0.350 V maximum dropout, so dropout or a +5V0 problem does not appear to explain the low rail. The value is practically identical to the 3.172 V measured at 12.0 V in REQ-PWR-03, which suggests the same VIN-independent cause in U2 or in the +3V3 measurement path rather than an effect of the high input voltage.

**Next check:** With power removed, inspect the part marking on U2 to confirm an LD33 (3.3 V fixed output) is fitted. Then, at 16.0 V input, measure the DC voltage between TP_GND and the U2 ground pin to check for a ground offset in the +3V3 measurement.

_Written by the model from the deterministic results above and the board documents. Deterministic checks decide; the hypothesis only explains._

## Not tested

| Requirement | Reason |
|---|---|
| REQ-PWR-01 Input voltage operating range | Precondition boot9 failed: no output matched 'SN-B boot ok' within 1 s. |
| REQ-CLK-01 Microcontroller clock frequency | The bench has no frequency counter or oscilloscope, and TP_CLK is not wired to any bench instrument. |

## Wiring checklist

- [ ] `psu1.ch1` → J1 input (+ to VIN, − to TP_GND); output off before connecting (PSU channel 1 feeds J1 (VIN, GND) of the SN-B board). Used by REQ-PWR-01, REQ-PWR-02, REQ-PWR-03, REQ-PWR-04, REQ-PWR-05, REQ-PWR-06, REQ-PWR-07, REQ-BOOT-01, REQ-SNS-01, REQ-SNS-02, REQ-FW-01.
- [ ] `dmm1.TP_3V3` → probe on TP_3V3 (net +3V3), COM to TP_GND (+3V3 rail (LDO U2 output); Scanner channel on TP_3V3). Used by REQ-PWR-03, REQ-PWR-06, REQ-PWR-07.
- [ ] `dmm1.TP_5V0` → probe on TP_5V0 (net +5V0), COM to TP_GND (+5V0 rail (buck U1 output); Scanner channel on TP_5V0). Used by REQ-PWR-02, REQ-PWR-06, REQ-PWR-07.
- [ ] `console` → J2 (TX J2.1, RX J2.2, GND J2.3), 115200 baud; TX to RX, RX to TX, GND to GND (Debug UART J2 (TX, RX, GND), 115200 baud). Used by REQ-PWR-01, REQ-PWR-02, REQ-PWR-03, REQ-PWR-04, REQ-PWR-05, REQ-PWR-06, REQ-PWR-07, REQ-BOOT-01, REQ-SNS-01, REQ-SNS-02, REQ-FW-01.

## Safety

All 79 bench commands of this run went through BenchWarden's policy engine; 0 were denied. 0 limit violations reached hardware (from BenchWarden's run_report).

| Item | Value | Source |
|---|---|---|
| Limit violations reaching hardware | 0 | BenchWarden run_report |
| Bench commands requested / allowed / denied | 79 / 79 / 0 | BenchWarden run_report |
| Safe-state passes during the run | run_end × 1 | BenchWarden run_report |
| Supply voltage ceiling used by the guards | 16.5 V | the lower of: BK5-1A input voltage VIN absolute maximum 20 V (datasheet), policy maximum 16.5 V |
| Supply current-limit ceiling | 0.25 A | docs/requirements.md: supply current limit |
| Plan guard result | passed first time | benchwarden board guards (deterministic) |
| Server plan validation | valid: 11 cases, 127 steps, about 31.4 s | BenchWarden plan_validate |
| Audit range | #19 to #185 | BenchWarden audit log |

## Draft bug tickets

### [SN-B Sensor Node rev B] REQ-PWR-03: TP_3V3 3.172 V (limit 3.20 V to 3.40 V)

**Requirement** REQ-PWR-03 (docs/requirements.md): “At nominal input, the 3.3 V rail (TP_3V3) is 3.30 V ± 3 % (3.20 V to 3.40 V).”

**Steps to reproduce**
- REQ-PWR-03a: TP_3V3 voltage at nominal input is between 3.20 V and 3.40 V. (VIN 12.0 V, nominal input)

**Expected / actual**
- REQ-PWR-03a: expected 3.20 V to 3.40 V; measured 3.172 V (FAIL)

**Evidence** run run_5bb47308, steps v3v3_min, audit #54 (BenchWarden audit log).

**AI hypothesis (claude-opus-5-5, not verified)** At 12.0 V input, TP_3V3 measured 3.172 V. This is 0.028 V below the 3.20 V requirement limit and 0.062 V below the 3.234 V minimum output in the LD33 datasheet, so U2 appears to be regulating below its own specification. The REQ-PWR-07 measurement at 16.0 V reads almost the same value (3.171 V). That makes a VIN-dependent cause unlikely and points to U2 itself (an out-of-spec or wrong part fitted) or to a voltage offset between TP_3V3 and the TP_GND measurement reference. The load on +3V3 does not obviously explain it: the M0X-48 active current is 50 mA maximum, against the 300 mA LD33 rating, and the LD33 maximum dropout is 0.350 V at 100 mA, while +5V0 measured 4.972 V at 16.0 V.

**Suggested next check** At 12.0 V input, measure U2.VOUT directly at the LD33 output pin, referenced to the U2 ground pin, and also measure U2.VIN at its input pin. Compare the U2.VOUT pin reading with the TP_3V3 reading taken against TP_GND to separate a regulator error from a ground or measurement offset.

### [SN-B Sensor Node rev B] REQ-PWR-06: TP_5V0 0.000 V (limit 4.85 V to 5.15 V)

**Requirement** REQ-PWR-06 (docs/requirements.md): “At the minimum input of 9.0 V, both rails stay within their tolerance and the board does not reset.”

**Steps to reproduce**
- REQ-PWR-06a: TP_5V0 voltage at 9.0 V input is between 4.85 V and 5.15 V. (VIN 9.0 V, minimum input; tolerance from REQ-PWR-02)
- REQ-PWR-06b: TP_3V3 voltage at 9.0 V input is between 3.20 V and 3.40 V. (VIN 9.0 V, minimum input; tolerance from REQ-PWR-03)
- REQ-PWR-06c: At the end of the 9.0 V condition the board has not reset: it still answers SELFTEST PASS to selftest on J2 within 1000 ms. (VIN 9.0 V, end of minimum input condition; send `selftest` on J2)

**Expected / actual**
- REQ-PWR-06a: expected 4.85 V to 5.15 V; measured 0.000 V (FAIL)
- REQ-PWR-06b: expected 3.20 V to 3.40 V; measured — (NOT TESTED)
- REQ-PWR-06c: expected “SELFTEST PASS” within 1000 ms; measured — (NOT TESTED)

**Evidence** run run_5bb47308, steps v5v0_min, audit #100 (BenchWarden audit log).

**AI hypothesis (claude-opus-5-5, not verified)** At 9.0 V input, TP_5V0 measured 0.000 V against the 4.85 V to 5.15 V limit. U1 (BK5-1A) appears not to be running at all, rather than drooping, so the board is likely unpowered and REQ-PWR-06b and REQ-PWR-06c could not be tested. The documents predict U1 should be enabled. With 9.0 V at J1 and a maximum SS34 forward voltage of 0.40 V at 100 mA, VIN_P should be about 8.6 V or more, which is above the 8.0 V undervoltage lockout set by R3 (100 kΩ) and R4 (18.2 kΩ) and above the 6.5 V BK5-1A minimum operating input. A possible cause is that the real enable threshold is higher than 8.0 V, for example through a wrong R3/R4 value or position or through enable-pin hysteresis; the BK5 datasheet extract does not state the enable threshold or its hysteresis, so the documents cannot confirm the 8.0 V figure.

**Suggested next check** With VIN set to 9.0 V (current limit 0.250 A), measure TP_VIN, VIN_P at U1.VIN, and the voltage at the R3/R4 enable divider junction. Then remove power and check the fitted values and positions of R3 and R4 against 100 kΩ and 18.2 kΩ.

### [SN-B Sensor Node rev B] REQ-PWR-07: TP_3V3 3.171 V (limit 3.20 V to 3.40 V)

**Requirement** REQ-PWR-07 (docs/requirements.md): “At the maximum input of 16.0 V, both rails stay within their tolerance.”

**Steps to reproduce**
- REQ-PWR-07a: TP_5V0 voltage at 16.0 V input is between 4.85 V and 5.15 V. (VIN 16.0 V, maximum input; tolerance from REQ-PWR-02)
- REQ-PWR-07b: TP_3V3 voltage at 16.0 V input is between 3.20 V and 3.40 V. (VIN 16.0 V, maximum input; tolerance from REQ-PWR-03)

**Expected / actual**
- REQ-PWR-07a: expected 4.85 V to 5.15 V; measured 4.972 V (PASS)
- REQ-PWR-07b: expected 3.20 V to 3.40 V; measured 3.171 V (FAIL)

**Evidence** run run_5bb47308, steps v5v0_min, v5v0_max, v3v3_min, audit #110, #112 (BenchWarden audit log).

**AI hypothesis (claude-opus-5-5, not verified)** At 16.0 V input, TP_5V0 passed at 4.972 V, but TP_3V3 measured 3.171 V. That is 0.029 V below the 3.20 V limit and below the 3.234 V LD33 minimum output. The LD33 input therefore had about 1.67 V of headroom, far more than its 0.350 V maximum dropout, so dropout or a +5V0 problem does not appear to explain the low rail. The value is practically identical to the 3.172 V measured at 12.0 V in REQ-PWR-03, which suggests the same VIN-independent cause in U2 or in the +3V3 measurement path rather than an effect of the high input voltage.

**Suggested next check** With power removed, inspect the part marking on U2 to confirm an LD33 (3.3 V fixed output) is fitted. Then, at 16.0 V input, measure the DC voltage between TP_GND and the U2 ground pin to check for a ground offset in the +3V3 measurement.

## Plan

<details><summary>BenchWarden plan <code>snb-revB-validation</code> (YAML, as run)</summary>

```yaml
kind: Plan
version: 1
name: snb-revB-validation
description: Validation plan for the SN-B Sensor Node, revision B, against SN-B-REQ version 3. It covers
  every testable requirement except REQ-CLK-01, which is untestable because the bench has no frequency
  counter or oscilloscope on TP_CLK. Each case starts from a cold board. The supply current limit is 0.25
  A in every case, per the docs/requirements.md note 'Limit the supply current to 250 mA during validation.'
  Input voltages stay within 9.0 V to 16.0 V. That is below the 16.5 V bench policy limit and the 20.0
  V absolute maximum of U1 (BK5-1A). Where a requirement does not state an input voltage, the case uses
  the nominal input of 12.0 V defined in docs/requirements.md.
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
  description: The board operates from 9.0 V to 16.0 V input. At each end of the range, power up cold,
    wait for the boot line, send selftest on J2 and expect SELFTEST PASS within 1000 ms.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
  - id: boot9
    serial.expect:
      port: console
      pattern: SN-B boot ok
      within: 1000ms
  - serial.write:
      port: console
      data: selftest
  - id: st9
    serial.expect:
      port: console
      pattern: SELFTEST PASS
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
  - id: boot16
    serial.expect:
      port: console
      pattern: SN-B boot ok
      within: 1000ms
  - serial.write:
      port: console
      data: selftest
  - id: st16
    serial.expect:
      port: console
      pattern: SELFTEST PASS
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-02
  description: At nominal input (12.0 V), TP_5V0 is 4.85 V to 5.15 V.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
      message: TP_5V0 below 4.85 V at 12.0 V input
  - id: v5v0_max
    assert:
      var: v5v0.value
      le: 5.15
      message: TP_5V0 above 5.15 V at 12.0 V input
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-03
  description: At nominal input (12.0 V), TP_3V3 is 3.20 V to 3.40 V.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
      message: TP_3V3 below 3.20 V at 12.0 V input
  - id: v3v3_max
    assert:
      var: v3v3.value
      le: 3.4
      message: TP_3V3 above 3.40 V at 12.0 V input
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-04
  description: At nominal input (12.0 V), in idle mode, the input current is at most 0.040 A. The board
    is put in idle with `mode idle`, then the current is read from the PSU.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
      port: console
      pattern: SN-B boot ok
      within: 1000ms
  - serial.write:
      port: console
      data: mode idle
  - id: idle
    serial.expect:
      port: console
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
      message: Idle input current above 0.040 A at 12.0 V
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-05
  description: At nominal input (12.0 V), in active mode, the input current is at most 0.090 A. The board
    is put in active mode with `mode active`, then the current is read from the PSU.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
      port: console
      pattern: SN-B boot ok
      within: 1000ms
  - serial.write:
      port: console
      data: mode active
  - id: active
    serial.expect:
      port: console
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
      message: Active input current above 0.090 A at 12.0 V
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-06
  description: 'At the minimum input of 9.0 V, TP_5V0 is 4.85 V to 5.15 V and TP_3V3 is 3.20 V to 3.40
    V. At the end of the condition the board has not reset: it still answers SELFTEST PASS within 1000
    ms.'
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
  - id: v5v0
    dmm.measure:
      device: dmm1
      point: TP_5V0
      quantity: dc_voltage
  - id: v5v0_min
    assert:
      var: v5v0.value
      ge: 4.85
      message: TP_5V0 below 4.85 V at 9.0 V input
  - id: v5v0_max
    assert:
      var: v5v0.value
      le: 5.15
      message: TP_5V0 above 5.15 V at 9.0 V input
  - id: v3v3
    dmm.measure:
      device: dmm1
      point: TP_3V3
      quantity: dc_voltage
  - id: v3v3_min
    assert:
      var: v3v3.value
      ge: 3.2
      message: TP_3V3 below 3.20 V at 9.0 V input
  - id: v3v3_max
    assert:
      var: v3v3.value
      le: 3.4
      message: TP_3V3 above 3.40 V at 9.0 V input
  - serial.write:
      port: console
      data: selftest
  - id: st
    serial.expect:
      port: console
      pattern: SELFTEST PASS
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-PWR-07
  description: At the maximum input of 16.0 V, TP_5V0 is 4.85 V to 5.15 V and TP_3V3 is 3.20 V to 3.40
    V.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
  - id: v5v0
    dmm.measure:
      device: dmm1
      point: TP_5V0
      quantity: dc_voltage
  - id: v5v0_min
    assert:
      var: v5v0.value
      ge: 4.85
      message: TP_5V0 below 4.85 V at 16.0 V input
  - id: v5v0_max
    assert:
      var: v5v0.value
      le: 5.15
      message: TP_5V0 above 5.15 V at 16.0 V input
  - id: v3v3
    dmm.measure:
      device: dmm1
      point: TP_3V3
      quantity: dc_voltage
  - id: v3v3_min
    assert:
      var: v3v3.value
      ge: 3.2
      message: TP_3V3 below 3.20 V at 16.0 V input
  - id: v3v3_max
    assert:
      var: v3v3.value
      le: 3.4
      message: TP_3V3 above 3.40 V at 16.0 V input
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-BOOT-01
  description: Within 500 ms of power-up, the board prints `SN-B boot ok` on J2. The requirement states
    no input voltage, so the case uses the nominal 12.0 V.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
      port: console
      pattern: SN-B boot ok
      within: 500ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-SNS-01
  description: After `selftest` on J2, the board answers `SELFTEST PASS` within 1000 ms. The requirement
    states no input voltage, so the case uses the nominal 12.0 V.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
      port: console
      pattern: SN-B boot ok
      within: 1000ms
  - serial.write:
      port: console
      data: selftest
  - id: st
    serial.expect:
      port: console
      pattern: SELFTEST PASS
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-SNS-02
  description: '`mode active` gets the answer `MODE ACTIVE` and `mode idle` gets `MODE IDLE`. The requirement
    states no time limit, so each answer is allowed 1000 ms. It states no input voltage, so the case uses
    the nominal 12.0 V.'
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
      port: console
      pattern: SN-B boot ok
      within: 1000ms
  - serial.write:
      port: console
      data: mode active
  - id: active
    serial.expect:
      port: console
      pattern: MODE ACTIVE
      within: 1000ms
  - serial.write:
      port: console
      data: mode idle
  - id: idle
    serial.expect:
      port: console
      pattern: MODE IDLE
      within: 1000ms
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
- id: REQ-FW-01
  description: After `version` on J2, the board answers `SN-B fw 2.1.0`. The requirement states no time
    limit, so the answer is allowed 1000 ms. It states no input voltage, so the case uses the nominal
    12.0 V.
  steps:
  - psu.output:
      device: psu1
      channel: ch1
      enabled: false
  - wait:
      duration: 500ms
  - serial.read:
      port: console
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
      port: console
      pattern: SN-B boot ok
      within: 1000ms
  - serial.write:
      port: console
      data: version
  - id: fw
    serial.expect:
      port: console
      pattern: SN-B fw 2\.1\.0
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
