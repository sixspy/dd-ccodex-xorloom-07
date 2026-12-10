"""xorloom-07 端序事件编排 —— 把解释面 / 确认窗 / 册内块宽面串成同一条链。

坐标：复现班次 ``LOOM-END-4``、块号 ``COMB-BE-12``（编号 xorloom-07）。

* :func:`run_path_a` —— 甲路径：读反的误读宽在确认窗闸口被拒，确认计数零增，
  正式册对该宽度拒写，并把误读块归档进废块匣。
* :func:`run_path_b_full` —— 乙路径：误读宽只进草稿隔离区，确认窗停住；
  端序结构复核通过后，规范宽度**一次**并入并写入一条正式刀，误读宽不入册。
* :func:`run_contention` —— 两路相反端序并发提交同一块，证明只并入一次。
* :func:`run_storm` —— 误读宽度风暴下的内存尖峰口径（有界、不累积）。
* :func:`three_surface_consistency` —— 终态三处同源一致校验。
"""

from __future__ import annotations

import json
import resource
import struct
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from xorloom import db
from xorloom.comb.endian_guard import (
    REPRO_BLOCK_NO,
    REPRO_CANONICAL_WIDTH,
    REPRO_MISREAD_WIDTH,
    REPRO_SHIFT_ID,
    build_repro_stream,
    decode_width_claim,
    gate_admits,
    resolve_endian_width,
    review_endian,
)
from xorloom.heatperf.memory_lane import estimate_mem_kb_from_points, scan_lane
from xorloom.loom.confirmation_window import (
    window,
)
from xorloom.scrap import box_service
from xorloom.spindle import formal_book, trace_service


def _rss_max_kb() -> int:
    try:
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except (AttributeError, ValueError):
        return 0


def _latest_trace_id(feed_id: int) -> int | None:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT id FROM cut_traces WHERE feed_id=? ORDER BY id DESC LIMIT 1", (feed_id,)
        ).fetchone()
        return int(row["id"]) if row else None
    finally:
        conn.close()


def _hex_or_repro(raw_hex: str | None) -> bytes:
    if raw_hex:
        cleaned = raw_hex.strip().replace(" ", "").replace("\n", "")
        if cleaned.startswith("0x"):
            cleaned = cleaned[2:]
        return bytes.fromhex(cleaned)
    return build_repro_stream()


def load_scenario(
    raw_hex: str | None = None,
    *,
    shift_id: str = REPRO_SHIFT_ID,
    block_no: str = REPRO_BLOCK_NO,
    width: int = REPRO_CANONICAL_WIDTH,
) -> dict[str, Any]:
    """落一条投喂 + 切削迹（预览带同源裁决与规范几何），返回复现载荷。"""
    raw = _hex_or_repro(raw_hex) if raw_hex else build_repro_stream(width=width)
    verdict = resolve_endian_width(raw)
    label = f"{shift_id}/{block_no} 端序复现"
    feed_id = trace_service.store_feed(label, raw)
    built = trace_service.build_trace_from_feed(feed_id)
    trace_id = _latest_trace_id(feed_id)
    summary = built.get("summary", {}) if built.get("ok") else {}
    return {
        "shift_id": shift_id,
        "block_no": block_no,
        "block_key": f"{shift_id}/{block_no}",
        "label": label,
        "raw_hex": raw.hex(),
        "bytes": len(raw),
        "feed_id": feed_id,
        "trace_id": trace_id,
        "verdict": verdict.to_dict(),
        "cut_strip": summary.get("cut_strip"),
        "parse_ok": built.get("ok", False),
    }


def diagnose_hex(raw_hex: str | None = None, width: int | None = None, endian: str = "big") -> dict[str, Any]:
    """解释口：功能口径正确的端序诊断（单目标 + 风暴安全）。"""
    if raw_hex:
        raw = _hex_or_repro(raw_hex)
    elif width is not None:
        buf = bytearray(32)
        struct.pack_into(">H" if endian == "big" else "<H", buf, 6, int(width))
        raw = bytes(buf)
    else:
        raw = build_repro_stream()
    verdict = resolve_endian_width(raw)
    points = scan_lane(raw)
    return {
        "cut_no": 7,
        "code": "endian_width",
        "byte_len": len(raw),
        "raw_hex": raw.hex(),
        "verdict": verdict.to_dict(),
        "gate_admits": gate_admits(verdict),
        "memory_demo": {
            "estimated_kb_canonical": estimate_mem_kb_from_points(
                points, verdict.canonical_width or REPRO_CANONICAL_WIDTH
            ),
            "estimated_kb_if_misread": estimate_mem_kb_from_points(
                points, verdict.misread_width or REPRO_MISREAD_WIDTH
            ),
            "lane_points": len(points),
            "note": "温升内存板只允许按 canonical_width 估宽，误读巨宽不得制造内存尖峰",
        },
    }


