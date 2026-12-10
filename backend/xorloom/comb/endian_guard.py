"""第 7 刀主线 —— 端序块宽误读禁并确认窗（端序解释面 / 唯一真值源）。

帧机理约定（见 CUTS.md 与 comb.parser.build_header_bytes）：

* COMB 头固定 32 字节，块宽字段位于 ``header[6:8]``，线序为**大端** ``>H``；
* 两个字节的宽字段若被按相反端序解读，窄块（如 ``00 12`` = 18）会被看成
  巨块（``12 00`` 反序读成 0x1200 = 4608，越过 MAX_BLOCK_WIDTH=4096）；
* 本模块是三处终态（端序解释面 / 确认窗并入面 / 册内块宽面）共用的唯一
  宽度裁决来源：任何下游都只能采用 ``EndianVerdict.canonical_width``，
  ``misread_width`` 永远只是被拦截的观测，不得并入确认窗、不得入账正式册。

内存口径：本模块只读取宽字段两个字节并做有界结构复核，**绝不**按解码宽度
分配 ``width`` 级缓冲（不 ``bytearray(width)``、不 ``[0] * width``），
因此误读宽度风暴下每次调用都是 O(1) 宽字段 + 有界记录扫描。
"""

from __future__ import annotations

import struct
from dataclasses import asdict, dataclass, field
from typing import Any

from xorloom.comb.constants import (
    HEADER_FIXED_WIDTH,
    MAX_TOOTH_INDEX,
    TOOTH_MAGIC,
)
from xorloom.comb.width import validate_block_width
from xorloom.comb.xor_lane import verify_record_parity

#: 复现班次与块号（任务坐标 xorloom-07 / LOOM-END-4 / COMB-BE-12）。
REPRO_SHIFT_ID = "LOOM-END-4"
REPRO_BLOCK_NO = "COMB-BE-12"
#: COMB-BE-12 的真窄宽：线序字节 00 12（大端 0x0012 = 18，满足 MIN_BLOCK_WIDTH=16）。
REPRO_CANONICAL_WIDTH = 0x0012  # 18
#: 端序读反后得到的巨宽：0x1200 = 4608 > MAX_BLOCK_WIDTH(4096)，与 50 字节缓冲常识相反。
REPRO_MISREAD_WIDTH = 0x1200  # 4608

ENDIAN_BIG = "big"
ENDIAN_LITTLE = "little"

#: 结构复核最多检查的记录条数，保证风暴/巨宽流下面的工作量有界。
STRUCTURE_REVIEW_MAX_RECORDS = 64


@dataclass(slots=True)
class WidthReading:
    endian: str
    width: int
    valid: bool
    reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class StructureReview:
    """按候选宽度走梳齿记录的结构证据。

    confirmed=True  至少一条 TOTH 记录魔数 + 校验带 + 字段全部自洽；
    confirmed=False 存在完整记录但没有一条自洽；
    confirmed=None  缓冲连一条完整候选记录都放不下（无法用结构佐证）。
    """

    candidate_width: int
    records_checked: int = 0
    valid_records: int = 0
    confirmed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class EndianVerdict:
    """端序裁决 —— 三处同源一致的唯一载体。"""

    ok: bool
    status: str
    bytes_hex: str
    be_width: int | None
    le_width: int | None
    canonical_width: int | None
    canonical_endian: str | None
    misread_width: int | None
    misread_endian: str | None
    misread_detected: bool
    review_required: bool
    expected_endian: str
    reasons: list[str] = field(default_factory=list)
    readings: dict[str, WidthReading] = field(default_factory=dict)
    structure: StructureReview | None = None
    reviewed: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": self.ok,
            "status": self.status,
            "bytes_hex": self.bytes_hex,
            "be_width": self.be_width,
            "le_width": self.le_width,
            "canonical_width": self.canonical_width,
            "canonical_endian": self.canonical_endian,
            "misread_width": self.misread_width,
            "misread_endian": self.misread_endian,
            "misread_detected": self.misread_detected,
            "review_required": self.review_required,
            "window_admissible": self.window_admissible,
            "expected_endian": self.expected_endian,
            "reasons": list(self.reasons),
            "readings": {k: r.to_dict() for k, r in self.readings.items()},
            "structure": self.structure.to_dict() if self.structure else None,
            "reviewed": self.reviewed,
        }
        return data

    @property
    def window_admissible(self) -> bool:
        """确认窗只接受已定论、无需复核的规范宽度。"""
        return (
            self.ok
            and not self.review_required
            and self.canonical_width is not None
            and self.canonical_endian in (ENDIAN_BIG, ENDIAN_LITTLE)
        )


def read_width_pair(buf: bytes) -> tuple[int | None, int | None]:
    """读取 header[6:8] 的大端/小端两种解读；不足 8 字节返回 (None, None)。"""
    if len(buf) < 8:
        return None, None
    return struct.unpack_from(">H", buf, 6)[0], struct.unpack_from("<H", buf, 6)[0]


