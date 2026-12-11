# ADR-0001: Implement BenchWarden in Python

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

BenchWarden drives lab instruments, CAN interfaces, serial consoles and relay boards. The libraries
for these are mature in Python: PyVISA/pyvisa-py, python-can, pyserial, pymodbus and cantools. So
are the official MCP SDK and the test tooling (pytest, Hypothesis). Validation engineers who will
extend BenchWarden (profiles, drivers, actions) usually write Python already.

## Decision

Implement BenchWarden in Python ≥ 3.11 (developed on 3.12; CI on 3.11–3.13), packaged with hatchling
in a src layout and managed with uv. Use `mypy --strict`, ruff and import-linter to make up for
Python's dynamic nature.

## Consequences

- Direct use of the lab ecosystem, and a low barrier for contributors.
- BenchWarden is not real-time (ARCHITECTURE §18). Fast control loops belong in the DUT or the
  instrument.
- Correctness relies on strict typing, contracts and a high test bar rather than on the language.
