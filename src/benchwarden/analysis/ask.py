"""Ask your trace: the local engine behind the AI questions (docs/tools/TRACE_TRIAGE.md §7).

The browser keeps the conversation. Claude asks for data with the fixed tools of `TOOL_SPECS`
(written to `schemas/analysis/ask_tools.json`), and the browser answers each `tool_use` with
`AskSession.call(name, args)`. The trace and the DBC never leave the page: only the small
`for_model` part of each result is sent; `for_ui` (plots at full resolution) stays local.

**Opening.** `AskSession.open(trace, fmt, *, dbc, reference, reference_fmt, report, ...)`
reads the traces once, as `analyze_failure` does, and keeps per message the timestamps and
payload rows. Signals are decoded on first use and cached as `array("d")` series (at most
`CACHE_POINTS` values; the oldest are dropped first). `AskSession.analyze(...)` takes the
arguments of `analyze_failure` and returns the `FailureReport` and the session from one read.
Without a `report` the session runs the failure analysis itself when a tool needs it.

**Calls.** `call(name, args)` checks `args` against the tool's `input_schema` (types, bounds,
unknown keys) and then the meaning (`from_s < to_s`, a window that overlaps the trace, names
that exist). It never raises for bad input: it returns `{"error": <one sentence>, "hint":
<what to do, with close matches of a misspelt name>}`. `args` may also be a JSON text.

- *Times* are seconds on the failing trace's axis, as in the report (ASC and BLF: from the
  measurement start). A window is `[from_s, to_s]`, both included; a missing bound is the
  trace's first or last frame. The passing reference uses its own axis from its start.
- *Messages* are found by DBC name (exact, then ignoring case), by hex id (`0x1A0`) or by
  decimal id (`416`); an id up to 0x7FF is a standard id unless only the extended one exists.
  A message on several channels is read on the channel with the most frames.
- *Signals* are found by exact name in the message, then ignoring case; values are physical
  (DBC scale and offset). Multiplexed signals are not decoded.
- *Spans* (`when`, out-of-range spans) run from the first frame where the condition holds to
  the next frame where it no longer holds (it may lie after the window), or to the last frame.
- *Time at a labelled value*: each frame holds its value until the next frame, at most one
  cycle (DBC `GenMsgCycleTime`, else the observed median gap), and not past the window end.
- *Gaps* (`message_timing`) are gaps of at least 1.5 cycles that overlap the window, with
  `round(gap / cycle) - 1` frames missing; a message that stops before the end of the trace
  ends with a gap whose `to_s` is null. *Silences* (`node_activity`) are gaps of at least 3
  cycles; a node is silent when none of its cyclic messages sends during one of them.
- *Results*: `for_model` is at most `MAX_RESULT_BYTES` (8 KiB) as compact JSON (`dumps`):
  lists are capped (and cut further if needed) with the count dropped per list in `omitted`,
  strings are cut to 200 characters, numbers are rounded as in `to_dict()` (seconds and values
  to 6 decimals, milliseconds to 3) and never NaN or Infinity. `signal_series` returns at most
  60 points, `show_plot`'s `for_ui` at most 2000 per series (min/max-preserving), in the shape
  of the report's `signals[]` (DBC range, the timeline's marks, and `reference_points`: the
  passing run over the same window numbers on its own axis, or null). `reference_points` is
  never in `for_model`. Output is deterministic.

`suggested_questions(report)` gives three questions for the page, built from the report's top
causes, signals and nodes. Pure, apart from the session's caches.
"""

from __future__ import annotations

import bisect
import difflib
import itertools
import json
import math
import operator
import re
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from benchwarden.analysis.collect import Bitrate, Key
from benchwarden.analysis.dbc import Dbc, MessageInfo, Number, SignalInfo
from benchwarden.analysis.errors import AnalysisError
from benchwarden.analysis.events import LINK_S, SILENT_CYCLES, TraceData
from benchwarden.analysis.failure import Prepared, analyze_prepared, prepare
from benchwarden.analysis.limits import Limits, OnStage, Progress
from benchwarden.analysis.model import MAX_ABS_TS, r3, r6
from benchwarden.analysis.report import (
    FailureReport,
    Mark,
    MessageRef,
    SignalPlot,
    Source,
    hex_id,
    number,
    secs,
)
from benchwarden.analysis.signals import Decoder, downsample, supply_factor
from benchwarden.analysis.testlog import TestLogFormat
from benchwarden.analysis.timing import LATE_FACTOR, cycle_of
from benchwarden.analysis.triage import is_checksum_name, is_counter_name

__all__ = [
    "MAX_RESULT_BYTES",
    "TOOL_SPECS",
    "AskSession",
    "ToolResult",
    "dumps",
    "suggested_questions",
    "tool_specs",
]

MAX_RESULT_BYTES = 8192
MAX_MODEL_POINTS = 60
MAX_UI_POINTS = 2000
MAX_PLOT_SERIES = 4
MAX_EVENTS = 50
MAX_LIMIT = 20
MAX_SPANS = 10  # out-of-range spans per statistics
MAX_LABELS = 16
MAX_STRING = 200
MAX_NODES = 20
MAX_NODE_MESSAGES = 20
MAX_SILENCES = 10
MAX_GAPS = 20
MAX_ARGS_JSON = 64 * 1024
CACHE_POINTS = 4_000_000
CLOSE_MATCHES = 5
CLOSE_CANDIDATES = 5000  # names difflib compares, at most (it is quadratic in the worst case)
EVENT_KINDS = (
    "ecu_reset",
    "node_silent",
    "supply_dip",
    "signal_out_of_range",
    "signal_stuck",
    "message_missing",
    "error_burst",
    "differs_from_reference",
    "test_step",
)
OPS = ("<", "<=", ">", ">=", "==", "!=", "changes")

# ------------------------------------------------------------------ the tool specs
_AXIS = "seconds on the failing trace's time axis (as in the report)"
_MESSAGE: dict[str, Any] = {
    "type": ["string", "integer"],
    "maxLength": 200,
    "description": 'The message: its DBC name ("EngineStatus") or its CAN id, in hex ("0x100") '
    "or decimal (256).",
}
_SIGNAL: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "maxLength": 200,
    "description": 'The signal name in that message, as in the DBC ("BattVoltage"); case does '
    "not matter. Use find_signals first when you are not sure of the exact name.",
}


def _time(what: str, default: str | None) -> dict[str, Any]:
    tail = f" Default: {default}." if default else ""
    return {"type": "number", "description": f"{what}, in {_AXIS}.{tail}"}