def decode_width_claim(buf: bytes, endian: str) -> int | None:
    """按调用方声称的端序解码宽字段（端序争用两路各自的读法）。"""
    be, le = read_width_pair(buf)
    if be is None:
        return None
    return be if endian == ENDIAN_BIG else le


def structure_review_width(buf: bytes, width: int) -> StructureReview:
    """用候选块宽游标走梳齿区，检查 TOTH 魔数 / 异或校验带 / 字段自洽。

    不按 width 分配内存：仅在 ``off + width <= len(buf)`` 时切片，
    巨宽候选在小缓冲上循环零次，天然有界。
    """
    review = StructureReview(candidate_width=int(width))
    if width <= 0 or len(buf) < HEADER_FIXED_WIDTH:
        review.confirmed = None
        return review
    off = HEADER_FIXED_WIDTH
    saw_complete = False
    while off + width <= len(buf):
        chunk = buf[off : off + width]
        review.records_checked += 1
        if chunk[:4] == TOOTH_MAGIC:
            saw_complete = True
            parity_ok = verify_record_parity(chunk)
            cut_seq, tooth_no, payload_decl = struct.unpack(">HHH", chunk[4:10])
            fields_sane = tooth_no <= MAX_TOOTH_INDEX and payload_decl <= max(0, width - 11)
            if parity_ok and fields_sane:
                review.valid_records += 1
        off += width
        if review.records_checked >= STRUCTURE_REVIEW_MAX_RECORDS:
            break
    if review.valid_records > 0:
        review.confirmed = True
    elif saw_complete:
        review.confirmed = False
    else:
        review.confirmed = None
    return review


def _reading(endian: str, width: int, cap: int) -> WidthReading:
    ok, reason = validate_block_width(width, buffer_cap=cap)
    return WidthReading(endian=endian, width=width, valid=ok, reason=reason)


def resolve_endian_width(
    buf: bytes,
    expected_endian: str = ENDIAN_BIG,
    buffer_cap: int | None = None,
    structural_review: bool = True,
) -> EndianVerdict:
    """对一条 COMB 流做端序裁决，返回唯一规范宽度与被拦截的误读宽度。

    主链路不变量：**端序读反的块宽（misread_*）永远不是 canonical_width**，
    下游确认窗 / 迹预览 / 正式册只允许使用 canonical_width。
    """
    cap = len(buf) if buffer_cap is None else buffer_cap
    be, le = read_width_pair(buf)
    if be is None or le is None:
        return EndianVerdict(
            ok=False,
            status="header_short",
            bytes_hex=buf[6:8].hex() if len(buf) >= 6 else buf.hex(),
            be_width=None,
            le_width=None,
            canonical_width=None,
            canonical_endian=None,
            misread_width=None,
            misread_endian=None,
            misread_detected=False,
            review_required=True,
            expected_endian=expected_endian,
            reasons=["header_too_short"],
        )

    readings = {
        ENDIAN_BIG: _reading(ENDIAN_BIG, be, cap),
        ENDIAN_LITTLE: _reading(ENDIAN_LITTLE, le, cap),
    }
    expected_key = expected_endian if expected_endian in readings else ENDIAN_BIG
    swap_key = ENDIAN_LITTLE if expected_key == ENDIAN_BIG else ENDIAN_BIG
    exp_reading = readings[expected_key]
    swap_reading = readings[swap_key]
    pair_hex = buf[6:8].hex()
    reasons: list[str] = []

    structure: StructureReview | None = None
    if structural_review:
        structure = structure_review_width(buf, exp_reading.width)

    # 1) 帧规范端序（默认大端）读数自洽 —— COMB-BE-12 正属此情形。
    if exp_reading.valid:
        canonical_width = exp_reading.width
        misread_detected = (
            swap_reading.width != canonical_width and not swap_reading.valid
        )
        misread_width = swap_reading.width if misread_detected else None
        misread_endian = swap_key if misread_detected else None
        if misread_detected:
            reasons.append("endian_width")
            reasons.append(swap_reading.reason or "width_invalid")
        structure_ok = structure is None or structure.confirmed is not False
        if not structure_ok:
            # 头宽合法但梳齿结构全部对不上：不能直接放行，转端序复核。
            return EndianVerdict(
                ok=False,
                status="structure_mismatch_review",
                bytes_hex=pair_hex,
                be_width=be,
                le_width=le,
                canonical_width=None,
                canonical_endian=None,
                misread_width=exp_reading.width,
                misread_endian=expected_key,
                misread_detected=False,
                review_required=True,
                expected_endian=expected_key,
                reasons=reasons + ["tooth_structure_mismatch"],
                readings=readings,
                structure=structure,
            )
        return EndianVerdict(
            ok=True,
            status=f"canonical_{expected_key}_endian",
            bytes_hex=pair_hex,
            be_width=be,
            le_width=le,
            canonical_width=canonical_width,
            canonical_endian=expected_key,
            misread_width=misread_width,
            misread_endian=misread_endian,
            misread_detected=misread_detected,
            review_required=False,
            expected_endian=expected_key,
            reasons=reasons,
            readings=readings,
            structure=structure,
        )

    # 2) 规范端序读数非法，但反端序读数合法 —— 真正的端序歧义，必须停住复核。
    if swap_reading.valid:
        reasons.append("endian_width")
        reasons.append(exp_reading.reason or "width_invalid")
        return EndianVerdict(
            ok=False,
            status="swap_requires_review",
            bytes_hex=pair_hex,
            be_width=be,
            le_width=le,
            canonical_width=None,
            canonical_endian=None,
            misread_width=exp_reading.width,
            misread_endian=expected_key,
            misread_detected=True,
            review_required=True,
            expected_endian=expected_key,
            reasons=reasons,
            readings=readings,
            structure=structure,
        )

    # 3) 两种解读都不合法 —— 块宽本身畸形，拒绝。
    reasons.extend([exp_reading.reason or "width_invalid", swap_reading.reason or "width_invalid"])
    return EndianVerdict(
        ok=False,
        status="width_invalid",
        bytes_hex=pair_hex,
        be_width=be,
        le_width=le,
        canonical_width=None,
        canonical_endian=None,
        misread_width=None,
        misread_endian=None,
        misread_detected=False,
        review_required=False,
        expected_endian=expected_key,
        reasons=list(dict.fromkeys(reasons)),
        readings=readings,
        structure=structure,
    )


