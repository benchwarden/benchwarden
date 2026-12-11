"""JSON Schema export of the configuration document kinds (CFG-5).

The schemas under `schemas/` are generated from the pydantic models and must never be edited by
hand. `check_schemas()` reports files that are missing, stale or unexpected, so CI can fail on
schemas that are out of date.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from benchwarden.config.bench import Bench
from benchwarden.config.plan import Plan
from benchwarden.config.policy import Policy
from benchwarden.config.profile import DeviceProfile

SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"

SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "bench": Bench,
    "profile": DeviceProfile,
    "policy": Policy,
    "plan": Plan,
}


def schema_filename(name: str) -> str:
    return f"{name}.schema.json"


def build_schemas() -> dict[str, str]:
    """Return {filename: JSON text} for every document kind. Deterministic output."""
    out: dict[str, str] = {}
    for name, model in SCHEMA_MODELS.items():
        schema = model.model_json_schema(by_alias=True, mode="validation")
        schema = {"$schema": SCHEMA_DIALECT, **schema}
        schema["description"] = (
            f"BenchWarden {model.__name__} document (format version 1). Generated from the "
            "pydantic models; do not edit by hand. See docs/POLICY_SPEC.md."
        )
        text = json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        out[schema_filename(name)] = text
    return out


def export_schemas(out_dir: Path) -> list[Path]:
    """Write all schemas to `out_dir` (created if needed). Side effect: writes files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename, text in build_schemas().items():
        path = out_dir / filename
        path.write_text(text, encoding="utf-8", newline="\n")
        written.append(path)
    return written


def check_schemas(out_dir: Path) -> list[str]:
    """Compare committed schemas with the models; one problem per stale, missing or extra file."""
    problems: list[str] = []
    expected = build_schemas()
    for filename, text in expected.items():
        path = out_dir / filename
        if not path.is_file():
            problems.append(f"{path} is missing.")
        elif path.read_text(encoding="utf-8") != text:
            problems.append(f"{path} is stale.")
    if out_dir.is_dir():
        for path in sorted(out_dir.glob("*.schema.json")):
            if path.name not in expected:
                problems.append(f"{path} does not belong to any document kind.")
    return problems
