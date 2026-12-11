"""A minimal, bounded DBC parser and signal decoder (DRV-13, ADR-0020). Standard library only.

It reads what the analysis uses and nothing more:

- `BO_` messages (id with bit 31 for extended ids, name, length, transmitter; `Vector__XXX`,
  no node, reads as none) and their `SG_` signals: start bit, length, byte order (`@1` Intel /
  little endian, `@0` Motorola / big endian), sign, scale, offset, minimum, maximum, unit and
  multiplexer markers (`M`, `m<n>`, `m<n>M`);
- `BA_DEF_` / `BA_DEF_DEF_` / `BA_` for `GenMsgCycleTime` (the message cycle time, ms);
- `SIG_VALTYPE_` (IEEE float and double signals), `SG_MUL_VAL_` (extended multiplexing) and
  `VAL_` (the numbers decide, as in cantools, whether a multiplexer value is known; the labels,
  cut to 64 characters, word failure findings such as "Pressure invalid (255)");
- everything else (`CM_`, `VAL_TABLE_`, `BU_`, `EV_`, ...) is skipped statement by statement,
  strings included, so a comment can never be mistaken for a message.

Decoding matches cantools (`decode_choices=False`, `allow_truncated=False`, `allow_excess=True`)
for these constructs; tests compare both on generated frames. `VECTOR__INDEPENDENT_SIG_MSG` is
skipped like cantools does, and so are messages longer than 64 bytes (not CAN frames, e.g. J1939
transport-protocol messages); their names are in `Dbc.skipped`. Signals may overlap (cantools
refuses that).

Hard limits (`Limits`): the text size, the number of messages and signals, one statement's
length, a signal's length (64 bits in classic messages, 512 in CAN FD messages) and its fit in
the message. Every violation raises `DbcError` with the line number.
"""

from __future__ import annotations

import math
import re
import struct
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from benchwarden.analysis.errors import DbcError
from benchwarden.analysis.limits import DEFAULT_LIMITS, Limits
from benchwarden.analysis.model import Frame

Number = int | float
MAX_DLC_BYTES = 64
MIN_CYCLE_MS = 0.05  # below this, GenMsgCycleTime is ignored (no CAN frame is that frequent)
MAX_CYCLE_MS = 1e9
INDEPENDENT = "VECTOR__INDEPENDENT_SIG_MSG"

_WORD = r"[A-Za-z_][A-Za-z0-9_]*"
_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_STRING = r'"[^"\\]*(?:\\.[^"\\]*)*"'
_KEYWORD = re.compile(r"\s*(" + _WORD + r")")
_WORD_RE = re.compile(_WORD)
# A ';'-terminated statement: anything up to the first ';' outside a string (unrolled, linear).
_STATEMENT = re.compile(r'[^";]*(?:"[^"\\]*(?:\\.[^"\\]*)*"[^";]*)*;')
_NS_ITEM = re.compile(r"[ \t]*\r?\n[ \t]+" + _WORD + r"[ \t]*(?=\r?\n|$)")
_BO = re.compile(r"BO_\s+(\d{1,10})\s+(" + _WORD + r")\s*:\s*(\d{1,10})(?:\s+(\S+))?\s*$")
_SG = re.compile(
    r"SG_\s+("
    + _WORD
    + r")\s*(M|m\d{1,10}M?)?\s*:\s*(\d{1,6})\s*\|\s*(\d{1,6})\s*@\s*([01])\s*([+-])\s*"
    r"\(\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)\s*"
    r"\[\s*(" + _NUM + r")\s*\|\s*(" + _NUM + r")\s*\]\s*(" + _STRING + r")(.*)$"
)
_BA_DEF = re.compile(r'BA_DEF_\s+BO_\s+"(' + _WORD + r')"\s+(INT|HEX|FLOAT)\b', re.S)
_BA_DEF_DEF = re.compile(r'BA_DEF_DEF_\s+"(' + _WORD + r')"\s+(' + _NUM + r")\s*;", re.S)
_BA_BO = re.compile(r'BA_\s+"(' + _WORD + r')"\s+BO_\s+(\d{1,10})\s+(' + _NUM + r")\s*;", re.S)
_SIG_VALTYPE = re.compile(r"SIG_VALTYPE_\s+(\d{1,10})\s+(" + _WORD + r")\s*:\s*([0-3])\s*;", re.S)
_VAL = re.compile(r"VAL_\s+(\d{1,10})\s+(" + _WORD + r")\s+(.*);", re.S)
_VAL_ITEM = re.compile(r"(" + _NUM + r')\s+"([^"\\]*(?:\\.[^"\\]*)*)"')
_UNESCAPE = re.compile(r"\\(.)", re.S)
MAX_LABEL_CHARS = 64
NO_NODE = "Vector__XXX"
_MUL_VAL = re.compile(
    r"SG_MUL_VAL_\s+(\d{1,10})\s+(" + _WORD + r")\s+(" + _WORD + r")\s+(.*);", re.S
)
_RANGE = re.compile(r"(\d{1,10})\s*-\s*(\d{1,10})")

