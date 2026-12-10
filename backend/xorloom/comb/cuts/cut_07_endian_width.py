"""第 7 刀 xorloom-07：端序块宽误读禁并确认窗。

复现坐标：班次 ``LOOM-END-4``、块号 ``COMB-BE-12``。
线序宽字段 ``00 12``：大端规范宽 18（窄块），反端序误读为 4608（巨块，
越过 MAX_BLOCK_WIDTH=4096）。本路由暴露端序解释口与确认窗甲/乙路径、
争用、风暴、三处同源校验；母仓 ``POST /api/cuts/07/run`` 仍按十五刀
约定保持 ``pending``，不直接写正式册。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from xorloom.cut_registry import cut_meta, record_pending
from xorloom.loom import endian_case
from xorloom.loom.confirmation_window import window

router = APIRouter(tags=["cuts"])

REPRO = {
    "task_id": "xorloom-07",
    "shift_id": "LOOM-END-4",
    "block_no": "COMB-BE-12",
    "width_field_hex": "0012",
    "canonical_width_be": 18,
    "misread_width_le": 4608,
    "main_link": "端序块宽误读禁并确认窗",
}


class CutPayload(BaseModel):
    sample_hex: str | None = Field(default=None, description="可选样例十六进制流")
    note: str | None = None
    loom_id: int | None = None
    buffer_cap: int | None = None


class DiagnoseBody(BaseModel):
    raw_hex: str | None = None
    width: int | None = None
    endian: str = "big"


class ScenarioBody(BaseModel):
    raw_hex: str | None = None
    shift_id: str = REPRO["shift_id"]
    block_no: str = REPRO["block_no"]
    width: int = REPRO["canonical_width_be"]


class PathBody(BaseModel):
    raw_hex: str | None = None
    shift_id: str = REPRO["shift_id"]
    block_no: str = REPRO["block_no"]
    claim_endian: str = "little"


class ReviewBody(BaseModel):
    draft_id: int | None = None
    block_key: str | None = None
    reviewer: str = "loom01"


class StormBody(BaseModel):
    iterations: int = 5000
    varied: bool = False


class ConsistencyBody(BaseModel):
    block_key: str | None = None


@router.get("/api/cuts/07/info")
def cut_info() -> dict[str, Any]:
    meta = cut_meta(7)
    return {
        "cut": meta,
        "status": "active",
        "writes_formal": True,
        "formal_gated_by_endian": True,
        "repro": REPRO,
        "paths": {
            "A": "误读宽拒并确认窗：确认计数零增，正式册拒写，废块匣归档",
            "B": "误读宽草稿侧隔离 → 端序复核停住 → 复核通过一次并入 → 规范宽入正式册",
        },
        "endpoints": [
            "POST /api/cuts/07/diagnose",
            "GET  /api/cuts/07/window",
            "POST /api/cuts/07/reset",
            "POST /api/cuts/07/scenario/load",
            "POST /api/cuts/07/path-a",
            "POST /api/cuts/07/path-b",
            "POST /api/cuts/07/path-b/stage",
            "POST /api/cuts/07/path-b/review",
            "POST /api/cuts/07/contention",
            "POST /api/cuts/07/storm",
            "GET  /api/cuts/07/consistency",
        ],
        "hint": "端序块宽误读禁并确认窗；三处（解释面/并入面/册内宽面）同源一致",
    }


@router.post("/api/cuts/07/run")
def cut_run(body: CutPayload) -> dict[str, Any]:
    run_id = record_pending(7, body.model_dump())
    meta = cut_meta(7) or {}
    return {
        "status": "pending",
        "run_id": run_id,
        "cut_no": 7,
        "code": meta.get("code"),
        "title": meta.get("title"),
        "formal_mutated": False,
        "repro": REPRO,
        "hint": "大小端块宽误读禁并确认窗；实操走 /api/cuts/07/path-a|path-b",
    }


@router.post("/api/cuts/07/diagnose")
def cut_diagnose(body: DiagnoseBody) -> dict[str, Any]:
    return endian_case.diagnose_hex(raw_hex=body.raw_hex, width=body.width, endian=body.endian)


@router.get("/api/cuts/07/window")
def cut_window() -> dict[str, Any]:
    return window.snapshot()


@router.post("/api/cuts/07/reset")
def cut_window_reset() -> dict[str, Any]:
    return {"reset": True, **window.reset()}


@router.post("/api/cuts/07/scenario/load")
def cut_scenario_load(body: ScenarioBody) -> dict[str, Any]:
    return endian_case.load_scenario(
        raw_hex=body.raw_hex,
        shift_id=body.shift_id,
        block_no=body.block_no,
        width=body.width,
    )


@router.post("/api/cuts/07/path-a")
def cut_path_a(body: PathBody) -> dict[str, Any]:
    return endian_case.run_path_a(
        raw_hex=body.raw_hex,
        shift_id=body.shift_id,
        block_no=body.block_no,
        claim_endian=body.claim_endian,
    )


@router.post("/api/cuts/07/path-b/stage")
def cut_path_b_stage(body: PathBody) -> dict[str, Any]:
    return endian_case.path_b_stage(
        raw_hex=body.raw_hex,
        shift_id=body.shift_id,
        block_no=body.block_no,
        claim_endian=body.claim_endian,
    )


@router.post("/api/cuts/07/path-b/review")
def cut_path_b_review(body: ReviewBody) -> dict[str, Any]:
    return endian_case.path_b_review(
        draft_id=body.draft_id,
        block_key=body.block_key,
        reviewer=body.reviewer,
    )


@router.post("/api/cuts/07/path-b")
def cut_path_b(body: PathBody) -> dict[str, Any]:
    return endian_case.run_path_b_full(
        raw_hex=body.raw_hex,
        shift_id=body.shift_id,
        block_no=body.block_no,
        claim_endian=body.claim_endian,
    )


@router.post("/api/cuts/07/contention")
def cut_contention(body: PathBody) -> dict[str, Any]:
    return endian_case.run_contention(
        raw_hex=body.raw_hex,
        shift_id=body.shift_id,
        block_no=body.block_no,
    )


@router.post("/api/cuts/07/storm")
def cut_storm(body: StormBody) -> dict[str, Any]:
    return endian_case.run_storm(iterations=body.iterations, varied=body.varied)


@router.get("/api/cuts/07/consistency")
def cut_consistency_get(block_key: str | None = None) -> dict[str, Any]:
    return endian_case.three_surface_consistency(block_key=block_key)


@router.post("/api/cuts/07/consistency")
def cut_consistency(body: ConsistencyBody) -> dict[str, Any]:
    return endian_case.three_surface_consistency(block_key=body.block_key)


def diagnose_buffer(buf: bytes) -> dict[str, Any]:
    """供单元测试与沙箱调用的离线诊断钩（保留母仓 pending_only 契约）。

    对真实 COMB-BE-12 复现流额外附带完整端序裁决；对母仓探针短流
    ``b"\\x00\\x01COMB"`` 仍返回 ``pending_only=True`` 的基础形状。
    """
    base: dict[str, Any] = {
        "cut_no": 7,
        "code": "endian_width",
        "byte_len": len(buf),
        "pending_only": True,
    }
    if len(buf) >= 8:
        try:
            verdict = endian_case.resolve_endian_width(buf)
            base["endian"] = verdict.to_dict()
            base["canonical_width"] = verdict.canonical_width
            base["misread_width"] = verdict.misread_width
            base["window_admissible"] = verdict.window_admissible
        except Exception as exc:  # 诊断钩永不因畸形流抛出
            base["diagnose_error"] = str(exc)
    return base
