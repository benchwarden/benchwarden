"""The diff report: one self-contained HTML file, English or German (RELEASE_DIFF_SPEC §8).

Inline CSS (the design tokens and components of `benchwarden/design`, plus a few rules on those
tokens), inline SVG plots, no script and no external request; fonts fall back to the system
stacks. Every value from a trace or DBC is escaped. Severity is shown as a glyph and a word.
"""

# The string tables and HTML fragments read best one per line.
# ruff: noqa: E501

from __future__ import annotations

import html
import itertools
from collections.abc import Sequence
from pathlib import Path

from benchwarden import __version__
from benchwarden.disclaimer import DISCLAIMER as PRODUCT_DISCLAIMER
from benchwarden.engine.diff.model import DiffResult
from benchwarden.engine.diff.plots import Plot
from benchwarden.engine.model import Finding, Json

DESIGN = Path(__file__).resolve().parents[2] / "design"
LANGS = ("en", "de")
DISCLAIMER = {
    "en": PRODUCT_DISCLAIMER,
    "de": "BenchWarden ist ein Werkzeug zur Testanalyse. Es ist keine Sicherheitsfunktion und nicht zertifiziert.",
}
T: dict[str, dict[str, str]] = {
    "en": {
        "title": "Release diff",
        "verdict_differences_found": "Differences found",
        "verdict_no_relevant_difference": "No relevant difference",
        "summary": "Summary",
        "first": "First divergence",
        "none_first": "No first divergence: no relevant difference with a time.",
        "at": "at",
        "likely": "Likely cause",
        "undetermined": "Undetermined",
        "evidence": "Evidence",
        "follows": "Follows within 1 s",
        "story": "What happened before",
        "findings": "Findings",
        "top": "Top {n} of {total}",
        "more": "All other differences ({n})",
        "t": "Time",
        "severity": "Severity",
        "subject": "Subject",
        "what": "What changed",
        "signals": "Signals around the divergence",
        "no_plots": "No decodable signal around the divergence.",
        "pass": "pass",
        "fail": "fail",
        "both": "both",
        "inputs": "Inputs",
        "file": "File",
        "format": "Format",
        "frames": "Frames",
        "channels": "Channels",
        "dbc": "DBC",
        "messages": "messages",
        "alignment": "Alignment",
        "first_frame": "first frame of each run",
        "anchor": "anchor",
        "offset": "offset (fail - pass)",
        "options": "Options",
        "tool": "Tool",
        "generated": "Generated with BenchWarden",
        "counts": "{e} errors, {w} warnings, {i} info",
        "error": "Error",
        "warning": "Warning",
        "info": "Info",
        "run_pass": "Passing run",
        "run_fail": "Failing run",
        "aligned": "Times are aligned: seconds from each run's origin.",
        "evidence_dir": "Trace slices (±10 s) are in",
        "undet_no_divergence": "No relevant difference with a time was found.",
        "undet_alignment": "The failing run's messages start {shift} later than the passing run's after aligning on the first frame, so the alignment itself is in doubt. Rerun with --anchor on an id or a signal edge both runs share.",
        "undet_ambiguous": "Two different changes start within 50 ms of each other ({names}); the trace can't tell which came first causally.",
        "node_silent": "The other messages of {sender} stopped too, so the whole node {sender} likely went silent.",
        "node_alive": "The other messages of {sender} kept coming, so only this message stopped.",
        "divergence": "divergence",
    },
    "de": {
        "title": "Release-Vergleich",
        "verdict_differences_found": "Unterschiede gefunden",
        "verdict_no_relevant_difference": "Kein relevanter Unterschied",
        "summary": "Zusammenfassung",
        "first": "Erste Abweichung",
        "none_first": "Keine erste Abweichung: kein relevanter Unterschied mit Zeitpunkt.",
        "at": "bei",
        "likely": "Wahrscheinliche Ursache",
        "undetermined": "Nicht bestimmbar",
        "evidence": "Belege",
        "follows": "Folgt innerhalb von 1 s",
        "story": "Was vorher geschah",
        "findings": "Befunde",
        "top": "Die wichtigsten {n} von {total}",
        "more": "Alle weiteren Unterschiede ({n})",
        "t": "Zeit",
        "severity": "Schwere",
        "subject": "Betrifft",
        "what": "Was sich geändert hat",
        "signals": "Signale um die Abweichung",
        "no_plots": "Kein dekodierbares Signal um die Abweichung.",
        "pass": "bestanden",
        "fail": "fehlgeschlagen",
        "both": "beide",
        "inputs": "Eingaben",
        "file": "Datei",
        "format": "Format",
        "frames": "Frames",
        "channels": "Kanäle",
        "dbc": "DBC",
        "messages": "Botschaften",
        "alignment": "Ausrichtung",
        "first_frame": "erster Frame jedes Laufs",
        "anchor": "Anker",
        "offset": "Versatz (fehlgeschlagen - bestanden)",
        "options": "Optionen",
        "tool": "Werkzeug",
        "generated": "Erstellt mit BenchWarden",
        "counts": "{e} Fehler, {w} Warnungen, {i} Hinweise",
        "error": "Fehler",
        "warning": "Warnung",
        "info": "Hinweis",
        "run_pass": "Bestandener Lauf",
        "run_fail": "Fehlgeschlagener Lauf",
        "aligned": "Zeiten sind ausgerichtet: Sekunden ab dem Ursprung jedes Laufs.",
        "evidence_dir": "Trace-Ausschnitte (±10 s) liegen in",
        "undet_no_divergence": "Es wurde kein relevanter Unterschied mit Zeitpunkt gefunden.",
        "undet_alignment": "Nach der Ausrichtung auf den ersten Frame beginnen die Botschaften des fehlgeschlagenen Laufs {shift} später als die des bestandenen; die Ausrichtung selbst ist fraglich. Starten Sie den Vergleich erneut mit --anchor auf eine ID oder Signalflanke, die beide Läufe haben.",
        "undet_ambiguous": "Zwei verschiedene Änderungen beginnen innerhalb von 50 ms ({names}); der Trace zeigt nicht, welche zuerst kam.",
        "node_silent": "Auch die anderen Botschaften von {sender} blieben aus; wahrscheinlich ist der ganze Knoten {sender} verstummt.",
        "node_alive": "Die anderen Botschaften von {sender} kamen weiter; nur diese Botschaft blieb aus.",
        "divergence": "Abweichung",
    },
}
CSS = """
body{margin:0;background:var(--bw-surface-0);color:var(--bw-text-1);font:var(--bw-text-body)}
main{max-width:var(--bw-report-max);margin:0 auto;padding:var(--bw-space-8) var(--bw-space-4)}
h1{font:var(--bw-text-h1);margin:0 0 var(--bw-space-2)}
h2{font:var(--bw-text-h2);margin:var(--bw-space-10) 0 var(--bw-space-4)}
h3{font:var(--bw-text-h3);margin:var(--bw-space-6) 0 var(--bw-space-2)}
.rd-meta{color:var(--bw-text-2);font:var(--bw-text-body-sm)}
.rd-card{border:var(--bw-border-width) solid var(--bw-border-subtle);border-radius:var(--bw-radius-3);padding:var(--bw-space-6);margin:var(--bw-space-4) 0;background:var(--bw-surface-1)}
.rd-cause{border-left:3px solid var(--bw-accent-edge)}
.rd-mono{font:var(--bw-text-mono);overflow-wrap:anywhere}
.bw-table td.rd-time{white-space:nowrap}
.rd-story{list-style:none;margin:0;padding:0}
.rd-story li{display:grid;grid-template-columns:7em 8em 1fr;gap:var(--bw-space-3);padding:var(--bw-space-2) 0;border-top:var(--bw-border-width) solid var(--bw-border-subtle)}
.rd-story li.rd-div{font-weight:600}
.rd-plot{margin:var(--bw-space-4) 0}
.rd-plot svg{width:100%;height:auto;display:block}
.rd-legend{display:flex;gap:var(--bw-space-4);font:var(--bw-text-body-sm);color:var(--bw-text-2)}
.rd-pass{stroke:var(--bw-text-3);stroke-dasharray:4 3}
.rd-fail{stroke:var(--bw-accent-text)}
.rd-mark{stroke:var(--bw-deny)}
.rd-axis{stroke:var(--bw-border-strong)}
.rd-tick{fill:var(--bw-text-2);font:var(--bw-text-mono-sm);font-size:10px}
footer{margin-top:var(--bw-space-12);padding-top:var(--bw-space-4);border-top:var(--bw-border-width) solid var(--bw-border-subtle);color:var(--bw-text-2);font:var(--bw-text-body-sm)}
details summary{cursor:pointer;margin:var(--bw-space-4) 0}
@media (max-width:600px){.rd-story li{grid-template-columns:1fr}}
"""
_GLYPHS = {
    "error": '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3 3l6 6M9 3l-6 6" stroke="currentColor" stroke-width="1.6"/></svg>',
    "warning": '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M6 1.5l5 9H1z" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M6 5v2.6M6 8.8v.4" stroke="currentColor" stroke-width="1.3"/></svg>',
    "info": '<svg viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="4.5" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M6 5.4v3M6 3.6v.4" stroke="currentColor" stroke-width="1.3"/></svg>',
}
_BADGE_CLASS = {"error": "bw-badge--deny", "warning": "bw-badge--warn", "info": "bw-badge--unknown"}


