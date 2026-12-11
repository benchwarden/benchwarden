"""YAML → model loading with positions, strict checks and readable errors (CFG-1/2/6/9).

Parsing uses PyYAML's SafeLoader only (no custom tags, no code execution). On top of it:
- every node's line:col is recorded, so errors point at the source
- duplicate mapping keys are an error (PyYAML would silently keep the last one)
- YAML merge keys (`<<`) are rejected, and plans, which are untrusted agent input, may not use
  anchors/aliases and are limited to 256 KiB
- unquoted on/off/yes/no that YAML 1.1 turns into booleans produce a warning unless they land in a
  boolean field
"""

from __future__ import annotations

import types
import typing
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, Generic, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from benchwarden.config.bench import Bench
from benchwarden.config.canonical import document_hash
from benchwarden.config.issues import (
    ConfigError,
    ConfigIssue,
    SourceMap,
    YamlPath,
    format_path,
    pydantic_issues,
    yaml11_bool_word,
)
from benchwarden.config.ops import OPS
from benchwarden.config.plan import Placeholder, Plan
from benchwarden.config.policy import Policy
from benchwarden.config.profile import DeviceProfile

M = TypeVar("M", bound=BaseModel)

MAX_PLAN_BYTES = 256 * 1024
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024

KINDS: dict[str, type[BaseModel]] = {
    "Bench": Bench,
    "Policy": Policy,
    "Plan": Plan,
    "DeviceProfile": DeviceProfile,
}
_KIND_OPTION = {"Bench": "--bench", "Policy": "--policy", "Plan": "--plan", "DeviceProfile": None}
_MERGE_TAG = "tag:yaml.org,2002:merge"


@dataclass(frozen=True)
class _BoolWord:
    path: YamlPath
    text: str
    is_key: bool


@dataclass
class ParsedYaml:
    data: Any
    source: SourceMap
    bool_words: list[_BoolWord] = field(default_factory=list)


@dataclass(frozen=True)
class LoadedDocument(Generic[M]):
    """A validated document with its source positions, hash and warnings."""

    model: M
    source: SourceMap
    hash: str
    warnings: tuple[ConfigIssue, ...] = ()
    path: Path | None = None

    @property
    def file(self) -> str | None:
        return self.source.file


# ---------------------------------------------------------------------------- YAML parsing
class _Builder:
    def __init__(self, source: SourceMap, *, untrusted: bool) -> None:
        self.source = source
        self.untrusted = untrusted
        self.loader = yaml.SafeLoader("")
        self.issues: list[ConfigIssue] = []
        self.bool_words: list[_BoolWord] = []
        self._seen: set[int] = set()
        self._stack: set[int] = set()

    def _mark(self, node: yaml.Node) -> tuple[int, int]:
        return (node.start_mark.line + 1, node.start_mark.column + 1)

    def _error(self, node: yaml.Node, path: YamlPath, message: str, hint: str | None) -> None:
        line, col = self._mark(node)
        self.issues.append(
            ConfigIssue(
                "error", message, self.source.file, format_path(path), line, col, hint, "yaml"
            )
        )

    def build(self, node: yaml.Node, path: YamlPath) -> Any:
        node_id = id(node)
        if node_id in self._stack:
            self._error(node, path, "Recursive YAML aliases are not allowed.", None)
            return None
        if node_id in self._seen and self.untrusted:
            self._error(
                node,
                path,
                "YAML anchors and aliases are not allowed in plans.",
                "Write the repeated values out in full.",
            )
            return None
        self._seen.add(node_id)
        self.source.marks.setdefault(path, self._mark(node))
        self._stack.add(node_id)
        try:
            if isinstance(node, yaml.MappingNode):
                return self._mapping(node, path)
            if isinstance(node, yaml.SequenceNode):
                return [self.build(child, (*path, i)) for i, child in enumerate(node.value)]
            assert isinstance(node, yaml.ScalarNode)  # noqa: S101 - YAML has only three node kinds
            value = self.loader.construct_object(node)
            if isinstance(value, bool) and node.style is None and yaml11_bool_word(node.value):
                self.bool_words.append(_BoolWord(path, node.value, is_key=False))
            return value
        finally:
            self._stack.discard(node_id)

    def _mapping(self, node: yaml.MappingNode, path: YamlPath) -> dict[Any, Any]:
        out: dict[Any, Any] = {}
        first_line: dict[Any, int] = {}
        for key_node, value_node in node.value:
            if key_node.tag == _MERGE_TAG:
                self._error(
                    key_node, path, "YAML merge keys (<<) are not supported.", "Write the keys out."
                )
                continue
            if not isinstance(key_node, yaml.ScalarNode):
                self._error(key_node, path, "Mapping keys must be plain scalars.", None)
                continue
            key = self.loader.construct_object(key_node)
            if (
                isinstance(key, bool)
                and key_node.style is None
                and yaml11_bool_word(key_node.value)
            ):
                self.bool_words.append(_BoolWord((*path, key), key_node.value, is_key=True))
            key_path = (*path, key)
            if key in out:
                self._error(
                    key_node,
                    key_path,
                    f"Duplicate key {key_node.value!r} (first defined on line {first_line[key]}).",
                    "Remove one of them; YAML would otherwise silently keep the last one.",
                )
                continue
            first_line[key] = key_node.start_mark.line + 1
            self.source.key_marks[key_path] = self._mark(key_node)
            out[key] = self.build(value_node, key_path)
        return out