_LINE_KEYWORDS = frozenset(("VERSION", "NS_", "BS_", "BU_", "BO_", "SG_"))
_STATEMENT_KEYWORDS = frozenset(
    (
        "CM_", "BA_DEF_", "BA_DEF_DEF_", "BA_", "VAL_", "VAL_TABLE_", "SIG_VALTYPE_",
        "SG_MUL_VAL_", "BO_TX_BU_", "EV_", "ENVVAR_DATA_", "SGTYPE_", "SGTYPE_VAL_",
        "SIG_GROUP_", "SIG_TYPE_REF_", "SIGTYPE_VALTYPE_", "BA_DEF_SGTYPE_", "BA_SGTYPE_",
        "BA_DEF_REL_", "BA_REL_", "BA_DEF_DEF_REL_", "BU_SG_REL_", "BU_EV_REL_", "BU_BO_REL_",
        "CAT_DEF_", "CAT_", "FILTER", "NS_DESC_",
    )
)  # fmt: skip
_HINT = "Check the DBC syntax near that line (cantools or CANdb++ can show the problem)."


def _num(text: str) -> Number:
    """A DBC number as cantools reads it: int when it is written as one, else float."""
    try:
        return int(text)
    except ValueError:
        return float(text)


@dataclass(frozen=True, slots=True)
class SignalInfo:
    """One signal. `start` is the DBC start bit (the LSB for little endian, the MSB in the
    DBC's sawtooth numbering for big endian)."""

    name: str
    length: int  # bits
    is_signed: bool
    start: int = 0
    little_endian: bool = True
    scale: Number = 1
    offset: Number = 0
    minimum: Number | None = None
    maximum: Number | None = None
    unit: str = ""
    is_float: bool = False
    is_multiplexer: bool = False
    multiplexer: str | None = None  # the switch this signal depends on
    multiplexer_ids: tuple[tuple[int, int], ...] | None = None  # inclusive ranges
    choice_values: frozenset[int] = frozenset()  # VAL_ numbers
    choice_labels: tuple[tuple[int, str], ...] = ()  # VAL_ (number, label), sorted by number

    @property
    def network_start(self) -> int:
        """cantools' `start_bit`: the bit position counted MSB-first for big endian."""
        if self.little_endian:
            return self.start
        return 8 * (self.start // 8) + (7 - self.start % 8)

    def in_mux(self, value: int) -> bool:
        return self.multiplexer_ids is not None and any(
            lo <= value <= hi for lo, hi in self.multiplexer_ids
        )


@dataclass(frozen=True, slots=True)
class MessageInfo:
    name: str
    frame_id: int
    extended: bool
    length: int  # bytes
    cycle_time_ms: float | None  # GenMsgCycleTime, if set and > 0
    signals: tuple[SignalInfo, ...]  # sorted by start bit, as cantools does
    multiplexed: bool = False
    sender: str | None = None  # the transmitting node (`BO_ ... <sender>`); None for Vector__XXX


@dataclass
class _RawMessage:
    raw_id: int
    name: str
    length: int
    line: int
    sender: str | None
    signals: list[tuple[SignalInfo, str | None]] = field(default_factory=list)  # (signal, mux)


class Dbc:
    """A loaded DBC. Build it with `load_dbc(text)`. Immutable after loading."""

    def __init__(self, messages: Iterable[MessageInfo], skipped: Iterable[str] = ()) -> None:
        # One message per (id, id type); a later definition replaces an earlier one.
        self._info = {(i.frame_id, i.extended): i for i in messages}
        self.messages: tuple[MessageInfo, ...] = tuple(self._info[k] for k in sorted(self._info))
        self.skipped: tuple[str, ...] = tuple(skipped)

    def message(self, can_id: int, extended: bool) -> MessageInfo | None:
        """The message with this id (and id type), or None."""
        return self._info.get((can_id, extended))

    def decode(self, frame: Frame, *, raw: bool = False) -> dict[str, Any] | None:
        """The frame's signal values (`raw`: unscaled integers), or None if the DBC does not
        know the id or the data can't be decoded (too short, unknown multiplexer value)."""
        info = self._info.get((frame.can_id, frame.extended))
        if info is None or len(frame.data) < info.length:
            return None
        return decode_message(info, frame.data, raw=raw)


def _raw_bits(signal: SignalInfo, little: int, big: int, nbits: int) -> int:
    mask = (1 << signal.length) - 1
    if signal.little_endian:
        return (little >> signal.start) & mask
    return (big >> (nbits - signal.network_start - signal.length)) & mask


def _value(signal: SignalInfo, bits: int, raw: bool) -> Number:
    value: Number
    if signal.is_float:
        fmt = ">f" if signal.length == 32 else ">d"
        value = struct.unpack(fmt, bits.to_bytes(signal.length // 8, "big"))[0]
    elif signal.is_signed and bits >> (signal.length - 1):
        value = bits - (1 << signal.length)
    else:
        value = bits
    if raw:
        return value
    scale, offset = signal.scale, signal.offset
    # cantools' conversion classes: identity, integer-linear, linear; with choices always linear.
    if signal.choice_values:
        return value * scale + offset
    if scale == 1 and offset == 0:
        return value
    if _integral(scale) and _integral(offset) and not signal.is_float:
        return value * int(scale) + int(offset)
    return value * scale + offset


def _integral(x: Number) -> bool:
    return isinstance(x, int) or x.is_integer()


def decode_message(info: MessageInfo, data: bytes, *, raw: bool = False) -> dict[str, Any] | None:
    """The signal values of `data` for `info`, or None (too short, unknown multiplexer value).
    Extra bytes are ignored. Pure."""
    if len(data) < info.length:
        return None
    payload = data[: info.length]
    little = int.from_bytes(payload, "little")
    big = int.from_bytes(payload, "big")
    nbits = 8 * info.length
    out: dict[str, Any] = {}
    if not info.multiplexed:
        for s in info.signals:
            out[s.name] = _value(s, _raw_bits(s, little, big, nbits), raw)
        return out
    return out if _decode_node(info, None, None, little, big, nbits, raw, out) else None


def _decode_node(
    info: MessageInfo,
    parent: str | None,
    mux_value: int | None,
    little: int,
    big: int,
    nbits: int,
    raw: bool,
    out: dict[str, Any],
) -> bool:
    # cantools' codec tree: the signals of this node, then each switch's chosen child node.
    node = [
        s
        for s in info.signals
        if s.multiplexer == parent and (mux_value is None or s.in_mux(mux_value))
    ]
    for s in node:
        out[s.name] = _value(s, _raw_bits(s, little, big, nbits), raw)
    for s in node:
        if not s.is_multiplexer:
            continue
        children = [c for c in info.signals if c.multiplexer == s.name]
        known = [c for c in children if c.multiplexer_ids is not None]
        if not known and not s.choice_values:
            continue
        value = out[s.name]
        if isinstance(value, float) and not math.isfinite(value):
            return False
        chosen = int(value)
        if not (any(c.in_mux(chosen) for c in known) or chosen in s.choice_values):
            return False  # cantools: "expected multiplexer id ..., but got ..."
        if not _decode_node(info, s.name, chosen, little, big, nbits, raw, out):
            return False
    return True


# ------------------------------------------------------------------ parsing
class _Parser:
    def __init__(self, text: str, limits: Limits) -> None:
        self.text = text
        self.limits = limits
        self.messages: list[_RawMessage] = []
        self.current: _RawMessage | None = None
        self.signal_count = 0
        self.cycle_defined = False
        self.cycle_default: float | None = None
        self.cycles: dict[int, float] = {}
        self.float_types: dict[tuple[int, str], int] = {}
        self.choices: dict[tuple[int, str], tuple[tuple[int, str], ...]] = {}
        self.mux_values: dict[tuple[int, str], tuple[str, tuple[tuple[int, int], ...]]] = {}
        self._line_pos = 0
        self._line_no = 0

    def line_of(self, pos: int) -> int:
        # Positions only grow while parsing: count newlines incrementally (counting from the
        # start every time would be quadratic in the number of messages).
        if pos >= self._line_pos:
            self._line_no += self.text.count("\n", self._line_pos, pos)
            self._line_pos = pos
            return self._line_no + 1
        return self.text.count("\n", 0, pos) + 1

    def fail(self, pos: int, what: str, hint: str = _HINT) -> DbcError:
        return DbcError(f"DBC line {self.line_of(pos)}: {what}.", hint=hint)

    def parse(self) -> None:
        text = self.text
        size = len(text)
        pos = 0
        keyword = _KEYWORD.match
        while True:
            m = keyword(text, pos)
            if m is None:
                rest = text[pos : pos + 1]
                if not text[pos:].strip():
                    return
                raise self.fail(pos, f"unexpected character {rest!r}")
            word, start = m.group(1), m.start(1)
            if word in _LINE_KEYWORDS:
                end = text.find("\n", start)
                end = size if end < 0 else end
                self.check_length(start, end)
                self.line(word, text[start:end].rstrip("\r"), start)
                pos = end
                if word == "NS_":
                    while (item := _NS_ITEM.match(text, pos)) is not None:
                        pos = item.end()
            elif word in _STATEMENT_KEYWORDS:
                # Match inside a window of the allowed length: the regex engine's memory grows
                # with the statement, so a 6 MB comment must not reach it whole.
                window = start + self.limits.max_dbc_line_bytes
                s = _STATEMENT.match(text, start, window)
                if s is None:
                    if window < size:
                        self.check_length(start, window + 1)
                    raise self.fail(start, f"the {word} statement has no closing ';'")
                self.statement(word, s.group(0), start)
                pos = s.end()
            else:
                raise self.fail(start, f"{word[:40]!r} is not a DBC keyword")

    def check_length(self, start: int, end: int) -> None:
        if end - start > self.limits.max_dbc_line_bytes:
            raise self.fail(
                start, f"the statement is longer than {self.limits.max_dbc_line_bytes} characters"
            )

    def line(self, word: str, line: str, pos: int) -> None:
        if word == "BO_":
            m = _BO.match(line)
            if m is None:
                raise self.fail(pos, "the BO_ line is not 'BO_ <id> <name>: <length> <sender>'")
            if len(self.messages) >= self.limits.max_dbc_messages:
                raise self.fail(
                    pos,
                    f"the DBC has more than {self.limits.max_dbc_messages} messages",
                    "Split the DBC, or raise Limits.max_dbc_messages.",
                )
            raw_id, length = int(m.group(1)), int(m.group(3))
            sender = m.group(4)
            if sender is not None and (sender == NO_NODE or not _WORD_RE.fullmatch(sender)):
                sender = None
            self.current = _RawMessage(raw_id, m.group(2), length, self.line_of(pos), sender)
            self.messages.append(self.current)
        elif word == "SG_":
            if self.current is None:
                raise self.fail(pos, "an SG_ signal comes before any BO_ message")
            self.signal(line, pos, self.current)
        # VERSION, NS_, BS_, BU_: nothing the analysis needs

    def signal(self, line: str, pos: int, msg: _RawMessage) -> None:
        m = _SG.match(line)
        if m is None:
            raise self.fail(
                pos,
                "the SG_ line is not 'SG_ <name> : <start>|<length>@<order><sign> "
                '(<scale>,<offset>) [<min>|<max>] "<unit>" <receivers>\'',
            )
        self.signal_count += 1
        if self.signal_count > self.limits.max_dbc_signals:
            raise self.fail(
                pos,
                f"the DBC has more than {self.limits.max_dbc_signals} signals",
                "Split the DBC, or raise Limits.max_dbc_signals.",
            )
        name, marker = m.group(1), m.group(2)
        start, length = int(m.group(3)), int(m.group(4))
        numbers = [_num(m.group(i)) for i in (7, 8, 9, 10)]
        if not all(math.isfinite(x) for x in numbers):
            raise self.fail(pos, f"the signal {name} has a number that is not finite")
        if length < 1:
            raise self.fail(pos, f"the signal {name} has a length of 0 bits")
        if length > 512 or start >= 512:
            raise self.fail(pos, f"the signal {name} is outside the 512 bits of a CAN FD frame")
        scale, offset, minimum, maximum = numbers
        both_zero = m.group(9) == m.group(10) == "0"
        info = SignalInfo(
            name=name,
            length=length,
            is_signed=m.group(6) == "-",
            start=start,
            little_endian=m.group(5) == "1",
            scale=scale,
            offset=offset,
            minimum=None if both_zero else minimum,
            maximum=None if both_zero else maximum,
            unit=m.group(11)[1:-1],
        )
        msg.signals.append((info, marker))

    def statement(self, word: str, stmt: str, pos: int) -> None:
        if word == "BA_DEF_":
            if (m := _BA_DEF.match(stmt)) and m.group(1) == "GenMsgCycleTime":
                self.cycle_defined = True
        elif word == "BA_DEF_DEF_":
            if (m := _BA_DEF_DEF.match(stmt)) and m.group(1) == "GenMsgCycleTime":
                self.cycle_default = float(m.group(2))
        elif word == "BA_":
            if (m := _BA_BO.match(stmt)) and m.group(1) == "GenMsgCycleTime":
                self.cycles[int(m.group(2))] = float(m.group(3))
        elif word == "SIG_VALTYPE_":
            if (m := _SIG_VALTYPE.match(stmt)) is not None:
                self.float_types[(int(m.group(1)), m.group(2))] = int(m.group(3))
        elif word == "VAL_":
            if (m := _VAL.match(stmt)) is not None:
                labels: dict[int, str] = {}
                for number, label in _VAL_ITEM.findall(m.group(3)):
                    value = _num(number)
                    if math.isfinite(value):
                        labels[int(value)] = _UNESCAPE.sub(r"\1", label)[:MAX_LABEL_CHARS]
                self.choices[(int(m.group(1)), m.group(2))] = tuple(sorted(labels.items()))
        elif word == "SG_MUL_VAL_" and (m := _MUL_VAL.match(stmt)) is not None:
            ranges = tuple((int(a), int(b)) for a, b in _RANGE.findall(m.group(4)))
            self.mux_values[(int(m.group(1)), m.group(2))] = (m.group(3), ranges)

    def build(self) -> Dbc:
        out: list[MessageInfo] = []
        skipped: list[str] = []
        for msg in self.messages:
            if msg.name == INDEPENDENT:
                continue
            if msg.length > MAX_DLC_BYTES:
                skipped.append(msg.name)
                continue
            out.append(self.message(msg))
        if not out and not skipped:
            raise DbcError(
                "The DBC defines no messages.",
                hint="Check that the file is a DBC with BO_ message definitions.",
            )
        return Dbc(out, skipped)

    def message(self, msg: _RawMessage) -> MessageInfo:
        frame_id = msg.raw_id & 0x7FFFFFFF
        extended = bool(msg.raw_id & 0x80000000)
        if frame_id > (0x1FFFFFFF if extended else 0x7FF):
            raise DbcError(
                f"DBC line {msg.line}: the message {msg.name} has the id 0x{frame_id:X}, out of "
                f"range for {'an extended' if extended else 'a standard'} id.",
                hint=_HINT,
            )
        switches = [s.name for s, marker in msg.signals if marker and marker.endswith("M")]
        switch = switches[0] if len(switches) == 1 else None
        signals: list[SignalInfo] = []
        for s, marker in msg.signals:
            signals.append(self.complete(msg, s, marker, switch))
        signals.sort(key=lambda s: s.network_start)
        return MessageInfo(
            name=msg.name,
            frame_id=frame_id,
            extended=extended,
            length=msg.length,
            cycle_time_ms=self.cycle(msg.raw_id),
            signals=tuple(signals),
            multiplexed=any(s.is_multiplexer or s.multiplexer is not None for s in signals),
            sender=msg.sender,
        )

    def complete(
        self, msg: _RawMessage, s: SignalInfo, marker: str | None, switch: str | None
    ) -> SignalInfo:
        key = (msg.raw_id, s.name)
        where = f"DBC line {msg.line}: the signal {s.name} of {msg.name}"
        max_bits = 64 if msg.length <= 8 else 512
        if s.length > max_bits:
            raise DbcError(
                f"{where} has {s.length} bits, more than the {max_bits} a message of "
                f"{msg.length} bytes can hold.",
                hint=_HINT,
            )
        if s.network_start + s.length > 8 * msg.length:
            raise DbcError(f"{where} does not fit in its {msg.length} bytes.", hint=_HINT)
        value_type = self.float_types.get(key, 0)
        is_float = value_type in (1, 2)
        if is_float and s.length != (32 if value_type == 1 else 64):
            raise DbcError(f"{where} is a float of {s.length} bits, not 32 or 64.", hint=_HINT)
        # Multiplexing as cantools resolves it: one switch per message, else SG_MUL_VAL_.
        mux: str | None = None
        ids: list[tuple[int, int]] = []
        extra = self.mux_values.get(key)
        if switch is not None:
            if marker is not None and s.name != switch:
                mux = switch
                if not marker.endswith("M"):
                    value = int(marker[1:])
                    ids.append((value, value))
            if extra is not None and extra[0] == switch:
                ids.extend(extra[1])
        elif extra is not None:
            mux = extra[0]
            ids.extend(extra[1])
        return SignalInfo(
            name=s.name,
            length=s.length,
            is_signed=s.is_signed,
            start=s.start,
            little_endian=s.little_endian,
            scale=s.scale,
            offset=s.offset,
            minimum=s.minimum,
            maximum=s.maximum,
            unit=s.unit,
            is_float=is_float,
            is_multiplexer=bool(marker and marker.endswith("M")),
            multiplexer=mux,
            multiplexer_ids=tuple(ids) if ids else None,
            choice_values=frozenset(v for v, _ in self.choices.get(key, ())),
            choice_labels=self.choices.get(key, ()),
        )

    def cycle(self, raw_id: int) -> float | None:
        if not self.cycle_defined:
            return None
        value = self.cycles.get(raw_id, self.cycle_default)
        if value is None or not math.isfinite(value) or value < MIN_CYCLE_MS:
            return None
        return value if value <= MAX_CYCLE_MS else None


def load_dbc(text: str | bytes | bytearray | memoryview, *, limits: Limits | None = None) -> Dbc:
    """Parse DBC text (bytes are read as UTF-8, invalid bytes replaced). Raises DbcError with
    the line number for a syntax error or an exceeded limit. Pure."""
    lim = limits or DEFAULT_LIMITS
    cap = lim.max_dbc_bytes
    too_large = DbcError(
        f"The DBC is larger than the {cap} byte limit.",
        hint="Pass a smaller DBC, or raise Limits.max_dbc_bytes.",
    )
    if isinstance(text, str):
        if len(text) > cap or len(text.encode("utf-8", errors="replace")) > cap:
            raise too_large
        source = text
    else:
        raw = bytes(text)
        if len(raw) > cap:
            raise too_large
        source = raw.decode("utf-8", errors="replace")
    source = source.lstrip("\ufeff")  # a UTF-8 byte order mark
    parser = _Parser(source, lim)
    parser.parse()
    return parser.build()


def decode_frames(frames: Iterable[Mapping[str, Any]], dbc: Dbc) -> list[dict[str, Any]]:
    """`can_read` frames with `decoded {message, signals}` added where the DBC knows them.
    Frames it can't read or decode are returned unchanged. Pure."""
    out: list[dict[str, Any]] = []
    for item in frames:
        try:
            frame = Frame(
                ts=float(item.get("ts", 0.0)),
                can_id=int(item["id"]),
                data=bytes.fromhex(str(item.get("data_hex", "")).replace(" ", "")),
                extended=bool(item.get("extended", False)),
            )
        except (KeyError, ValueError, TypeError):
            out.append(dict(item))
            continue
        info = dbc.message(frame.can_id, frame.extended)
        signals = dbc.decode(frame)
        if info is None or signals is None:
            out.append(dict(item))
        else:
            out.append({**item, "decoded": {"message": info.name, "signals": signals}})
    return out
