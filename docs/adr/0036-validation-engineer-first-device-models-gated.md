# ADR-0036: Focus back on the AI validation engineer; device models as a gated second workflow

- **Status:** Accepted
- **Date:** 2026-11-27
- **Deciders:** owner ("focus on the real product we have pitched and the real problem we are
  trying to solve", and "write it up in concept.md and the ADR", 27 Nov 2026)
- **Partly supersedes:** ADR-0032 (the release track as the main line of work)

## Context

ADR-0032 (23 Nov 2026) made the release trace diff the work until its v0.1, and paused the
bench phases. The diff, its engine and five free browser tools are built; the tools are live on
benchwarden.dev. But the product the owner pitched (the Physical AI Growth Lab application and
`benchwarden-application/concept.md`, private repository) is the AI validation engineer: it reads a new board
revision's schematic, datasheets and requirements, plans the validation, runs it on the lab's
own instruments inside limits it cannot override through BenchWarden's MCP tools (that holds when it cannot run commands or edit files as the server's OS user), and writes the report against the spec. The
problem it solves is the days to weeks of manual work per board revision.

Where that product stands on 27 Nov 2026 (STATUS):

- built: the safety layer (policy engine, safety runtime, audit, 32 MCP tools, INV-1 to INV-14)
  and the validator flow (`benchwarden board run|demo`, ADR-0027 to ADR-0031);
- proven only in simulation: the flow runs end to end on the simulated SN-B board, with real
  ESP32 firmware in an emulator (ADR-0029), but always with the scripted model: the real model
  has never run, because no Anthropic key has been available;
- missing: a real SCPI multimeter driver (profiles cover power supplies only), any run on real
  hardware, and pilots.

A second idea came up on 27 Nov: emulate the external devices of a board (sensors, EEPROMs,
displays, UART modules, CAN and Modbus nodes, motor driver chips) at their interface, and let
the agent build those device models from datasheets and vendor drivers, each with a published
confidence level. Firmware and validation plans could then be tested before the hardware
exists, and the growing model library would be an asset that is hard to copy.

## Decision

1. **The AI validation engineer is the main line of work again.** The bench track paused by
   ADR-0032 resumes. In order: the first run of `benchwarden board run` with the real model on
   SN-B, recorded as it is; a SCPI multimeter driver and profile format; the first validation on
   a real bench (SCPI power supply, SCPI multimeter, an ESP32 dev board, then an evaluation
   board); pilots on customers' boards.
2. **The trace diff and the free tools stay, as a side track.** The tools bring traffic and stay
   free and live. The diff ships when it serves a pilot or the free tools; the 20 Dec 2026
   pre-order and its price are withdrawn from the landing page (benchwarden-tools `669d26d`), which
   now offers a pilot of the validation engineer.
3. **Device models become a second workflow on the same core, gated by one experiment.** The
   workflow is: datasheet, application notes, errata and existing drivers in; a structured spec
   (register map in SystemRDL, behaviour, interface) extracted twice by independent runs and
   reviewed where they differ; one model generated for two runtimes (a simulation model, first in
   Renode, and later an emulator target); validation without the part (consistency checks,
   worked examples from the datasheet as tests, the vendor's own driver run against the model,
   fault injection); a check against the real part on a bench; publication with a confidence
   tier (T0 extracted and consistent, T1 datasheet examples pass, T2 vendor drivers pass, T3
   matches a real-part recording, T4 used in customer projects without reported defects).
4. **The gate.** Before any device-model work beyond the experiment, measure on real inputs:
   the extraction accuracy of the real model on SN-B's documents and on three public datasheets
   (for example BME280, SHT4x, INA219), the disagreement rate between two extractions, the human
   review minutes per part, and, for one of them, whether the vendor's driver runs correctly
   against a generated model in Renode. The same measurement is the proof the pitched product
   needs (the "Read" step), so the experiment costs the main line nothing extra.
5. **Not now:** an emulator board, FPGA work, motor models (they need real-time physics) and a
   batch of ten sensors. They are revisited after the gate and after the first real-bench
   validation.

## Consequences

- STATUS marks the bench track as resumed. The safety invariants INV-1 to INV-14 and their tests
  are unchanged; the release-track engine (ADR-0032 decision 3, `engine-is-pure`) stays as it is.
- New work items, in order: real-model run on SN-B; extraction measurements on three datasheets;
  SCPI multimeter driver; real-bench run; Renode differential test for one sensor; bus capture
  (I2C/SPI) as an instrument for real-part checks.
- Public wording follows the existing rules: device models are labelled with their tier, never
  presented as equivalent to the real part. Emulation tests firmware and plans against a part's
  documented behaviour; it does not catch the real part's quirks and errata, noise, signal
  integrity, layout errors, thermal or EMI effects. Final validation stays on the real board.
- The buyer widens from validation teams to firmware teams once device models ship; messaging
  stays aimed at validation and test engineers until pilots show otherwise.

## Alternatives

- **Keep the trace diff as the main line (ADR-0032).** Rejected by the owner on 27 Nov: it is
  not the product pitched, and it leaves the core claim (the AI reads, plans and runs safely on
  real hardware) unproven.
- **Build the device-model library now, as its own product.** Rejected for now: it depends on
  the same unproven datasheet extraction, needs a new buyer, and the go/pivot review is on
  8 Jan 2027. It is gated by the experiment in decision 4.
- **Design an emulator board first.** Rejected for now: a PC simulator (Renode) delivers the
  "before hardware" value without hardware design or stock; a board, and later an FPGA, follow
  only if timing needs them.