def review_endian(
    buf: bytes,
    decision: str = "pass",
    reviewer: str = "loom01",
) -> EndianVerdict:
    """乙路径的端序复核：用结构证据在两种端序间定论。

    ``decision="pass"`` 时只有拿到结构佐证（或至少唯一合法读数）的候选
    才能成为 canonical；被读反的巨宽永远不会被复核通过。
    """
    base = resolve_endian_width(buf, structural_review=True)
    if base.window_admissible:
        base.reviewed = True
        return base
    if decision != "pass":
        base.status = "review_rejected"
        base.review_required = True
        base.reasons.append(f"review_{decision}")
        return base

    # 在两个候选里找结构自洽者。
    candidates: list[tuple[str, int]] = []
    for key in (ENDIAN_BIG, ENDIAN_LITTLE):
        reading = base.readings.get(key)
        if reading and reading.valid:
            candidates.append((key, reading.width))
    for endian, width in candidates:
        review = structure_review_width(buf, width)
        if review.confirmed is True:
            return EndianVerdict(
                ok=True,
                status=f"review_confirmed_{endian}_endian",
                bytes_hex=base.bytes_hex,
                be_width=base.be_width,
                le_width=base.le_width,
                canonical_width=width,
                canonical_endian=endian,
                misread_width=base.be_width if endian == ENDIAN_LITTLE else base.le_width,
                misread_endian=ENDIAN_BIG if endian == ENDIAN_LITTLE else ENDIAN_LITTLE,
                misread_detected=True,
                review_required=False,
                expected_endian=base.expected_endian,
                reasons=base.reasons + [f"review_pass:{review.valid_records}_teeth:{reviewer}"],
                readings=base.readings,
                structure=review,
                reviewed=True,
            )
    # 没有结构佐证：若恰好只有一个合法读数，允许以宽度口径复核通过（仍记录复核人）。
    if len(candidates) == 1:
        endian, width = candidates[0]
        return EndianVerdict(
            ok=True,
            status=f"review_confirmed_{endian}_width_only",
            bytes_hex=base.bytes_hex,
            be_width=base.be_width,
            le_width=base.le_width,
            canonical_width=width,
            canonical_endian=endian,
            misread_width=base.be_width if endian == ENDIAN_LITTLE else base.le_width,
            misread_endian=ENDIAN_BIG if endian == ENDIAN_LITTLE else ENDIAN_LITTLE,
            misread_detected=True,
            review_required=False,
            expected_endian=base.expected_endian,
            reasons=base.reasons + [f"review_pass:width_only:{reviewer}"],
            readings=base.readings,
            structure=base.structure,
            reviewed=True,
        )
    base.status = "review_failed_no_evidence"
    base.reasons.append("review_no_structure_evidence")
    return base


def build_repro_stream(width: int = REPRO_CANONICAL_WIDTH, tooth_no: int = 12) -> bytes:
    """构造 COMB-BE-12 复现流：标准大端窄块 + 一条自洽 TOTH 齿记录。"""
    from xorloom.comb.parser import build_header_bytes, build_tooth_record

    header = build_header_bytes(version=2, block_width=width, spindle_id=9012)
    tooth = build_tooth_record(width, cut_seq=7, tooth_no=tooth_no, payload=b"BE12")
    return header + tooth


def gate_admits(verdict: EndianVerdict | dict[str, Any]) -> bool:
    """确认窗并入闸：只有同源裁决给出的规范宽度可并入。"""
    if isinstance(verdict, EndianVerdict):
        return verdict.window_admissible
    return bool(
        verdict.get("ok")
        and not verdict.get("review_required")
        and verdict.get("canonical_width") is not None
    )
