"""Vector BLF reading, bounded and dependency-free (ADR-0020).

The layout follows python-can's `can/io/blf.py` (itself based on Toby Lorenz' vector_blf): a
`LOGG` file header, then `LOBJ` objects; `LOG_CONTAINER` objects hold more objects, stored or
zlib-compressed, and an object may continue in the next container. Supported object types:
CAN_MESSAGE (1), CAN_MESSAGE2 (86), CAN_FD_MESSAGE (100), CAN_FD_MESSAGE_64 (101) and
CAN_ERROR_EXT (73); other types are skipped, as python-can does.

Unlike python-can, every size is checked before use, so hostile files end with
`TraceFormatError` instead of hanging, looping or allocating without bound:

- an object must be at least its 16-byte header and fit in the bytes left (top level), or in
  `max_blf_object_bytes` (inside containers); every step advances by at least 16 bytes;
- an object too small for its type is an error (python-can reads into the next object);
- a container inflates to at most `max_blf_container_bytes`, all containers together to at most
  `max_blf_inflated_bytes` (a 500 KB file can otherwise inflate to gigabytes);
- an incomplete object at the very end (a log cut off while writing) is ignored.

Timestamps are the objects' own (10 µs or 1 ns units), i.e. relative to the file's start time,
like ASC. Channels keep the file's numbering ("1" is CAN 1; python-can subtracts one).
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Iterator
from typing import BinaryIO

from benchwarden.analysis.errors import TraceFormatError
from benchwarden.analysis.limits import Limits
from benchwarden.analysis.model import MAX_ABS_TS, Frame

FILE_HEADER = struct.Struct("<4sLBBBBBBBBQQLL8H8H")
OBJ_BASE = struct.Struct("<4sHHLL")  # signature, header size, header version, size, type
OBJ_V1 = struct.Struct("<LHHQ")  # flags, client index, object version, timestamp
OBJ_V2 = struct.Struct("<LBxHQ8x")  # flags, timestamp status, object version, timestamp
CONTAINER = struct.Struct("<H6xL4x")  # compression method, uncompressed size
CAN_MSG = struct.Struct("<HBBL8s")  # channel, flags, dlc, id, data
CAN_FD_MSG = struct.Struct("<HBBLLBBB5x64s")  # channel, flags, dlc, id, len, bits, fd flags...
CAN_FD_MSG_64 = struct.Struct("<BBBBLLLLLLLHBBL")  # channel, dlc, valid bytes, ..., ext offset
CAN_ERROR_EXT = struct.Struct("<HHLBBBxLLH2x8s")

CAN_MESSAGE = 1
LOG_CONTAINER = 10
CAN_ERROR_EXT_TYPE = 73
CAN_MESSAGE2 = 86
CAN_FD_MESSAGE = 100
CAN_FD_MESSAGE_64 = 101
NO_COMPRESSION = 0
ZLIB_DEFLATE = 2
CAN_MSG_EXT = 0x80000000
REMOTE_FLAG = 0x80
DIR_TX = 0x01  # CAN_MESSAGE flags bit 0: transmitted (python-can's `DIR`)
_DLC_TO_LEN = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
_HINT = "Check that the file is a Vector BLF trace and was written completely."


def _fail(what: str) -> TraceFormatError:
    return TraceFormatError(f"The BLF trace can't be read: {what}.", hint=_HINT)


def _id(raw: int, where: str) -> tuple[int, bool]:
    extended = bool(raw & CAN_MSG_EXT)
    can_id = raw & 0x1FFFFFFF
    if not extended and can_id > 0x7FF:
        raise _fail(f"{where} has the standard id 0x{can_id:X}, above 0x7FF")
    return can_id, extended


class _Inner:
    """The objects inside containers, parsed from a buffer that keeps only an incomplete object
    between two containers (python-can re-joins its whole tail every time: quadratic)."""

    def __init__(self, limits: Limits) -> None:
        self.buf = bytearray()
        self.max_object = limits.max_blf_object_bytes
        self.objects = 0
        self.channels: dict[int, str] = {}

    def channel(self, number: int) -> str:
        name = self.channels.get(number)
        if name is None:
            name = self.channels[number] = str(number)
        return name

    def feed(self, data: bytes) -> Iterator[Frame]:
        buf = self.buf
        buf += data
        end = len(buf)
        p = 0
        while end - p >= OBJ_BASE.size:
            if buf[p : p + 4] != b"LOBJ":
                # Objects are padded to 4 bytes inside containers: the next signature starts
                # within the next few bytes (python-can searches 8 bytes for it).
                q = buf.find(b"LOBJ", p, p + 8)
                if q < 0:
                    raise _fail(f"object {self.objects + 1} has no LOBJ signature")
                p = q
                if end - p < OBJ_BASE.size:
                    break
            _, header_size, version, size, kind = OBJ_BASE.unpack_from(buf, p)
            where = f"object {self.objects + 1}"
            if size < OBJ_BASE.size:
                raise _fail(f"{where} claims {size} bytes, less than its own header")
            if size > self.max_object:
                raise _fail(f"{where} claims {size} bytes, above the {self.max_object} limit")
            if end - p < size:
                break  # continues in the next container
            self.objects += 1
            frame = self._object(buf, p, header_size, version, size, kind, where)
            p += size
            if frame is not None:
                yield frame
        del buf[:p]

    def _object(
        self,
        buf: bytearray,
        p: int,
        header_size: int,
        version: int,
        size: int,
        kind: int,
        where: str,
    ) -> Frame | None:
        if kind not in (
            CAN_MESSAGE,
            CAN_MESSAGE2,
            CAN_FD_MESSAGE,
            CAN_FD_MESSAGE_64,
            CAN_ERROR_EXT_TYPE,
        ):
            return None  # other object types (and unknown header versions) are skipped
        if version == 1:
            header = OBJ_V1
        elif version == 2:
            header = OBJ_V2
        else:
            return None
        body = p + OBJ_BASE.size + header.size
        limit = p + size
        if body > limit:
            raise _fail(f"{where} is too small for its header")
        flags, _, _, stamp = header.unpack_from(buf, p + OBJ_BASE.size)
        ts = stamp / 100_000 if flags == 1 else stamp / 1_000_000_000  # 10 µs or 1 ns units
        if ts > MAX_ABS_TS:
            raise _fail(f"{where} has a timestamp above {MAX_ABS_TS:g} s")
        if kind in (CAN_MESSAGE, CAN_MESSAGE2):
            if body + CAN_MSG.size > limit:
                raise _fail(f"{where} is too small for a CAN message")
            channel, msg_flags, dlc, raw_id, data = CAN_MSG.unpack_from(buf, body)
            can_id, extended = _id(raw_id, where)
            if dlc > 15:
                raise _fail(f"{where} has the DLC {dlc}, above 15")
            length = min(dlc, 8)  # classic CAN: a DLC of 9 to 15 means 8 bytes
            direction = "tx" if msg_flags & DIR_TX else "rx"
            if msg_flags & REMOTE_FLAG:
                return Frame(
                    ts,
                    can_id,
                    b"",
                    extended,
                    False,
                    False,
                    length,
                    self.channel(channel),
                    True,
                    direction,
                )
            return Frame(
                ts,
                can_id,
                data[:length],
                extended,
                False,
                False,
                length,
                self.channel(channel),
                False,
                direction,
            )
        if kind == CAN_ERROR_EXT_TYPE:
            if body + CAN_ERROR_EXT.size > limit:
                raise _fail(f"{where} is too small for an error frame")
            members = CAN_ERROR_EXT.unpack_from(buf, body)
            return Frame(ts, 0, b"", False, False, True, 0, self.channel(members[0]), False)
        if kind == CAN_FD_MESSAGE:
            if body + CAN_FD_MSG.size > limit:
                raise _fail(f"{where} is too small for a CAN FD message")
            channel, msg_flags, dlc, raw_id, _, _, fd_flags, valid, data = CAN_FD_MSG.unpack_from(
                buf, body
            )
            return self._fd(
                ts,
                channel,
                raw_id,
                dlc,
                valid,
                bytes(data),
                bool(fd_flags & 0x1),
                bool(msg_flags & REMOTE_FLAG),
                where,
                "tx" if msg_flags & DIR_TX else "rx",
            )
        # CAN_FD_MESSAGE_64
        if body + CAN_FD_MSG_64.size > limit:
            raise _fail(f"{where} is too small for a CAN FD message")
        members = CAN_FD_MSG_64.unpack_from(buf, body)
        channel, dlc, valid, raw_id, fd_flags, direction, ext_offset = (
            members[0],
            members[1],
            members[2],
            members[4],
            members[6],
            members[12],
            members[13],
        )
        start = body + CAN_FD_MSG_64.size
        available = (ext_offset or size) - header_size - CAN_FD_MSG_64.size
        stop = min(start + max(0, min(valid, available)), limit)
        data = bytes(buf[start:stop]).ljust(valid, b"\x00")  # what CANoe and python-can do
        return self._fd(
            ts,
            channel,
            raw_id,
            dlc,
            valid,
            data,
            bool(fd_flags & 0x1000),
            bool(fd_flags & 0x0010),
            where,
            "tx" if direction else "rx",
        )

    def _fd(
        self,
        ts: float,
        channel: int,
        raw_id: int,
        dlc: int,
        valid: int,
        data: bytes,
        fd: bool,
        remote: bool,
        where: str,
        direction: str,
    ) -> Frame:
        can_id, extended = _id(raw_id, where)
        if dlc > 15:
            raise _fail(f"{where} has the DLC {dlc}, above 15")
        if remote:
            return Frame(
                ts,
                can_id,
                b"",
                extended,
                fd,
                False,
                _DLC_TO_LEN[dlc] if fd else min(dlc, 8),
                self.channel(channel),
                True,
                direction,
            )
        if valid > (64 if fd else 8) or (fd and valid not in _DLC_TO_LEN):
            raise _fail(
                f"{where} has {valid} data bytes, not a valid CAN{' FD' if fd else ''} length"
            )
        return Frame(
            ts,
            can_id,
            data[:valid],
            extended,
            fd,
            False,
            valid,
            self.channel(channel),
            False,
            direction,
        )


def blf_frames(data: bytes, limits: Limits) -> Iterator[Frame]:
    """Frames of BLF bytes, in file order. Raises TraceFormatError (see the module docstring).
    Pure: reads only `data`."""
    if len(data) < FILE_HEADER.size or data[:4] != b"LOGG":
        raise TraceFormatError(
            "The file is not a BLF trace (no LOGG header).",
            hint="Pass a Vector .blf file, or pick the format that matches the file.",
        )
    header_size = FILE_HEADER.unpack_from(data)[1]
    if header_size < FILE_HEADER.size or header_size > len(data):
        raise _fail(f"the file header claims {header_size} bytes")
    inner = _Inner(limits)
    inflated = 0
    end = len(data)
    view = memoryview(data)
    pos = header_size
    top = 0
    while end - pos >= OBJ_BASE.size:
        signature, _, _, size, kind = OBJ_BASE.unpack_from(data, pos)
        top += 1
        if signature != b"LOBJ":
            raise _fail(f"top-level object {top} has no LOBJ signature")
        if size < OBJ_BASE.size or size > end - pos:
            raise _fail(f"top-level object {top} claims {size} bytes, but {end - pos} are left")
        if kind == LOG_CONTAINER:
            if size < OBJ_BASE.size + CONTAINER.size:
                raise _fail(f"container {top} is too small for its header")
            method, _ = CONTAINER.unpack_from(data, pos + OBJ_BASE.size)
            payload = view[pos + OBJ_BASE.size + CONTAINER.size : pos + size]
            chunk: bytes | None
            if method == NO_COMPRESSION:
                chunk = bytes(payload)
            elif method == ZLIB_DEFLATE:
                chunk = _inflate(payload, top, limits)
            else:
                chunk = None  # unknown compression: skipped, as python-can does
            if chunk is not None:
                inflated += len(chunk)
                if inflated > limits.max_blf_inflated_bytes:
                    raise _fail(
                        f"the containers inflate to more than {limits.max_blf_inflated_bytes} bytes"
                    )
                yield from inner.feed(chunk)
        pos += size + size % 4  # objects are padded to 4 bytes
    if any(data[pos:]):
        raise _fail(f"{end - pos} stray byte(s) at the end of the file")


def _inflate(payload: memoryview, top: int, limits: Limits) -> bytes:
    cap = limits.max_blf_container_bytes
    inflater = zlib.decompressobj()
    try:
        chunk = inflater.decompress(payload, cap + 1)  # never inflates more than the cap
    except zlib.error:
        raise _fail(f"container {top} is not valid zlib data") from None
    if len(chunk) > cap:
        raise _fail(f"container {top} inflates to more than {cap} bytes")
    return chunk


_SKIP_CHUNK = 1 << 20  # a skipped top-level object is read in pieces of at most 1 MiB


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    """`n` bytes from `stream` (fewer only at the end of the file)."""
    parts: list[bytes] = []
    left = n
    while left > 0:
        piece = stream.read(left)
        if not piece:
            break
        parts.append(piece)
        left -= len(piece)
    return b"".join(parts)


def blf_frames_stream(stream: BinaryIO, limits: Limits) -> Iterator[Frame]:
    """Frames of a BLF trace read from a binary file object, in file order, holding at most one
    top-level object at a time. The same checks as `blf_frames`, plus: a top-level container may
    hold at most `max_blf_container_bytes` compressed bytes (a file can be far larger than
    memory, so a container's claimed size is never trusted). Reads only `stream`; the caller
    opens and closes it."""
    head = _read_exact(stream, FILE_HEADER.size)
    if len(head) < FILE_HEADER.size or head[:4] != b"LOGG":
        raise TraceFormatError(
            "The file is not a BLF trace (no LOGG header).",
            hint="Pass a Vector .blf file, or pick the format that matches the file.",
        )
    header_size = FILE_HEADER.unpack_from(head)[1]
    if header_size < FILE_HEADER.size:
        raise _fail(f"the file header claims {header_size} bytes")
    rest = _read_exact(stream, header_size - FILE_HEADER.size)
    if len(rest) < header_size - FILE_HEADER.size:
        raise _fail(f"the file header claims {header_size} bytes")
    inner = _Inner(limits)
    inflated = 0
    top = 0
    max_container = limits.max_blf_container_bytes + OBJ_BASE.size + CONTAINER.size
    while True:
        base = _read_exact(stream, OBJ_BASE.size)
        if len(base) < OBJ_BASE.size:
            if any(base):
                raise _fail(f"{len(base)} stray byte(s) at the end of the file")
            return
        signature, _, _, size, kind = OBJ_BASE.unpack(base)
        top += 1
        if signature != b"LOBJ":
            raise _fail(f"top-level object {top} has no LOBJ signature")
        if size < OBJ_BASE.size:
            raise _fail(f"top-level object {top} claims {size} bytes, less than its own header")
        body_size = size - OBJ_BASE.size
        if kind == LOG_CONTAINER:
            if size > max_container:
                raise _fail(
                    f"container {top} claims {size} bytes, above the {max_container} byte limit"
                )
            body = _read_exact(stream, body_size)
            if len(body) < body_size:
                raise _fail(
                    f"top-level object {top} claims {size} bytes, "
                    f"but {len(body) + OBJ_BASE.size} are left"
                )
            if body_size < CONTAINER.size:
                raise _fail(f"container {top} is too small for its header")
            method, _ = CONTAINER.unpack_from(body)
            payload = memoryview(body)[CONTAINER.size :]
            chunk: bytes | None
            if method == NO_COMPRESSION:
                chunk = bytes(payload)
            elif method == ZLIB_DEFLATE:
                chunk = _inflate(payload, top, limits)
            else:
                chunk = None  # unknown compression: skipped, as python-can does
            if chunk is not None:
                inflated += len(chunk)
                if inflated > limits.max_blf_inflated_bytes:
                    raise _fail(
                        f"the containers inflate to more than {limits.max_blf_inflated_bytes} bytes"
                    )
                yield from inner.feed(chunk)
        else:
            left = body_size
            while left > 0:
                piece = stream.read(min(left, _SKIP_CHUNK))
                if not piece:
                    raise _fail(
                        f"top-level object {top} claims {size} bytes, "
                        f"but {body_size - left + OBJ_BASE.size} are left"
                    )
                left -= len(piece)
        _read_exact(stream, size % 4)  # objects are padded to 4 bytes