def parse_yaml(text: str, file: str | None, *, untrusted: bool = False) -> ParsedYaml:
    """Parse one YAML document safely, recording positions. Raise ConfigError on problems."""
    source = SourceMap(file)
    limit = MAX_PLAN_BYTES if untrusted else MAX_DOCUMENT_BYTES
    size = len(text.encode("utf-8"))
    if size > limit:
        raise ConfigError(
            [
                ConfigIssue(
                    "error",
                    f"Document is {size} bytes; the limit is {limit} bytes.",
                    file,
                    rule="yaml",
                )
            ]
        )
    try:
        nodes = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        line = mark.line + 1 if mark else None
        col = mark.column + 1 if mark else None
        message = f"YAML syntax error: {exc.problem or exc}."
        hint = (
            "Check indentation and quoting near this line. Quote values that contain ': ' or "
            "start with '{', '[', '*', '&', '!' or '%'."
        )
        raise ConfigError(
            [ConfigIssue("error", message, file, "", line, col, hint, "yaml")]
        ) from None
    except yaml.YAMLError as exc:
        raise ConfigError(
            [ConfigIssue("error", f"YAML error: {exc}.", file, rule="yaml")]
        ) from None
    if not nodes:
        raise ConfigError([ConfigIssue("error", "Document is empty.", file, rule="yaml")])
    if len(nodes) > 1:
        line = nodes[1].start_mark.line + 1
        raise ConfigError(
            [
                ConfigIssue(
                    "error",
                    "Only one YAML document per file is allowed.",
                    file,
                    "",
                    line,
                    1,
                    "Remove the extra '---' document.",
                    "yaml",
                )
            ]
        )
    builder = _Builder(source, untrusted=untrusted)
    data = builder.build(nodes[0], ())
    if builder.issues:
        raise ConfigError(builder.issues)
    if not isinstance(data, dict):
        raise ConfigError(
            [
                source.issue(
                    "error", "The document must be a mapping (key: value pairs).", (), rule="yaml"
                )
            ]
        )
    return ParsedYaml(data, source, builder.bool_words)


# ---------------------------------------------------------------------------- vocabulary
def _model_vocabulary() -> frozenset[str]:
    """Every field name and alias of the config models, plus op names (for 'did you mean')."""
    words: set[str] = set(OPS)
    pending: list[type[BaseModel]] = list(KINDS.values())
    seen: set[type[BaseModel]] = set()
    while pending:
        model = pending.pop()
        if model in seen:
            continue
        seen.add(model)
        for name, info in model.model_fields.items():
            words.add(info.alias or name)
            if info.validation_alias is not None:
                for choice in getattr(info.validation_alias, "choices", []):
                    if isinstance(choice, str):
                        words.add(choice)
            pending.extend(_models_in(info.annotation))
    return frozenset(words)


