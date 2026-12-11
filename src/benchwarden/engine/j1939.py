"""J1939 29-bit identifiers (ENGINE_SPEC §4, RT-ENG-6).

Built in: priority, PGN, source address and the PDU format of any extended identifier. SPNs are
decoded only from a J1939 DBC the user supplies (`decode.DbcSet`); BenchWarden ships no SPN
definitions (they are SAE-licensed).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from benchwarden.analysis.errors import AnalysisError

MAX_EXT_ID = 0x1FFFFFFF
PDU2_MIN_PF = 240  # PDU format 240 to 255: broadcast (PDU2), the PS byte is a group extension


@dataclass(frozen=True, slots=True)
class J1939Id:
    """The fields of one 29-bit J1939 identifier."""

    priority: int
    extended_data_page: int
    data_page: int
    pdu_format: int
    pdu_specific: int
    source_address: int
    pgn: int
    pdu: Literal["PDU1", "PDU2"]
    destination_address: int | None  # PDU1 only: the PS byte; None for broadcast PDU2

    def to_dict(self) -> dict[str, Any]:
        return {
            "priority": self.priority,
            "edp": self.extended_data_page,
            "dp": self.data_page,
            "pf": self.pdu_format,
            "ps": self.pdu_specific,
            "sa": self.source_address,
            "pgn": self.pgn,
            "pdu": self.pdu,
            "da": self.destination_address,
        }


def pgn_of(can_id: int) -> int:
    """The parameter group number of a 29-bit identifier (PDU1: without the destination)."""
    pf = (can_id >> 16) & 0xFF
    ps = (can_id >> 8) & 0xFF
    page = (can_id >> 24) & 0x3  # EDP and DP
    return (page << 16) | (pf << 8) | (ps if pf >= PDU2_MIN_PF else 0)


def decode_j1939_id(can_id: int) -> J1939Id:
    """The J1939 fields of `can_id`. Raises AnalysisError for a value outside 29 bits."""
    if not 0 <= can_id <= MAX_EXT_ID:
        raise AnalysisError(
            f"0x{can_id:X} is not a 29-bit identifier.",
            hint="J1939 uses extended CAN identifiers (0 to 0x1FFFFFFF).",
        )
    pf = (can_id >> 16) & 0xFF
    ps = (can_id >> 8) & 0xFF
    pdu1 = pf < PDU2_MIN_PF
    return J1939Id(
        priority=(can_id >> 26) & 0x7,
        extended_data_page=(can_id >> 25) & 0x1,
        data_page=(can_id >> 24) & 0x1,
        pdu_format=pf,
        pdu_specific=ps,
        source_address=can_id & 0xFF,
        pgn=pgn_of(can_id),
        pdu="PDU1" if pdu1 else "PDU2",
        destination_address=ps if pdu1 else None,
    )
