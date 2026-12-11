# ADR-0028: Command results commit in device order, not in thread order

- **Status:** Accepted
- **Date:** 2026-11-11
- **Deciders:** project owner (release soak of 2026-11-10, NFR-REL-1)

## Context

The 12-hour release soak (`tests/soak`, the chaos machine of `tests/property/test_chaos.py`)
stopped after 1.5 hours and 15,260 examples with one physical violation: **"K4 closed while the
PSU output is on"**, the combination the sim policy's interlock `no-short-while-powered` forbids.
Hypothesis could not replay the example (the machine uses real threads), so the cause was found
by reading the executor.

Two actuations on the same state key can both be allowed: `psu.output off` and `psu.output on`
while K4 is open (the interlock is definitively false whatever the output is). The executor marks
the key unknown and *pending* for both (ADR-0017 D1), enqueues the jobs under the gate lock, and
the device worker runs them in that order: off, then on. Each submitting thread then waits for its
own job and commits its result under the gate lock. Before this ADR the commit order was the
thread order: when the key became free, the *last committer's* projection was written. If the
thread of the earlier command (off) was descheduled between its job finishing and taking the lock,
it committed after the later command (on), and the state recorded `psu1.ch1.output = False,
known` while the supply was on. The next `relay.set K4 closed` with a valid approval was then
allowed by the interlock and closed K4 on a powered output. The unit test
`test_a_result_committed_late_never_overwrites_a_later_command` reproduces this deterministically
(it fails on the previous executor).

The same inversion applied to read-back values the job returned (`commanded`) and to
measurements (`measured`).

## Decision

1. **Every dispatch gets a sequence number** (`_Dispatched.seq`), taken under the gate lock.
   Because the worker queue is ordered by submission and each device worker runs one job at a
   time, dispatch order is execution order on a device.
2. **The executor remembers, per state key, the sequence number of the latest command that
   changes it** (`_latest`). On completion, a command's projection is applied only to the keys it
   is the latest dispatched command for; those are known from then on, even if an earlier command
   on the same key has not committed yet (the worker ran it earlier). A command that is not the
   latest for a key leaves that key alone: a later command owns it, whether that command is still
   running (the key stays unknown and pending) or has already committed (its value stands).
3. **Read-back and measured values follow the same rule:** a value for a key a later command has
   changed since is dropped.
4. Unchanged: a safe-state pass that began after the dispatch owns the state (the commit is
   skipped), fenced and failed actuations leave their keys unknown (STA-4), and keys stay pending
   until the last in-flight command on them has settled.

## Consequences

- The state can no longer regress to an earlier command's value; INV-10 holds across commit-order
  inversions. `tests/unit/core/test_executor_races.py` gains the reproduction.
- Behaviour change visible to tests only: a key becomes known as soon as its *latest* command
  completes, not when *all* in-flight commands on it have completed. The earlier commands have
  already run on the serial worker, so the value is the device's.
- Monitor measurements are still written in arrival order (the monitor does not go through the
  dispatch sequence); they are informational and bounded by the next read.
- The soak is rerun after this change; its result is recorded in STATUS.
