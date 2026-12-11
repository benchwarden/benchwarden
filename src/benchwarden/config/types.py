"""Value types shared by the configuration documents (POLICY_SPEC §1, CFG-4).

All types validate strictly and never coerce. Error messages are one sentence that names the
expected form, so the loader can show them to users unchanged.
"""

from __future__ import annotations

import re
import zoneinfo
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    PlainValidator,
    Tag,
    WithJsonSchema,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import PydanticCustomError, core_schema

# Prefix of union tag names. Pydantic puts the tag into error locations; the loader drops
# location parts that start with it when mapping errors back to YAML paths.
TAG_PREFIX = "§"

IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]{0,31}$"
_IDENTIFIER_RE = re.compile(IDENTIFIER_PATTERN)

MAX_REGEX_LENGTH = 200
MAX_CAN_DATA_BYTES = 64
MAX_CAN_ID = 0x1FFFFFFF


def _fmt(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


class StrictModel(BaseModel):
    """Base for all configuration models: unknown fields rejected, no coercion, immutable."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        validate_by_alias=True,
        validate_by_name=True,
        serialize_by_alias=True,
        use_enum_values=True,
    )


# ---------------------------------------------------------------------------- Duration
DURATION_PATTERN = r"^(?:(\d+)h)?(?:(\d+)m(?!s))?(?:(\d+)s)?(?:(\d+)ms)?$"
_DURATION_RE = re.compile(DURATION_PATTERN)
_DURATION_FORMS = 'durations look like "250ms", "2s", "15m" or "1h30m"'


@dataclass(frozen=True, order=True, slots=True)
class Duration:
    """A non-negative duration with millisecond resolution. Written as e.g. "1h30m"."""

    ms: int

    @property
    def seconds(self) -> float:
        return self.ms / 1000.0

    @property
    def timedelta(self) -> timedelta:
        return timedelta(milliseconds=self.ms)

    def __str__(self) -> str:
        hours, rest = divmod(self.ms, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        secs, millis = divmod(rest, 1000)
        parts = [
            f"{n}{unit}"
            for n, unit in ((hours, "h"), (minutes, "m"), (secs, "s"), (millis, "ms"))
            if n
        ]
        return "".join(parts) or "0s"

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            validate_duration,
            serialization=core_schema.plain_serializer_function_ser_schema(str, when_used="json"),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {"type": "string", "pattern": DURATION_PATTERN, "examples": ["250ms", "2s", "1h30m"]}


def parse_duration(text: str) -> Duration:
    """Parse "250ms", "2s", "1h30m", ... Raise ValueError for anything else (incl. bare numbers)."""
    match = _DURATION_RE.match(text)
    if not text or match is None or not any(match.groups()):
        raise ValueError(f"{_fmt(text)} is not a valid duration; {_DURATION_FORMS}")
    h, m, s, ms = (int(g) if g else 0 for g in match.groups())
    return Duration(((h * 60 + m) * 60 + s) * 1000 + ms)


def validate_duration(value: Any) -> Duration:
    if isinstance(value, Duration):
        return value
    if isinstance(value, str):
        try:
            return parse_duration(value)
        except ValueError as exc:
            raise PydanticCustomError("bw_duration", str(exc)) from None
    raise PydanticCustomError(
        "bw_duration",
        "{value} has no unit; " + _DURATION_FORMS,
        {"value": _fmt(value)},
    )


# ---------------------------------------------------------------------------- CAN ids
_HEX_ID_RE = re.compile(r"^0[xX][0-9A-Fa-f]+$")


def validate_can_id(value: Any) -> int:
    result: int | None = None
    if isinstance(value, int) and not isinstance(value, bool):
        result = value
    elif isinstance(value, str) and _HEX_ID_RE.match(value):
        result = int(value, 16)
    if result is None or not 0 <= result <= MAX_CAN_ID:
        raise PydanticCustomError(
            "bw_can_id",
            'CAN id must be an integer 0..0x1FFFFFFF or a hex string like "0x7E0"; got {value}',
            {
                "value": f"{value:#x}"
                if isinstance(value, int) and not isinstance(value, bool)
                else _fmt(value)
            },
        )
    return result


CanId = Annotated[
    int,
    PlainValidator(validate_can_id),
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "integer", "minimum": 0, "maximum": MAX_CAN_ID},
                {"type": "string", "pattern": _HEX_ID_RE.pattern},
            ]
        }
    ),
]


class CanIdRange(StrictModel):
    """An inclusive range of CAN arbitration ids."""

    from_: CanId = Field(alias="from")
    to: CanId

    @model_validator(mode="after")
    def _ordered(self) -> CanIdRange:
        if self.from_ > self.to:
            raise PydanticCustomError(
                "bw_can_range",
                "CAN id range 'from' ({lo:#x}) must not be greater than 'to' ({hi:#x})",
                {"lo": self.from_, "hi": self.to},
            )
        return self

    def __contains__(self, can_id: object) -> bool:
        return isinstance(can_id, int) and self.from_ <= can_id <= self.to


def _id_or_range_tag(value: Any) -> str:
    return f"{TAG_PREFIX}range" if isinstance(value, dict | CanIdRange) else f"{TAG_PREFIX}id"


CanIdOrRange = Annotated[
    Annotated[CanId, Tag(f"{TAG_PREFIX}id")] | Annotated[CanIdRange, Tag(f"{TAG_PREFIX}range")],
    Discriminator(_id_or_range_tag),
]


def can_id_in(can_id: int, allowed: list[int | CanIdRange]) -> bool:
    """True if `can_id` equals one of the ids or lies in one of the ranges."""
    return any(can_id == a if isinstance(a, int) else can_id in a for a in allowed)


# ---------------------------------------------------------------------------- CAN data
_HEX_TOKEN_RE = re.compile(r"^(?:[0-9A-Fa-f]{2})+$")


class HexBytes(bytes):
    """CAN payload bytes. Accepts "02 10 01", "021001" or [2, 16, 1]; written as "02 10 01"."""

    def __str__(self) -> str:
        return " ".join(f"{b:02X}" for b in self)

    def __repr__(self) -> str:
        return f"HexBytes({str(self)!r})"

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            validate_can_data,
            serialization=core_schema.plain_serializer_function_ser_schema(str, when_used="json"),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {
            "anyOf": [
                {"type": "string", "pattern": r"^([0-9A-Fa-f]{2})*( ([0-9A-Fa-f]{2})+)*$"},
                {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0, "maximum": 255},
                    "maxItems": MAX_CAN_DATA_BYTES,
                },
            ]
        }


def _bad_data(value: Any) -> PydanticCustomError:
    return PydanticCustomError(
        "bw_can_data",
        'CAN data must be a hex string like "02 10 01" or a list of byte values 0-255; got {value}',
        {"value": _fmt(value)},
    )


def _check_len(n: int) -> None:
    if n > MAX_CAN_DATA_BYTES:
        raise PydanticCustomError(
            "bw_can_data_length",
            "CAN data is at most {max} bytes; got {n}",
            {"max": MAX_CAN_DATA_BYTES, "n": n},
        )


def _is_byte(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 255


def validate_can_data(value: Any) -> HexBytes:
    if isinstance(value, HexBytes):
        return value
    if isinstance(value, str):
        tokens = value.split(" ") if value else []
        if not all(_HEX_TOKEN_RE.match(t) for t in tokens):
            raise _bad_data(value)
        data = bytes.fromhex("".join(tokens))
    elif isinstance(value, list) and all(_is_byte(v) for v in value):
        data = bytes(value)
    else:
        raise _bad_data(value)
    _check_len(len(data))
    return HexBytes(data)


CanData = HexBytes


# ---------------------------------------------------------------------------- CAN patterns
_PATTERN_TOKEN_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}|\?\?)+$")


@dataclass(frozen=True, slots=True)
class CanPattern:
    """CAN payload pattern with `??` wildcard bytes. Matches the first len(pattern) bytes."""

    values: tuple[int | None, ...]

    def matches(self, data: bytes) -> bool:
        if len(data) < len(self.values):
            return False
        return all(p is None or p == d for p, d in zip(self.values, data, strict=False))

    def __str__(self) -> str:
        return " ".join("??" if b is None else f"{b:02X}" for b in self.values)

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            validate_can_pattern,
            serialization=core_schema.plain_serializer_function_ser_schema(str, when_used="json"),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {
            "anyOf": [
                {
                    "type": "string",
                    "pattern": r"^(([0-9A-Fa-f]{2}|\?\?)+)?( ([0-9A-Fa-f]{2}|\?\?)+)*$",
                },
                {
                    "type": "array",
                    "items": {
                        "anyOf": [
                            {"type": "integer", "minimum": 0, "maximum": 255},
                            {"const": "??"},
                        ]
                    },
                    "maxItems": MAX_CAN_DATA_BYTES,
                },
            ]
        }


def validate_can_pattern(value: Any) -> CanPattern:
    if isinstance(value, CanPattern):
        return value
    out: list[int | None] = []
    ok = True
    if isinstance(value, str):
        tokens = value.split(" ") if value else []
        ok = all(_PATTERN_TOKEN_RE.match(t) for t in tokens)
        if ok:
            joined = "".join(tokens)
            for i in range(0, len(joined), 2):
                pair = joined[i : i + 2]
                out.append(None if pair == "??" else int(pair, 16))
    elif isinstance(value, list):
        for v in value:
            if v == "??":
                out.append(None)
            elif _is_byte(v):
                out.append(v)
            else:
                ok = False
    else:
        ok = False
    if not ok:
        raise PydanticCustomError(
            "bw_can_pattern",
            'CAN data pattern must be hex bytes with "??" wildcards, like "02 ?? 01"; got {value}',
            {"value": _fmt(value)},
        )
    _check_len(len(out))
    return CanPattern(tuple(out))


# ---------------------------------------------------------------------------- identifiers
def _validate_identifier(value: str) -> str:
    if not _IDENTIFIER_RE.match(value):
        raise PydanticCustomError(
            "bw_identifier",
            "{value} is not a valid identifier: start with a letter, then use letters, digits, "
            "'_' or '-', at most 32 characters",
            {"value": _fmt(value)},
        )
    return value


Identifier = Annotated[
    str,
    AfterValidator(_validate_identifier),
    WithJsonSchema({"type": "string", "pattern": IDENTIFIER_PATTERN}),
]


# ---------------------------------------------------------------------------- regex
def _validate_regex(value: str) -> str:
    if len(value) > MAX_REGEX_LENGTH:
        raise PydanticCustomError(
            "bw_regex_length",
            "Regular expressions are limited to {max} characters; this one has {n}",
            {"max": MAX_REGEX_LENGTH, "n": len(value)},
        )
    try:
        re.compile(value)
    except re.error as exc:
        raise PydanticCustomError(
            "bw_regex",
            "{value} is not a valid regular expression: {reason}",
            {"value": _fmt(value), "reason": str(exc)},
        ) from None
    return value


Regex = Annotated[
    str,
    AfterValidator(_validate_regex),
    WithJsonSchema({"type": "string", "maxLength": MAX_REGEX_LENGTH}),
]


# ---------------------------------------------------------------------------- time zone
def _validate_timezone(value: str) -> str:
    try:
        zoneinfo.ZoneInfo(value)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        raise PydanticCustomError(
            "bw_timezone",
            '{value} is not a known IANA time zone (for example "Europe/Berlin" or "UTC")',
            {"value": _fmt(value)},
        ) from None
    return value


TimeZone = Annotated[
    str,
    AfterValidator(_validate_timezone),
    WithJsonSchema({"type": "string", "examples": ["Europe/Berlin", "UTC"]}),
]


# ---------------------------------------------------------------------------- misc
# Free-form metadata values (`dut:`): scalars only, so documents stay JSON-hashable.
MetadataValue = str | int | float | bool | None
