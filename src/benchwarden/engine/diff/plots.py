"""Signal plots around the first divergence for the report (RELEASE_DIFF_SPEC §8): up to 4
signals, both runs on the aligned axis, ±10 s, at most 600 points per run."""

from __future__ import annotations

from dataclasses import dataclass

from benchwarden.analysis.dbc import MessageInfo, SignalInfo
from benchwarden.analysis.signals import downsample
from benchwarden.engine.checks.config import is_checksum, is_counter
from benchwarden.engine.diff.align import Alignment
from benchwarden.engine.model import Finding, Key
from benchwarden.engine.timeline import Timeline

WINDOW_NS = 10_000_000_000
MAX_PLOTS = 4
MAX_POINTS = 600


@dataclass(frozen=True, slots=True)
class Plot:
    title: str
    unit: str
    marker_ns: int
    window_ns: tuple[int, int]
    pass_points: list[tuple[float, float]]
    fail_points: list[tuple[float, float]]


def _points(
    tl: Timeline, key: Key, signal: SignalInfo, t0: int, lo: int, hi: int
) -> list[tuple[float, float]]:
    series = tl.signal(key, signal)
    if series is None:
        return []
    ts, vs = [], []
    for t, v in zip(series.ts_ns, series.values, strict=True):
        at = t - t0
        if lo <= at <= hi:
            ts.append(float(at))
            vs.append(float(v))
    return downsample(ts, vs, MAX_POINTS)


def _candidates(info: MessageInfo, first: str | None) -> list[SignalInfo]:
    plain = [
        s
        for s in info.signals
        if not is_counter(s.name) and not is_checksum(s.name) and s.multiplexer is None
    ]
    ranked = sorted(
        plain, key=lambda s: (s.name != first, not s.unit, s.minimum is None, info.signals.index(s))
    )
    return ranked


def plots(
    a: Timeline, b: Timeline, al: Alignment, div: Finding | None, top: list[Finding]
) -> list[Plot]:
    """The divergence's signal (or the best signals of its message: a unit first, then a DBC
    range), then the signals of the other top findings, at most 4."""
    if div is None or div.t_start_ns is None:
        return []
    t = div.t_start_ns
    lo, hi = t - WINDOW_NS, t + WINDOW_NS
    wanted: list[tuple[Key, MessageInfo, SignalInfo]] = []
    for f in [div, *top]:
        if f.subject.id is None:
            continue
        key: Key = (f.subject.channel, f.subject.id, f.subject.extended)
        info = b.infos.get(key) or a.infos.get(key)
        if info is None:
            continue
        cands = _candidates(info, f.subject.signal)
        if f.subject.signal is not None:
            cands = [s for s in cands if s.name == f.subject.signal]
        elif f is not div:
            cands = []  # only the divergence's message gets its best signals
        wanted.extend((key, info, s) for s in cands)
    out: list[Plot] = []
    seen: set[tuple[Key, str]] = set()
    for key, info, signal in wanted:
        if len(out) >= MAX_PLOTS:
            break
        if (key, signal.name) in seen:
            continue
        seen.add((key, signal.name))
        pa = _points(a, key, signal, al.pass_t0_ns, lo, hi)
        pb = _points(b, key, signal, al.fail_t0_ns, lo, hi)
        if not pa and not pb:
            continue
        own = div.subject.signal == signal.name and div.subject.id == key[1]
        if not own and len({v for _, v in pa + pb}) == 1:
            continue  # the same constant in both runs: nothing to see
        stamps = [x for x, _ in pa + pb] + [float(t)]
        window = (int(min(stamps)), int(max(stamps)))  # the data's extent, at most ±10 s
        out.append(Plot(f"{info.name}.{signal.name}", signal.unit, t, window, pa, pb))
    return out