def _tool(
    name: str, description: str, props: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    schema = {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }
    return {"name": name, "description": description, "input_schema": schema}


TOOL_SPECS: tuple[dict[str, Any], ...] = (
    _tool(
        "overview",
        "Start here. Returns what the trace holds and what the automatic failure analysis "
        "found: the failing trace, DBC and passing-reference files (frames, duration in s, "
        "channels), the ECUs (DBC nodes) with the messages each one sends, the most frequent "
        "messages with their frame count and cycle time in ms, the failure time and where it "
        "came from, the verdict, and the ranked likely causes with their times. All times are "
        f"{_AXIS}. Every fact comes from deterministic checks of the local trace.",
        {},
        [],
    ),
    _tool(
        "find_signals",
        "Search the DBC for messages and signals by name, sending ECU, unit or value label "
        "(ignoring case; with several words, matches of more words come first). Returns per "
        "match: message name and CAN id, sending ECU, signal name, unit, DBC range [min, max], "
        "value labels (e.g. 0 = OFF), the cycle time in ms and whether the message is in the "
        "trace. Use it first whenever you are not sure of an exact message or signal name: the "
        "other tools need the exact names.",
        {
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": 'Words to look for, e.g. "battery voltage", "BrakeCtrl", "RUN".',
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "Matches returned, at most 20. Default: 10.",
            },
        },
        ["query"],
    ),
    _tool(
        "signal_stats",
        "Statistics of one decoded signal over a time window (default: the whole trace): "
        "the number of frames n, min and max with the time each first occurred, mean, first "
        "and last value, the number of value changes, the frames and spans outside the DBC "
        "range, and for a signal with value labels the frames and seconds spent at each "
        "labelled value. Values are physical (DBC scale and offset) in the signal's unit; "
        f"times are {_AXIS}. Use it to check a level, a range or a state before you state "
        "anything about a signal. Results come from deterministic checks.",
        {
            "message": _MESSAGE,
            "signal": _SIGNAL,
            "from_s": _time("Window start", "the first frame of the trace"),
            "to_s": _time("Window end", "the last frame of the trace"),
        },
        ["message", "signal"],
    ),
    _tool(
        "signal_series",
        "Up to max_points points of one decoded signal between from_s and to_s, thinned "
        "keeping each time bucket's minimum and maximum so spikes and dips survive. Returns "
        "[t_s, value] pairs in time order (values in the signal's unit, times in "
        f"{_AXIS}) and the number of frames in the window. Use it to describe the shape of a "
        "signal (when it fell, how fast it recovered); to show the engineer a plot, use "
        "show_plot instead.",
        {
            "message": _MESSAGE,
            "signal": _SIGNAL,
            "from_s": _time("Window start", None),
            "to_s": _time("Window end", None),
            "max_points": {
                "type": "integer",
                "minimum": 2,
                "maximum": 60,
                "description": "Points returned, at most 60. Default: 60.",
            },
        },
        ["message", "signal", "from_s", "to_s"],
    ),
    _tool(
        "when",
        "Find when a condition on one signal holds. op is <, <=, >, >=, == or != against "
        'value (a number in the signal\'s unit, or a value label such as "RUN"), or '
        '"changes" (no value) for the times the value changed. Returns the spans where the '
        "condition holds, each from the first frame where it holds to the next frame where it "
        "no longer holds (or the last frame; if the message went silent right after, to_s is "
        "its last frame and silent_until_s when it came back), with frame counts, in time "
        "order; or the change times with the values before and after. At most limit items; "
        f"the total count is always given. Times are {_AXIS}.",
        {
            "message": _MESSAGE,
            "signal": _SIGNAL,
            "op": {"type": "string", "enum": list(OPS), "description": "The comparison."},
            "value": {
                "type": ["number", "string"],
                "maxLength": 64,
                "description": 'A number in the signal\'s unit, or a value label ("RUN"). '
                'Needed for every op but "changes".',
            },
            "from_s": _time("Window start", "the first frame of the trace"),
            "to_s": _time("Window end", "the last frame of the trace"),
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "Spans or changes listed, at most 20. Default: 20.",
            },
        },
        ["message", "signal", "op"],
    ),
    _tool(
        "message_timing",
        "Timing of one message in a window (default: the whole trace): the frame count, "
        "first and last frame, the cycle time in ms (DBC GenMsgCycleTime, else the observed "
        "median gap) and the observed median gap, and the gaps of 1.5 cycles or more that "
        "overlap the window with the frames missing in each (at most 20, the longest; a gap "
        "with to_s null means the message never came back). Use it to see whether and when a "
        "message stopped, was late or resumed. Times are " + _AXIS + ".",
        {
            "message": _MESSAGE,
            "from_s": _time("Window start", "the first frame of the trace"),
            "to_s": _time("Window end", "the last frame of the trace"),
        },
        ["message"],
    ),
    _tool(
        "node_activity",
        "What one ECU (a DBC node: the sender of its messages) sent in a window (default: the "
        "whole trace): per message the frame count, first and last frame, cycle time and its "
        "silences (gaps of 3 cycles or more), and the node's own silences (times when none of "
        "its cyclic messages was sent for 3 cycles or more, as when the ECU resets). Use it "
        'for questions like "what did BrakeCtrl send before the reset" or "which messages '
        f'stopped". Times are {_AXIS}.',
        {
            "node": {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
                "description": 'The node name from the DBC ("EngineECU"); case does not matter.',
            },
            "from_s": _time("Window start", "the first frame of the trace"),
            "to_s": _time("Window end", "the last frame of the trace"),
        },
        ["node"],
    ),
    _tool(
        "events",
        "The events the automatic failure analysis found, in time order, optionally in a "
        "window and of some kinds only: ECU resets, silent nodes, supply dips, out-of-range "
        "and stuck signals, missing messages, error-frame bursts, differences from the "
        "passing run, and test steps. Each has an id (e1, ...), start and end time, kind, "
        "severity (info, warn, fail), a label, and its message and signal. At most 50 (fail "
        f"and warn first); narrow the window for more. Times are {_AXIS}.",
        {
            "from_s": _time("Window start", "the start of the trace"),
            "to_s": _time("Window end", "the end of the trace"),
            "kinds": {
                "type": "array",
                "items": {"type": "string", "enum": list(EVENT_KINDS)},
                "minItems": 1,
                "maxItems": len(EVENT_KINDS),
                "uniqueItems": True,
                "description": "Only these kinds. Default: all.",
            },
        },
        [],
    ),
    _tool(
        "compare_signal",
        "The statistics of signal_stats for one signal on the failing trace and on the "
        "passing reference trace, over the same window (default: each whole trace). Times are "
        f"{_AXIS}; the reference uses its own axis from its start the same way, so the same "
        "test step lines up. Needs a passing reference trace: without one it returns an error. "
        'Use it for questions like "what is different from the good run".',
        {
            "message": _MESSAGE,
            "signal": _SIGNAL,
            "from_s": _time("Window start", "the first frame of each trace"),
            "to_s": _time("Window end", "the last frame of each trace"),
        },
        ["message", "signal"],
    ),
    _tool(
        "show_plot",
        "Show the engineer a plot of up to 4 signals between from_s and to_s, with a title. "
        "The page draws the full-resolution data with the DBC range and the analysis' marks; "
        "you get {shown: true} and each series' statistics (n, min, max, mean, first, last) "
        "to refer to. Use it whenever a plot helps the engineer see what you describe, and "
        "refer to the plot in your answer instead of listing many values. Times are "
        f"{_AXIS}.",
        {
            "series": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_PLOT_SERIES,
                "items": {
                    "type": "object",
                    "properties": {"message": _MESSAGE, "signal": _SIGNAL},
                    "required": ["message", "signal"],
                    "additionalProperties": False,
                },
                "description": "The signals to plot, at most 4.",
            },
            "from_s": _time("Plot start", None),
            "to_s": _time("Plot end", None),
            "title": {
                "type": "string",
                "minLength": 1,
                "maxLength": 120,
                "description": 'A short title, e.g. "Supply and engine state around the reset".',
            },
        },
        ["series", "from_s", "to_s", "title"],
    ),
)
_SPECS = {spec["name"]: spec for spec in TOOL_SPECS}


def tool_specs() -> list[dict[str, Any]]:
    """A deep copy of `TOOL_SPECS` as a list (the content of schemas/analysis/ask_tools.json).
    Pure."""
    copied: list[dict[str, Any]] = json.loads(json.dumps(list(TOOL_SPECS)))
    return copied


def dumps(data: Any) -> str:
    """Compact JSON as the tools' results are measured: no spaces, UTF-8 text, no NaN. Pure."""
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


# ------------------------------------------------------------------ results
@dataclass(frozen=True, slots=True)
class ToolResult:
    """One tool's answer: `for_model` (sent to the model, at most 8 KiB as `dumps`) and
    `for_ui` (kept in the page: `show_plot`'s full-resolution series, else None)."""

    for_model: dict[str, Any]
    for_ui: dict[str, Any] | None = None

    @property
    def is_error(self) -> bool:
        return "error" in self.for_model

    def to_dict(self) -> dict[str, Any]:
        return {"for_model": self.for_model, "for_ui": self.for_ui}


class _Problem(AnalysisError):
    """A bad argument or a name that does not exist: becomes `{"error", "hint"}`."""


def _error(message: str, hint: str) -> dict[str, Any]:
    return _clean({"error": message, "hint": hint})  # type: ignore[no-any-return]  # a dict in, a dict out


def _q(text: object) -> str:
    """A user-supplied text quoted for a message, cut short."""
    shown = str(text)
    return '"' + (shown[:60] + "…" if len(shown) > 60 else shown) + '"'


def _clean(data: Any) -> Any:
    if isinstance(data, float):
        return data if math.isfinite(data) else None
    if isinstance(data, str):
        return data if len(data) <= MAX_STRING else data[: MAX_STRING - 1] + "…"
    if isinstance(data, Mapping):
        return {str(k): _clean(v) for k, v in data.items()}
    if isinstance(data, list | tuple):
        return [_clean(v) for v in data]
    if data is None or isinstance(data, int):  # bool is an int
        return data
    return None  # nothing else is JSON (a report dict from the page is not trusted blindly)


def _size(data: Any) -> int:
    return len(dumps(data).encode("utf-8"))


def _largest_list(data: dict[str, Any], prefix: str = "") -> tuple[str, list[Any]] | None:
    """The largest list of objects or strings in `data` (through nested objects), by size."""
    best: tuple[int, str, list[Any]] | None = None
    for key, value in data.items():
        if key == "omitted":
            continue
        path = f"{prefix}{key}"
        found: tuple[str, list[Any]] | None = None
        if isinstance(value, list) and value and isinstance(value[0], dict | str):
            found = (path, value)
        elif isinstance(value, dict):
            found = _largest_list(value, path + ".")
        if found is not None:
            size = _size(found[1])
            if best is None or size > best[0]:
                best = (size, found[0], found[1])
    return None if best is None else (best[1], best[2])


def _fit(data: dict[str, Any]) -> dict[str, Any]:
    """`data` made safe for the model: cleaned, and cut until it is at most 8 KiB."""
    out: dict[str, Any] = _clean(data)
    while _size(out) > MAX_RESULT_BYTES:
        found = _largest_list(out)
        if found is None:
            return _error(
                "The result is too large to send.", "Narrow the window or ask for fewer items."
            )
        path, items = found
        cut = max(1, len(items) // 4)
        del items[len(items) - cut :]
        omitted = out.setdefault("omitted", {})
        omitted[path] = omitted.get(path, 0) + cut
    return out


def _cap(items: list[Any], limit: int, path: str, omitted: dict[str, int]) -> list[Any]:
    if len(items) > limit:
        omitted[path] = omitted.get(path, 0) + len(items) - limit
        return items[:limit]
    return items


def _num(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return r6(value)


def _mean(vals: Sequence[float]) -> float:
    """The mean of finite values. `math.fsum` raises OverflowError when its exact running sum
    leaves the float range (many values near ±1e308 of one sign), although the mean itself is
    finite; then each value is scaled first."""
    n = len(vals)
    try:
        return math.fsum(vals) / n
    except OverflowError:
        return math.fsum(v / n for v in vals)


# ------------------------------------------------------------------ argument checks
def _kind_of(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int | float):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list | tuple):
        return "a list"
    if isinstance(value, Mapping):
        return "an object"
    return type(value).__name__


def _type_ok(kind: str, value: object) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        if isinstance(value, bool):
            return False
        return isinstance(value, int) or (isinstance(value, float) and value.is_integer())
    if kind == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list | tuple)
    if kind == "object":
        return isinstance(value, Mapping)
    return kind == "boolean" and isinstance(value, bool)


