"""Validation issues (errors and warnings) with file, YAML path, line:col and a fix hint (CFG-2/6).

Pydantic errors are turned into one human sentence plus a hint. Their locations are mapped back to
YAML paths such as `devices.psu1.psu.set.limits.voltage.max` or `cases[0].steps[2]`.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Literal

from pydantic import ValidationError

from benchwarden.config.ops import PLAN_OPS
from benchwarden.config.types import TAG_PREFIX

Severity = Literal["error", "warning"]
PathElem = str | int
YamlPath = tuple[PathElem, ...]
Mark = tuple[int, int]  # 1-based (line, column)


@dataclass(frozen=True)
class ConfigIssue:
    """One validation finding."""

    severity: Severity
    message: str
    file: str | None = None
    path: str = ""
    line: int | None = None
    col: int | None = None
    hint: str | None = None
    rule: str | None = None

    def format(self) -> str:
        """`file:line:col: [warning: ]path: message Hint: hint`."""
        where = self.file or "<input>"
        if self.line is not None:
            where += f":{self.line}"
            if self.col is not None:
                where += f":{self.col}"
        prefix = "warning: " if self.severity == "warning" else ""
        text = f"{where}: {prefix}"
        if self.path:
            text += f"{self.path}: "
        text += self.message
        if self.hint:
            text += f" Hint: {self.hint}"
        return text

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ConfigError(Exception):
    """Raised when a document cannot be loaded. Carries every issue found."""

    def __init__(self, issues: Sequence[ConfigIssue]) -> None:
        self.issues = list(issues)
        errors = [i for i in self.issues if i.severity == "error"]
        first = errors[0].format() if errors else "configuration error"
        more = f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""
        super().__init__(first + more)


def format_path(path: Iterable[PathElem]) -> str:
    """("cases", 0, "steps", 2) → "cases[0].steps[2]"."""
    out = ""
    for elem in path:
        if isinstance(elem, int):
            out += f"[{elem}]"
        else:
            out += ("." if out else "") + elem
    return out


@dataclass
class SourceMap:
    """Positions of YAML nodes: value marks and key marks by path."""

    file: str | None
    marks: dict[YamlPath, Mark] = field(default_factory=dict)
    key_marks: dict[YamlPath, Mark] = field(default_factory=dict)

    def locate(self, path: YamlPath, *, prefer_key: bool = False) -> Mark | None:
        """Mark of `path`, or of its closest existing ancestor."""
        if prefer_key and path in self.key_marks:
            return self.key_marks[path]
        probe = path
        while True:
            if probe in self.marks:
                return self.marks[probe]
            if not probe:
                return None
            probe = probe[:-1]

    def issue(
        self,
        severity: Severity,
        message: str,
        path: YamlPath,
        *,
        hint: str | None = None,
        rule: str | None = None,
        prefer_key: bool = False,
    ) -> ConfigIssue:
        mark = self.locate(path, prefer_key=prefer_key)
        return ConfigIssue(
            severity=severity,
            message=message,
            file=self.file,
            path=format_path(path),
            line=mark[0] if mark else None,
            col=mark[1] if mark else None,
            hint=hint,
            rule=rule,
        )


# ---------------------------------------------------------------------------- pydantic mapping
def resolve_loc(loc: Sequence[Any], data: Any) -> tuple[YamlPath, bool]:
    """Map a pydantic error location onto the input data.

    Drops union tags and pydantic's `[key]` markers. Returns the YAML path and whether the error
    is about a mapping key (an unknown field or an invalid key) rather than a value.
    """
    path: list[PathElem] = []
    is_key = False
    current: Any = data
    for elem in loc:
        if isinstance(elem, str) and (elem.startswith(TAG_PREFIX) or elem.startswith("function-")):
            continue
        if elem == "[key]":
            is_key = True
            continue
        path.append(elem)
        in_map = isinstance(current, Mapping) and elem in current
        in_list = isinstance(current, list) and isinstance(elem, int) and 0 <= elem < len(current)
        current = current[elem] if in_map or in_list else None
    return tuple(path), is_key


def _field_name(path: YamlPath) -> str:
    for elem in reversed(path):
        if isinstance(elem, str):
            return elem
    return "value"


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


_YAML11_BOOL_WORDS = {"on", "off", "yes", "no", "y", "n"}


def _type_hint(err_type: str, value: Any, path: YamlPath, bool_paths: set[YamlPath]) -> str | None:
    if path in bool_paths:
        return (
            "YAML reads unquoted on/off/yes/no as booleans; quote the value (for example "
            '"on") or use the expected word.'
        )
    if isinstance(value, bool) and err_type in {"string_type", "bw_text"}:
        return 'Quote the value to make it a string, e.g. "true".'
    if "safe_state" in path:
        return "Safe-state steps may only de-energize the bench (POLICY_SPEC §2)."
    name = _field_name(path)
    if err_type == "bw_duration" and isinstance(value, int) and not isinstance(value, bool):
        return f"Write {value}s if you meant seconds."
    if isinstance(value, int) and name in {"from", "to"} and "time_windows" in path:
        return 'YAML reads unquoted times like 18:00 as numbers; quote them: "18:00".'
    if isinstance(value, date):
        return 'YAML reads unquoted dates as dates; quote the value, e.g. "2026-10-01".'
    if err_type == "string_type" and isinstance(value, int | float):
        return 'Quote the value to make it a string, e.g. "4.2".'
    if err_type in {"float_type", "int_type"} and isinstance(value, str):
        return "Write numbers without quotes."
    return None


_SPECIFIC_HINTS: dict[str, str] = {
    "bw_duration": "Use whole numbers with h, m, s or ms, for example 1h30m or 250ms.",
    "bw_identifier": "Ids start with a letter, then letters, digits, '_' or '-' (e.g. psu1, K1).",
    "bw_can_id": 'Write CAN ids as integers (0x7E0) or hex strings ("0x7E0").',
    "bw_can_data": 'Write CAN data as hex bytes: data: "02 10 01".',
    "bw_can_pattern": 'Use two hex digits or "??" per byte: data: "02 ?? 01".',
    "bw_safe_state_op": "Safe-state steps may only de-energize the bench (POLICY_SPEC §2).",
    "bw_driver": "Check the driver name against POLICY_SPEC §3.",
    "bw_placeholder": 'A placeholder is a whole value naming a matrix variable: "{voltage}".',
    "bw_regex": "Check the regular expression syntax (Python re module).",
    "bw_clock_time": 'Quote times and use two digits: from: "08:00".',
    "bw_timezone": "Use an IANA name such as Europe/Berlin.",
    "bw_limit_param": "limits/max_step keys must be numeric parameters of the op (POLICY_SPEC §2).",
}

_FIELD_HINTS: dict[str, str] = {
    "safe": "Every relay must declare its safe position: safe: open or safe: closed.",
    "kind": "Start the document with kind: Bench, Policy, Plan or DeviceProfile.",
    "version": "This BenchWarden reads version: 1 documents.",
}


def _did_you_mean(word: str, vocabulary: Iterable[str]) -> str | None:
    matches = difflib.get_close_matches(word, list(vocabulary), n=1, cutoff=0.75)
    return f"Did you mean '{matches[0]}'?" if matches else None


def pydantic_issues(
    exc: ValidationError,
    data: Any,
    source: SourceMap,
    *,
    vocabulary: Iterable[str] = (),
    bool_paths: Iterable[YamlPath] = (),
) -> list[ConfigIssue]:
    """Convert a pydantic ValidationError into ConfigIssues located in the YAML source.

    `bool_paths` are the paths where an unquoted on/off/yes/no was read as a boolean; errors
    there get a hint about YAML 1.1 booleans.
    """
    vocab = set(vocabulary)
    bools = set(bool_paths)
    issues: list[ConfigIssue] = []
    seen: set[tuple[str, str]] = set()
    for err in exc.errors(include_url=False):
        path, is_key = resolve_loc(err["loc"], data)
        err_type = err["type"]
        value = err.get("input")
        name = _field_name(path)
        hint: str | None = None
        if err_type == "extra_forbidden":
            message = f"Unknown field '{name}'."
            hint = _did_you_mean(name, vocab) or "Remove it or check the spelling."
            is_key = True
        elif err_type == "missing":
            message = f"Missing required field '{name}'."
            hint = _FIELD_HINTS.get(name)
        elif is_key:
            message = f"Invalid key {_short(path[-1]) if path else ''}: {err['msg']}."
        else:
            raw = str(err["msg"])
            if raw.startswith("Value error, "):
                raw = raw[len("Value error, ") :]
            if raw.startswith("Input should be "):
                message = f"{name} must be {raw[len('Input should be ') :]}"
                if not isinstance(value, dict | list):
                    message += f"; got {_short(value)}"
            elif raw.startswith("must "):
                message = f"{name} {raw}"
            else:
                message = raw[0].upper() + raw[1:] if raw else raw
            if not message.endswith("."):
                message += "."
            hint = (
                _type_hint(err_type, value, path, bools)
                or _SPECIFIC_HINTS.get(err_type)
                or _FIELD_HINTS.get(name)
            )
            if err_type == "bw_plan_step":
                hint = _plan_step_hint(value, vocab)
        key = (format_path(path), message)
        if key in seen:
            continue
        seen.add(key)
        issues.append(
            source.issue("error", message, path, hint=hint, rule="schema", prefer_key=is_key)
        )
    return issues


def _plan_step_hint(value: Any, vocab: set[str]) -> str:
    if not isinstance(value, dict):
        return "Write each step as a mapping, e.g. - wait: {duration: 1s}."
    ops = [k for k in value if k in PLAN_OPS]
    if len(ops) > 1:
        return f"Split it into separate steps, one for each of: {', '.join(ops)}."
    unknown = [k for k in value if k not in PLAN_OPS and k not in {"id", "timeout", "name"}]
    suggestions = [s for k in unknown if isinstance(k, str) and (s := _did_you_mean(k, vocab))]
    if suggestions:
        return " ".join(suggestions)
    return "Add an operation key, e.g. wait: {duration: 1s}."


def yaml11_bool_word(text: str) -> bool:
    """True for scalars YAML 1.1 turns into booleans although they look like words."""
    return text.lower() in _YAML11_BOOL_WORDS and text.lower() not in {"y", "n"}
