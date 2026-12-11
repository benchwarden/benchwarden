"""The board document readers (ADR-0030): PDF datasheets through pypdf, KiCad netlists as
Markdown tables, and the size bounds that stop a run before any model call."""

from __future__ import annotations

import re
import zlib
from pathlib import Path

import pytest

from benchwarden.board import documents
from benchwarden.board.documents import DocumentError, load_board
from benchwarden.board.netlist import NetlistError, parse_netlist, parse_sexp, to_markdown


# ---------------------------------------------------------------------------- a PDF by hand
def make_pdf(pages: list[str]) -> bytes:
    """A minimal PDF with one text line per page, built without any library (what pypdf will
    read back is exactly the text in parentheses)."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    pages_id = len(objects) + 2 * len(pages) + 1  # after every page and content object
    for text in pages:
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1")
        content = add(
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"
        )
        page = add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>".encode()
        )
        page_ids.append(page)
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    assert add(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()) == pages_id
    catalog = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    trailer = (
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    )
    out += trailer.encode()
    return bytes(out)


def board_with(tmp_path: Path, files: dict[str, bytes]) -> Path:
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "datasheets").mkdir(exist_ok=True)
    (tmp_path / "docs" / "requirements.md").write_text("# SN-B requirements", encoding="utf-8")
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    return tmp_path


# ---------------------------------------------------------------------------- PDF
def test_a_pdf_datasheet_is_read_page_by_page(tmp_path: Path) -> None:
    pdf = make_pdf(["Absolute maximum ratings: VIN 20 V", "Electrical characteristics"])
    docs = load_board(board_with(tmp_path, {"datasheets/u1.pdf": pdf, "datasheets/u1.bin": b""}))
    ds = next(d for d in docs if d.name == "datasheets/u1.pdf")
    assert [d.name for d in docs] == ["docs/requirements.md", "datasheets/u1.pdf"]  # .bin ignored
    assert ds.kind == "datasheets"
    assert "## Page 1\n\nAbsolute maximum ratings: VIN 20 V" in ds.text
    assert "## Page 2\n\nElectrical characteristics" in ds.text


def test_a_pdf_without_a_text_layer_is_refused_with_a_hint(tmp_path: Path) -> None:
    board = board_with(tmp_path, {"datasheets/scan.pdf": make_pdf(["   "])})
    with pytest.raises(DocumentError, match=r"no text layer .*scanned.*OCR"):
        load_board(board)


def test_a_broken_pdf_is_a_document_error(tmp_path: Path) -> None:
    board = board_with(tmp_path, {"datasheets/bad.pdf": b"%PDF-1.7\ngarbage" + zlib.compress(b"x")})
    with pytest.raises(DocumentError, match="can't be read as a PDF"):
        load_board(board)


def test_pdf_page_limit_is_stated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(documents, "MAX_PDF_PAGES", 2)
    pdf = make_pdf(["one", "two", "three", "four"])
    docs = load_board(board_with(tmp_path, {"datasheets/long.pdf": pdf}))
    text = next(d for d in docs if d.name.endswith("long.pdf")).text
    assert "## Page 2" in text and "## Page 3" not in text
    assert "[2 more pages not read: 2 page limit]" in text


# ---------------------------------------------------------------------------- KiCad netlist
NET = """(export (version "E")
  (design (source "/home/eng/sn-b/sn-b.kicad_sch") (date "2026-11-12") (tool "Eeschema 8.0.4"))
  (components
    (comp (ref "R10") (value "15k") (footprint "Resistor_SMD:R_0603_1608Metric") (datasheet "~"))
    (comp (ref "R2") (value "4k7") (footprint "Resistor_SMD:R_0603_1608Metric") (datasheet "~"))
    (comp (ref "U1") (value "BK5-1A") (footprint "Package_TO_SOT_SMD:SOT-23-6")
      (datasheet "https://example.com/bk5.pdf") (property (name "Sheetname") (value "")))
    (comp (ref "J1") (value "Input") (footprint "Conn:JST_2") (datasheet "~")))
  (libparts (libpart (lib "Device") (part "R")))
  (nets
    (net (code "1") (name "+3V3")
      (node (ref "U1") (pin "5") (pinfunction "VOUT") (pintype "power_out"))
      (node (ref "R2") (pin "1") (pintype "passive")))
    (net (code "2") (name "VIN_P")
      (node (ref "J1") (pin "1") (pintype "passive"))
      (node (ref "R10") (pin "2") (pintype "passive"))
      (node (ref "U1") (pin "1") (pinfunction "VIN") (pintype "power_in")))
    (net (code "3") (name "Net-(R2-Pad2)") (node (ref "R2") (pin "2") (pintype "passive")))))