_ARTICLE = {"string": "a string", "integer": "an integer", "number": "a number",
            "array": "a list", "object": "an object", "boolean": "a boolean"}  # fmt: skip


def _check(schema: Mapping[str, Any], value: object, name: str) -> None:
    """Raise `_Problem` when `value` does not match `schema` (the subset TOOL_SPECS uses)."""
    kinds = schema.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else list(kinds)
        if not any(_type_ok(k, value) for k in kinds):
            wanted = " or ".join(_ARTICLE[k] for k in kinds)
            raise _Problem(f"{name} must be {wanted}, not {_kind_of(value)}.",
                           hint=_describe(schema))  # fmt: skip
    if isinstance(value, float) and not math.isfinite(value):
        raise _Problem(f"{name} must be a finite number.", hint=_describe(schema))
    if isinstance(value, int | float) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise _Problem(f"{name} must be at least {schema['minimum']}.", hint=_describe(schema))
        if "maximum" in schema and value > schema["maximum"]:
            raise _Problem(f"{name} must be at most {schema['maximum']}.", hint=_describe(schema))
        if name.endswith("_s") and abs(value) > MAX_ABS_TS:
            raise _Problem(f"{name} must be within ±{MAX_ABS_TS:g}.", hint=_describe(schema))
    if isinstance(value, str):
        if len(value) > schema.get("maxLength", MAX_STRING):
            raise _Problem(f"{name} is longer than {schema.get('maxLength', MAX_STRING)} "
                           "characters.", hint=_describe(schema))  # fmt: skip
        if len(value.strip()) < schema.get("minLength", 0):
            raise _Problem(f"{name} must not be empty.", hint=_describe(schema))
        if "enum" in schema and value not in schema["enum"]:
            raise _Problem(f"{name} must be one of {', '.join(schema['enum'])}, not {_q(value)}.",
                           hint=_describe(schema))  # fmt: skip
    if isinstance(value, list | tuple):
        _check_list(schema, value, name)
    if isinstance(value, Mapping):
        _check_object(schema, value, name)


def _check_list(schema: Mapping[str, Any], value: Sequence[Any], name: str) -> None:
    if len(value) > schema.get("maxItems", MAX_LIMIT):
        raise _Problem(f"{name} has more than {schema.get('maxItems', MAX_LIMIT)} items.",
                       hint=_describe(schema))  # fmt: skip
    if len(value) < schema.get("minItems", 0):
        raise _Problem(f"{name} needs at least {schema['minItems']} item.", hint=_describe(schema))
    items = schema.get("items", {})
    for i, item in enumerate(value):
        _check(items, item, f"{name}[{i}]")
    if schema.get("uniqueItems") and len({dumps(v) for v in value}) != len(value):
        raise _Problem(f"{name} lists an item twice.", hint=_describe(schema))


def _check_object(schema: Mapping[str, Any], value: Mapping[str, Any], name: str) -> None:
    props: Mapping[str, Any] = schema.get("properties", {})
    known = ", ".join(props) or "none"
    for key in value:
        if key not in props:
            raise _Problem(f"{name} has no argument {_q(key)}.",
                           hint=f"The arguments are: {known}.")  # fmt: skip
    for key in schema.get("required", ()):
        if value.get(key) is None:
            raise _Problem(f"{name} needs the argument {_q(key)}.",
                           hint=f"The arguments are: {known}.")  # fmt: skip
    for key, sub in props.items():
        if value.get(key) is not None:
            _check(sub, value[key], key)


def _describe(schema: Mapping[str, Any]) -> str:
    text = str(schema.get("description", "")).strip()
    return text or "Check the tool's input schema."


# ------------------------------------------------------------------ names
def _close(word: str, names: Iterable[str]) -> list[str]:
    """Up to CLOSE_MATCHES names like `word`: containing it first, then difflib's matches."""
    pool = sorted(set(itertools.islice(names, CLOSE_CANDIDATES)))
    low = word.lower()
    found = [n for n in pool if low and low in n.lower()][:CLOSE_MATCHES]
    lowered = {n.lower()[:100]: n for n in reversed(pool)}  # difflib is quadratic in length
    for match in difflib.get_close_matches(low[:100], list(lowered), n=CLOSE_MATCHES):
        if lowered[match] not in found:
            found.append(lowered[match])
    return found[:CLOSE_MATCHES]


def _hint(word: str, names: Iterable[str], otherwise: str) -> str:
    close = _close(word, names)
    return f"Close matches: {', '.join(close)}." if close else otherwise


_HEX = re.compile(r"0[xX]([0-9A-Fa-f]{1,8})")
_DEC = re.compile(r"[0-9]{1,10}")


@dataclass(frozen=True, slots=True)
class _Msg:
    can_id: int
    extended: bool
    info: MessageInfo | None


@dataclass(frozen=True, slots=True)
class _Series:
    """A decoded signal of one key: times on the output axis, physical values, raw values
    (labelled signals only)."""

    ts: array[float]
    values: array[float]
    raw: array[float] | None

    @property
    def points(self) -> int:
        return len(self.ts) * (3 if self.raw is not None else 2)


def _floats(values: Sequence[Number]) -> array[float]:
    try:
        return array("d", values)
    except OverflowError:  # an integer beyond the float range (a hostile DBC scale)
        return array("d", (_to_float(v) for v in values))


def _to_float(value: Number) -> float:
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


class _Run:
    """One trace of the session with its message index, by (id, extended)."""

    def __init__(self, name: str, tr: TraceData) -> None:
        self.name = name
        self.tr = tr
        keys = tr.collected.keys
        self.by_id: dict[tuple[int, bool], Key] = {}
        for key in sorted(keys, key=lambda k: (-len(keys[k].stamps), k[0] or "", k[1], k[2])):
            self.by_id.setdefault((key[1], key[2]), key)
        self.span = (tr.first - tr.t0, tr.last - tr.t0)
        self.cycles: dict[Key, tuple[float, str] | None] = {}

    def key(self, msg: _Msg) -> Key | None:
        return self.by_id.get((msg.can_id, msg.extended))

    def cycle(self, key: Key) -> tuple[float, str] | None:
        """(cycle in seconds, "dbc" | "observed") of a key, cached."""
        if key not in self.cycles:
            info = self.tr.info(key)
            stamps = self.tr.collected.keys[key].stamps
            self.cycles[key] = cycle_of(stamps, info.cycle_time_ms if info else None)
        return self.cycles[key]


# ------------------------------------------------------------------ helpers on series
def _runs(flags: Iterable[int]) -> list[tuple[int, int]]:
    """(first, last) of runs of consecutive indices in a sorted iterable."""
    runs: list[tuple[int, int]] = []
    for j in flags:
        if runs and j == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], j)
        else:
            runs.append((j, j))
    return runs


def _span(ts: Sequence[float], a: int, i: int, j: int, cycle: float | None) -> dict[str, Any]:
    """Window indices i..j (offset a in `ts`): from the first frame to the next frame after
    the run (it may lie after the window), or the run's last frame. When the message was
    silent (3 cycles or more) after the run, `to_s` is the run's last frame and
    `silent_until_s` the next frame."""
    end, last = a + j + 1, ts[a + j]
    out: dict[str, Any] = {"from_s": r6(ts[a + i]), "to_s": r6(last), "frames": j - i + 1}
    if end < len(ts):
        if cycle is not None and ts[end] - last >= SILENT_CYCLES * cycle:
            out["silent_until_s"] = r6(ts[end])
        else:
            out["to_s"] = r6(ts[end])
    return out