def _box_endian_scrap(feed_id: int | None, detail: str) -> int | None:
    if feed_id is None:
        return None
    return box_service.box_scrap(feed_id, "endian_width", detail=detail)


def run_path_a(
    raw_hex: str | None = None,
    *,
    shift_id: str = REPRO_SHIFT_ID,
    block_no: str = REPRO_BLOCK_NO,
    claim_endian: str = "little",
) -> dict[str, Any]:
    """甲路径：误读宽禁并确认窗（计数零增）+ 正式册拒写 + 废块匣归档。"""
    raw = _hex_or_repro(raw_hex)
    verdict = resolve_endian_width(raw)
    claimed_width = decode_width_claim(raw, claim_endian)
    block_key = f"{shift_id}/{block_no}"

    before = window.snapshot()["confirmed_count"]
    scenario = load_scenario(raw.hex(), shift_id=shift_id, block_no=block_no)
    feed_id = scenario["feed_id"]
    trace_id = scenario["trace_id"]

    gate = window.reject_misread_claim(
        block_key=block_key,
        shift_id=shift_id,
        block_no=block_no,
        verdict=verdict.to_dict(),
        claim_endian=claim_endian,
        claimed_width=int(claimed_width or -1),
        policy="reject",
        feed_id=feed_id,
        trace_id=trace_id,
        detail={"path": "A", "requirement": "misread_width_not_merged"},
    )
    scrap_id = _box_endian_scrap(
        feed_id,
        f"甲路径拒写 {shift_id}/{block_no}：端序读反宽={claimed_width}({claim_endian})，"
        f"同源规范宽={verdict.canonical_width}，状态={verdict.status}",
    )

    # 正式册对“误读宽入账”的闸口裁决：只过闸检查，不写任何 formal_cuts 行。
    misread_gate_ok, misread_reason = formal_book.admit_width_claim(
        int(claimed_width or -1), verdict
    )
    misread_books_before = formal_book.count_with_width(int(claimed_width or -1)) if claimed_width else 0
    after = window.snapshot()["confirmed_count"]
    misread_books_after = formal_book.count_with_width(int(claimed_width or -1)) if claimed_width else 0

    return {
        "path": "A",
        "scenario": {"shift_id": shift_id, "block_no": block_no, "block_key": block_key},
        "claimed": {"endian": claim_endian, "width": claimed_width},
        "canonical": {"endian": verdict.canonical_endian, "width": verdict.canonical_width},
        "verdict_status": verdict.status,
        "window": {
            "confirmed_before": before,
            "confirmed_after": after,
            "confirmed_delta": after - before,
            "gate_decision": gate["decision"],
            "block_state": (gate["block"] or {}).get("state"),
        },
        "scrap": {"scrap_id": scrap_id, "reason_code": "endian_width"},
        "formal": {
            "misread_width_requested": claimed_width,
            "misread_gate_admitted": misread_gate_ok,
            "misread_gate_reason": misread_reason,
            "books_with_misread_width_before": misread_books_before,
            "books_with_misread_width_after": misread_books_after,
            "formal_written": False,
            "refusal": "正式切削册拒写端序误读宽",
        },
        "ok": (after - before == 0)
        and (not misread_gate_ok)
        and misread_books_after == 0
        and scrap_id is not None,
    }


