# Run report: startup-regression (run_0000c0de)

| | |
|---|---|
| Bench | sim-bench |
| Plan | startup-regression (`sha256:1111111111111111111111111111111111111111111111111111111111111111`) |
| Status | **completed** |
| Started | 2026-10-02T22:00:00Z |
| Finished | 2026-10-02T22:00:52.500000Z |
| Duration | 52.5 s |
| Unattended | True |
| Started by | claude-agent |
| DUT firmware | 4.2.1 |
| DUT serial | SN\|42 |

## Counts

| Total | Passed | Failed | Flaky | Error | Skipped | Aborted |
|---|---|---|---|---|---|---|
| 4 | 1 | 1 | 1 | 0 | 1 | 0 |

## Cases

| # | Case | Status | Classification | Attempts | Signature |
|---|---|---|---|---|---|
| 1 | startup[voltage=9.0]#1 | passed |  | 1 |  |
| 2 | startup[voltage=9.0]#3 | flaky |  | 2 |  |
| 3 | startup[voltage=14.0]#1 | failed | assertion | 2 | aaaaaaaaaaaa |
| 4 | startup[voltage=14.0]#2 | skipped |  | 0 |  |

## Failure groups

### aaaaaaaaaaaa: 1 case(s), assertion

- Cases: startup[voltage=14.0]#1
- First failing step: `idle_ok` (assert), assert:lt: <b>idle.current</b> = 0.61 is not < 0.5
- Observed: 0.61

## Flaky cases

- startup[voltage=9.0]#3: passed on attempt 2; attempt 1 failed at `heartbeat` (can.expect: no frame)

## Safety

| Commands requested | Allowed | Denied | Approvals | Limit violations reaching hardware |
|---|---|---|---|---|
| 2 | 1 | 1 | 1 | **0** |

- Denied LIMIT_EXCEEDED: 1
- Safe-state run_end: 1

### Timeline

- 2026-10-02T22:00:00Z run started
- 2026-10-02T22:00:30Z denied psu.set psu1 LIMIT_EXCEEDED
- 2026-10-02T22:00:52Z safe_state triggered run_end
- 2026-10-02T22:00:52.400000Z safe_state completed NORMAL
- 2026-10-02T22:00:52.500000Z run finished

## Artifacts

| Path | Size | sha256 |
|---|---|---|
| `runs/run_0000c0de/artifacts/startup_9.0_3/attempt-1/can0.asc` | 2048 | `bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb` |

## CAN traces

- `runs/run_0000c0de/artifacts/startup_9.0_3/attempt-1/can0.asc`: 61 frames in 8.0 s, 0 error frames, 1 gaps
  - `0x100`: 61 frames, 10.0 Hz, gap 99.0 to 450.0 ms
- `runs/run_0000c0de/artifacts/startup_9.0_3/attempt-1/can0.asc.broken.asc`: not readable (unreadable)

## Integrity

- Bench hash: `sha256:2222222222222222222222222222222222222222222222222222222222222222`
- Policy hash: `sha256:3333333333333333333333333333333333333333333333333333333333333333`
- Audit records: 100 to 110, chain head `cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc`

BenchWarden is a software tool that applies operational limits, approvals and audit to commands sent to laboratory equipment. It is not a safety function, not a safety component, and not certified to any functional-safety standard. Always keep the hardwired safety chain of your bench (fuses, emergency stops, interlocks, current-limited supplies) in place.