def _models_in(tp: Any) -> list[type[BaseModel]]:
    found: list[type[BaseModel]] = []
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        found.append(tp)
    for arg in typing.get_args(tp):
        found.extend(_models_in(arg))
    return found


VOCABULARY = _model_vocabulary()


# ---------------------------------------------------------------------------- bool warnings
def _is_bool_annotation(tp: Any) -> bool:
    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        return _is_bool_annotation(typing.get_args(tp)[0])
    if origin in (typing.Union, types.UnionType):
        members = [a for a in typing.get_args(tp) if a not in (type(None), Placeholder)]
        return bool(members) and all(_is_bool_annotation(a) for a in members)
    return tp is bool


def _lands_in_bool_field(model: BaseModel, path: YamlPath) -> bool:
    current: Any = model
    annotation: Any = None
    for elem in path:
        if isinstance(current, BaseModel):
            fields = type(current).model_fields
            match = next(
                (n for n, f in fields.items() if elem in (n, f.alias)),
                None,
            )
            if match is None:
                return False
            annotation = fields[match].annotation
            current = getattr(current, match)
        elif isinstance(current, dict):
            annotation = None
            current = current.get(elem)
        elif isinstance(current, list) and isinstance(elem, int) and elem < len(current):
            annotation = None
            current = current[elem]
        else:
            return False
    return annotation is not None and _is_bool_annotation(annotation)


def _bool_warnings(parsed: ParsedYaml, model: BaseModel | None) -> list[ConfigIssue]:
    out: list[ConfigIssue] = []
    for word in parsed.bool_words:
        if word.is_key:
            message = f"Unquoted key {word.text!r} is read by YAML as a boolean."
        elif model is None or _lands_in_bool_field(model, word.path):
            continue
        else:
            message = f"Unquoted {word.text!r} is read by YAML as a boolean, not as text."
        out.append(
            parsed.source.issue(
                "warning",
                message,
                word.path,
                hint=f'Quote it ("{word.text}") if you meant the word, or use true/false.',
                rule="yaml-bool",
                prefer_key=word.is_key,
            )
        )
    return out


# ---------------------------------------------------------------------------- documents
def _check_kind(parsed: ParsedYaml, expected: str) -> None:
    data = parsed.data
    kind = data.get("kind")
    if kind != expected:
        if kind is None:
            message = f"Missing 'kind'; expected kind: {expected}."
        elif kind in KINDS:
            option = _KIND_OPTION.get(str(kind))
            message = f"This is a {kind} document, but a {expected} document was expected."
            hint = f"Pass it with {option}." if option else None
            raise ConfigError(
                [parsed.source.issue("error", message, ("kind",), hint=hint, rule="kind")]
            )
        else:
            message = f"Unknown kind {kind!r}; expected {expected}."
        raise ConfigError(
            [
                parsed.source.issue(
                    "error", message, ("kind",), hint=f"Use kind: {expected}.", rule="kind"
                )
            ]
        )
    version = data.get("version")
    if version != 1 or isinstance(version, bool):
        message = (
            "Missing 'version'; expected version: 1."
            if version is None
            else f"Unsupported version {version!r}; this BenchWarden reads version: 1."
        )
        raise ConfigError(
            [
                parsed.source.issue(
                    "error", message, ("version",), hint="Use version: 1.", rule="kind"
                )
            ]
        )


def load_text(
    text: str,
    model: type[M],
    *,
    file: str | None = None,
    path: Path | None = None,
) -> LoadedDocument[M]:
    """Parse and validate one document of the given model type. Raise ConfigError on errors."""
    kind = next(k for k, v in KINDS.items() if v is model)
    parsed = parse_yaml(text, file, untrusted=model is Plan)
    _check_kind(parsed, kind)
    try:
        instance = model.model_validate(parsed.data)
    except ValidationError as exc:
        issues = pydantic_issues(
            exc,
            parsed.data,
            parsed.source,
            vocabulary=VOCABULARY,
            bool_paths=[w.path for w in parsed.bool_words if not w.is_key],
        )
        raise ConfigError([*issues, *_bool_warnings(parsed, None)]) from None
    return LoadedDocument(
        model=instance,
        source=parsed.source,
        hash=document_hash(instance),
        warnings=tuple(_bool_warnings(parsed, instance)),
        path=path,
    )