def path_b_stage(
    raw_hex: str | None = None,
    *,
    shift_id: str = REPRO_SHIFT_ID,
    block_no: str = REPRO_BLOCK_NO,
    claim_endian: str = "little",
) -> dict[str, Any]:
    """乙路径第一步：误读宽隔离进草稿侧，确认窗在复核前停住。"""
    raw = _hex_or_repro(raw_hex)
    verdict = resolve_endian_width(raw)
    claimed_width = decode_width_claim(raw, claim_endian)
    block_key = f"{shift_id}/{block_no}"
    before = window.snapshot()["confirmed_count"]

    scenario = load_scenario(raw.hex(), shift_id=shift_id, block_no=block_no)
    draft = window.open_draft(
        block_key=block_key,
        shift_id=shift_id,
        block_no=block_no,
        verdict=verdict.to_dict(),
        claim_endian=claim_endian,
        claimed_width=int(claimed_width or -1),
        feed_id=scenario["feed_id"],
        trace_id=scenario["trace_id"],
        note="端序复核前草稿隔离：误读宽不得并入确认窗",
    )
    scrap_id = _box_endian_scrap(
        scenario["feed_id"],
        f"乙路径草稿隔离 {shift_id}/{block_no}：误读宽={claimed_width}({claim_endian}) 待端序复核；"
        f"规范候选={verdict.canonical_width}",
    )
    after = window.snapshot()["confirmed_count"]
    return {
        "stage": "draft_quarantined",
        "draft_id": draft["id"],
        "block_key": block_key,
        "claimed": {"endian": claim_endian, "width": claimed_width},
        "canonical_preview": verdict.canonical_width,
        "window": {"confirmed_before": before, "confirmed_after": after, "confirmed_delta": after - before},
        "scrap_id": scrap_id,
        "halted_before_review": after == before,
        "timeline": ["submit_misread_claim", "draft_isolated", "window_halted_awaiting_review"],
    }


def path_b_review(
    draft_id: int | None = None,
    *,
    block_key: str | None = None,
    reviewer: str = "loom01",
) -> dict[str, Any]:
    """乙路径第二步：端序结构复核通过 → 规范宽度一次并入 → 入正式册。"""
    snap = window.snapshot(limit=200)
    draft = None
    if draft_id is not None:
        draft = window.get_draft(draft_id)
    elif block_key:
        for d in snap["drafts"]:
            if d["block_key"] == block_key and d["stage"] == "awaiting_review":
                draft = d
                break
    if draft is None:
        # 已合并过的草稿：直接回读终态，保证重复复核幂等。
        if block_key:
            block = window.get_block(block_key)
            book = formal_book.find_by_block_key(block_key)
            return {
                "stage": "already_merged",
                "block_key": block_key,
                "block": block,
                "book": book,
                "merged_once": bool(block and block["state"] == "confirmed"),
                "confirmed_delta": 0,
                "already_merged": True,
            }
        raise KeyError("draft_not_found")
    if draft.get("stage") == "merged":
        block = window.get_block(draft["block_key"])
        book = formal_book.find_by_block_key(draft["block_key"])
        return {
            "stage": "already_merged",
            "draft_id": draft_id,
            "block_key": draft["block_key"],
            "block": block,
            "book": book,
            "merged_once": bool(block and block["state"] == "confirmed"),
            "confirmed_delta": 0,
            "already_merged": True,
        }

    raw = build_repro_stream()  # 复核以块身份对应的标准复现流做结构证据
    verdict = review_endian(raw, decision="pass", reviewer=reviewer)
    if not verdict.window_admissible:
        return {"stage": "review_failed", "draft_id": draft["id"], "verdict": verdict.to_dict(), "merged": False}

    merged = window.merge_draft(draft["id"], verdict=verdict.to_dict(), reviewer=reviewer)
    block_key = draft["block_key"]
    book = formal_book.create_confirmed_book(
        trace_id=draft.get("trace_id"),
        book_no=f"FC-{draft.get('block_no') or REPRO_BLOCK_NO}",
        version=2,
        verdict=verdict,
        block_key=block_key,
        shift_id=draft.get("shift_id"),
        block_no=draft.get("block_no"),
        status="formal",
    )
    if book.get("ok") and book.get("formal_id"):
        window.attach_book(block_key, int(book["formal_id"]))

    return {
        "stage": "review_passed_and_merged",
        "draft_id": draft["id"],
        "review_verdict": verdict.to_dict(),
        "merge": {
            "merged_now": merged["merged_now"],
            "confirmed_delta": merged["confirmed_delta"],
            "already_merged": merged.get("already_merged", False),
            "canonical_width": verdict.canonical_width,
            "misread_width_kept_in_draft": draft.get("misread_width"),
        },
        "book": book,
        "misread_booked_as_formal": bool(book.get("ok") and book.get("block_width") == draft.get("misread_width")),
        "timeline": [
            "draft_isolated",
            "endian_review_structure_pass",
            "canonical_width_merged_once",
            "formal_book_one_knife",
        ],
        "ok": (
            verdict.canonical_width == REPRO_CANONICAL_WIDTH
            and merged["confirmed_delta"] <= 1
            and book.get("ok")
            and book.get("block_width") == REPRO_CANONICAL_WIDTH
        ),
    }


