"""正式切削册 —— 块宽入账面（册内块宽面）。

第 7 刀之后，正式册每一刀都必须携带与端序解释面 / 确认窗同源的
``block_width`` 与端序溯源：

* 普通迹提案（``propose_book``）先跑端序裁决，规范宽度未定论则**拒写**；
* 乙路径复核通过后由 ``create_confirmed_book`` 落一条 ``formal`` 刀，
  块身份 ``block_key`` 上有唯一索引，重复并入 / 重复入册不会多出刀；
* 被读反的误读宽（如 4608）在任何入口都不能作为 ``block_width`` 入账。
"""

from __future__ import annotations

import json
from typing import Any

from xorloom import db
from xorloom.comb.endian_guard import EndianVerdict, resolve_endian_width


def list_formal_books(limit: int = 40) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, trace_id, book_no, version, status, promoted_at, "
            "block_width, width_status, block_key, shift_id, block_no, guard_json "
            "FROM formal_cuts ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            if item.get("guard_json"):
                try:
                    item["guard"] = json.loads(item.pop("guard_json"))
                except (ValueError, TypeError):
                    item.pop("guard_json", None)
            else:
                item.pop("guard_json", None)
            out.append(item)
        return out
    finally:
        conn.close()


def _guard_for_trace(conn: Any, trace_id: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """从迹摘要或其投喂原始流重建同源端序裁决。"""
    trace = conn.execute(
        "SELECT id, feed_id, preview_ok, summary_json FROM cut_traces WHERE id=?",
        (trace_id,),
    ).fetchone()
    if not trace:
        return None, None
    summary: dict[str, Any] = {}
    if trace["summary_json"]:
        try:
            summary = json.loads(trace["summary_json"])
        except (ValueError, TypeError):
            summary = {}
    guard = summary.get("width_guard")
    if isinstance(guard, dict) and guard.get("canonical_width") is not None:
        return guard, dict(trace)
    feed = conn.execute("SELECT raw_hex FROM comb_feeds WHERE id=?", (trace["feed_id"],)).fetchone()
    if feed and feed["raw_hex"]:
        raw = bytes.fromhex(feed["raw_hex"])
        verdict = resolve_endian_width(raw)
        return verdict.to_dict(), dict(trace)
    return guard, dict(trace)


def propose_book(trace_id: int, book_no: str, version: int) -> dict[str, Any]:
    """晋升正式册入口 —— 预览绿且端序宽度同源可定论才落草稿行。"""
    conn = db.connect()
    try:
        trace = conn.execute("SELECT id, preview_ok FROM cut_traces WHERE id=?", (trace_id,)).fetchone()
        if not trace:
            return {"ok": False, "error": "trace_missing"}
        if not trace["preview_ok"]:
            return {"ok": False, "error": "preview_not_green", "status": "pending"}

        guard, _ = _guard_for_trace(conn, trace_id)
        canonical_width = (guard or {}).get("canonical_width")
        guard_status = (guard or {}).get("status")
        # 端序闸：误读宽 / 复核未完成 / 宽度畸形一律拒写，绝不落册。
        if not guard or not guard.get("ok") or guard.get("review_required") or canonical_width is None:
            return {
                "ok": False,
                "error": "endian_width_not_confirmed",
                "reason": guard_status or "guard_missing",
                "canonical_width": canonical_width,
                "status": "refused",
            }

        cur = conn.execute(
            "INSERT INTO formal_cuts(trace_id, book_no, version, status, block_width, width_status, guard_json) "
            "VALUES (?,?,?, 'draft', ?, ?, ?)",
            (
                trace_id,
                book_no,
                version,
                canonical_width,
                guard_status,
                json.dumps(guard, ensure_ascii=False),
            ),
        )
        conn.commit()
        return {
            "ok": True,
            "formal_id": cur.lastrowid,
            "status": "draft",
            "block_width": canonical_width,
            "width_status": guard_status,
        }
    finally:
        conn.close()


def promote_book(formal_id: int) -> dict[str, Any] | None:
    """把草稿刀晋升为正式刀。"""
    conn = db.connect()
    try:
        row = conn.execute("SELECT id FROM formal_cuts WHERE id=?", (formal_id,)).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE formal_cuts SET status='formal', promoted_at=datetime('now') WHERE id=?",
            (formal_id,),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM formal_cuts WHERE id=?", (formal_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def find_by_block_key(block_key: str) -> dict[str, Any] | None:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM formal_cuts WHERE block_key=? ORDER BY id DESC LIMIT 1", (block_key,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def count_with_width(width: int) -> int:
    conn = db.connect()
    try:
        return int(
            conn.execute("SELECT COUNT(*) AS c FROM formal_cuts WHERE block_width=?", (width,)).fetchone()["c"]
        )
    finally:
        conn.close()


def admit_width_claim(width: int | None, verdict: EndianVerdict | dict[str, Any] | None) -> tuple[bool, str]:
    """册内块宽闸：主张宽度必须等于同源裁决的 canonical_width。"""
    if isinstance(verdict, EndianVerdict):
        canon = verdict.canonical_width
        admissible = verdict.window_admissible
    elif isinstance(verdict, dict):
        canon = verdict.get("canonical_width")
        admissible = bool(
            verdict.get("ok") and not verdict.get("review_required") and canon is not None
        )
    else:
        canon = None
        admissible = False
    if width is None:
        return False, "width_missing"
    if not admissible or canon is None:
        return False, "endian_review_pending"
    if int(width) != int(canon):
        return False, "misread_width_not_bookable"
    return True, "ok"


def create_confirmed_book(
    *,
    trace_id: int | None,
    book_no: str,
    version: int,
    verdict: EndianVerdict | dict[str, Any],
    block_key: str | None = None,
    shift_id: str | None = None,
    block_no: str | None = None,
    status: str = "formal",
) -> dict[str, Any]:
    """乙路径复核通过后的入册入口 —— 只认 canonical 宽度，按 block_key 幂等。"""
    vd = verdict.to_dict() if isinstance(verdict, EndianVerdict) else dict(verdict)
    ok, reason = admit_width_claim(vd.get("canonical_width"), vd)
    if not ok:
        return {"ok": False, "error": reason, "status": "refused", "formal_written": False}

    canonical_width = int(vd["canonical_width"])
    conn = db.connect()
    try:
        if block_key:
            existing = conn.execute(
                "SELECT * FROM formal_cuts WHERE block_key=? ORDER BY id DESC LIMIT 1", (block_key,)
            ).fetchone()
            if existing:
                conn.commit()
                return {
                    "ok": True,
                    "formal_id": existing["id"],
                    "status": existing["status"],
                    "block_width": existing["block_width"],
                    "created": False,
                    "idempotent": True,
                    "formal_written": True,
                }
        cur = conn.execute(
            "INSERT INTO formal_cuts(trace_id, book_no, version, status, promoted_at, block_width, "
            "width_status, block_key, shift_id, block_no, guard_json) "
            "VALUES (?,?,?,?,datetime('now'),?,?,?,?,?,?)",
            (
                trace_id,
                book_no,
                version,
                status,
                canonical_width,
                vd.get("status"),
                block_key,
                shift_id,
                block_no,
                json.dumps(vd, ensure_ascii=False),
            ),
        )
        conn.commit()
        return {
            "ok": True,
            "formal_id": int(cur.lastrowid),
            "status": status,
            "block_width": canonical_width,
            "created": True,
            "idempotent": False,
            "formal_written": True,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def book_with_trace(formal_id: int) -> dict[str, Any] | None:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT f.id, f.trace_id, f.book_no, f.version, f.status, f.promoted_at, "
            "f.block_width, f.width_status, f.block_key, f.shift_id, f.block_no, "
            "t.summary_json "
            "FROM formal_cuts f LEFT JOIN cut_traces t ON t.id=f.trace_id WHERE f.id=?",
            (formal_id,),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        if row["summary_json"]:
            data["trace_summary"] = json.loads(row["summary_json"])
        data.pop("summary_json", None)
        return data
    finally:
        conn.close()
