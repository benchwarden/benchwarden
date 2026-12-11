# ADR-0025: Multimeter (`dmm`) and the simulated sensor-node example

- **Status:** Accepted
- **Date:** 2026-11-07
- **Deciders:** project owner ("start", for the prototype of the funding application due
  13 November 2026); the design choices below follow the contract agreed with the validator
  project (`benchwarden-application/example-board/CONTRACT.md`, private repository)

## Context

The prototype shows an AI validation engineer that reads a board's requirements, schematic and
datasheets, writes a BenchWarden plan and reports against the requirements. Validating a board
needs voltages at its test points, which a power supply cannot give. BenchWarden had no meter.
The prototype also needs a board to validate: a simulated one, with known faults that the
engineer must find from measurements alone.

## Decision

1. **Device type `dmm`.** A bench device with the driver `sim.dmm` and a required map of
   `points`: named test points the meter reaches through its scanner, each `{label}` (optional).
   Point ids follow the identifier rule and are written as in the schematic (`TP_3V3`). A map
   mirrors PSU `channels` and relay `relays`. How a point is routed (scanner channel numbers)
   belongs to a real driver's connection settings and is not part of v1.

2. **Operation `dmm.measure`**, class *read*. Params: `point` (a declared point) and `quantity`
   (only `dc_voltage` in v1, required). Result data: `{point, quantity, value, unit}`, with
   `value` a float and `unit` `"V"`. It is a read because a DC voltage measurement has a
   high-impedance input and never drives the board; routing the scanner is part of the read.
   A future quantity that injects current (resistance, continuity) or sits in the current path
   (DC current) changes that and needs its own decision.

3. **Policy.** Default deny is unchanged: a `dmm.measure` rule with `allow: true` per device,
   optionally narrowed with `points` (a list; default all declared points). A point the meter
   does not declare is denied `UNKNOWN_DEVICE` with rule id `bench.devices.<dmm>.points.<point>`
   (like an unknown channel); a declared point outside `points` is `NOT_ALLOWED`
   (`devices.<dmm>.dmm.measure.points`). The op has no numeric params, so a rule takes no
   `limits`. All other rule fields (approval, unattended, windows, rate limit) apply as usual.

4. **Executor.** `dmm.measure` runs through the single choke point like `psu.measure`: one short
   job on the meter's own worker, a decision record before the worker is reached and a result
   record with the reading. No control lock is needed (a read). The value is passed on exactly
   as the meter gave it; a value that is not a finite number, or a unit other than the one of
   the quantity, is `DRIVER_PROTOCOL_ERROR` (never converted). Driver errors count toward the
   fault threshold of EXE-6 like for any device.

5. **No state keys.** A reading is returned, audited and saved in plan variables, but not kept
   in `BenchState`. A point-in-time value through a scanner would go stale at once, and an
   interlock built on it would decide on an old reading. A key `<dmm>.<point>.<quantity>` can be
   added later if a real use case appears.

6. **Safe state and monitor.** A meter has nothing to de-energize: it is not part of
   `safe_state`, and cross-validation rule 4 does not ask for it. The measurement monitor does
   not read meters: it watches energy sources (PSU channels) against the policy maximum and
   their protection flags, and a meter has neither. Periodic monitor reads would also switch the
   scanner under a plan's own measurement. Reads stay possible while `LATCHED`, `SAFING` or
   `SAFE_STATE_FAILED` (POLICY_SPEC §7.1); a meter read is a short job on its own worker, so a
   safe-state pass never waits for one.

7. **Plans.** A step `dmm.measure: {device, point, quantity, save_as?}` saves `.value` under
   `save_as`, or under the step's own `id` when there is no `save_as` (the contract asks for
   `<id>.value`; `save_as` keeps the step consistent with `psu.measure`). A step with neither
   saves nothing. A generated step id is never used as a variable name.

8. **MCP.** A new read tool `dmm_measure(device, point, quantity)`: `device` and `point` are
   bounded ids, `quantity` is the literal `"dc_voltage"`. That makes 32 tools. `policy_check`
   accepts the op, and `bench_describe` lists each meter's points with their labels.

9. **Drivers: simulator only.** The `DeviceProfile` format is PSU-only (`type: psu` and PSU
   SCPI templates). A generic SCPI meter would need a new profile type plus scanner routing
   templates, which do not fit the current profile mechanism cleanly. So there is no `scpi.dmm`
   yet. A real driver will need a profile with a programming-manual reference and stays
   `verified: false` until it is tested on hardware.

10. **Simulated board `sim.sensor_node`.** A world device like `sim.ecu`: it has no operations
    and policy cannot reference it. The bench configures only its wiring (PSU channel, an
    optional relay, the serial console, the meter that probes it) and a noise seed. Its
    behaviour (the SN-B board, revision B, as assembled, with two assembly faults) is fixed in
    `drivers/sim/sensor_node.py`, so neither the bench files nor `bench_describe` reveal the
    faults to an agent that has to find them. It offers the test points `TP_VIN`, `TP_5V0`,
    `TP_3V3` and `TP_GND`; `TP_CLK` (16 MHz) is not offered, because the bench has no frequency
    counter. A meter point the board does not offer is a cross-validation warning and a
    protocol error when read, never a made-up value. The board's numbers follow the example's
    ground truth, which is kept outside this repository.

11. **Example.** `examples/sensor-node-bench/` (bench, policy, reference plan) is an example,
    not a `benchwarden init` template, so no CLI flag changes.

## Consequences

- Spec: POLICY_SPEC §2, §3, §6, §8 and §9; MCP_INTERFACE §2.1 and §2.2 (32 tools);
  ARCHITECTURE §4, §8.7, §11 and §21; REQUIREMENTS MCP-2 and the new DRV-14.
- The INV-3 non-vacuity test requires every agent-callable op to be allowed somewhere. The
  reference sim bench has no meter, so `dmm.measure` is checked on the sensor-node bench; the
  test still fails for any new op without such a case.
- The reference plan on the simulator gives REQ-PWR-03, REQ-PWR-06 and REQ-PWR-07 failed and
  all other cases passed. REQ-PWR-07 fails because the 3.3 V rail is 3.17 V at every input
  voltage (the same wrong LDO as REQ-PWR-03). The example's ground truth lists only REQ-PWR-03
  and REQ-PWR-06 as expected failures; that list needs the owner's decision.
