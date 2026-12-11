"""JSON Schema export (CFG-5): deterministic, committed and up to date, and describes the format."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from benchwarden.config.schema import build_schemas, check_schemas, export_schemas

ROOT = Path(__file__).resolve().parents[3]
SCHEMAS = ROOT / "schemas"
EX = ROOT / "examples"

DOCS = [
    ("bench", EX / "sim-bench/bench.yaml"),
    ("bench", EX / "real-bench-template/bench.yaml"),
    ("policy", EX / "sim-bench/policy.yaml"),
    ("policy", EX / "real-bench-template/policy.yaml"),
    ("plan", EX / "sim-bench/plans/startup-regression.yaml"),
    ("plan", EX / "sim-bench/plans/quick-smoke.yaml"),
    ("bench", EX / "sensor-node-bench/bench.yaml"),
    ("policy", EX / "sensor-node-bench/policy.yaml"),
    ("plan", EX / "sensor-node-bench/plans/sn-b-validation.yaml"),
    ("profile", EX / "profiles/sim_psu_30v5a.yaml"),
    ("profile", EX / "profiles/generic_scpi_psu.yaml"),
]


def _validator(kind: str) -> jsonschema.Draft202012Validator:
    schema = json.loads((SCHEMAS / f"{kind}.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def test_committed_schemas_are_up_to_date() -> None:
    assert check_schemas(SCHEMAS) == [], "run: uv run benchwarden schema export"


def test_build_is_deterministic() -> None:
    first = build_schemas()
    assert first == build_schemas()
    assert sorted(first) == [
        "bench.schema.json",
        "plan.schema.json",
        "policy.schema.json",
        "profile.schema.json",
    ]


@pytest.mark.parametrize(("kind", "path"), DOCS, ids=[f"{k}:{p.name}" for k, p in DOCS])
def test_examples_validate_against_schema(kind: str, path: Path) -> None:
    data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    errors = sorted(_validator(kind).iter_errors(data), key=str)
    assert not errors, errors[0].message


def test_schema_rejects_unknown_fields_and_double_device() -> None:
    policy: Any = yaml.safe_load((EX / "sim-bench/policy.yaml").read_text(encoding="utf-8"))
    policy["devices"]["psu1"]["psu.set"]["limts"] = {}
    assert list(_validator("policy").iter_errors(policy))
    plan: Any = yaml.safe_load(
        (EX / "sim-bench/plans/quick-smoke.yaml").read_text(encoding="utf-8")
    )
    plan["cases"][0]["steps"][3]["can.expect"]["device"] = "can0"  # bus is already set
    assert list(_validator("plan").iter_errors(plan))


def test_check_reports_missing_stale_and_extra(tmp_path: Path) -> None:
    assert len(check_schemas(tmp_path)) == 4
    export_schemas(tmp_path)
    assert check_schemas(tmp_path) == []
    (tmp_path / "plan.schema.json").write_text("{}", encoding="utf-8")
    (tmp_path / "old.schema.json").write_text("{}", encoding="utf-8")
    problems = check_schemas(tmp_path)
    assert any("plan.schema.json is stale" in p for p in problems)
    assert any("old.schema.json does not belong" in p for p in problems)