def e(value: object) -> str:
    return html.escape(str(value), quote=True)


def seconds(ns: int | None, lang: str) -> str:
    if ns is None:
        return "-"
    text = f"{ns / 1e9:.3f} s"
    return text.replace(".", ",") if lang == "de" else text


def badge(severity: str, lang: str) -> str:
    return f'<span class="bw-badge bw-badge--sm {_BADGE_CLASS[severity]}">{_GLYPHS[severity]}{e(T[lang][severity])}</span>'


def _ms(ns: Json, lang: str) -> str:
    text = f"{float(ns) / 1e6:.1f} ms"
    return text.replace(".", ",") if lang == "de" else text


def describe(f: Finding, lang: str) -> str:
    """One sentence for a difference, in the report's language (English: the finding's own)."""
    if lang == "en":
        return f.message
    ev, name, t = f.evidence, f.subject.name(), seconds(f.t_start_ns, lang)
    kind = f.rule.removeprefix("diff.")
    if kind == "id_only_in_pass":
        return f"{name} ist im bestandenen Lauf ({ev.get('frames_pass')} Frames) und fehlt im fehlgeschlagenen Lauf."
    if kind == "id_only_in_fail":
        return f"{name} erscheint nur im fehlgeschlagenen Lauf ({ev.get('frames_fail')} Frames ab {t})."
    if kind == "message_dropout":
        return f"{name} bleibt im fehlgeschlagenen Lauf ab {t} für {_ms(ev.get('gap_ns', 0), lang)} aus; der bestandene Lauf sendet es alle {_ms(ev.get('period_pass_ns', 0), lang)}."
    if kind == "cycle_time_changed":
        return f"{name} kommt im fehlgeschlagenen Lauf alle {_ms(ev.get('period_fail_ns', 0), lang)} statt alle {_ms(ev.get('period_pass_ns', 0), lang)} (ab {t})."
    if kind == "dlc_changed":
        return f"{name} hat im fehlgeschlagenen Lauf die Datenlängen {ev.get('dlc_fail')}, im bestandenen {ev.get('dlc_pass')}."
    if kind == "error_frames_new":
        return f"{name} hat im fehlgeschlagenen Lauf {ev.get('error_frames_fail')} Error Frames ab {t}, im bestandenen {ev.get('error_frames_pass')}."
    if kind == "signal_out_of_range_new":
        return f"{name} verlässt im fehlgeschlagenen Lauf ab {t} seinen DBC-Bereich ({ev.get('frames')} Frames, extremster Wert {ev.get('worst')}); im bestandenen Lauf blieb es innerhalb."
    if kind == "signal_deviation":
        unit = f" {ev.get('unit')}" if ev.get("unit") else ""
        va = ev.get("label_pass") or f"{ev.get('value_pass')}{unit}"
        vb = ev.get("label_fail") or f"{ev.get('value_fail')}{unit}"
        return f"{name} weicht ab {t} vom bestandenen Lauf ab: {vb} statt {va}."
    if kind == "signal_states_changed":
        return f"{name}: Zustände nur im bestandenen Lauf: {', '.join(ev.get('states_only_pass') or []) or '-'}; nur im fehlgeschlagenen: {', '.join(ev.get('states_only_fail') or []) or '-'}."
    if kind == "finding_new":
        return f"Neu im fehlgeschlagenen Lauf ({ev.get('rule')}): {f.message.removeprefix('New in the failing run: ')}"
    return f"{name}: {ev.get('rule')} {ev.get('count_fail')}-mal im fehlgeschlagenen Lauf, {ev.get('count_pass')}-mal im bestandenen."


