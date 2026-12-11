"""Our DBC parser and decoder against cantools (ADR-0020): the same values, of the same type,
for the corpus DBC and for generated DBCs with every construct the analysis reads (byte order,
sign, lengths 1 to 64 bits, integer and float scaling, IEEE floats, multiplexing, extended and
CAN FD messages, value tables), on random frames. cantools is a test dependency only."""

from __future__ import annotations

import math
import random
from pathlib import Path
from typing import Any

import pytest

from benchwarden.analysis import Frame, load_dbc

cantools = pytest.importorskip("cantools")

CORPUS = Path(__file__).parents[2] / "fixtures" / "analysis"


def _bits(little: bool, start: int, length: int) -> set[tuple[int, int]]:
    """The (byte, bit) cells a signal occupies."""
    if little:
        return {((start + i) // 8, (start + i) % 8) for i in range(length)}
    msb = 8 * (start // 8) + 7 - start % 8
    return {((msb + i) // 8, 7 - (msb + i) % 8) for i in range(length)}


def _signal(rng: random.Random, name: str, size: int, used: set[tuple[int, int]]) -> str | None:
    for _ in range(50):
        little = rng.random() < 0.5
        kind = rng.choice(["int", "int", "int", "float32", "float64"])
        length = {"float32": 32, "float64": 64}.get(
            kind, rng.choice([1, 2, 4, 7, 8, 12, 16, 31, 64])
        )
        if length > 8 * size:
            continue
        if little:
            start = rng.randrange(0, 8 * size - length + 1)
        else:
            msb = rng.randrange(0, 8 * size - length + 1)
            start = 8 * (msb // 8) + 7 - msb % 8
        cells = _bits(little, start, length)
        if cells & used:
            continue
        used |= cells
        sign = "-" if kind == "int" and rng.random() < 0.4 else "+"
        scale, offset = rng.choice(
            [("1", "0"), ("2", "-5"), ("0.5", "0"), ("0.01", "-40"), ("1.0", "0")]
        )
        if kind != "int":
            scale, offset = "1", "0"
        order = "1" if little else "0"
        line = f' SG_ {name} : {start}|{length}@{order}{sign} ({scale},{offset}) [0|0] "u" X'
        return line + (
            f"\n__FLOAT__ {name} {1 if kind == 'float32' else 2}" if kind != "int" else ""
        )
    return None


def generated_dbc(seed: int) -> str:
    rng = random.Random(seed)  # noqa: S311 - test data
    lines = ['VERSION ""', "", "NS_ :", "", "BS_:", "", "BU_: X", ""]
    floats: list[str] = []
    vals: list[str] = []
    for m in range(12):
        size = rng.choice([1, 2, 4, 8, 8, 8, 12, 64])
        extended = rng.random() < 0.3
        frame_id = rng.randrange(0x800, 0x1FFFFFFF) if extended else rng.randrange(0, 0x800)
        raw_id = frame_id | 0x80000000 if extended else frame_id
        lines.append(f"BO_ {raw_id} M{m}: {size} X")
        used: set[tuple[int, int]] = set()
        for s in range(rng.randrange(1, 6)):
            got = _signal(rng, f"M{m}S{s}", size, used)
            if got is None:
                continue
            for part in got.split("\n"):
                if part.startswith("__FLOAT__"):
                    _, name, kind = part.split()
                    floats.append(f"SIG_VALTYPE_ {raw_id} {name} : {kind};")
                else:
                    lines.append(part)
            if rng.random() < 0.2 and "@1+" in got and "(1,0)" in got:
                vals.append(f'VAL_ {raw_id} M{m}S{s} 0 "off" 1 "on" ;')
        lines.append("")
    # one simple multiplexed message
    lines += [
        "BO_ 1792 Mux: 8 X",
        ' SG_ Sel M : 0|8@1+ (1,0) [0|0] "" X',
        ' SG_ A m0 : 8|16@1- (1,0) [0|0] "" X',
        ' SG_ B m1 : 8|16@0+ (0.1,0) [0|0] "" X',
        ' SG_ C m1 : 32|8@1+ (1,0) [0|0] "" X',
        ' SG_ Always : 56|8@1+ (1,0) [0|0] "" X',
        "",
        # extended multiplexing: two switches, so SG_MUL_VAL_ says who depends on whom
        "BO_ 1793 ExtMux: 8 X",
        ' SG_ S0 M : 0|2@1+ (1,0) [0|0] "" X',
        ' SG_ S1 m0M : 2|2@1+ (1,0) [0|0] "" X',
        ' SG_ S2 m1 : 8|8@1+ (1,0) [0|0] "" X',
        ' SG_ S3 m2 : 8|8@1- (1,0) [0|0] "" X',
        ' SG_ S4 m1 : 16|8@1+ (1,0) [0|0] "" X',
        "",
        # a switch whose values are named (VAL_) but which multiplexes no signal
        "BO_ 1794 Named: 2 X",
        ' SG_ Mode M : 0|8@1+ (1,0) [0|0] "" X',
        ' SG_ Rest : 8|8@1+ (1,0) [0|0] "" X',
        "",
        'BA_DEF_ BO_ "GenMsgSendType" STRING ;',
        'BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;',
        'BA_DEF_DEF_ "GenMsgSendType" "Cyclic";',
        'BA_DEF_DEF_ "GenMsgCycleTime" 0;',
        'BA_ "GenMsgSendType" BO_ 1793 "Cyclic";',
        'BA_ "GenMsgCycleTime" BO_ 1793 20;',
        "SG_MUL_VAL_ 1793 S1 S0 0-0;",
        "SG_MUL_VAL_ 1793 S2 S1 1-1;",
        "SG_MUL_VAL_ 1793 S3 S1 2-3;",
        "SG_MUL_VAL_ 1793 S4 S1 1-1, 3-3;",
        'VAL_ 1794 Mode 0 "off" 1 "on" ;',
    ]
    return "\n".join(lines + floats + vals) + "\n"


def _same(ours: Any, theirs: Any) -> bool:
    if ours is None or theirs is None:
        return ours is theirs
    if set(ours) != set(theirs):
        return False
    for k, a in ours.items():
        b = theirs[k]
        if type(a) is not type(b):
            return False
        if isinstance(a, float) and math.isnan(a):
            if not math.isnan(b):
                return False
        elif a != b:
            return False
    return True


def _theirs(db: Any, frame: Frame, raw: bool) -> dict[str, Any] | None:
    try:
        msg = db.get_message_by_frame_id(frame.can_id | (0x80000000 if frame.extended else 0))
    except KeyError:
        try:
            msg = db.get_message_by_frame_id(frame.can_id)
        except KeyError:
            return None
    if msg.is_extended_frame != frame.extended:
        return None
    try:
        values = msg.decode(frame.data, decode_choices=False, scaling=not raw)
    except Exception:  # cantools' DecodeError and friends: "can't decode"
        return None
    return dict(values)


def compare(text: str, seed: int, frames_per_message: int = 40) -> int:
    ours = load_dbc(text)
    theirs = cantools.database.load_string(text, database_format="dbc")
    assert sorted((m.frame_id, m.is_extended_frame, m.name, m.length) for m in theirs.messages) == [
        (m.frame_id, m.extended, m.name, m.length) for m in ours.messages
    ]
    by_key = {(m.frame_id, m.is_extended_frame): m for m in theirs.messages}
    rng = random.Random(seed)  # noqa: S311 - test data
    checked = 0
    for info in ours.messages:
        cycle = by_key[(info.frame_id, info.extended)].cycle_time
        assert info.cycle_time_ms == (float(cycle) if cycle else None)
        assert [s.name for s in info.signals] == [
            s.name for s in by_key[(info.frame_id, info.extended)].signals
        ]
        for _ in range(frames_per_message):
            extra = rng.choice([0, 0, 0, 3])
            data = rng.randbytes(info.length + extra)
            frame = Frame(0.0, info.frame_id, data, extended=info.extended, fd=len(data) > 8)
            for raw in (False, True):
                mine = ours.decode(frame, raw=raw)
                other = _theirs(theirs, frame, raw)
                assert _same(mine, other), (info.name, data.hex(), raw, mine, other)
                checked += 1
        short = Frame(0.0, info.frame_id, b"\x01" * (info.length - 1), extended=info.extended)
        if info.length:
            assert ours.decode(short) is None and _theirs(theirs, short, False) is None
    return checked


def test_the_corpus_dbc_decodes_like_cantools() -> None:
    assert compare((CORPUS / "ecu.dbc").read_text(encoding="utf-8"), seed=1) > 0


@pytest.mark.parametrize("seed", range(8))
def test_generated_dbcs_decode_like_cantools(seed: int) -> None:
    assert compare(generated_dbc(seed), seed) > 0