def read_text(path: Path, *, limit: int = MAX_DOCUMENT_BYTES) -> str:
    """Read a UTF-8 config file, turning I/O problems into ConfigError."""
    try:
        with path.open("rb") as fh:
            raw = fh.read(limit + 1)
    except FileNotFoundError:
        raise ConfigError(
            [ConfigIssue("error", "File not found.", str(path), hint="Check the path.", rule="io")]
        ) from None
    except OSError as exc:
        raise ConfigError(
            [ConfigIssue("error", f"Cannot read file: {exc.strerror}.", str(path), rule="io")]
        ) from None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(
            [ConfigIssue("error", "File is not valid UTF-8 text.", str(path), rule="io")]
        ) from None


def load_file(path: Path, model: type[M], *, display: str | None = None) -> LoadedDocument[M]:
    """Load and validate one document from a file."""
    limit = MAX_PLAN_BYTES if model is Plan else MAX_DOCUMENT_BYTES
    text = read_text(path, limit=limit)
    return load_text(text, model, file=display or str(path), path=path)


def load_bench(path: Path) -> LoadedDocument[Bench]:
    return load_file(path, Bench)


def load_policy(path: Path) -> LoadedDocument[Policy]:
    return load_file(path, Policy)


def load_plan(path: Path) -> LoadedDocument[Plan]:
    return load_file(path, Plan)


def load_profile(path: Path) -> LoadedDocument[DeviceProfile]:
    return load_file(path, DeviceProfile)


# ---------------------------------------------------------------------------- profiles
@dataclass
class ProfileSet:
    """Device profiles by id (packaged ones overridden by the bench project's `profiles/`)."""

    profiles: dict[str, LoadedDocument[DeviceProfile]] = field(default_factory=dict)
    issues: list[ConfigIssue] = field(default_factory=list)

    def get(self, profile_id: str) -> DeviceProfile | None:
        doc = self.profiles.get(profile_id)
        return None if doc is None else doc.model


def _collect(
    entries: list[tuple[str, Callable[[], str]]],
    into: ProfileSet,
    overrides: bool,
) -> None:
    found: dict[str, str] = {}
    for display, read in entries:
        try:
            doc = load_text(read(), DeviceProfile, file=display)
        except ConfigError as exc:
            into.issues.extend(exc.issues)
            continue
        pid = doc.model.id
        if pid in found:
            into.issues.append(
                ConfigIssue(
                    "error",
                    f"Profile id {pid!r} is defined twice ({found[pid]} and {display}).",
                    display,
                    "id",
                    rule="profiles",
                )
            )
            continue
        found[pid] = display
        if overrides and pid in into.profiles:
            into.issues.append(
                ConfigIssue(
                    "warning",
                    f"Profile {pid!r} from {display} overrides the packaged profile.",
                    display,
                    "id",
                    hint="Rename the id if you meant to add a new profile.",
                    rule="profiles",
                )
            )
        into.issues.extend(doc.warnings)
        into.profiles[pid] = doc


def load_profiles(project_dir: Path | None = None) -> ProfileSet:
    """Packaged profiles plus `<project_dir>/profiles/*.yaml` (overriding by id, with a warning)."""
    result = ProfileSet()
    packaged = resources.files("benchwarden.profiles")
    entries: list[tuple[str, Callable[[], str]]] = [
        (f"benchwarden/profiles/{p.name}", p.read_text)
        for p in sorted(packaged.iterdir(), key=lambda p: p.name)
        if p.name.endswith(".yaml")
    ]
    _collect(entries, result, overrides=False)
    if project_dir is not None:
        local = project_dir / "profiles"
        if local.is_dir():
            files = sorted(local.glob("*.yaml"))
            _collect([(str(f), _reader(f)) for f in files], result, overrides=True)
    return result


def _reader(path: Path) -> Callable[[], str]:
    return lambda: read_text(path)
