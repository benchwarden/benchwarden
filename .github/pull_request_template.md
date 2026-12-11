## What and why

<!-- One or two sentences. Link the issue or requirement ID (REQUIREMENTS.md) if there is one. -->

## Checklist

- [ ] Every commit is signed off (`git commit -s`, DCO; see CONTRIBUTING.md).
- [ ] `uv run python scripts/check.py` passes locally.
- [ ] No invariant test (INV-1…INV-14) was weakened, skipped or removed.
- [ ] Spec, CHANGELOG (Unreleased) and, for a decision, an ADR are updated with the change.
- [ ] Public contracts (MCP tools, config format, CLI flags, exit codes) are unchanged, or the snapshot, docs and CHANGELOG say how they changed.
- [ ] UI changes follow docs/design/DESIGN.md (tokens only, glyph + word for every state).
