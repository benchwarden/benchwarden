"""DBCs for the engine: one or more DBC files, J1939-aware lookup (ENGINE_SPEC §3, §4).

Parsing is `benchwarden.analysis.dbc` (bounded, stdlib only; ADR-0024). This module adds:

- several DBCs in the order given: the first that defines an `(id, extended)` wins, and every
  later definition of it is listed in `conflicts`;
- J1939 messages (a `VFrameFormat` of `J1939PG`, or every extended message of a DBC whose
  `ProtocolType` is `J1939`) match frames by PGN, so priority and source address can differ.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from benchwarden.analysis.dbc import Dbc, MessageInfo, SignalInfo, load_dbc
from benchwarden.analysis.errors import DbcError
from benchwarden.analysis.limits import DEFAULT_LIMITS
from benchwarden.engine.j1939 import pgn_of
from benchwarden.engine.model import Json, id_text

_ENUM_DEF = re.compile(r'BA_DEF_\s+BO_\s+"VFrameFormat"\s+ENUM\s+([^;]*);')
_FRAME_FORMAT = re.compile(r'BA_\s+"VFrameFormat"\s+BO_\s+(\d+)\s+(\d+)\s*;')
_PROTOCOL = re.compile(r'BA_\s+"ProtocolType"\s+"([^"]*)"\s*;')
_EXT_FLAG = 0x80000000


@dataclass(frozen=True, slots=True)
class DbcSource:
    """One loaded DBC with what the engine needs beyond `Dbc`."""

    file: str  # the base name only (no paths in results)
    sha256: str
    dbc: Dbc
    j1939_ids: frozenset[int] = frozenset()  # frame ids (29 bit) of the J1939 messages

    def to_dict(self) -> dict[str, Json]:
        return {"file": self.file, "sha256": self.sha256, "messages": len(self.dbc.messages)}


def _j1939_ids(text: str, dbc: Dbc) -> frozenset[int]:
    if (m := _PROTOCOL.search(text)) is not None and m.group(1).strip().upper() == "J1939":
        return frozenset(info.frame_id for info in dbc.messages if info.extended)
    enum = _ENUM_DEF.search(text)
    if enum is None:
        return frozenset()
    names = [n.strip().strip('"') for n in enum.group(1).split(",")]
    if "J1939PG" not in names:
        return frozenset()
    j1939 = names.index("J1939PG")
    out = set()
    for raw, value in _FRAME_FORMAT.findall(text):
        if int(value) == j1939 and int(raw) & _EXT_FLAG:
            out.add(int(raw) & 0x1FFFFFFF)
    return frozenset(out)


def load_dbc_bytes(name: str, data: bytes) -> DbcSource:
    """A DBC from its bytes. Raises DbcError (with the file name) for a bad DBC."""
    try:
        dbc = load_dbc(data, limits=DEFAULT_LIMITS)
    except DbcError as exc:
        raise DbcError(f"{name}: {exc.message}", hint=exc.hint) from None
    text = data.decode("utf-8", errors="replace")
    return DbcSource(Path(name).name, hashlib.sha256(data).hexdigest(), dbc, _j1939_ids(text, dbc))


def load_dbc_file(path: Path) -> DbcSource:
    """A DBC from a file (read whole: DBCs are bounded to 16 MiB). Raises DbcError."""
    cap = DEFAULT_LIMITS.max_dbc_bytes
    try:
        with path.open("rb") as fh:
            data = fh.read(cap + 1)
    except OSError as exc:
        raise DbcError(
            f"The DBC {path.name} can't be read ({exc.strerror or exc}).",
            hint="Check the path and the file permissions.",
        ) from None
    if len(data) > cap:
        raise DbcError(f"The DBC {path.name} is larger than {cap} bytes.", hint="Split the DBC.")
    return load_dbc_bytes(path.name, data)


@dataclass
class DbcSet:
    """Several DBCs as one: lookup by `(id, extended)`, then by J1939 PGN."""

    sources: Sequence[DbcSource]
    conflicts: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._exact: dict[tuple[int, bool], MessageInfo] = {}
        self._pgn: dict[int, MessageInfo] = {}
        self._by_name: dict[str, MessageInfo] = {}
        self._origin: dict[tuple[int, bool], str] = {}
        for source in self.sources:
            for info in source.dbc.messages:
                key = (info.frame_id, info.extended)
                if key in self._exact:
                    self.conflicts.append(
                        f"{source.file} defines {id_text(*key)} ({info.name}) again; "
                        f"{self._origin[key]} wins"
                    )
                    continue
                self._exact[key] = info
                self._origin[key] = source.file
                self._by_name.setdefault(info.name, info)
                if info.extended and info.frame_id in source.j1939_ids:
                    self._pgn.setdefault(pgn_of(info.frame_id), info)
        self._cache: dict[tuple[int, bool], MessageInfo | None] = {}

    @classmethod
    def from_files(cls, paths: Sequence[Path]) -> DbcSet:
        return cls([load_dbc_file(p) for p in paths])

    @property
    def empty(self) -> bool:
        return not self._exact

    def lookup(self, can_id: int, extended: bool) -> MessageInfo | None:
        """The message for a frame id, or None. Cached: called once per frame."""
        key = (can_id, extended)
        try:
            return self._cache[key]
        except KeyError:
            pass
        info = self._exact.get(key)
        if info is None and extended and self._pgn:
            info = self._pgn.get(pgn_of(can_id))
        self._cache[key] = info
        return info

    def message(self, name: str) -> MessageInfo | None:
        return self._by_name.get(name)

    def messages(self) -> list[MessageInfo]:
        """Every message, in (id, extended) order."""
        return [self._exact[k] for k in sorted(self._exact)]

    def signal(self, message: str, signal: str) -> tuple[MessageInfo, SignalInfo] | None:
        info = self._by_name.get(message)
        if info is None:
            return None
        for s in info.signals:
            if s.name == signal:
                return info, s
        return None

    def to_list(self) -> list[dict[str, Json]]:
        out = []
        for source in self.sources:
            item = source.to_dict()
            item["conflicts"] = sorted(c for c in self.conflicts if c.startswith(source.file))
            out.append(item)
        return out
