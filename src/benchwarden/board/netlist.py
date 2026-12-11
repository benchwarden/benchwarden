"""KiCad netlist (`.net`, the S-expression export of Eeschema) as Markdown for the model
(ADR-0030).

The model needs the board's parts (reference, value, footprint, datasheet) and its nets (which
pin of which part sits on which net) to put datasheet limits on the right nets. A KiCad
netlist carries exactly that, in an S-expression:

    (export (version "E")
      (design (source "/path/board.kicad_sch") (date "...") (tool "Eeschema 8.0"))
      (components (comp (ref "R1") (value "10k") (footprint "R_0603") (datasheet "~")) ...)
      (nets (net (code "1") (name "+3V3")
              (node (ref "C1") (pin "1") (pintype "passive"))
              (node (ref "U2") (pin "5") (pinfunction "VOUT") (pintype "power_out"))) ...))

`to_markdown` turns it into two tables. The parser is small, bounded (no recursion deeper than
the netlist's own nesting, a size cap) and refuses anything that is not an `export` form; it is
not a general S-expression library. Nothing here touches the network or the filesystem.
"""

from __future__ import annotations

from dataclasses import dataclass, field

MAX_NETLIST_BYTES = 20_000_000
MAX_DEPTH = 64


class NetlistError(Exception):
    """The text is not a KiCad netlist this reader understands."""


# ------------------------------------------------------------------ S-expressions
Sexp = str | list["Sexp"]


def parse_sexp(text: str) -> Sexp:
    """One S-expression. Atoms and quoted strings become `str`, forms become lists."""
    if len(text) > MAX_NETLIST_BYTES:
        raise NetlistError(f"the netlist is larger than {MAX_NETLIST_BYTES // 1_000_000} MB.")
    stack: list[list[Sexp]] = []
    root: Sexp | None = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch == "(":
            if len(stack) >= MAX_DEPTH:
                raise NetlistError("the netlist nests deeper than a KiCad export does.")
            stack.append([])
            i += 1
        elif ch == ")":
            if not stack:
                raise NetlistError("unbalanced ')' in the netlist.")
            done = stack.pop()
            if stack:
                stack[-1].append(done)
            elif root is None:
                root = done
            else:
                raise NetlistError("more than one top-level form in the netlist.")
            i += 1
        elif ch == '"':
            j = i + 1
            out: list[str] = []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    j += 1
                out.append(text[j])
                j += 1
            if j >= n:
                raise NetlistError("unterminated string in the netlist.")
            _append(stack, "".join(out))
            i = j + 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in "()":
                j += 1
            _append(stack, text[i:j])
            i = j
    if stack:
        raise NetlistError("unbalanced '(' in the netlist.")
    if root is None:
        raise NetlistError("the netlist is empty.")
    return root


def _append(stack: list[list[Sexp]], atom: str) -> None:
    if not stack:
        raise NetlistError("text outside the top-level form of the netlist.")
    stack[-1].append(atom)


def _forms(node: Sexp, head: str) -> list[list[Sexp]]:
    """The child forms of `node` whose first atom is `head`."""
    if not isinstance(node, list):
        return []
    return [c for c in node if isinstance(c, list) and c and c[0] == head]


def _value(node: Sexp, head: str) -> str:
    """The first atom after `head` in the first child form `(head value ...)`, or ''."""
    for form in _forms(node, head):
        if len(form) > 1 and isinstance(form[1], str):
            return form[1]
    return ""


# ------------------------------------------------------------------ the netlist
@dataclass(frozen=True)
class Component:
    ref: str
    value: str
    footprint: str
    datasheet: str


@dataclass(frozen=True)
class Node:
    ref: str
    pin: str
    function: str


@dataclass(frozen=True)
class Net:
    name: str
    nodes: tuple[Node, ...]


@dataclass(frozen=True)
class Netlist:
    source: str
    tool: str
    components: tuple[Component, ...]
    nets: tuple[Net, ...]
    skipped: list[str] = field(default_factory=list)  # forms the reader left out, for the log


def parse_netlist(text: str) -> Netlist:
    """A KiCad netlist from its text. Raises NetlistError."""
    root = parse_sexp(text)
    if not isinstance(root, list) or not root or root[0] != "export":
        raise NetlistError("not a KiCad netlist: the top-level form is not (export ...).")
    design = next(iter(_forms(root, "design")), [])
    components = tuple(
        Component(
            ref=_value(comp, "ref"),
            value=_value(comp, "value"),
            footprint=_value(comp, "footprint"),
            datasheet=_value(comp, "datasheet"),
        )
        for section in _forms(root, "components")
        for comp in _forms(section, "comp")
        if _value(comp, "ref")
    )
    nets: list[Net] = []
    for section in _forms(root, "nets"):
        for net in _forms(section, "net"):
            nodes = tuple(
                Node(_value(node, "ref"), _value(node, "pin"), _value(node, "pinfunction"))
                for node in _forms(net, "node")
                if _value(node, "ref")
            )
            nets.append(Net(_value(net, "name") or f"net {_value(net, 'code')}", nodes))
    if not components and not nets:
        raise NetlistError("the netlist has no components and no nets.")
    return Netlist(
        source=_value(design, "source"),
        tool=_value(design, "tool"),
        components=components,
        nets=tuple(nets),
    )


def _cell(text: str) -> str:
    """A table cell; KiCad's "~" (no value) and an empty string show as "-"."""
    text = text.replace("|", "\\|").replace("\n", " ").strip()
    return "-" if text in ("", "~") else text


def to_markdown(netlist: Netlist, name: str) -> str:
    """The netlist as two Markdown tables: parts, then nets with their nodes."""
    lines = [f"# Netlist {name}"]
    meta = [f"source: {netlist.source}" if netlist.source else "", netlist.tool]
    if any(meta):
        lines.append(" · ".join(m for m in meta if m))
    lines += [
        "",
        f"## Components ({len(netlist.components)})",
        "",
        "| Ref | Value | Footprint | Datasheet |",
        "|---|---|---|---|",
    ]
    for c in sorted(netlist.components, key=lambda c: _ref_key(c.ref)):
        lines.append(
            f"| {_cell(c.ref)} | {_cell(c.value)} | {_cell(c.footprint)} | {_cell(c.datasheet)} |"
        )
    lines += [
        "",
        f"## Nets ({len(netlist.nets)})",
        "",
        "| Net | Nodes (ref.pin, function) |",
        "|---|---|",
    ]
    for net in sorted(netlist.nets, key=lambda n: n.name):
        nodes = ", ".join(
            f"{n.ref}.{n.pin}" + (f" ({n.function})" if n.function else "")
            for n in sorted(net.nodes, key=lambda n: (_ref_key(n.ref), n.pin))
        )
        lines.append(f"| {_cell(net.name)} | {_cell(nodes)} |")
    return "\n".join(lines) + "\n"


def _ref_key(ref: str) -> tuple[str, int, str]:
    """R10 sorts after R2: the letters, then the number, then the rest."""
    head = ref.rstrip("0123456789")
    digits = ref[len(head) :]
    return (head, int(digits) if digits else -1, ref)
