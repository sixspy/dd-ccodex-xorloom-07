"""xorloom-07 / LOOM-END-4 / COMB-BE-12 验收测试。

覆盖任务书的全部硬口径：

* 端序解释面：``00 12`` 大端规范宽 18（窄块），反端序误读 4608（巨块）；
* 甲路径：误读宽禁并确认窗、确认计数零增、正式册拒写、废块匣留痕；
* 乙路径：误读宽草稿侧隔离、复核前停住、结构复核通过后一次并入、
  误读宽不入正式册、重复复核幂等；
* 争用：两路相反端序并发，确认窗只并入一次；
* 三处同源：端序裁决 / 确认窗 / 正式册（+迹预览）canonical_width 一致；
* 风暴：20k 误读裁决内存峰值有界且不随轮次累积；
* HTTP 面：cut-07 新路由、母仓 run 仍 pending、投喂→迹预览几何用规范宽。
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from xorloom.app import create_app
from xorloom.comb.endian_guard import (
    REPRO_BLOCK_NO,
    REPRO_CANONICAL_WIDTH,
    REPRO_MISREAD_WIDTH,
    REPRO_SHIFT_ID,
    build_repro_stream,
    resolve_endian_width,
    review_endian,
)
from xorloom.comb.xor_lane import compute_lane_parity
from xorloom.loom import endian_case
from xorloom.loom.confirmation_window import window
from xorloom.scrap import box_service
from xorloom.spindle import formal_book, trace_service


@pytest.fixture(scope="module")
def client():
    return TestClient(create_app())


@pytest.fixture(scope="module")
def token(client):
    r = client.post("/api/auth/login", json={"username": "loom01", "password": "loom01"})
    assert r.status_code == 200
    return r.json()["token"]


def _unique_coords() -> tuple[str, str, str]:
    tag = uuid.uuid4().hex[:10]
    shift = f"LOOM-END-4-{tag}"
    block = f"COMB-BE-12-{tag}"
    return shift, block, f"{shift}/{block}"


# ---------------------------------------------------------------- 解释面
def test_repro_coordinates_are_narrow_vs_giant():
    stream = build_repro_stream()
    pair = stream[6:8]
    assert pair == b"\x00\x12"
    import struct

    assert struct.unpack(">H", pair)[0] == REPRO_CANONICAL_WIDTH == 18
    assert struct.unpack("<H", pair)[0] == REPRO_MISREAD_WIDTH == 4608
    assert REPRO_MISREAD_WIDTH > 4096  # 越过 MAX_BLOCK_WIDTH，与 50 字节缓冲常识相反
    assert len(stream) == 50


def test_guard_resolves_canonical_and_blocks_misread():
    verdict = resolve_endian_width(build_repro_stream())
    assert verdict.status == "canonical_big_endian"
    assert verdict.ok is True
    assert verdict.canonical_width == 18
    assert verdict.canonical_endian == "big"
    assert verdict.misread_width == 4608
    assert verdict.misread_endian == "little"
    assert verdict.misread_detected is True
    assert verdict.review_required is False
    assert verdict.window_admissible is True
    assert verdict.structure is not None and verdict.structure.confirmed is True
    assert "endian_width" in verdict.reasons


def test_diagnose_buffer_keeps_mother_hook_contract_and_adds_verdict():
    from xorloom.comb.cuts import cut_07_endian_width as cut07

    hook = cut07.diagnose_buffer(b"\x00\x01COMB")  # 母仓探针：6 字节短流
    assert hook["cut_no"] == 7
    assert hook["code"] == "endian_width"
    assert hook["pending_only"] is True

    real = cut07.diagnose_buffer(build_repro_stream())
    assert real["pending_only"] is True  # 母仓契约不被破坏
    assert real["canonical_width"] == 18
    assert real["misread_width"] == 4608
    assert real["window_admissible"] is True


def test_guard_width_invalid_when_both_endians_giant():
    buf = bytearray(32)
    buf[0:4] = b"COMB"
    buf[6:8] = b"\xff\xff"
    verdict = resolve_endian_width(bytes(buf), structural_review=False)
    assert verdict.status == "width_invalid"
    assert verdict.canonical_width is None
    assert verdict.window_admissible is False


def test_symmetric_little_endian_swap_requires_review_then_passes():
    """真·小端窄块（30 00 = 48）被大端读法看成 12288；结构复核支持 48。"""
    from xorloom.comb.parser import build_header_bytes, build_tooth_record

    bw = 48
    hdr = bytearray(build_header_bytes(2, bw, 9011))
    hdr[6:8] = b"\x30\x00"  # 把宽字段改成小端线序
    hdr[31] = compute_lane_parity(bytes(hdr[:31]))
    stream = bytes(hdr) + build_tooth_record(bw, 1, 12, b"LE-SWAP")

    ambiguous = resolve_endian_width(stream)
    assert ambiguous.status == "swap_requires_review"
    assert ambiguous.canonical_width is None
    assert ambiguous.review_required is True

    reviewed = review_endian(stream, decision="pass")
    assert reviewed.ok is True
    assert reviewed.canonical_width == 48
    assert reviewed.canonical_endian == "little"
    assert reviewed.window_admissible is True


# ---------------------------------------------------------------- 甲路径
def test_path_a_rejects_misread_zero_delta_and_no_book():
    shift, block, key = _unique_coords()
    result = endian_case.run_path_a(shift_id=shift, block_no=block, claim_endian="little")

    assert result["ok"] is True
    assert result["claimed"]["width"] == 4608
    assert result["canonical"]["width"] == 18
    assert result["window"]["confirmed_delta"] == 0
    assert result["window"]["confirmed_before"] == result["window"]["confirmed_after"]
    assert result["window"]["gate_decision"] == "rejected_misread"
    assert result["formal"]["misread_gate_admitted"] is False
    assert result["formal"]["misread_gate_reason"] == "misread_width_not_bookable"
    assert result["formal"]["books_with_misread_width_after"] == 0
    assert result["formal"]["formal_written"] is False
    assert result["scrap"]["scrap_id"] is not None

    block_row = window.get_block(key)
    assert block_row is not None and block_row["state"] == "rejected"
    assert block_row["canonical_width"] == 18  # 账上仍留同源规范真值
    assert formal_book.find_by_block_key(key) is None  # 正式册拒写

    scrap_rows = box_service.list_scrap(limit=200)
    assert any(s["reason_code"] == "endian_width" and block in (s["detail"] or "") for s in scrap_rows)


def test_http_path_a_and_window_and_scrap(client, token):
    shift, block, key = _unique_coords()
    r = client.post("/api/cuts/07/path-a", json={"shift_id": shift, "block_no": block, "claim_endian": "little"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["window"]["confirmed_delta"] == 0

    w = client.get("/api/cuts/07/window").json()
    assert any(b["block_key"] == key and b["state"] == "rejected" for b in w["blocks"])

    s = client.get("/api/scrap/box", headers={"X-Xorloom-Token": token}).json()
    assert any(x["reason_code"] == "endian_width" and block in (x["detail"] or "") for x in s)


# ---------------------------------------------------------------- 乙路径
def test_path_b_quarantine_review_once_and_book():
    shift, block, key = _unique_coords()
    stage = endian_case.path_b_stage(shift_id=shift, block_no=block)
    assert stage["halted_before_review"] is True
    assert stage["window"]["confirmed_delta"] == 0
    draft_id = stage["draft_id"]

    draft = window.get_draft(draft_id)
    assert draft["stage"] == "awaiting_review"
    assert draft["misread_width"] == 4608  # 误读宽只在草稿侧

    review = endian_case.path_b_review(draft_id=draft_id)
    assert review["ok"] is True
    assert review["merge"]["merged_now"] is True
    assert review["merge"]["confirmed_delta"] == 1
    assert review["book"]["ok"] is True
    assert review["book"]["block_width"] == 18
    assert review["book"]["status"] == "formal"
    assert review["misread_booked_as_formal"] is False

    # 重复复核 / 重复并入幂等：零增量。
    again = endian_case.path_b_review(draft_id=draft_id)
    assert again["already_merged"] is True
    assert again["confirmed_delta"] == 0

    consistency = endian_case.three_surface_consistency(block_key=key)
    assert consistency["consistent"] is True, consistency
    surfaces = consistency["checks"][0]["surfaces"]
    assert surfaces["endian_interpretation"] == 18
    assert surfaces["confirmation_window"] == 18
    assert surfaces["formal_book"] == 18
    assert surfaces["trace_preview"] == 18

    book = formal_book.find_by_block_key(key)
    assert book is not None and book["block_width"] == 18
    assert formal_book.count_with_width(4608) == 0


def test_http_path_b_full_is_consistent_and_idempotent(client):
    shift, block, key = _unique_coords()
    r1 = client.post("/api/cuts/07/path-b", json={"shift_id": shift, "block_no": block})
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["review"]["ok"] is True
    assert b1["consistency"]["consistent"] is True

    r2 = client.post("/api/cuts/07/path-b", json={"shift_id": shift, "block_no": block})
    b2 = r2.json()
    # 第二次一键编排会新建草稿，但同块复核走已合并终态，确认计数不重复 +1。
    assert b2["review"]["merge"]["confirmed_delta"] <= 1
    assert b2["consistency"]["consistent"] is True

    # 正式册列表（带鉴权）能看到该块唯一一刀且宽度 18。
    lst = client.get("/api/spindle/formal", headers={"X-Xorloom-Token": _login(client)}).json()
    rows = [f for f in lst if f.get("block_key") == key]
    assert len(rows) == 1
    assert rows[0]["block_width"] == 18
    assert rows[0]["status"] == "formal"


def _login(client) -> str:
    r = client.post("/api/auth/login", json={"username": "loom01", "password": "loom01"})
    return r.json()["token"]


# ---------------------------------------------------------------- 争用
def test_contention_opposite_endians_merges_once():
    shift, block, key = _unique_coords()
    result = endian_case.run_contention(shift_id=shift, block_no=block)
    assert result["ok"] is True, result
    assert result["merged_twice"] is False
    assert result["window"]["merge_events"] <= 1
    assert result["window"]["confirmed_widths_for_key"] == [18]
    assert result["window"]["canonical_width"] == 18
    le_road = [r for r in result["roads"] if r["claim_endian"] == "little"][0]
    assert le_road["claimed_width"] == 4608 and le_road["delta"] == 0


def test_concurrent_duplicate_canonical_submits_exactly_one_merge():
    """16 路线程对同一块身份并发提交同一规范宽度，UNIQUE+锁只许一次并入。"""
    shift, block, key = _unique_coords()
    verdict = resolve_endian_width(build_repro_stream()).to_dict()

    def submit(_: int) -> int:
        res = window.confirm_block(
            block_key=key, shift_id=shift, block_no=block,
            verdict=verdict, claim_endian="big", claim_width=18,
            merge_mode="concurrent_hammer",
        )
        return 1 if res["merged_now"] else 0

    with ThreadPoolExecutor(max_workers=16) as pool:
        merged = sum(pool.map(submit, range(16)))
    assert merged == 1
    block_row = window.get_block(key)
    assert block_row["state"] == "confirmed" and block_row["canonical_width"] == 18
    snap = window.snapshot(limit=500)
    delta_claims = [
        c for c in snap["claims"]
        if c["block_key"] == key and c["decision"] == "accepted_canonical" and c["confirmed_delta"] == 1
    ]
    assert len(delta_claims) == 1


def test_http_contention_endpoint(client):
    shift, block, key = _unique_coords()
    r = client.post("/api/cuts/07/contention", json={"shift_id": shift, "block_no": block})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["merged_twice"] is False


# ---------------------------------------------------------------- 三处同源（固定坐标，可重复）
def test_canonical_coords_end_state_three_surfaces_same_source():
    # 固定任务坐标；重复运行必须幂等，终态始终只有一条 18 宽正式刀。
    r1 = endian_case.run_path_b_full()
    assert r1["path"] == "B" and r1["consistency"]["consistent"] is True
    r2 = endian_case.run_path_b_full()
    assert r2["consistency"]["consistent"] is True

    key = f"{REPRO_SHIFT_ID}/{REPRO_BLOCK_NO}"
    block = window.get_block(key)
    assert block is not None and block["state"] == "confirmed"
    assert block["canonical_width"] == REPRO_CANONICAL_WIDTH
    book = formal_book.find_by_block_key(key)
    assert book is not None and book["block_width"] == REPRO_CANONICAL_WIDTH
    # 正式册中该 block_key 只有一行（唯一索引 + 幂等入册）。
    conn = __import__("xorloom.db", fromlist=["connect"]).connect()
    try:
        n = conn.execute("SELECT COUNT(*) AS c FROM formal_cuts WHERE block_key=?", (key,)).fetchone()["c"]
        assert n == 1
    finally:
        conn.close()
    consistency = endian_case.three_surface_consistency(block_key=key)
    assert consistency["consistent"] is True


# ---------------------------------------------------------------- 风暴内存
def test_storm_memory_peak_bounded_and_flat():
    small = endian_case.run_storm(300, varied=True)
    big = endian_case.run_storm(20_000, varied=True)
    assert small["stable"] is True and big["stable"] is True
    assert big["iterations"] == 20_000
    assert big["misread_blocked"] == big["admitted_canonical"] or big["misread_blocked"] > 0
    # 峰值绝对有界（< 8MiB Python 跟踪），且不随轮次线性累积。
    assert big["tracemalloc_peak_kb"] < 8192
    assert big["tracemalloc_peak_kb"] < small["tracemalloc_peak_kb"] + 8192
    assert big["throughput_per_sec"] > 1000


def test_http_storm_endpoint_stable(client):
    r = client.post("/api/cuts/07/storm", json={"iterations": 5000, "varied": False})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stable"] is True
    assert body["iterations"] == 5000


# ---------------------------------------------------------------- 投喂→预览链
def test_feed_trace_preview_strips_use_canonical_width(client, token):
    stream = build_repro_stream()
    r = client.post(
        "/api/loom/feed",
        headers={"X-Xorloom-Token": token},
        json={"label": f"COMB-BE-12 预览链 {uuid.uuid4().hex[:6]}", "raw_hex": stream.hex()},
    )
    assert r.status_code == 200, r.text
    feed = r.json()
    assert feed["parse_ok"] is True
    assert feed["trace"]["summary"]["width_guard"]["canonical_width"] == 18

    traces = client.get("/api/spindle/traces", headers={"X-Xorloom-Token": token}).json()
    trace = next(t for t in traces if t["feed_id"] == feed["feed_id"])
    summary = trace["summary"]
    guard = summary["width_guard"]
    strip = summary["cut_strip"]
    assert guard["misread_width"] == 4608
    assert strip["unit_width"] == 18
    assert strip["axis_max"] == len(stream) == 50
    assert len(strip["segments"]) == 1
    seg = strip["segments"][0]
    assert seg["offset"] == 32 and seg["span"] == 18
    assert seg["offset"] + seg["span"] == 50
    # 几何中绝不出现误读巨宽 4608 作为段宽 / 轴长。
    assert all(s["span"] != 4608 for s in strip["segments"])
    assert strip["axis_max"] != 4608


def test_formal_propose_records_canonical_width(client, token):
    """普通绿迹提案入册时携带同源块宽；旧摘要迹可回灌原始流重建裁决。"""
    stream = build_repro_stream()
    feed = client.post(
        "/api/loom/feed",
        headers={"X-Xorloom-Token": token},
        json={"label": f"正式册块宽 {uuid.uuid4().hex[:6]}", "raw_hex": stream.hex()},
    ).json()
    traces = client.get("/api/spindle/traces", headers={"X-Xorloom-Token": token}).json()
    trace = next(t for t in traces if t["feed_id"] == feed["feed_id"])
    book_no = f"FC-WIDTH-{uuid.uuid4().hex[:8]}"
    r = client.post(
        "/api/spindle/formal/propose",
        headers={"X-Xorloom-Token": token},
        json={"trace_id": trace["id"], "book_no": book_no, "version": 2},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True, body
    assert body["block_width"] == 18
    lst = client.get("/api/spindle/formal", headers={"X-Xorloom-Token": token}).json()
    row = next(f for f in lst if f["id"] == body["formal_id"])
    assert row["block_width"] == 18
    assert row["width_status"] == "canonical_big_endian"


def test_formal_book_refuses_misread_claim():
    verdict = resolve_endian_width(build_repro_stream()).to_dict()
    ok, reason = formal_book.admit_width_claim(4608, verdict)
    assert ok is False and reason == "misread_width_not_bookable"
    blocked = formal_book.create_confirmed_book(
        trace_id=None, book_no="FC-BAD", version=2, verdict={"canonical_width": None, "ok": False}
    )
    assert blocked["ok"] is False and blocked["formal_written"] is False


# ---------------------------------------------------------------- 母仓契约 + 页面
def test_cut07_info_and_pending_run_contract(client):
    info = client.get("/api/cuts/07/info")
    assert info.status_code == 200
    data = info.json()
    assert data["repro"]["block_no"] == "COMB-BE-12"
    assert data["repro"]["misread_width_le"] == 4608
    assert "确认窗" in data["repro"]["main_link"]

    run = client.post("/api/cuts/07/run", json={"note": "LOOM-END-4"})
    assert run.status_code == 200
    assert run.json()["status"] == "pending"
    assert run.json()["formal_mutated"] is False


def test_index_page_contains_all_required_pages(client):
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    for label in ("登录", "正式切削册", "切削迹预览", "温升内存板", "梳状块投喂", "端序确认窗", "废块匣"):
        assert label in html
