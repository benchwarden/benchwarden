# ADR-0030: The board validator reads PDF datasheets and KiCad netlists, bounded

- **Status:** Accepted
- **Date:** 2026-11-12
- **Deciders:** project owner (MVP Phase C, "go")

## Context

Until now the validator read Markdown and plain text only; a PDF datasheet was refused with
"convert it to Markdown". Real boards come with PDF datasheets and a schematic exported from the
CAD tool, not with hand-written extracts. Phase C makes `benchwarden board run` work on such a
board directory, and makes the first run against the real model possible without BenchWarden
handling the key itself.

## Decision

1. **PDF datasheets through pypdf** (BSD-3, pure Python, in the `board` extra with the Anthropic
   SDK). The text layer is read page by page with `## Page N` headings so the model can cite
   pages; tables come out as the words in reading order, which is what the absolute-maximum and
   electrical-characteristics tables need. A PDF with no text layer (a scan) is refused with the
   hint to OCR it; an encrypted or unreadable file is a `DocumentError` naming the file. No
   other PDF library: pypdf has no native code and no network use.
2. **KiCad netlists** (`.net`, the Eeschema S-expression export) become two Markdown tables:
   parts (reference, value, footprint, datasheet link) and nets (name, `ref.pin (function)`).
   The parser in `board/netlist.py` is small and bounded (size cap, nesting cap, one `export`
   form) and is not a general S-expression library. Other CAD exports are out of scope; a
   Markdown netlist, as in the example board, still works.
3. **Bounds before any model call.** One document is cut at 1 MB of text with a visible marker;
   the set must fit 1.5 MB (about 400k tokens, a third of the model's context) or the run stops
   with the three largest documents named. A PDF is read up to 400 pages. Nothing is silently
   dropped: every cut is in the text the model sees and in the error the engineer reads.
4. **Credentials.** BenchWarden still takes `ANTHROPIC_API_KEY` from the environment or from
   `./.env` and passes it explicitly. When it finds none, it now lets the Anthropic SDK resolve
   its own sources (`ANTHROPIC_AUTH_TOKEN`, an `ant auth login` profile) and refuses only when
   the SDK has nothing either, naming all three ways. No key is ever logged or written.
5. **Default model `claude-opus-5-5`** (was `claude-opus-5`), effort `high` set explicitly
   because this model's default is `medium`; adaptive thinking and the server-side fallback stay
   as they were (ADR-0027).

## Consequences

- A board directory with `docs/*.md`, `docs/*.net` and `datasheets/*.pdf` runs end to end; the
  report lists each document with its SHA-256 as before.
- The first run against the real model needs credentials the repository does not hold: it is
  the owner's step, documented in the README. The fake model remains the test path.
- `tests/unit/board/test_readers.py` builds its PDFs by hand (no library) so the loader is tested
  against real PDF structure, not against pypdf's own writer.