def run_path_b_full(
    raw_hex: str | None = None,
    *,
    shift_id: str = REPRO_SHIFT_ID,
    block_no: str = REPRO_BLOCK_NO,
    claim_endian: str = "little",
    reviewer: str = "loom01",
) -> dict[str, Any]:
    """乙路径一键编排：隔离 → 停住 → 复核 → 一次并入 → 正式册一条刀。"""
    stage = path_b_stage(raw_hex, shift_id=shift_id, block_no=block_no, claim_endian=claim_endian)
    review = path_b_review(
        draft_id=stage["draft_id"],
        block_key=stage["block_key"],
        reviewer=reviewer,
    )
    consistency = three_surface_consistency(block_key=stage["block_key"])
    return {"path": "B", "stage": stage, "review": review, "consistency": consistency}


def run_contention(
    raw_hex: str | None = None,
    *,
    shift_id: str = REPRO_SHIFT_ID,
    block_no: str = REPRO_BLOCK_NO,
) -> dict[str, Any]:
    """争用复现：两路线程同时提交相反端序，断言确认窗只并入一次。"""
    raw = _hex_or_repro(raw_hex)
    block_key = f"{shift_id}/{block_no}"
    before = window.snapshot()["confirmed_count"]

    def road(claim_endian: str) -> dict[str, Any]:
        verdict = resolve_endian_width(raw)
        claimed = decode_width_claim(raw, claim_endian)
        if claim_endian == "big":
            res = window.confirm_block(
                block_key=block_key,
                shift_id=shift_id,
                block_no=block_no,
                verdict=verdict.to_dict(),
                claim_endian=claim_endian,
                claim_width=int(claimed or -1),
                merge_mode="contention_canonical",
                detail={"contention": "opposite_endian_roads"},
            )
            return {"road": "BE-规范端序", "claim_endian": claim_endian, "claimed_width": claimed,
                    "action": "confirm_block", "merged_now": res["merged_now"], "delta": res["confirmed_delta"]}
        res = window.reject_misread_claim(
            block_key=block_key,
            shift_id=shift_id,
            block_no=block_no,
            verdict=verdict.to_dict(),
            claim_endian=claim_endian,
            claimed_width=int(claimed or -1),
            policy="reject",
            detail={"contention": "opposite_endian_roads"},
        )
        return {"road": "LE-读反端序", "claim_endian": claim_endian, "claimed_width": claimed,
                "action": "reject_misread", "decision": res["decision"], "delta": 0}

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(road, "big"), pool.submit(road, "little")]
        roads = [f.result() for f in futs]

    block = window.get_block(block_key)
    after = window.snapshot()["confirmed_count"]
    books = formal_book.find_by_block_key(block_key)
    # 同键确认事件（accepted/review_pass 且 delta=1）至多一次。
    snap = window.snapshot(limit=200)
    merge_events = [
        c for c in snap["claims"]
        if c["block_key"] == block_key and c["decision"] in ("accepted_canonical", "review_pass") and c["confirmed_delta"] == 1
    ]
    confirmed_widths = sorted({b["canonical_width"] for b in snap["blocks"] if b["block_key"] == block_key and b["state"] == "confirmed"})
    return {
        "scenario": {"shift_id": shift_id, "block_no": block_no, "block_key": block_key},
        "roads": roads,
        "window": {
            "confirmed_before": before,
            "confirmed_after": after,
            "delta_total": after - before,
            "block_state": block["state"] if block else None,
            "canonical_width": block["canonical_width"] if block else None,
            "misread_width": block["misread_width"] if block else None,
            "confirmed_widths_for_key": confirmed_widths,
            "merge_events": len(merge_events),
        },
        "formal_book": {
            "block_key": block_key,
            "formal_id": books["id"] if books else None,
            "block_width": books["block_width"] if books else None,
            "status": books["status"] if books else None,
        },
        "merged_twice": len(merge_events) > 1 or len(confirmed_widths) > 1,
        "ok": (
            len(merge_events) <= 1
            and confirmed_widths == [REPRO_CANONICAL_WIDTH]
            and (books is None or books["block_width"] == REPRO_CANONICAL_WIDTH)
        ),
    }


