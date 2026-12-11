"""Step 1 input: the board's documents.

A board directory holds `docs/` (requirements, schematic netlist, BOM) and `datasheets/`. Only
those two folders are read; anything else in the board directory (for example a simulator's
hidden ground truth) is never opened.

Loaders turn a file into plain text for the model (ADR-0030):
- Markdown and plain text as they are;
- PDF datasheets page by page through pypdf (the text layer only: a scanned PDF without one is
  refused with a hint, tables come out as the words in reading order);
- KiCad netlists (`.net`) as Markdown tables of parts and nets (`board/netlist.py`).

Everything is bounded: a PDF is read up to `MAX_PDF_PAGES`, each document is cut off at
`MAX_DOCUMENT_BYTES` with a marker, and the whole set must fit `MAX_TOTAL_BYTES` (about a third
of the model's context) or the run stops before any model call, naming the largest documents.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

DOC_FOLDERS = ("docs", "datasheets")
MAX_PDF_PAGES = 400
MAX_DOCUMENT_BYTES = 1_000_000  # one document, as UTF-8 text
MAX_TOTAL_BYTES = 1_500_000  # all documents together (roughly 400k tokens)
TRUNCATED = "\n\n[cut here: the document is longer than {limit} bytes; split it or trim it]\n"


class DocumentError(Exception):
    """The board directory can't be read as a set of board documents."""


@dataclass(frozen=True)
class Document:
    name: str  # relative to the board dir, e.g. docs/requirements.md
    kind: str  # docs | datasheets
    text: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


class DocumentLoader(Protocol):
    suffixes: tuple[str, ...]

    def load(self, path: Path) -> str:
        """Return the document as text. Raises DocumentError."""
        ...


class TextLoader:
    """Markdown and plain text, read as UTF-8."""

    suffixes: tuple[str, ...] = (".md", ".markdown", ".txt")

    def load(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise DocumentError(f"{path} can't be read as UTF-8 text ({exc}).") from None


class PdfLoader:
    """PDF text, page by page, through pypdf (`pip install "benchwarden[board]"`)."""

    suffixes: tuple[str, ...] = (".pdf",)

    def load(self, path: Path) -> str:
        try:
            import pypdf
            from pypdf.errors import PyPdfError
        except ImportError:
            raise DocumentError(
                f"{path.name} is a PDF and pypdf is not installed. Install it with: "
                'pip install "benchwarden[board]", or convert the datasheet to Markdown.'
            ) from None
        try:
            reader = pypdf.PdfReader(str(path))
            if reader.is_encrypted:
                raise DocumentError(f"{path.name} is encrypted; decrypt it or export its text.")
            pages = len(reader.pages)
            parts: list[str] = []
            extracted: list[str] = []
            for index in range(min(pages, MAX_PDF_PAGES)):
                text = reader.pages[index].extract_text() or ""
                extracted.append(text)
                parts.append(f"## Page {index + 1}\n\n{text.strip()}")
        except DocumentError:
            raise
        except (PyPdfError, OSError, ValueError, KeyError, TypeError) as exc:
            raise DocumentError(f"{path.name} can't be read as a PDF ({exc}).") from None
        if pages > MAX_PDF_PAGES:
            parts.append(
                f"[{pages - MAX_PDF_PAGES} more pages not read: {MAX_PDF_PAGES} page limit]"
            )
        body = "\n\n".join(parts)
        if not any(ch.isalnum() for ch in "".join(extracted)):
            raise DocumentError(
                f"{path.name} has no text layer ({pages} page(s), probably a scanned datasheet). "
                "Run OCR on it, or export the relevant tables to Markdown."
            )
        return body


class KicadNetlistLoader:
    """A KiCad netlist export (`.net`) as Markdown tables of parts and nets."""

    suffixes: tuple[str, ...] = (".net",)

    def load(self, path: Path) -> str:
        from benchwarden.board.netlist import NetlistError, parse_netlist, to_markdown

        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise DocumentError(f"{path} can't be read as UTF-8 text ({exc}).") from None
        try:
            return to_markdown(parse_netlist(text), path.name)
        except NetlistError as exc:
            raise DocumentError(f"{path.name}: {exc}") from None


DEFAULT_LOADERS: tuple[DocumentLoader, ...] = (TextLoader(), PdfLoader(), KicadNetlistLoader())


def _bounded(text: str) -> str:
    data = text.encode("utf-8")
    if len(data) <= MAX_DOCUMENT_BYTES:
        return text
    cut = data[:MAX_DOCUMENT_BYTES].decode("utf-8", errors="ignore")
    return cut + TRUNCATED.format(limit=MAX_DOCUMENT_BYTES)


def load_board(
    board_dir: Path, loaders: tuple[DocumentLoader, ...] = DEFAULT_LOADERS
) -> list[Document]:
    """Load every supported file under `<board_dir>/docs` and `<board_dir>/datasheets`, sorted by
    name (a stable order keeps the prompt cache warm). Raises DocumentError."""
    if not board_dir.is_dir():
        raise DocumentError(f"The board directory {board_dir} does not exist.")
    return load_folders({folder: board_dir / folder for folder in DOC_FOLDERS}, loaders)


def load_folders(
    folders: Mapping[str, Path], loaders: tuple[DocumentLoader, ...] = DEFAULT_LOADERS
) -> list[Document]:
    """Load every supported file of each folder, keyed by kind (`docs`, `datasheets`), named
    `<kind>/<path in the folder>` and sorted by name. A board revision keeps its folders apart
    (board/revisions.py). Raises DocumentError."""
    docs: list[Document] = []
    for folder in DOC_FOLDERS:
        base = folders.get(folder)
        if base is None or not base.is_dir():
            continue
        for path in sorted(p for p in base.rglob("*") if p.is_file()):
            loader = next((ld for ld in loaders if path.suffix.lower() in ld.suffixes), None)
            if loader is None:
                continue
            name = f"{folder}/{path.relative_to(base).as_posix()}"
            docs.append(Document(name, folder, _bounded(loader.load(path))))
    if not any(d.kind == "docs" for d in docs):
        raise DocumentError(
            f"No documents found in {folders.get('docs')}. Put the requirements and the "
            "schematic netlist there (Markdown, text or a KiCad .net export)."
        )
    total = sum(len(d.text.encode("utf-8")) for d in docs)
    if total > MAX_TOTAL_BYTES:
        largest = sorted(docs, key=lambda d: len(d.text), reverse=True)[:3]
        named = ", ".join(f"{d.name} ({len(d.text.encode('utf-8')) // 1000} kB)" for d in largest)
        raise DocumentError(
            f"The documents are {total // 1000} kB of text together, more than the "
            f"{MAX_TOTAL_BYTES // 1000} kB the model is given. Largest: {named}. Keep the pages "
            "that matter (electrical characteristics, absolute maximum ratings) and drop the rest."
        )
    return docs


def as_prompt(docs: list[Document]) -> str:
    """All documents in one text block, each fenced with its file name."""
    parts = [f'<document name="{d.name}">\n{d.text.strip()}\n</document>' for d in docs]
    return "\n\n".join(parts)