def _median_gap_ms(ts: Sequence[float], a: int, b: int) -> float | None:
    if b - a < 2:
        return None
    step = max(1, (b - a - 1) // 10_000)  # a strided sample bounds the sort
    gaps = sorted(ts[i] - ts[i - 1] for i in range(a + 1, b, step))
    return r3(gaps[len(gaps) // 2] * 1000)


def _gaps(
    st: Sequence[float], last: float, lo: float, hi: float, threshold: float
) -> list[tuple[float, float | None]]:
    """Gaps of at least `threshold` between frames (raw axis) that overlap [lo, hi], and a
    final gap to the end of the trace (`last`) as (start, None)."""
    n = len(st)
    a, b = bisect.bisect_left(st, lo), bisect.bisect_right(st, hi)
    first, stop = max(a, 1), min(b, n - 1)  # gap i is (st[i - 1], st[i])
    out: list[tuple[float, float | None]] = []
    if first <= stop:
        deltas = map(operator.sub, itertools.islice(st, first, stop + 1),
                     itertools.islice(st, first - 1, stop))  # fmt: skip
        hits = itertools.compress(range(first, stop + 1), map(threshold.__le__, deltas))
        out = [(st[i - 1], st[i]) for i in hits]
    if n and st[-1] <= hi and last >= lo and last - st[-1] >= threshold:
        out.append((st[-1], None))
    return out


# ------------------------------------------------------------------ the session
class AskSession:
    """The traces of one analysis, read once, answering the tools of `TOOL_SPECS`. Build it
    with `AskSession.open(...)` or `AskSession.analyze(...)`. Not thread-safe (it caches)."""

    def __init__(
        self, prepared: Prepared, report: FailureReport | Mapping[str, Any] | None
    ) -> None:
        if report is not None and not isinstance(report, FailureReport | Mapping):
            raise AnalysisError(
                "The report must be a FailureReport or its dict.",
                hint="Pass analyze_failure(...) or its to_dict().",
            )
        self._p = prepared
        self._report: dict[str, Any] | None = (
            report.to_dict() if isinstance(report, FailureReport)
            else dict(report) if report is not None else None
        )  # fmt: skip
        self._fail = _Run("fail", prepared.fail)
        self._ref = _Run("ref", prepared.ref) if prepared.ref is not None else None
        self._cache: dict[tuple[str, Key, str], _Series] = {}
        self._cached = 0
        self._handlers: dict[str, Callable[[dict[str, Any]], ToolResult]] = {
            "overview": self._overview,
            "find_signals": self._find_signals,
            "signal_stats": self._signal_stats,
            "signal_series": self._signal_series,
            "when": self._when,
            "message_timing": self._message_timing,
            "node_activity": self._node_activity,
            "events": self._events,
            "compare_signal": self._compare_signal,
            "show_plot": self._show_plot,
        }

    # -------------------------------------------------------------- building
    @classmethod
    def open(
        cls,
        trace: Source,
        fmt: str,
        *,
        dbc: Dbc | str | bytes | bytearray | memoryview | None = None,
        reference: Source | None = None,
        reference_fmt: str | None = None,
        report: FailureReport | Mapping[str, Any] | None = None,
        limits: Limits | None = None,
        progress: Progress | None = None,
        bitrate: Bitrate = None,
        trace_name: str = "trace",
        dbc_name: str = "dbc",
        reference_name: str = "reference",
    ) -> AskSession:
        """Read `trace` (and `reference`) once, as `analyze_failure` does, for questions.
        `report` is the trace's `FailureReport` (or its dict) for `overview` and `events`;
        without it the session runs the failure analysis when a tool first needs it (the
        failing trace's triage is then read too). `progress(frames)` counts the frames of both
        traces; returning False cancels. Raises `AnalysisError`. Pure apart from `progress`."""
        prepared = prepare(
            trace, fmt, dbc=dbc, reference=reference, reference_fmt=reference_fmt,
            bitrate=bitrate, limits=limits, progress=progress, trace_name=trace_name,
            dbc_name=dbc_name, reference_name=reference_name, with_triage=report is None,
        )  # fmt: skip
        return cls(prepared, report)

    @classmethod
    def analyze(
        cls,
        trace: Source,
        fmt: str,
        *,
        dbc: Dbc | str | bytes | bytearray | memoryview | None = None,
        reference: Source | None = None,
        reference_fmt: str | None = None,
        test_log: str | bytes | bytearray | memoryview | None = None,
        test_log_fmt: TestLogFormat | None = None,
        failure_time_s: float | None = None,
        bitrate: Bitrate = None,
        limits: Limits | None = None,
        progress: Progress | None = None,
        trace_name: str = "trace",
        dbc_name: str = "dbc",
        reference_name: str = "reference",
        test_log_name: str = "test log",
        on_stage: OnStage | None = None,
    ) -> tuple[FailureReport, AskSession]:
        """`analyze_failure(...)` (the same arguments, `on_stage` included, and result) and a
        session on the same read traces, so the page reads each file once. Raises
        `AnalysisError`. Pure apart from `progress` and `on_stage`."""
        prepared = prepare(
            trace, fmt, dbc=dbc, reference=reference, reference_fmt=reference_fmt,
            test_log=test_log, test_log_fmt=test_log_fmt, failure_time_s=failure_time_s,
            bitrate=bitrate, limits=limits, progress=progress, trace_name=trace_name,
            dbc_name=dbc_name, reference_name=reference_name, test_log_name=test_log_name,
            on_stage=on_stage,
        )  # fmt: skip
        report = analyze_prepared(prepared, progress, on_stage)
        return report, cls(prepared, report)

    # -------------------------------------------------------------- calling
    def call(self, name: object, args: object = None) -> ToolResult:
        """Run tool `name` with `args` (a mapping, a JSON object text, or None for none).
        Bad input never raises: the result is `{"error", "hint"}`. Fills the session's signal
        cache; may run the failure analysis once (without a report). Otherwise pure."""
        if not isinstance(name, str) or name not in self._handlers:
            shown = name if isinstance(name, str) else _kind_of(name)
            return ToolResult(_error(
                f"There is no tool named {_q(shown)}.",
                f"The tools are: {', '.join(self._handlers)}.",
            ))  # fmt: skip
        try:
            parsed = _parse_args(args)
            _check(_SPECS[name]["input_schema"], parsed, f"The arguments of {name}")
            result = self._handlers[name](parsed)
        except _Problem as problem:
            return ToolResult(_error(problem.message, problem.hint or "Check the arguments."))
        return ToolResult(_fit(result.for_model), result.for_ui)

    def call_json(self, name: str, args: str | None = None) -> str:
        """`call(name, args)` with `args` as JSON text, returning `{"for_model", "for_ui"}` as
        compact JSON text (for a Web Worker). Same side effects as `call`."""
        return dumps(self.call(name, args).to_dict())

    def report(self) -> dict[str, Any]:
        """The failure report as a dict: the one given, else computed once from the read
        traces (without a test log). Raises `AnalysisError` only if the analysis fails."""
        if self._report is None:
            self._report = analyze_prepared(self._p).to_dict()
        return self._report

    def suggested_questions(self) -> list[str]:
        """Three questions for the page, from the report and the DBC's senders. Pure apart
        from computing the report once."""
        return suggested_questions(self.report(), dbc=self._p.db)

    # -------------------------------------------------------------- lookups
    def _multi(self) -> bool:
        return len(self._fail.tr.collected.channels) > 1

    def _mref(self, msg: _Msg, key: Key | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": msg.info.name if msg.info is not None else None,
            "id": hex_id(msg.can_id),
        }
        if msg.extended:
            out["extended"] = True
        if key is not None and self._multi():
            out["channel"] = key[0]
        return out

    def _message(self, arg: object) -> _Msg:
        db = self._p.db
        if isinstance(arg, int | float) and not isinstance(arg, bool):
            can_id = int(arg)
        else:
            text = str(arg).strip()
            hexed, dec = _HEX.fullmatch(text), _DEC.fullmatch(text)
            if hexed is None and dec is None:
                return self._message_by_name(text)
            can_id = int(hexed.group(1), 16) if hexed is not None else int(text)
        if not 0 <= can_id <= 0x1FFFFFFF:
            raise _Problem(f"{_q(can_id)} is not a CAN id.", hint="CAN ids are 0 to 0x1FFFFFFF.")
        for extended in (False, True) if can_id <= 0x7FF else (True,):
            info = db.message(can_id, extended) if db is not None else None
            if info is not None or (can_id, extended) in self._fail.by_id:
                return _Msg(can_id, extended, info)
        ids = [hex_id(i) for i, _ in sorted(self._fail.by_id)][:10]
        where = "the trace or the DBC" if db is not None else "the trace"
        listed = ", ".join(ids) or "none"
        raise _Problem(
            f"There is no message {hex_id(can_id)} in {where}.",
            hint=f"The ids in the trace include {listed}.",
        )

    def _message_by_name(self, text: str) -> _Msg:
        db = self._p.db
        if db is None:
            raise _Problem(
                f"No DBC was loaded, so there is no message named {_q(text)}.",
                hint="Use the CAN id, e.g. 0x100; overview lists the ids in the trace.",
            )
        exact = next((m for m in db.messages if m.name == text), None)
        low = text.lower()
        info = exact or next((m for m in db.messages if m.name.lower() == low), None)
        if info is None:
            raise _Problem(f"There is no message named {_q(text)} in the DBC.",
                           hint=_hint(text, (m.name for m in db.messages),
                                      "Use find_signals to search the DBC."))  # fmt: skip
        return _Msg(info.frame_id, info.extended, info)

    def _signal(self, msg: _Msg, name: str) -> SignalInfo:
        who = msg.info.name if msg.info is not None else hex_id(msg.can_id)
        if msg.info is None:
            hint = "Load the DBC to decode signals." if self._p.db is None else (
                "find_signals lists the messages the DBC defines."
            )  # fmt: skip
            raise _Problem(f"The DBC does not define {who}, so its signals are not known.",
                           hint=hint)  # fmt: skip
        text = name.strip()
        signals = msg.info.signals
        signal = next((s for s in signals if s.name == text), None)
        if signal is None:
            low = text.lower()
            signal = next((s for s in signals if s.name.lower() == low), None)
        if signal is None:
            elsewhere = sorted(
                f"{m.name}.{s.name}" for m in (self._p.db.messages if self._p.db else ())
                for s in m.signals if s.name.lower() == text.lower()
            )[:CLOSE_MATCHES]  # fmt: skip
            hint = (f"It is in {', '.join(elsewhere)}." if elsewhere else
                    _hint(text, (s.name for s in signals),
                          f"The signals of {who}: "
                          f"{', '.join(s.name for s in signals[:10]) or 'none'}."))  # fmt: skip
            raise _Problem(f"{who} has no signal named {_q(text)}.", hint=hint)
        if signal.multiplexer is not None:
            raise _Problem(f"{who}.{signal.name} is multiplexed and is not decoded.",
                           hint="Ask about a plain signal of the message.")  # fmt: skip
        return signal

    def _series(self, run: _Run, key: Key, info: MessageInfo, signal: SignalInfo) -> _Series:
        cache_key = (run.name, key, signal.name)
        hit = self._cache.pop(cache_key, None)
        if hit is not None:
            self._cache[cache_key] = hit  # most recently used last
            return hit
        data = run.tr.collected.keys[key]
        if run.tr.collected.payloads_dropped:
            raise _Problem(
                f"{run.tr.name} is too large to keep its signal values.",
                hint="Ask about message timing instead, or load a shorter trace.",
            )
        column = Decoder(data, info).column(signal)
        if column is None:
            raise _Problem(f"{info.name}.{signal.name} can't be decoded from these frames.",
                           hint="Its frames are shorter than the DBC message.")  # fmt: skip
        stamps, t0, pos = data.stamps, run.tr.t0, column.positions
        if isinstance(pos, range) and len(pos) == len(stamps):
            ts = array("d", stamps) if t0 == 0 else array(
                "d", map(operator.sub, stamps, itertools.repeat(t0)))  # fmt: skip
        else:
            ts = array("d", [stamps[p] - t0 for p in pos])
        values = _floats(column.values)
        raw = _floats(column.raw) if signal.choice_labels else None
        if not all(map(math.isfinite, values)):  # a hostile scale: keep finite values only
            keep = [i for i, v in enumerate(values) if math.isfinite(v)]
            ts = array("d", [ts[i] for i in keep])
            values = array("d", [values[i] for i in keep])
            raw = array("d", [raw[i] for i in keep]) if raw is not None else None
        series = _Series(ts, values, raw)
        while self._cache and self._cached + series.points > CACHE_POINTS:
            old = self._cache.pop(next(iter(self._cache)))
            self._cached -= old.points
        self._cache[cache_key] = series
        self._cached += series.points
        return series

    def _window(self, args: Mapping[str, Any], run: _Run) -> tuple[float, float]:
        """[from_s, to_s] on `run`'s axis (missing bounds: its first and last frame); it must
        overlap the failing trace."""
        given_lo, given_hi = args.get("from_s"), args.get("to_s")
        lo = run.span[0] if given_lo is None else float(given_lo)
        hi = run.span[1] if given_hi is None else float(given_hi)
        if lo >= hi and (given_lo is not None and given_hi is not None):
            raise _Problem(
                f"from_s ({number(lo, 1e-6)}) must be before to_s ({number(hi, 1e-6)}).",
                hint="Give a window like from_s 11.0, to_s 14.0.",
            )
        first, last = self._fail.span
        if lo > hi or hi < first or lo > last:
            raise _Problem(
                f"The window {number(lo, 1e-6)} s to {number(hi, 1e-6)} s is outside the trace "
                f"({secs(first)} to {secs(last)}).",
                hint="Use times on the failing trace's axis; overview gives its duration.",
            )
        return lo, hi

    # -------------------------------------------------------------- statistics
    @staticmethod
    def _period(run: _Run, key: Key | None) -> float | None:
        found = run.cycle(key) if key is not None else None
        return found[0] if found is not None else None

    def _stats(
        self, run: _Run, msg: _Msg, signal: SignalInfo, lo: float, hi: float,
        omitted: dict[str, int], path: str,
    ) -> dict[str, Any]:  # fmt: skip
        key = run.key(msg)
        if key is None or msg.info is None:
            return {"n": 0}
        s = self._series(run, key, msg.info, signal)
        a, b = bisect.bisect_left(s.ts, lo), bisect.bisect_right(s.ts, hi)
        n = b - a
        if n == 0:
            return {"n": 0}
        vals, ts = s.values[a:b], s.ts[a:b]
        low, high = min(vals), max(vals)
        out: dict[str, Any] = {
            "n": n,
            "min": {"value": _num(low), "t_s": r6(ts[vals.index(low)])},
            "max": {"value": _num(high), "t_s": r6(ts[vals.index(high)])},
            "mean": _num(_mean(vals)),
            "first": {"value": _num(vals[0]), "t_s": r6(ts[0])},
            "last": {"value": _num(vals[-1]), "t_s": r6(ts[-1])},
            "changes": sum(map(operator.ne, itertools.islice(vals, 1, None), vals)),
        }
        mn, mx = signal.minimum, signal.maximum
        if mn is not None and mx is not None and mn < mx:
            tol = 1e-9 * max(1.0, abs(mx - mn))
            below, above = mn - tol, mx + tol
            spans: list[dict[str, Any]] = []
            count = 0
            if low < below or high > above:
                bad = [j for j, v in enumerate(vals) if v < below or v > above]
                count = len(bad)
                runs = _runs(bad)
                period = self._period(run, key)
                lo_v, hi_v = float(mn), float(mx)
                for i, j in runs[:MAX_SPANS]:
                    worst = max(vals[i : j + 1], key=lambda v: max(v - hi_v, lo_v - v))
                    spans.append({**_span(s.ts, a, i, j, period), "worst": _num(worst)})
                if len(runs) > MAX_SPANS:
                    omitted[f"{path}out_of_range"] = len(runs) - MAX_SPANS
            out["out_of_range_frames"] = count
            out["out_of_range"] = spans
        if s.raw is not None:
            out["labelled"] = _cap(
                self._labelled(run, key, s, a, b, hi, signal), MAX_LABELS, f"{path}labelled",
                omitted,
            )  # fmt: skip
        return out

    def _labelled(
        self, run: _Run, key: Key, s: _Series, a: int, b: int, hi: float, signal: SignalInfo
    ) -> list[dict[str, Any]]:
        """Frames and seconds at each labelled value (see the module docstring)."""
        assert s.raw is not None  # noqa: S101 - only called for labelled signals
        found = run.cycle(key)
        cycle = found[0] if found is not None else math.inf
        labels = dict(signal.choice_labels)
        ts, raws = s.ts, s.raw[a:b]
        last = (min(ts[b], hi) if b < len(ts) else hi,)  # the window's last frame holds to here
        nexts = itertools.chain(itertools.islice(ts, a + 1, b), last)
        holds = list(map(min, map(operator.sub, nexts, itertools.islice(ts, a, b)),
                         itertools.repeat(cycle)))  # fmt: skip
        out: list[dict[str, Any]] = []
        for r in sorted(set(raws).intersection(labels)):  # C-speed passes, one per label
            same = map(operator.eq, raws, itertools.repeat(float(r)))
            held = math.fsum(itertools.compress(holds, same))
            out.append({
                "value": _num(float(r) * signal.scale + signal.offset),
                "label": labels[int(r)],
                "frames": raws.count(r),
                "seconds": r6(max(0.0, held)),
            })  # fmt: skip
        return out

    def _target(self, signal: SignalInfo, value: object) -> float:
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
        text = str(value).strip()
        for raw, label in signal.choice_labels:
            if label.lower() == text.lower():
                return float(raw * signal.scale + signal.offset)
        try:
            number_value = float(text)
        except ValueError:
            number_value = math.nan
        if math.isfinite(number_value):
            return number_value
        labels = ", ".join(f"{v} = {lab}" for v, lab in signal.choice_labels[:10])
        raise _Problem(
            f"{signal.name} has no value labelled {_q(text)}.",
            hint=f"Its labels: {labels}." if labels else "Give a number in the signal's unit.",
        )

    def _signal_args(self, args: Mapping[str, Any]) -> tuple[_Msg, SignalInfo]:
        msg = self._message(args["message"])
        return msg, self._signal(msg, str(args["signal"]))

    def _head(self, msg: _Msg, signal: SignalInfo, key: Key | None) -> dict[str, Any]:
        has_range = signal.minimum is not None and signal.maximum is not None
        return {
            "message": self._mref(msg, key),
            "signal": signal.name,
            "unit": signal.unit.strip() or None,
            "dbc_range": [signal.minimum, signal.maximum] if has_range else None,
        }

    # -------------------------------------------------------------- the tools
    def _overview(self, args: dict[str, Any]) -> ToolResult:
        report = self.report()
        p, tr = self._p, self._fail.tr
        omitted: dict[str, int] = {}

        # No file names: they often carry project or customer names, and this result goes to the
        # model (TRACE_TRIAGE.md §7.1, like the explain allow-list of §5).
        out: dict[str, Any] = {
            "trace": {
                "format": p.fmt,
                "frames": tr.summary.frames,
                "start_s": r6(self._fail.span[0]),
                "end_s": r6(self._fail.span[1]),
                "channels": sorted(c for c in tr.collected.channels if c is not None),
                "truncated": tr.summary.truncated,
            },
            "dbc": None,
            "reference": None,
        }
        db = p.db
        if db is not None:
            out["dbc"] = {
                "messages": len(db.messages),
                "signals": sum(len(m.signals) for m in db.messages),
            }
        if self._ref is not None:
            ref = self._ref.tr
            out["reference"] = {
                "format": p.reference_fmt,
                "frames": ref.summary.frames,
                "duration_s": r6(ref.summary.duration_s),
            }
        if db is not None:
            senders = sorted({m.sender for m in db.messages if m.sender is not None})
            nodes = [
                {"node": node, "messages": _cap(
                    [m.name for m in db.messages if m.sender == node], 10,
                    f"nodes.{node}.messages", omitted)}
                for node in senders
            ]  # fmt: skip
            out["nodes"] = _cap(nodes, MAX_NODES, "nodes", omitted)
        keys = self._fail.tr.collected.keys
        top = sorted(keys, key=lambda k: (-len(keys[k].stamps), k[1], k[2], k[0] or ""))
        messages = []
        for key in top[:MAX_LIMIT]:
            info = tr.info(key)
            cycle = self._fail.cycle(key)
            msg = _Msg(key[1], key[2], info)
            messages.append({
                **self._mref(msg, key),
                "frames": len(keys[key].stamps),
                "cycle_ms": r3(cycle[0] * 1000) if cycle is not None else None,
                "sender": info.sender if info is not None else None,
            })  # fmt: skip
        if len(top) > MAX_LIMIT:
            omitted["messages"] = len(top) - MAX_LIMIT
        out["messages"] = messages
        out["ids_in_trace"] = len(keys)
        out["ids_not_in_dbc"] = sum(1 for k in keys if tr.info(k) is None) if db else len(keys)
        out["failure"] = report.get("failure")
        verdict = _dict(report, "verdict")
        out["verdict"] = {k: verdict.get(k) for k in ("headline", "confidence", "cause_kind")}
        out["causes"] = [
            {
                "rank": c.get("rank"),
                "kind": c.get("kind"),
                "title": c.get("title"),
                "at_s": c.get("at_s"),
                "until_s": c.get("until_s"),
                "relation_to_failure": c.get("relation_to_failure"),
                "node": c.get("node"),
                "message": _report_message(c.get("message")),
                "signal": c.get("signal"),
            }
            for c in _list(report, "causes")
        ]
        steps = _list(report, "steps")
        out["test_steps"] = {
            "total": len(steps),
            "failed": [s.get("name") for s in steps if s.get("status") in ("failed", "error")][:5],
        }
        out["notes"] = [n for n in report.get("notes") or () if isinstance(n, str)][:5]
        if omitted:
            out["omitted"] = omitted
        return ToolResult(out)

    def _find_signals(self, args: dict[str, Any]) -> ToolResult:
        db = self._p.db
        if db is None:
            raise _Problem(
                "No DBC was loaded, so there are no message or signal names to search.",
                hint="Use overview for the CAN ids in the trace and message_timing for one id.",
            )
        limit = int(args.get("limit") or 10)
        words = [w for w in re.split(r"[\s.,;:]+", str(args["query"]).lower()) if w][:8]
        scored: list[tuple[int, int, int, int, int, MessageInfo, SignalInfo | None]] = []
        for m in db.messages:
            head = " ".join((m.name, m.sender or "", hex_id(m.frame_id), str(m.frame_id))).lower()
            for order, s in enumerate(m.signals or (None,)):
                text = s.name.lower() if s is not None else ""
                extra = ""
                if s is not None:
                    labels = " ".join(label for _, label in s.choice_labels[:32])
                    supply = " supply voltage" if supply_factor(s) is not None else ""
                    extra = f"{s.unit} {labels}{supply}".lower()
                hits = [w for w in words if w in text or w in head or w in extra]
                if not hits:
                    continue
                if any(w == text for w in words):
                    kind = 0
                elif any(text.startswith(w) for w in words):
                    kind = 1
                elif any(w in text for w in words):
                    kind = 2
                else:
                    kind = 3
                scored.append((-len(hits), kind, m.frame_id, m.extended, order, m, s))
        fuzzy = False
        if not scored:
            by_name: dict[str, list[tuple[MessageInfo, SignalInfo]]] = {}
            for m in db.messages:
                for s in m.signals:
                    by_name.setdefault(s.name, []).append((m, s))
            for found in _close(str(args["query"]).strip(), by_name):
                scored += [(0, 4, m.frame_id, m.extended, 0, m, s) for m, s in by_name[found][:5]]
            fuzzy = True
        scored.sort(key=lambda x: x[:5])
        matches = [self._match(m, s) for *_, m, s in scored[:limit]]
        out: dict[str, Any] = {"query": args["query"], "matches": matches}
        if fuzzy and matches:
            out["note"] = "No name contains these words; these are the closest names."
        elif not matches:
            out["note"] = "Nothing matched. overview lists the nodes and messages."
        if len(scored) > limit:
            out["omitted"] = {"matches": len(scored) - limit}
        return ToolResult(out)

    def _match(self, m: MessageInfo, s: SignalInfo | None) -> dict[str, Any]:
        msg = _Msg(m.frame_id, m.extended, m)
        key = self._fail.key(msg)
        cycle = self._fail.cycle(key) if key is not None else None
        if cycle is None and m.cycle_time_ms is not None:
            cycle = (m.cycle_time_ms / 1000, "dbc")
        out: dict[str, Any] = {
            "message": m.name,
            "id": hex_id(m.frame_id),
            "sender": m.sender,
            "signal": s.name if s is not None else None,
        }
        if s is not None:
            has_range = s.minimum is not None and s.maximum is not None
            out["unit"] = s.unit.strip() or None
            out["dbc_range"] = [s.minimum, s.maximum] if has_range else None
            if s.choice_labels:
                out["labels"] = {str(v): label for v, label in s.choice_labels[:8]}
        out["cycle_ms"] = r3(cycle[0] * 1000) if cycle is not None else None
        out["in_trace"] = key is not None
        return out

    def _signal_stats(self, args: dict[str, Any]) -> ToolResult:
        msg, signal = self._signal_args(args)
        lo, hi = self._window(args, self._fail)
        omitted: dict[str, int] = {}
        key = self._fail.key(msg)
        out = self._head(msg, signal, key)
        out["window"] = [r6(lo), r6(hi)]
        out.update(self._stats(self._fail, msg, signal, lo, hi, omitted, ""))
        if key is None:
            out["note"] = (
                f"{msg.info.name if msg.info else hex_id(msg.can_id)} is not in the trace."
            )
        if omitted:
            out["omitted"] = omitted
        return ToolResult(out)

    def _signal_series(self, args: dict[str, Any]) -> ToolResult:
        msg, signal = self._signal_args(args)
        lo, hi = self._window(args, self._fail)
        key = self._fail.key(msg)
        out = self._head(msg, signal, key)
        out["window"] = [r6(lo), r6(hi)]
        points: list[list[float | None]] = []
        n = 0
        if key is not None and msg.info is not None:
            s = self._series(self._fail, key, msg.info, signal)
            a, b = bisect.bisect_left(s.ts, lo), bisect.bisect_right(s.ts, hi)
            n = b - a
            limit = int(args.get("max_points") or MAX_MODEL_POINTS)
            thinned = downsample(s.ts[a:b], s.values[a:b], limit)
            points = [[r6(t), _num(v)] for t, v in thinned]
        out["n"] = n
        out["points"] = points
        out["thinned"] = len(points) < n
        return ToolResult(out)

    def _when(self, args: dict[str, Any]) -> ToolResult:
        msg, signal = self._signal_args(args)
        op = str(args["op"])
        if op != "changes" and args.get("value") is None:
            raise _Problem(f'op "{op}" needs a value.',
                           hint='Give value, e.g. 9 or "RUN"; or use op "changes".')  # fmt: skip
        target = self._target(signal, args["value"]) if op != "changes" else None
        lo, hi = self._window(args, self._fail)
        limit = int(args.get("limit") or MAX_LIMIT)
        key = self._fail.key(msg)
        out = self._head(msg, signal, key)
        out["window"] = [r6(lo), r6(hi)]
        unit = f" {signal.unit.strip()}" if signal.unit.strip() else ""
        named = next(
            (f" ({label})" for raw, label in signal.choice_labels
             if target is not None and raw * signal.scale + signal.offset == target), "",
        )  # fmt: skip
        out["condition"] = (
            f"{signal.name} changes" if target is None
            else f"{signal.name} {op} {number(target, 1e-6)}{unit}{named}"
        )  # fmt: skip
        if signal.choice_labels:
            out["labels"] = {str(v): label for v, label in signal.choice_labels[:MAX_LABELS]}
        s = None
        if key is not None and msg.info is not None:
            s = self._series(self._fail, key, msg.info, signal)
        a, b = (bisect.bisect_left(s.ts, lo), bisect.bisect_right(s.ts, hi)) if s else (0, 0)
        vals = s.values[a:b] if s is not None else array("d")
        ts = s.ts if s is not None else array("d")
        out["frames"] = b - a
        omitted: dict[str, int] = {}
        if target is None:
            changed = map(operator.ne, itertools.islice(vals, 1, None), vals)
            idx = list(itertools.compress(range(1, len(vals)), changed))
            out["count"] = len(idx)
            out["changes"] = [
                {"t_s": r6(ts[a + i]), "from": _num(vals[i - 1]), "to": _num(vals[i])}
                for i in idx[:limit]
            ]
            if len(idx) > limit:
                omitted["changes"] = len(idx) - limit
        else:
            tol = 1e-9 * max(1.0, abs(target))
            tests: dict[str, Callable[[float], bool]] = {
                "<": lambda v: v < target - tol,
                "<=": lambda v: v <= target + tol,
                ">": lambda v: v > target + tol,
                ">=": lambda v: v >= target - tol,
                "==": lambda v: abs(v - target) <= tol,
                "!=": lambda v: abs(v - target) > tol,
            }
            hits = list(itertools.compress(range(len(vals)), map(tests[op], vals)))
            runs = _runs(hits)
            out["frames_matching"] = len(hits)
            out["count"] = len(runs)
            period = self._period(self._fail, key)
            out["spans"] = [_span(ts, a, i, j, period) for i, j in runs[:limit]]
            if len(runs) > limit:
                omitted["spans"] = len(runs) - limit
        if omitted:
            out["note"] = "Narrow the window to see the rest."
            out["omitted"] = omitted
        return ToolResult(out)

    def _message_timing(self, args: dict[str, Any]) -> ToolResult:
        msg = self._message(args["message"])
        lo, hi = self._window(args, self._fail)
        run, tr = self._fail, self._fail.tr
        key = run.key(msg)
        out: dict[str, Any] = {
            "message": self._mref(msg, key),
            "sender": msg.info.sender if msg.info is not None else None,
            "window": [r6(lo), r6(hi)],
        }
        if key is None:
            who = msg.info.name if msg.info is not None else hex_id(msg.can_id)
            out.update({"frames": 0, "note": f"{who} has no frames in the trace."})
            return ToolResult(out)
        st, t0 = tr.collected.keys[key].stamps, tr.t0
        a, b = bisect.bisect_left(st, lo + t0), bisect.bisect_right(st, hi + t0)
        cycle = run.cycle(key)
        out["frames"] = b - a
        out["first_s"] = r6(st[a] - t0) if b > a else None
        out["last_s"] = r6(st[b - 1] - t0) if b > a else None
        out["cycle_ms"] = r3(cycle[0] * 1000) if cycle is not None else None
        out["cycle_source"] = cycle[1] if cycle is not None else None
        out["observed_ms"] = _median_gap_ms(st, a, b)
        out["max_gap_ms"] = (
            r3(max(map(operator.sub, itertools.islice(st, a + 1, b),
                       itertools.islice(st, a, b - 1))) * 1000) if b - a >= 2 else None
        )  # fmt: skip
        if cycle is None:
            out["gaps"] = []
            out["note"] = "Too few frames for a cycle time, so no gaps are judged."
            return ToolResult(out)
        period = cycle[0]
        found = _gaps(st, tr.last, lo + t0, hi + t0, LATE_FACTOR * period)
        out["gaps_total"] = len(found)
        if len(found) > MAX_GAPS:
            longest = sorted(found, key=lambda g: -((g[1] if g[1] is not None else tr.last) - g[0]))
            found = sorted(longest[:MAX_GAPS])
            out["omitted"] = {"gaps": out["gaps_total"] - MAX_GAPS}
        out["gaps"] = [self._gap(start, end, period, tr) for start, end in found]
        return ToolResult(out)

    @staticmethod
    def _gap(start: float, end: float | None, period: float, tr: TraceData) -> dict[str, Any]:
        stop = end if end is not None else tr.last
        return {
            "from_s": r6(start - tr.t0),
            "to_s": r6(end - tr.t0) if end is not None else None,
            "gap_ms": r3((stop - start) * 1000),
            "missing": max(0, math.floor((stop - start) / period + 0.5) - 1),
        }

    def _node_activity(self, args: dict[str, Any]) -> ToolResult:
        db = self._p.db
        if db is None:
            raise _Problem("No DBC was loaded, so the nodes (ECUs) are not known.",
                           hint="Use message_timing with a CAN id instead.")  # fmt: skip
        text = str(args["node"]).strip()
        senders = sorted({m.sender for m in db.messages if m.sender is not None})
        node = next((n for n in senders if n == text), None) or next(
            (n for n in senders if n.lower() == text.lower()), None)  # fmt: skip
        if node is None:
            raise _Problem(f"No message in the DBC is sent by a node named {_q(text)}.",
                           hint=_hint(text, senders, "The senders: "
                                      f"{', '.join(senders[:10]) or 'none'}."))  # fmt: skip
        lo, hi = self._window(args, self._fail)
        run, tr = self._fail, self._fail.tr
        t0 = tr.t0
        omitted: dict[str, int] = {}
        messages: list[dict[str, Any]] = []
        cyclic: list[tuple[Key, float]] = []
        for m in (m for m in db.messages if m.sender == node):
            msg = _Msg(m.frame_id, m.extended, m)
            key = run.key(msg)
            item: dict[str, Any] = {"message": self._mref(msg, key)}
            if key is None:
                item["frames"] = 0
                messages.append(item)
                continue
            st = tr.collected.keys[key].stamps
            a, b = bisect.bisect_left(st, lo + t0), bisect.bisect_right(st, hi + t0)
            cycle = run.cycle(key)
            item.update({
                "frames": b - a,
                "first_s": r6(st[a] - t0) if b > a else None,
                "last_s": r6(st[b - 1] - t0) if b > a else None,
                "cycle_ms": r3(cycle[0] * 1000) if cycle is not None else None,
            })  # fmt: skip
            if cycle is not None:
                cyclic.append((key, cycle[0]))
                gaps = _gaps(st, tr.last, lo + t0, hi + t0, SILENT_CYCLES * cycle[0])
                item["silences"] = _cap(
                    [self._silence(g, tr) for g in gaps], MAX_SILENCES,
                    f"messages.{m.name}.silences", omitted)  # fmt: skip
            messages.append(item)
        out: dict[str, Any] = {"node": node, "window": [r6(lo), r6(hi)]}
        out["messages"] = _cap(messages, MAX_NODE_MESSAGES, "messages", omitted)
        out["silences"] = _cap(
            [self._silence(g, tr) for g in self._node_silences(cyclic, lo, hi)],
            MAX_SILENCES, "silences", omitted)  # fmt: skip
        if omitted:
            out["omitted"] = omitted
        return ToolResult(out)

    def _node_silences(
        self, cyclic: Sequence[tuple[Key, float]], lo: float, hi: float
    ) -> list[tuple[float, float | None]]:
        """Silences of one cyclic message during which no other cyclic message of the node
        sends (raw axis); overlapping ones are kept once, the earliest first."""
        tr = self._fail.tr
        found: list[tuple[float, float | None, float]] = []
        for key, period in cyclic:
            st = tr.collected.keys[key].stamps
            for start, end in _gaps(st, tr.last, lo + tr.t0, hi + tr.t0, SILENT_CYCLES * period):
                others = (tr.collected.keys[k].stamps for k, _ in cyclic if k != key)
                if not any(_sends_between(o, start, end) for o in others):
                    found.append((start, end, period))
        kept: list[tuple[float, float | None]] = []
        for start, end, _ in sorted(found, key=lambda g: (g[0], g[2])):
            if kept and (kept[-1][1] is None or start < kept[-1][1]):
                continue
            kept.append((start, end))
        return kept

    @staticmethod
    def _silence(gap: tuple[float, float | None], tr: TraceData) -> dict[str, Any]:
        start, end = gap
        stop = end if end is not None else tr.last
        return {
            "from_s": r6(start - tr.t0),
            "to_s": r6(end - tr.t0) if end is not None else None,
            "ms": r3((stop - start) * 1000),
        }

    def _events(self, args: dict[str, Any]) -> ToolResult:
        lo, hi = self._window(args, self._fail)
        kinds = set(args.get("kinds") or EVENT_KINDS)
        report = self.report()
        picked: list[dict[str, Any]] = []
        for ev in _list(report, "timeline"):
            t, until = ev.get("t_s"), ev.get("until_s")
            if not isinstance(t, int | float) or ev.get("kind") not in kinds:
                continue
            end = until if isinstance(until, int | float) else t
            if t <= hi and end >= lo:
                picked.append(ev)
        rank = {"fail": 0, "warn": 1, "info": 2}
        shown = sorted(picked, key=lambda e: rank.get(str(e.get("severity")), 3))[:MAX_EVENTS]
        chosen = {id(e) for e in shown}
        out: dict[str, Any] = {
            "window": [r6(lo), r6(hi)],
            "count": len(picked),
            "events": [
                {
                    "id": e.get("id"),
                    "t_s": e.get("t_s"),
                    "until_s": e.get("until_s"),
                    "kind": e.get("kind"),
                    "severity": e.get("severity"),
                    "label": e.get("label"),
                    "message": _report_message(e.get("message")),
                    "signal": e.get("signal"),
                }
                for e in picked
                if id(e) in chosen
            ],
        }
        if len(picked) > MAX_EVENTS:
            out["omitted"] = {"events": len(picked) - MAX_EVENTS}
            out["note"] = "Narrow the window or the kinds to see the rest."
        return ToolResult(out)

    def _compare_signal(self, args: dict[str, Any]) -> ToolResult:
        if self._ref is None:
            raise _Problem(
                "No passing reference trace was loaded, so there is nothing to compare with.",
                hint="Use signal_stats on the failing trace; a reference trace can be added "
                "on the page.",
            )
        msg, signal = self._signal_args(args)
        lo, hi = self._window(args, self._fail)
        ref = self._ref
        r_lo = ref.span[0] if args.get("from_s") is None else lo
        r_hi = ref.span[1] if args.get("to_s") is None else hi
        omitted: dict[str, int] = {}
        out = self._head(msg, signal, self._fail.key(msg))
        out["failing"] = {
            "window": [r6(lo), r6(hi)],
            **self._stats(self._fail, msg, signal, lo, hi, omitted, "failing."),
        }
        out["reference"] = {
            "window": [r6(r_lo), r6(r_hi)],
            **self._stats(ref, msg, signal, r_lo, r_hi, omitted, "reference."),
        }
        if omitted:
            out["omitted"] = omitted
        return ToolResult(out)

    def _show_plot(self, args: dict[str, Any]) -> ToolResult:
        lo, hi = self._window(args, self._fail)
        title = str(args["title"]).strip()
        model: list[dict[str, Any]] = []
        plots: list[dict[str, Any]] = []
        seen: set[tuple[int, bool, str]] = set()
        for i, item in enumerate(args["series"]):
            try:
                msg = self._message(item["message"])
                signal = self._signal(msg, str(item["signal"]))
            except _Problem as problem:
                raise _Problem(f"series[{i}]: {problem.message}", hint=problem.hint) from None
            if (msg.can_id, msg.extended, signal.name) in seen:
                continue
            seen.add((msg.can_id, msg.extended, signal.name))
            key = self._fail.key(msg)
            stats = self._stats(self._fail, msg, signal, lo, hi, {}, "")
            model.append({
                "message": self._mref(msg, key),
                "signal": signal.name,
                "unit": signal.unit.strip() or None,
                **{k: stats[k] for k in ("n", "min", "max", "mean", "first", "last")
                   if k in stats},
            })  # fmt: skip
            plots.append(self._plot(msg, signal, key, lo, hi))
        out = {"shown": True, "title": title, "window": [r6(lo), r6(hi)], "series": model}
        ui = {"title": title, "window": [r6(lo), r6(hi)], "series": plots}
        return ToolResult(out, ui)

    def _plot(
        self, msg: _Msg, signal: SignalInfo, key: Key | None, lo: float, hi: float
    ) -> dict[str, Any]:
        """One series in the shape of the report's `signals[]` items, with the reference's
        values over the same window numbers on its own axis (`reference_points`, or None)."""
        points: list[tuple[float, float]] = []
        if key is not None and msg.info is not None:
            s = self._series(self._fail, key, msg.info, signal)
            a, b = bisect.bisect_left(s.ts, lo), bisect.bisect_right(s.ts, hi)
            points = downsample(s.ts[a:b], s.values[a:b], MAX_UI_POINTS)
        ghost: list[tuple[float, float]] | None = None
        ref_key = self._ref.key(msg) if self._ref is not None else None
        if self._ref is not None and ref_key is not None and msg.info is not None:
            try:
                r = self._series(self._ref, ref_key, msg.info, signal)
            except _Problem:  # a reference too large to keep its values: no ghost line
                r = None
            if r is not None:
                a, b = bisect.bisect_left(r.ts, lo), bisect.bisect_right(r.ts, hi)
                ghost = downsample(r.ts[a:b], r.values[a:b], MAX_UI_POINTS)
        channel = key[0] if key is not None else None
        sender = msg.info.sender if msg.info is not None else None
        marks: list[Mark] = []
        bursts: list[tuple[float, float, str]] = []
        nodes: list[float] = []  # starts of this message's node resets and silences
        last = self._fail.span[1]
        for ev in _list(self.report(), "timeline"):
            t, until, em, kind = ev.get("t_s"), ev.get("until_s"), ev.get("message"), ev.get("kind")
            if not isinstance(t, int | float):
                continue
            end = (
                until if isinstance(until, int | float) else (last if kind == "node_silent" else t)
            )
            if kind == "error_burst":
                bursts.append((t, end, str(ev.get("label"))))
                continue
            if not isinstance(em, Mapping):
                continue
            event_id = em.get("id")
            if not isinstance(event_id, int):
                continue
            exact = event_id == msg.can_id and bool(em.get("extended")) == msg.extended
            same = exact
            node_event = kind in ("ecu_reset", "node_silent")
            if node_event and not same and sender is not None and self._p.db is not None:
                info = self._p.db.message(event_id, bool(em.get("extended")))
                same = info is not None and info.sender == sender
            if node_event and same:
                nodes.append(t)
            signal_of = ev.get("signal")
            mine = (exact and signal_of in (signal.name, None)) or (node_event and same)
            if mine and t <= hi and end >= lo:
                marks.append(Mark(max(t, lo), min(end, hi), str(kind), str(ev.get("label"))))
        for t, end, label in bursts:  # a burst next to this message's node going silent
            linked = any(abs(n - t) <= LINK_S for n in nodes)
            if linked and t <= hi and end >= lo:
                marks.append(Mark(max(t, lo), min(end, hi), "error_burst", label))
        marks.sort(key=lambda m: (m.from_s, m.kind, m.label))
        has_range = signal.minimum is not None and signal.maximum is not None
        plot = SignalPlot(
            message=MessageRef(
                msg.can_id, msg.extended, channel, msg.info.name if msg.info else None
            ),
            signal=signal.name,
            unit=signal.unit.strip() or None,
            dbc_min=signal.minimum if has_range else None,
            dbc_max=signal.maximum if has_range else None,
            window=(lo, hi),
            points=tuple(points),
            marks=tuple(marks),
            reference_points=None if ghost is None else tuple(ghost),
        )
        return plot.to_dict()


def _sends_between(ts: Sequence[float], start: float, end: float | None) -> bool:
    j = bisect.bisect_right(ts, start)
    return j < len(ts) and (end is None or ts[j] < end)


def _parse_args(args: object) -> dict[str, Any]:
    if args is None:
        return {}
    if isinstance(args, str | bytes | bytearray):
        if len(args) > MAX_ARGS_JSON:
            raise _Problem("The arguments are too long.", hint="Send a small JSON object.")
        try:
            args = json.loads(args, parse_constant=_no_constant)
        except (ValueError, RecursionError):
            raise _Problem("The arguments are not valid JSON.",
                           hint="Send a JSON object, e.g. {}.") from None  # fmt: skip
    if not isinstance(args, Mapping):
        raise _Problem(f"The arguments must be an object, not {_kind_of(args)}.",
                       hint="Send a JSON object, e.g. {}.")  # fmt: skip
    return {str(k): v for k, v in args.items()}


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not allowed")


def _dict(data: Mapping[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return dict(value) if isinstance(value, Mapping) else {}


def _list(data: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    value = data.get(key)
    if not isinstance(value, list | tuple):
        return []
    return [dict(v) for v in value if isinstance(v, Mapping)]


def _report_message(message: object) -> dict[str, Any] | None:
    """A report's message reference, compact for the model."""
    if not isinstance(message, Mapping):
        return None
    can_id = message.get("id")
    out: dict[str, Any] = {
        "name": message.get("name"),
        "id": hex_id(can_id) if isinstance(can_id, int) else None,
    }
    if message.get("extended"):
        out["extended"] = True
    return out


# ------------------------------------------------------------------ suggested questions
_PLOT_ORDER = (
    "supply_dip",
    "differs_from_reference",
    "signal_stuck",
    "signal_out_of_range",
    "ecu_reset",
    "node_silent",
    "message_missing",
    "error_burst",
)


def suggested_questions(
    report: FailureReport | Mapping[str, Any], *, dbc: Dbc | None = None
) -> list[str]:
    """Three questions an engineer could ask about this report, in plain words, from its top
    causes, their signals and nodes ("What did BrakeCtrl send in the 2 s before EngineECU
    reset?"); `dbc` names the sending ECUs. Generic questions fill in when the report has few
    causes. Pure."""
    data = report.to_dict() if isinstance(report, FailureReport) else dict(report)
    causes = _list(data, "causes")
    failure = _dict(data, "failure")
    out: list[str] = []

    def sender(cause: Mapping[str, Any]) -> str | None:
        message = cause.get("message")
        if not isinstance(message, Mapping):
            return None
        info = None
        if dbc is not None and isinstance(message.get("id"), int):
            info = dbc.message(int(message["id"]), bool(message.get("extended")))
        if info is not None and info.sender is not None:
            return info.sender
        name = message.get("name")
        return name if isinstance(name, str) else None

    node_cause = next(
        (c for c in causes
         if c.get("kind") in ("ecu_reset", "node_silent") and isinstance(c.get("node"), str)),
        None,
    )  # fmt: skip
    if node_cause is not None:
        node = str(node_cause["node"])
        verb = "reset" if node_cause.get("kind") == "ecu_reset" else "went silent"
        other = next(
            (who for c in causes if c is not node_cause
             for who in [sender(c)] if who is not None and who != node),
            None,
        )  # fmt: skip
        if other is not None:
            out.append(f"What did {other} send in the 2 s before {node} {verb}?")
        else:
            out.append(f"What happened in the 2 s before {node} {verb}?")
    plot = _plot_question(causes, failure)
    if plot is not None:
        out.append(plot)
    if node_cause is not None:
        verb = "reset" if node_cause.get("kind") == "ecu_reset" else "went silent"
        out.append(f"Which messages stopped when {node_cause['node']} {verb}?")
    time_s = failure.get("time_s")
    if isinstance(time_s, int | float):
        out.append(f"What happened in the 2 s before the failure at {secs(float(time_s))}?")
    if data.get("comparison"):
        out.append("What is different from the passing run?")
    for c in causes:
        message = _report_message(c.get("message"))
        name = message["name"] or message["id"] if message is not None else None
        if c.get("kind") == "message_missing" and name:
            out.append(f"When did {name} stop, and for how long?")
        elif c.get("signal") and name and c.get("kind") != "ecu_reset":
            out.append(f"When was {name}.{c['signal']} outside its normal values?")
    out += [
        "Which messages are on the bus, and how often are they sent?",
        "Are there gaps or silences in any message?",
        "Which ECUs went silent during the trace?",
    ]
    unique: list[str] = []
    for question in out:
        if question not in unique:
            unique.append(question)
    return unique[:3]


def _plot_question(causes: Sequence[Mapping[str, Any]], failure: Mapping[str, Any]) -> str | None:
    picked: list[str] = []
    for kind in _PLOT_ORDER:
        for c in causes:
            name = c.get("signal")
            if c.get("kind") != kind or not isinstance(name, str) or name in picked:
                continue
            if is_counter_name(name) or is_checksum_name(name):
                continue
            picked.append(name)
    if not picked:
        return None
    times: list[float] = []
    for c in causes[:3]:
        for k in ("at_s", "until_s"):
            if isinstance(c.get(k), int | float):
                times.append(float(c[k]))
    if isinstance(failure.get("time_s"), int | float):
        times.append(float(failure["time_s"]))
    what = " and ".join(picked[:2])
    if not times:
        return f"Plot {what} over the whole trace"
    lo = max(0.0, math.floor(round((min(times) - 1.0) * 10, 6)) / 10)
    hi = math.ceil(round((max(times) + 0.5) * 10, 6)) / 10
    return f"Plot {what} from {number(lo, 0.1)} s to {number(hi, 0.1)} s"