def _value(fact: str, value: Json, lang: str) -> str:
    """An evidence value for people: nanoseconds as ms, booleans as words."""
    if isinstance(value, bool):
        return {"en": ("yes", "no"), "de": ("ja", "nein")}[lang][0 if value else 1]
    if fact.endswith("_ns") and isinstance(value, int):
        return _ms(value, lang)
    return str(value)


def _cause(result: DiffResult, lang: str) -> str:
    c = result.cause
    tr = T[lang]
    div = result.divergence
    if c.status != "likely" or div is None:
        if c.reason == "alignment":
            text = tr["undet_alignment"].format(shift=seconds(int(c.data.get("shift_ns", 0)), lang))
        elif c.reason == "ambiguous":
            text = tr["undet_ambiguous"].format(
                names=", ".join(str(n) for n in c.data.get("names", []))
            )
        else:
            text = tr["undet_no_divergence"]
        return f'<div class="rd-card rd-cause"><p><span class="bw-label">{e(tr["likely"])}</span></p><p><span class="bw-badge bw-badge--sm bw-badge--unknown">{_GLYPHS["info"]}{e(tr["undetermined"])}</span> {e(text)}</p></div>'
    sentence = describe(div, lang)
    sender = c.data.get("sender")
    if c.data.get("node_silent") is True:
        sentence += " " + tr["node_silent"].format(sender=sender)
    elif c.data.get("node_silent") is False:
        sentence += " " + tr["node_alive"].format(sender=sender)
    facts = "".join(
        f"<li>{e(str(item.get('fact')).removesuffix('_ns').replace('_', ' '))}"
        + (
            f': <span class="rd-mono">{e(_value(str(item.get("fact")), item.get("value"), lang))}</span>'
            if "value" in item
            else ""
        )
        + "</li>"
        for item in c.evidence[1:]
    )
    follows = "".join(
        f"<li>{seconds(int(x['t_ns']), lang)}: {e(x['fact'])}</li>" for x in c.follows
    )
    out = [
        '<div class="rd-card rd-cause">',
        f'<p><span class="bw-label">{e(tr["likely"])}</span></p>',
        f"<p><strong>{e(tr['likely'])}:</strong> {e(sentence)}</p>",
        f"<h3>{e(tr['evidence'])}</h3><ul>{facts}</ul>" if facts else "",
        f"<h3>{e(tr['follows'])}</h3><ul>{follows}</ul>" if follows else "",
        "</div>",
    ]
    return "".join(out)


