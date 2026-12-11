# First run with a real model: SN-B revision B

11 December 2026 · model `claude-opus-5-5` · simulated bench · plan approved by a human · run
`run_5bb47308`

Until now, the reading and planning steps of `benchwarden board demo` used a scripted model. In
this run Claude read the board's documents and wrote the plan itself. BenchWarden checked the plan,
a person approved it, and BenchWarden ran it. The report is published as it came out, including
what it got wrong.

| Requirements | PASS | FAIL | NOT TESTED |
|---:|---:|---:|---:|
| 12 | 7 | 3 | 2 |

Full report: [report.md](report.md) (also [report.html](report.html), which GitHub shows as source;
the rendered copy is at [benchwarden.dev/runs/sn-b-rev-b/](https://benchwarden.dev/runs/sn-b-rev-b/)).

## What happened

- **Read.** Three documents: requirements, schematic netlist and a datasheet extract. Claude
  turned them into 12 requirements with 17 checkable criteria ([test-basis.json](test-basis.json)),
  and marked the clock requirement as not testable because the bench has no frequency counter.
- **Planned.** 11 test cases, 127 steps ([plan.yaml](plan.yaml)). The deterministic guards checked
  the plan before anything ran: supply voltages from 9.0 V to 16.0 V, under the 16.5 V policy limit
  and the 20 V absolute maximum of the buck converter; a 0.25 A current limit, as the requirements
  ask; every device, channel and test point exists; every testable criterion is covered. It passed
  the first time.
- **Approved.** A person approved the plan once, before the first command.
- **Ran.** 79 bench commands, all through BenchWarden's policy engine. 0 denied, 0 limit violations
  reached the instruments. The run took 15.9 s ([results.json](results.json)).
- **Reported.** Verdicts come from the measurements compared with the limits, in code. Claude only
  writes the hypotheses, and the report labels them as not verified.

## What it found

The simulated board has two assembly faults built in (`sim.sensor_node`, revision B). Their values
are in the simulator, not in any document Claude read, so they can only be found by measuring.

| Requirement | Limit | Measured | Claude's hypothesis (not verified) |
|---|---|---|---|
| REQ-PWR-03, 3.3 V rail at 12.0 V | 3.20 V to 3.40 V | 3.172 V | U2 regulates below its own datasheet minimum: a wrong or out-of-spec part, or a ground offset. |
| REQ-PWR-07, 3.3 V rail at 16.0 V | 3.20 V to 3.40 V | 3.171 V | The same value as at 12.0 V, so not caused by the input voltage. |
| REQ-PWR-06, rails at 9.0 V | 4.85 V to 5.15 V | 0.000 V | The buck converter does not start. A possible cause: its real enable threshold is above the 8.0 V the R3/R4 divider should give. |

Both hypotheses point at the faults that are built in: a wrong regulator variant (the rail sits at
3.17 V) and an undervoltage lockout that turns the board on only at 9.4 V.

## What it got wrong

REQ-PWR-01 says the board operates from 9.0 V to 16.0 V. It does not start at 9.0 V, so this should
be a FAIL. Claude's plan made "the board boots" a precondition of the check, the precondition
failed, and the verdict became NOT TESTED. The scripted demo marks it FAIL. We count this as a miss.

## Limits of this run

- The board, the power supply and the multimeter are simulated. No real instrument was connected.
- SN-B is a fictional example board with short documents. Real boards have longer datasheets and
  messier requirements.
- One run of one model. Another run can plan differently.

## Reproduce it

```
pip install "benchwarden[board]"
benchwarden board demo --out sn-b-work          # copies the example board, scripted model, no key
export ANTHROPIC_API_KEY=sk-ant-...             # or a line in ./.env
cd sn-b-work
benchwarden board run sn-b --bench sn-b/bench/bench.yaml --policy sn-b/bench/policy.yaml --revision rev-b
```

The run stops at `APPROVAL NEEDED` and prints the command that approves the plan. Local file paths
were removed from the files here; nothing else was changed.
