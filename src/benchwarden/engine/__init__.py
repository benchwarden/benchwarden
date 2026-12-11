"""The BenchWarden engine: parse → decode → validate → compare → export (ADR-0032).

Pure data processing over local trace files (ENGINE_SPEC): no BenchWarden runtime, no network,
no clock, no subprocess (import-linter contract `engine-is-pure`). ASC, BLF and CSV are read by
the bounded stdlib readers of `benchwarden.analysis`; MF4 needs the optional `mf4` extra.
"""

from benchwarden.analysis.errors import AnalysisError, DbcError, TraceFormatError
from benchwarden.engine.canonical import dumps
from benchwarden.engine.decode import DbcSet, DbcSource, load_dbc_bytes, load_dbc_file
from benchwarden.engine.j1939 import J1939Id, decode_j1939_id, pgn_of
from benchwarden.engine.model import (
    DecodedSignal,
    Event,
    Finding,
    Frame,
    Subject,
    TraceMeta,
    from_analysis,
    id_text,
    key_text,
    to_analysis,
)
from benchwarden.engine.readers import (
    SUFFIXES,
    TraceFormat,
    detect_format,
    file_digest,
    open_frames,
    read_frames,
)
from benchwarden.engine.timeline import (
    SignalSeries,
    Timeline,
    TimelineOptions,
    build_timeline,
    timeline_of_file,
)
from benchwarden.engine.writers import (
    BlfWriter,
    csv_lines,
    decoded_csv_lines,
    to_asc_bytes,
    write_asc,
    write_blf,
    write_lines,
)

__all__ = [
    "SUFFIXES",
    "AnalysisError",
    "BlfWriter",
    "DbcError",
    "DbcSet",
    "DbcSource",
    "DecodedSignal",
    "Event",
    "Finding",
    "Frame",
    "J1939Id",
    "SignalSeries",
    "Subject",
    "Timeline",
    "TimelineOptions",
    "TraceFormat",
    "TraceFormatError",
    "TraceMeta",
    "build_timeline",
    "csv_lines",
    "decode_j1939_id",
    "decoded_csv_lines",
    "detect_format",
    "dumps",
    "file_digest",
    "from_analysis",
    "id_text",
    "key_text",
    "load_dbc_bytes",
    "load_dbc_file",
    "open_frames",
    "pgn_of",
    "read_frames",
    "timeline_of_file",
    "to_analysis",
    "to_asc_bytes",
    "write_asc",
    "write_blf",
    "write_lines",
]