def _story(result: DiffResult, lang: str) -> str:
    tr = T[lang]
    if result.divergence is None:
        return f"<p>{e(tr['none_first'])}</p>"
    items = []
    for s in result.story:
        run = tr[s.run] if s.run in ("pass", "fail", "both") else s.run
        kind = tr["divergence"] if s.kind == "divergence" else s.kind.replace("_", " ")
        label = s.details.get("label")
        extra = f" → {label}" if label else ""
        cls = ' class="rd-div"' if s.kind == "divergence" else ""
        items.append(
            f'<li{cls}><span class="rd-mono">{seconds(s.t_ns, lang)}</span><span>{e(run)} · {e(kind)}</span><span>{e(s.subject)}{e(extra)}</span></li>'
        )
    return f'<p class="rd-meta">{e(tr["aligned"])}</p><ol class="rd-story">{"".join(items)}</ol>'


def _table(findings: Sequence[Finding], lang: str) -> str:
    tr = T[lang]
    rows = "".join(
        f'<tr><td class="bw-mono rd-time">{seconds(f.t_start_ns, lang)}</td><td>{badge(f.severity, lang)}</td><td class="bw-mono">{e(f.subject.name())}</td><td>{e(describe(f, lang))}</td></tr>'
        for f in findings
    )
    return f'<div class="bw-table-wrap"><table class="bw-table"><thead><tr><th>{e(tr["t"])}</th><th>{e(tr["severity"])}</th><th>{e(tr["subject"])}</th><th>{e(tr["what"])}</th></tr></thead><tbody>{rows}</tbody></table></div>'


