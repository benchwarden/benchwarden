# RIGOL DP832: device profile `rigol_dp832`

**Status: not tested on an instrument.** The profile is written from the manual and checked against
a simulated DP832 (`tests/unit/drivers/test_rigol_dp832.py`). It stays `verified: false` until the
hardware protocol below has passed and its results are recorded here.

**Source:** RIGOL, *DP800 Series Programming Guide*, Dec. 2013, publication PGH03105-1110. The page
for each command is in the profile.

## Before you connect it

1. **OVP and OCP are off by default on the DP832**, and programming a level does not switch them on
   (p. 2-54, 2-58). With `native_protection: {mode: required}` (the default), BenchWarden sets the
   levels, switches both on and reads back the level and the state before the first actuation
   (ADR-0039). Confirm it on the front panel the first time (check 7 below).
2. **Keep the track function off** (p. 2-62; off by default). With track on, changing one channel's
   voltage also changes the other channel's setpoint. BenchWarden checks the channel it commands,
   so a policy limit on CH2 does not stop a CH1 command from moving CH2. Declare both channels in
   `bench.yaml` even if you use one, so that OVP is programmed on both.
3. **CH3 is not in the profile.** It is a 5 V channel, and a profile has one rating for all its
   channels. Leave CH3 off or use it by hand.
4. **Check the interface.** On the DP832 (unlike the DP832A), LAN and RS232 are options (p. 2-25).

## Bench configuration

```yaml
psu1:
  driver: scpi.psu
  profile: rigol_dp832
  connection: {resource: "USB0::0x1AB1::0x0E11::DP8XXXXXXXXXX::INSTR"}   # CHANGE
  expect_identity: "^RIGOL TECHNOLOGIES,DP832,"     # a DP832A answers DP832A
  native_protection: {mode: required, ovp_margin_v: 0.5, ocp_margin_a: 0.2}
  channels:
    ch1: {label: "DUT supply"}
    ch2: {label: "unused"}
```

## Hardware protocol (TEST_PLAN §7) and DP832 checks

Use a dummy load. Record the date, the serial number's prefix, the firmware and the result.

| # | Check | Result |
|---|---|---|
| 1 | `benchwarden doctor`: the identity matches; note the exact `*IDN?` answer | not run |
| 2 | Set 5.00 V / 0.5 A on CH1, then CH2: front panel and read-back agree | not run |
| 3 | Set 12.345 V: how the 10 mV resolution of a DP832 without the accuracy option rounds, and whether the read-back stays within the tolerance | not run |
| 4 | A request above the policy maximum is denied; the instrument does not change | not run |
| 5 | Select another channel on the front panel during a run: commands still reach the right channel | not run |
| 6 | Output on and off per channel; `bench_status` matches the front panel | not run |
| 7 | After the first command, the front panel shows OVP and OCP **on** at policy maximum plus margin, on every declared channel. Lower OVP by hand until it trips: BenchWarden reports the trip | not run |
| 8 | Stop the client (HTTP, TTL 20 s): safe state on the front panel, bench latched | not run |
| 9 | `kill -9` the server: outputs keep their last state, OVP is still on; a restart turns the outputs off | not run |
| 10 | Switch OVP off on the front panel: the next check (`reverify_interval`, or after a driver error) switches it on again | not run |
| 11 | Track enabled by hand: record what BenchWarden does when CH1 is set | not run |
