# ADR-0007: Declared actions only, never a shell

- **Status:** Accepted
- **Date:** 2026-10-01
- **Deciders:** project owner (from the v0.1 specification, ARCHITECTURE §21)

## Context

Benches need external tools (for example firmware flashers). Letting agents run arbitrary commands,
or building command strings, invites remote code execution and prompt-injection attacks. A DUT log
line could steer the agent into running something harmful.

## Decision

Only actions declared in `bench.yaml` can run. Each runs as an argv list, never through a shell.
- Placeholders are typed, validated params substituted as whole argv elements.
- The executable is resolved to an absolute path and checked against `allowed_executables`.
- File params are confined to the allowed directories.
- The working directory is confined to the bench project and the environment is allowlisted.
- Every action has a timeout and is killed when it expires.
- Output goes to a bounded artifact.

No code path uses `shell=True`, `os.system` or string-built commands (INV-11).

## Consequences

- Injection strings stay single, inert argv elements, and traversal is rejected. Security tests
  cover both.
- Bench owners must declare each tool and its parameters up front.
- Only `drivers/actions.py` may start processes, and the lint configuration documents that.
