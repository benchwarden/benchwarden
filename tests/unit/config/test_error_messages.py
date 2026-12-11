"""Error-message snapshots for common mistakes (CFG-2, NFR-USE-2).

Each mistake applies one edit to the sim-bench example and renders every issue as
`benchwarden validate` would. Regenerate the goldens after a deliberate wording change with
`BW_UPDATE_SNAPSHOTS=1 uv run pytest tests/unit/config/test_error_messages.py` and review the diff.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from benchwarden.config.bench import Bench
from benchwarden.config.crossval import Context, cross_validate
from benchwarden.config.issues import ConfigError, ConfigIssue
from benchwarden.config.loader import LoadedDocument, load_profiles, load_text
from benchwarden.config.plan import Plan
from benchwarden.config.policy import Policy

ROOT = Path(__file__).resolve().parents[3]
SIM = ROOT / "examples" / "sim-bench"
SNAPSHOTS = ROOT / "tests" / "fixtures" / "config" / "snapshots"
TEXTS = {
    "bench": (SIM / "bench.yaml").read_text(encoding="utf-8"),
    "policy": (SIM / "policy.yaml").read_text(encoding="utf-8"),
    "plan": (SIM / "plans" / "quick-smoke.yaml").read_text(encoding="utf-8"),
}


@dataclass(frozen=True)
class Mistake:
    name: str
    doc: str  # which document the edit applies to
    old: str
    new: str
    as_kind: str | None = None  # load the edited text as another kind (wrong --flag)


MISTAKES = [
    Mistake("duration_bare_number", "policy", "lease_ttl: 120s", "lease_ttl: 120"),
    Mistake("unknown_field_typo", "policy", "max_step: {voltage: 6.0}", "max_stpe: {voltage: 6.0}"),
    Mistake("wrong_document_kind", "policy", "", "", as_kind="bench"),
    Mistake("unsupported_version", "bench", "version: 1", "version: 2"),
    Mistake(
        "unquoted_on_as_relay_state",
        "plan",
        "relay: K1, state: closed}\n\ncases",
        "relay: K1, state: on}\n\ncases",
    ),
    Mistake("invalid_identifier", "plan", "  - id: smoke", "  - id: smoke test"),
    Mistake(
        "can_id_out_of_range", "policy", "to: 0x2FF}    # test stimulus frames", "to: 0x20000000}"
    ),
    Mistake("can_data_bad_hex", "policy", 'data_prefix: "02 10 02"', 'data_prefix: "02 1G 02"'),
    Mistake(
        "limit_above_rating",
        "policy",
        "voltage: {min: 0.0, max: 14.5}",
        "voltage: {min: 0.0, max: 34.0}",
    ),
    Mistake(
        "unknown_device_in_policy",
        "policy",
        "  psu1:\n    psu.measure",
        "  psu_1:\n    psu.measure",
    ),
    Mistake(
        "agent_with_admin_role",
        "policy",
        "claude-agent: {kind: agent, role: operator}",
        "claude-agent: {kind: agent, role: admin}",
    ),
    Mistake(
        "relay_without_safe",
        "bench",
        '"KL15 ignition line", safe: open, index: 1}',
        '"KL15 ignition line", index: 1}',
    ),
    Mistake(
        "two_ops_in_one_step",
        "plan",
        "      - psu.output: {device: psu1, channel: ch1, enabled: true}",
        "      - psu.output: {device: psu1, channel: ch1, enabled: true}\n        wait: "
        "{duration: 1s}",
    ),
    Mistake("misspelled_op", "plan", "      - psu.set: {device", "      - psu.sett: {device"),
    Mistake(
        "energizing_safe_state_step",
        "bench",
        "channel: ch1, params: {enabled: false}}",
        "channel: ch1, params: {enabled: true}}",
    ),
    Mistake("unquoted_time_of_day", "policy", 'from: "18:00"', "from: 18:00"),
    Mistake("duplicate_key", "policy", "mode: assisted\n", "mode: assisted\nmode: autonomous\n"),
    Mistake(
        "interlock_unknown_state_key",
        "policy",
        "{state: relays.K4, eq: closed}",
        "{state: relays.K44, eq: closed}",
    ),
]

MODELS: dict[str, type[Bench] | type[Policy] | type[Plan]] = {
    "bench": Bench,
    "policy": Policy,
    "plan": Plan,
}


def _render(mistake: Mistake) -> str:
    texts = dict(TEXTS)
    if mistake.old:
        assert texts[mistake.doc].count(mistake.old) == 1, mistake.old
        texts[mistake.doc] = texts[mistake.doc].replace(mistake.old, mistake.new)
    issues: list[ConfigIssue] = []
    docs: dict[str, LoadedDocument[object] | None] = {}
    for kind in ("bench", "policy", "plan"):
        model = (
            MODELS[mistake.as_kind] if (kind == mistake.doc and mistake.as_kind) else MODELS[kind]
        )
        try:
            doc = load_text(texts[kind], model, file=f"{kind}.yaml")  # type: ignore[arg-type]
        except ConfigError as exc:
            issues.extend(exc.issues)
            docs[kind] = None
            continue
        issues.extend(doc.warnings)
        docs[kind] = doc  # type: ignore[assignment]
    bench = docs["bench"]
    if bench is not None and isinstance(bench.model, Bench):
        ctx = Context(
            bench=bench,  # type: ignore[arg-type]
            policy=docs["policy"],  # type: ignore[arg-type]
            profiles=load_profiles(),
            plans=[docs["plan"]] if docs["plan"] is not None else [],  # type: ignore[list-item]
            bench_dir=SIM,
        )
        issues.extend(cross_validate(ctx))
    return "".join(issue.format() + "\n" for issue in issues)


@pytest.mark.parametrize("mistake", MISTAKES, ids=[m.name for m in MISTAKES])
def test_error_message_snapshot(mistake: Mistake) -> None:
    rendered = _render(mistake)
    assert rendered, "the mistake produced no issue at all"
    assert any(
        line for line in rendered.splitlines() if "warning:" not in line
    ) or mistake.name.startswith("warn")
    golden = SNAPSHOTS / f"{mistake.name}.txt"
    if os.environ.get("BW_UPDATE_SNAPSHOTS") == "1":
        golden.write_text(rendered, encoding="utf-8")
    assert golden.is_file(), f"missing snapshot {golden.name}; run with BW_UPDATE_SNAPSHOTS=1"
    assert rendered == golden.read_text(encoding="utf-8")


def test_every_message_is_one_sentence_with_location() -> None:
    """NFR-USE-2: each issue has a location and a message ending in a full stop."""
    for mistake in MISTAKES:
        for line in _render(mistake).splitlines():
            location, _, rest = line.partition(": ")
            assert location.split(":")[0].endswith(".yaml")
            message = rest.split(" Hint: ")[0]
            assert message.rstrip().endswith((".", "?")), line


def test_no_stale_snapshots() -> None:
    names = {m.name for m in MISTAKES}
    assert {p.stem for p in SNAPSHOTS.glob("*.txt")} == names