def _svg(plot: Plot, lang: str) -> str:
    w, h, pad_l, pad_b, pad_t = 640, 180, 56, 22, 8
    lo, hi = plot.window_ns
    values = [v for _, v in plot.pass_points + plot.fail_points]
    vmin, vmax = min(values), max(values)
    if vmax == vmin:
        vmin, vmax = vmin - 1, vmax + 1

    def x(t: float) -> float:
        return pad_l + (t - lo) / (hi - lo) * (w - pad_l - 4)

    def y(v: float) -> float:
        return pad_t + (vmax - v) / (vmax - vmin) * (h - pad_t - pad_b)

    def path(points: list[tuple[float, float]]) -> str:
        """A polyline that breaks where the frames stop (a gap of 3 typical spacings), so a
        dropout shows as a gap, not as a straight line across it."""
        steps = sorted(b[0] - a[0] for a, b in itertools.pairwise(points))
        limit = 3 * steps[len(steps) // 2] if steps else 0.0
        out: list[str] = []
        prev: float | None = None
        for t, v in points:
            move = prev is None or (limit > 0 and t - prev > limit)
            out.append(f"{'M' if move else 'L'}{x(t):.1f},{y(v):.1f}")
            prev = t
        return " ".join(out)

    mark = x(plot.marker_ns)
    parts = [
        f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{e(plot.title)}">',
        f'<line class="rd-axis" x1="{pad_l}" y1="{h - pad_b}" x2="{w - 4}" y2="{h - pad_b}"/>',
        f'<line class="rd-axis" x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{h - pad_b}"/>',
        f'<text class="rd-tick" x="{pad_l - 4}" y="{pad_t + 10}" text-anchor="end">{e(f"{vmax:g}")}</text>',
        f'<text class="rd-tick" x="{pad_l - 4}" y="{h - pad_b}" text-anchor="end">{e(f"{vmin:g}")}</text>',
        f'<text class="rd-tick" x="{pad_l}" y="{h - 4}">{seconds(lo, lang)}</text>',
        f'<text class="rd-tick" x="{w - 4}" y="{h - 4}" text-anchor="end">{seconds(hi, lang)}</text>',
        f'<line class="rd-mark" x1="{mark:.1f}" y1="{pad_t}" x2="{mark:.1f}" y2="{h - pad_b}"/>',
    ]
    if plot.pass_points:
        parts.append(
            f'<path class="rd-pass" fill="none" stroke-width="1.5" d="{path(plot.pass_points)}"/>'
        )
    if plot.fail_points:
        parts.append(
            f'<path class="rd-fail" fill="none" stroke-width="1.5" d="{path(plot.fail_points)}"/>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _plots(result: DiffResult, lang: str) -> str:
    tr = T[lang]
    if not result.plots:
        return f"<p>{e(tr['no_plots'])}</p>"
    out = []
    for p in result.plots:
        unit = f" [{p.unit}]" if p.unit else ""
        out.append(
            f'<figure class="rd-plot"><figcaption class="rd-mono">{e(p.title)}{e(unit)}</figcaption>{_svg(p, lang)}'
            f'<div class="rd-legend"><span>- - - {e(tr["run_pass"])}</span><span>—— {e(tr["run_fail"])}</span><span>| {e(tr["first"])}</span></div></figure>'
        )
    return "".join(out)


def _inputs(result: DiffResult, lang: str) -> str:
    tr = T[lang]
    rows = []
    for label, m in ((tr["run_pass"], result.pass_meta), (tr["run_fail"], result.fail_meta)):
        rows.append(
            f'<tr><td>{e(label)}</td><td class="bw-mono">{e(m.file)}</td><td>{e(m.format)}</td><td class="bw-num">{m.frames}</td><td>{e(", ".join(m.channels))}</td><td class="bw-mono">{e(m.sha256)}</td></tr>'
        )
    for d in result.dbcs:
        rows.append(
            f'<tr><td>{e(tr["dbc"])}</td><td class="bw-mono">{e(d["file"])}</td><td>DBC</td><td class="bw-num">{e(d["messages"])} {e(tr["messages"])}</td><td></td><td class="bw-mono">{e(d["sha256"])}</td></tr>'
        )
    al = result.alignment
    mode = tr["first_frame"] if al.mode == "first_frame" else f"{tr['anchor']} {al.anchor}"
    table = f'<div class="bw-table-wrap"><table class="bw-table bw-table--dense"><thead><tr><th></th><th>{e(tr["file"])}</th><th>{e(tr["format"])}</th><th>{e(tr["frames"])}</th><th>{e(tr["channels"])}</th><th>sha256</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    return (
        table
        + f'<p>{e(tr["alignment"])}: {e(mode)}; {e(tr["offset"])}: <span class="rd-mono">{seconds(al.offset_ns, lang)}</span></p>'
        + f'<p>{e(tr["options"])}: <span class="rd-mono">{e(result.options.get("checks"))}</span></p>'
        + f'<p>{e(tr["tool"])}: BenchWarden {e(__version__)}. {e(tr["evidence_dir"])} <span class="rd-mono">evidence/</span>.</p>'
    )


def _design_css() -> str:
    return "\n".join(
        (DESIGN / n).read_text(encoding="utf-8") for n in ("tokens.css", "components.css")
    )


def render_html(result: DiffResult, lang: str = "en") -> str:
    """The report as one HTML document."""
    if lang not in LANGS:
        lang = "en"
    tr = T[lang]
    counts = result.counts()
    verdict = tr[f"verdict_{result.verdict}"]
    vbadge = "bw-badge--deny" if result.verdict == "differences_found" else "bw-badge--allow"
    glyph = (
        _GLYPHS["error"]
        if result.verdict == "differences_found"
        else '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 6.5l2.5 2.5 4.5-6" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>'
    )
    div = result.divergence
    first = (
        f'<p><strong>{e(tr["first"])}</strong> {e(tr["at"])} <span class="rd-mono">{seconds(div.t_start_ns, lang)}</span>: {e(describe(div, lang))}</p>'
        if div is not None
        else f"<p>{e(tr['none_first'])}</p>"
    )
    rest = [f for f in result.differences if f not in result.top]
    more = (
        f"<details><summary>{e(tr['more'].format(n=len(rest)))}</summary>{_table(rest, lang)}</details>"
        if rest
        else ""
    )
    title = f"{tr['title']}: {result.pass_meta.file} vs {result.fail_meta.file}"
    body = [
        "<!doctype html>",
        f'<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:\">",
        f"<title>{e(title)}</title><style>{_design_css()}{CSS}</style></head><body><main>",
        f'<p class="bw-label">BenchWarden · {e(tr["title"])}</p>',
        f"<h1>{e(result.pass_meta.file)} → {e(result.fail_meta.file)}</h1>",
        f'<section aria-labelledby="s-summary"><h2 id="s-summary">{e(tr["summary"])}</h2>',
        f'<p><span class="bw-badge {vbadge}">{glyph}{e(verdict)}</span> <span class="rd-meta">{e(tr["counts"].format(e=counts["error"], w=counts["warning"], i=counts["info"]))}</span></p>',
        first,
        _cause(result, lang),
        "</section>",
        f'<section aria-labelledby="s-first"><h2 id="s-first">{e(tr["first"])}</h2><h3>{e(tr["story"])}</h3>{_story(result, lang)}</section>',
        f'<section aria-labelledby="s-findings"><h2 id="s-findings">{e(tr["findings"])}</h2>',
        f'<p class="rd-meta">{e(tr["top"].format(n=len(result.top), total=len(result.differences)))}</p>',
        _table(result.top, lang) if result.top else "",
        more,
        "</section>",
        f'<section aria-labelledby="s-signals"><h2 id="s-signals">{e(tr["signals"])}</h2>{_plots(result, lang)}</section>',
        f'<section aria-labelledby="s-inputs"><h2 id="s-inputs">{e(tr["inputs"])}</h2>{_inputs(result, lang)}</section>',
        f"<footer><p>{e(tr['generated'])} {e(__version__)}.</p><p>{e(DISCLAIMER[lang])}</p></footer>",
        "</main></body></html>",
    ]
    return "\n".join(body) + "\n"


__all__ = ["DISCLAIMER", "LANGS", "describe", "render_html"]
