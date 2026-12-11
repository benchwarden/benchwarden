"""RT-DIFF-1: aligning the passing run A and the failing run B (RELEASE_DIFF_SPEC §1)."""

from __future__ import annotations

import operator
import re
from collections.abc import Callable
from dataclasses import dataclass

from benchwarden.analysis.errors import AnalysisError
from benchwarden.engine.model import Json, id_text
from benchwarden.engine.timeline import Timeline


class DiffInputError(AnalysisError):
    """An option or input of the diff is wrong (exit 2)."""


_ID = re.compile(r"id:(?:0[xX])?([0-9A-Fa-f]{1,8})([xX]?)")
_SIGNAL = re.compile(r"signal:([A-Za-z_][\w]*)\.([A-Za-z_][\w]*)\s*(==|=|!=|>=|<=|>|<)\s*(\S.*)")
_OPS: dict[str, Callable[[float, float], bool]] = {
    "=": operator.eq,
    "==": operator.eq,
    "!=": operator.ne,
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
}
ANCHOR_HINT = "Use id:0x123 (id:0x18FF0017x for extended) or signal:Message.Signal>=10 (or =Label)."


@dataclass(frozen=True, slots=True)
class Anchor:
    spec: str
    can_id: int | None = None
    extended: bool = False
    message: str | None = None
    signal: str | None = None
    op: str = "="
    value: str = ""


def parse_anchor(spec: str) -> Anchor:
    """An anchor from its CLI text. Raises DiffInputError."""
    text = spec.strip()
    if m := _ID.fullmatch(text):
        return Anchor(text, can_id=int(m.group(1), 16), extended=bool(m.group(2)))
    if m := _SIGNAL.fullmatch(text):
        return Anchor(
            text, message=m.group(1), signal=m.group(2), op=m.group(3), value=m.group(4).strip()
        )
    raise DiffInputError(f"The anchor {spec[:60]!r} can't be read.", hint=ANCHOR_HINT)


def _id_origin(tl: Timeline, anchor: Anchor) -> int | None:
    firsts = [
        rows.ns[0]
        for k, rows in tl.keys.items()
        if (k[1], k[2]) == (anchor.can_id, anchor.extended) and rows.ns
    ]
    return min(firsts) if firsts else None


def _signal_origin(tl: Timeline, anchor: Anchor) -> int | None:
    message, name = anchor.message or "", anchor.signal or ""
    found = tl.dbcs.signal(message, name)
    if found is None:
        raise DiffInputError(
            f"The anchor's signal {message}.{name} is not in the DBCs.",
            hint="Check the message and signal names (they are case-sensitive).",
        )
    info, signal = found
    labels = {text: number for number, text in signal.choice_labels}
    use_raw = anchor.value in labels
    if use_raw:
        target = float(labels[anchor.value])
    else:
        try:
            target = float(anchor.value)
        except ValueError:
            raise DiffInputError(
                f"The anchor value {anchor.value!r} is neither a number nor a label of "
                f"{anchor.message}.{anchor.signal}.",
                hint=ANCHOR_HINT,
            ) from None
    test = _OPS[anchor.op]
    best: int | None = None
    for key in tl.keys_of(info):
        series = tl.signal(key, signal)
        if series is None:
            continue
        values = series.raw if use_raw else series.values
        before = False
        for t, v in zip(series.ts_ns, values, strict=True):
            now = test(float(v), target)
            if now and not before:
                if best is None or t < best:
                    best = t
                break
            before = now
    return best


def origin(tl: Timeline, anchor: Anchor | None, run: str) -> int:
    """The origin t0 of a run (ns on its own axis). Raises DiffInputError when the anchor is
    not in the run, or the run has no frames."""
    if tl.meta.first_ts_ns is None:
        raise DiffInputError(
            f"The {run} trace {tl.meta.file} has no frames.", hint="Check the file."
        )
    if anchor is None:
        return tl.meta.first_ts_ns
    t = _id_origin(tl, anchor) if anchor.can_id is not None else _signal_origin(tl, anchor)
    if t is None:
        what = id_text(anchor.can_id, anchor.extended) if anchor.can_id is not None else anchor.spec
        raise DiffInputError(
            f"The anchor {what} is not found in the {run} trace {tl.meta.file}.",
            hint="Pick an id or a signal edge that both runs have.",
        )
    return t


@dataclass(frozen=True, slots=True)
class Alignment:
    mode: str  # "first_frame" or "anchor"
    anchor: str | None
    pass_t0_ns: int
    fail_t0_ns: int

    @property
    def offset_ns(self) -> int:
        return self.fail_t0_ns - self.pass_t0_ns

    def to_dict(self) -> dict[str, Json]:
        return {
            "mode": self.mode,
            "anchor": self.anchor,
            "pass_t0_ns": self.pass_t0_ns,
            "fail_t0_ns": self.fail_t0_ns,
            "offset_ns": self.offset_ns,
        }


def align(a: Timeline, b: Timeline, anchor: Anchor | None) -> Alignment:
    return Alignment(
        "anchor" if anchor else "first_frame",
        anchor.spec if anchor else None,
        origin(a, anchor, "passing"),
        origin(b, anchor, "failing"),
    )