"""


def test_kicad_netlist_becomes_parts_and_nets_tables() -> None:
    nl = parse_netlist(NET)
    assert nl.tool == "Eeschema 8.0.4" and nl.source.endswith("sn-b.kicad_sch")
    assert [c.ref for c in nl.components] == ["R10", "R2", "U1", "J1"]
    assert nl.components[2].datasheet == "https://example.com/bk5.pdf"
    assert {n.name: len(n.nodes) for n in nl.nets} == {"+3V3": 2, "VIN_P": 3, "Net-(R2-Pad2)": 1}
    md = to_markdown(nl, "sn-b.net")
    assert md.startswith(
        "# Netlist sn-b.net\nsource: /home/eng/sn-b/sn-b.kicad_sch · Eeschema 8.0.4\n"
    )
    assert "## Components (4)" in md and "## Nets (3)" in md
    rows = [line for line in md.splitlines() if line.startswith("| ")]
    assert rows.index("| J1 | Input | Conn:JST_2 | - |") < rows.index(
        "| R2 | 4k7 | Resistor_SMD:R_0603_1608Metric | - |"
    )
    assert rows.index("| R2 | 4k7 | Resistor_SMD:R_0603_1608Metric | - |") < rows.index(
        "| R10 | 15k | Resistor_SMD:R_0603_1608Metric | - |"
    )  # R2 before R10: numeric order
    assert "| VIN_P | J1.1, R10.2, U1.1 (VIN) |" in md
    assert "| +3V3 | R2.1, U1.5 (VOUT) |" in md


def test_a_net_file_in_docs_is_loaded_as_markdown(tmp_path: Path) -> None:
    docs = load_board(board_with(tmp_path, {"docs/sn-b.net": NET.encode()}))
    net = next(d for d in docs if d.name == "docs/sn-b.net")
    assert net.text.startswith("# Netlist sn-b.net")


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("(export (version E)", "unbalanced '('"),
        ("(export)) ", "unbalanced ')'"),
        ("(design (source x))", "not a KiCad netlist"),
        ("(export (version E))", "no components and no nets"),
        ('(export (name "unterminated))', "unterminated string"),
        ("", "empty"),
        ("(a) (b)", "more than one top-level form"),
        ("x (export)", "text outside"),
    ],
)
def test_netlists_that_are_not_netlists(text: str, problem: str) -> None:
    with pytest.raises(NetlistError, match=re.escape(problem)):
        parse_netlist(text)


def test_sexp_strings_keep_escapes_and_nesting_is_bounded() -> None:
    assert parse_sexp(r'(a "b \"c\" d" (e f))') == ["a", 'b "c" d', ["e", "f"]]
    with pytest.raises(NetlistError, match="nests deeper"):
        parse_sexp("(" * 100 + ")" * 100)


def test_a_broken_net_file_is_a_document_error(tmp_path: Path) -> None:
    with pytest.raises(DocumentError, match=r"bad\.net: not a KiCad netlist"):
        load_board(board_with(tmp_path, {"docs/bad.net": b"(hello world)"}))


# ---------------------------------------------------------------------------- bounds
def test_an_overlong_document_is_cut_with_a_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 100)
    monkeypatch.setattr(documents, "MAX_TOTAL_BYTES", 10_000)
    docs = load_board(board_with(tmp_path, {"docs/big.md": b"x" * 500}))
    big = next(d for d in docs if d.name == "docs/big.md")
    assert (
        big.text.startswith("x" * 100)
        and "[cut here: the document is longer than 100 bytes" in big.text
    )


def test_too_much_text_stops_before_any_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "MAX_TOTAL_BYTES", 300)
    board = board_with(tmp_path, {"docs/a.md": b"a" * 200, "datasheets/b.md": b"b" * 150})
    with pytest.raises(DocumentError, match=r"more than the 0 kB.*Largest: docs/a.md \(0 kB\)"):
        load_board(board)