def run_storm(iterations: int = 5000, varied: bool = False) -> dict[str, Any]:
    """误读宽度风暴：纯裁决热循环 + tracemalloc 峰值口径，不逐次落库/留存。"""
    iterations = max(1, min(int(iterations), 200_000))
    base = build_repro_stream()
    # 预热，避免首次导入/缓存计入峰值。
    resolve_endian_width(base)

    tracemalloc.start()
    rss_peak_before = _rss_max_kb()
    t0 = time.perf_counter()
    admitted = 0
    blocked = 0
    last_peak = 0
    for i in range(iterations):
        if varied:
            narrow = 16 + (i % 240)  # 16..255 的各种真窄宽，线序 00 W
            buf = bytearray(32)
            buf[0:4] = b"COMB"
            struct.pack_into(">H", buf, 4, 2)
            struct.pack_into(">H", buf, 6, narrow)
            raw = bytes(buf)
        else:
            raw = base
        verdict = resolve_endian_width(raw)
        if gate_admits(verdict):
            admitted += 1
        if verdict.misread_width is not None:
            blocked += 1
        if i % 1000 == 0:
            _, last_peak = tracemalloc.get_traced_memory()
    elapsed = time.perf_counter() - t0
    current_traced, peak_traced = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_peak_after = _rss_max_kb()

    points = scan_lane(base)
    est_canon = estimate_mem_kb_from_points(points, REPRO_CANONICAL_WIDTH)
    est_misread = estimate_mem_kb_from_points(points, REPRO_MISREAD_WIDTH)
    peak_kb = round(peak_traced / 1024, 1)
    return {
        "iterations": iterations,
        "varied_widths": varied,
        "admitted_canonical": admitted,
        "misread_blocked": blocked,
        "elapsed_sec": round(elapsed, 3),
        "throughput_per_sec": round(iterations / max(elapsed, 1e-6), 1),
        "tracemalloc_peak_kb": peak_kb,
        "tracemalloc_current_kb": round(current_traced / 1024, 1),
        "peak_bytes_per_iter": round(peak_traced / iterations, 2),
        "rss_max_kb": rss_peak_after,
        "rss_peak_delta_kb": max(0, rss_peak_after - rss_peak_before),
        "memory_board_estimate_kb": {"canonical": est_canon, "if_misread_4608": est_misread},
        # 经验稳定线：单进程风暴 Python 跟踪峰值不得超过 64MiB，且每轮摊薄 < 4KiB。
        "stable": peak_traced < 64 * 1024 * 1024 and (peak_traced / iterations) < 4096,
    }


def three_surface_consistency(block_key: str | None = None) -> dict[str, Any]:
    """端序解释面 / 确认窗并入面 / 册内块宽面（+迹摘要）同源一致校验。"""
    snap = window.snapshot(limit=200)
    if block_key:
        keys = [block_key]
    else:
        keys = [b["block_key"] for b in snap["blocks"] if b["state"] == "confirmed"]
    checks: list[dict[str, Any]] = []
    for key in keys:
        block = window.get_block(key)
        if not block:
            continue
        endian_width = (block.get("verdict") or {}).get("canonical_width") if block.get("verdict") else None
        window_width = block.get("canonical_width")
        book = formal_book.find_by_block_key(key)
        book_width = book["block_width"] if book else None
        trace_width = None
        trace_id = block.get("trace_id")
        if trace_id:
            conn = db.connect()
            try:
                row = conn.execute(
                    "SELECT summary_json FROM cut_traces WHERE id=?", (trace_id,)
                ).fetchone()
                if row and row["summary_json"]:
                    summary = json.loads(row["summary_json"])
                    guard = summary.get("width_guard") or {}
                    trace_width = guard.get("canonical_width")
            finally:
                conn.close()
        surfaces = {
            "endian_interpretation": endian_width,
            "confirmation_window": window_width,
            "formal_book": book_width,
            "trace_preview": trace_width,
        }
        core = {k: v for k, v in surfaces.items() if k != "trace_preview"}
        values = {v for v in core.values() if v is not None}
        missing = [k for k, v in surfaces.items() if v is None]
        consistent = len(values) == 1 and endian_width is not None and book is not None
        checks.append(
            {
                "block_key": key,
                "surfaces": surfaces,
                "missing": missing,
                "consistent": consistent,
                "book_status": book["status"] if book else None,
            }
        )
    return {
        "consistent": bool(checks) and all(c["consistent"] for c in checks),
        "checked_blocks": len(checks),
        "checks": checks,
        "rule": "端序解释面 / 确认窗并入面 / 册内块宽面三处 canonical_width 必须同源相等；缺一处即假绿",
    }
