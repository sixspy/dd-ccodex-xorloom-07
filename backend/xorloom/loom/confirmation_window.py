"""确认窗 —— 端序块宽的并入台账（确认窗并入面）。

主链路不变量「端序块宽误读禁并确认窗」在这里落地为三条硬约束：

1. 只有端序裁决给出的 ``canonical_width``（且 ``window_admissible``）能把
   ``confirm_blocks.state`` 置为 ``confirmed``；误读宽只写
   ``confirm_claims`` / ``confirm_drafts``（草稿侧隔离）。
2. 每个块身份 ``block_key = "{shift_id}/{block_no}"`` 在 ``confirm_blocks``
   中只有一行，且 ``block_key`` 有 UNIQUE 约束；进程内 ``RLock`` +
   SQLite ``busy_timeout`` 保证两路相反端序并发提交时**只并入一次**。
3. 复核通过后的并入是状态迁移（``awaiting_review -> merged`` 与
   ``-> confirmed``），重复复核 / 重复提交返回 ``delta=0``，不会二次计数。

风暴口径：本台账不保存每次误读的原始流，调用方在风暴循环里只做纯裁决，
不逐次写库；只有真实案例才落台账，避免误读宽度风暴把内存/磁盘顶起来。
"""

from __future__ import annotations

import json
import threading
from typing import Any

from xorloom import db

#: 块状态。
STATE_PENDING = "pending_review"
STATE_QUARANTINED = "quarantined"
STATE_CONFIRMED = "confirmed"
STATE_REJECTED = "rejected"

#: 草稿阶段（乙路径隔离区）。
DRAFT_AWAITING = "awaiting_review"
DRAFT_MERGED = "merged"
DRAFT_DISCARDED = "discarded"

#: 主张角色 / 决策。
ROLE_CANONICAL = "canonical"
ROLE_MISREAD = "misread"
ROLE_UNKNOWN = "unknown"

DEC_ACCEPTED = "accepted_canonical"
DEC_REJECTED_MISREAD = "rejected_misread"
DEC_QUARANTINED = "quarantined"
DEC_REVIEW_PASS = "review_pass"
DEC_DUPLICATE = "duplicate"
DEC_ALREADY = "already_confirmed"


def make_block_key(shift_id: str, block_no: str) -> str:
    return f"{shift_id}/{block_no}"


def _row_to_block(row: Any) -> dict[str, Any]:
    data = dict(row)
    for key in ("verdict_json", "detail_json"):
        if data.get(key):
            try:
                data[key.removesuffix("_json")] = json.loads(data[key])
            except (ValueError, TypeError):
                pass
    return data


class ConfirmationWindow:
    """确认窗台账（进程内单例 ``window`` 使用）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 读
    def snapshot(self, limit: int = 30) -> dict[str, Any]:
        conn = db.connect()
        try:
            counts = {
                "confirmed_count": conn.execute(
                    "SELECT COUNT(*) AS c FROM confirm_blocks WHERE state=?",
                    (STATE_CONFIRMED,),
                ).fetchone()["c"],
                "pending_count": conn.execute(
                    "SELECT COUNT(*) AS c FROM confirm_blocks WHERE state IN (?,?)",
                    (STATE_PENDING, STATE_QUARANTINED),
                ).fetchone()["c"],
                "quarantined_draft_count": conn.execute(
                    "SELECT COUNT(*) AS c FROM confirm_drafts WHERE stage=?",
                    (DRAFT_AWAITING,),
                ).fetchone()["c"],
                "merged_draft_count": conn.execute(
                    "SELECT COUNT(*) AS c FROM confirm_drafts WHERE stage=?",
                    (DRAFT_MERGED,),
                ).fetchone()["c"],
                "rejected_misread_count": conn.execute(
                    "SELECT COUNT(*) AS c FROM confirm_claims WHERE decision=?",
                    (DEC_REJECTED_MISREAD,),
                ).fetchone()["c"],
                "claim_count": conn.execute("SELECT COUNT(*) AS c FROM confirm_claims").fetchone()["c"],
            }
            blocks = [
                _row_to_block(r)
                for r in conn.execute(
                    "SELECT * FROM confirm_blocks ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            drafts = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM confirm_drafts ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            claims = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM confirm_claims ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            ]
            return {
                "counts": counts,
                "confirmed_count": counts["confirmed_count"],
                "blocks": blocks,
                "drafts": drafts,
                "claims": claims,
            }
        finally:
            conn.close()

    def get_block(self, block_key: str) -> dict[str, Any] | None:
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT * FROM confirm_blocks WHERE block_key=?", (block_key,)
            ).fetchone()
            return _row_to_block(row) if row else None
        finally:
            conn.close()

    def get_draft(self, draft_id: int) -> dict[str, Any] | None:
        conn = db.connect()
        try:
            row = conn.execute("SELECT * FROM confirm_drafts WHERE id=?", (draft_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def reset(self) -> dict[str, int]:
        """清空确认窗三张台账（演示重复 / 测试隔离用，不动投喂与正式册）。"""
        with self._lock:
            conn = db.connect()
            try:
                conn.execute("DELETE FROM confirm_claims")
                conn.execute("DELETE FROM confirm_drafts")
                conn.execute("DELETE FROM confirm_blocks")
                conn.commit()
                return {"cleared_blocks": 0, "cleared_drafts": 0, "cleared_claims": 0}
            finally:
                conn.close()

    # ------------------------------------------------------------ 审计主张
    def append_claim(
        self,
        *,
        block_key: str,
        shift_id: str,
        block_no: str,
        claim_endian: str | None,
        claimed_width: int | None,
        role: str,
        policy: str,
        decision: str,
        confirmed_delta: int = 0,
        detail: dict[str, Any] | None = None,
    ) -> int:
        with self._lock:
            conn = db.connect()
            try:
                cur = conn.execute(
                    "INSERT INTO confirm_claims(block_key, shift_id, block_no, claim_endian, "
                    "claimed_width, role, policy, decision, confirmed_delta, detail_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        block_key,
                        shift_id,
                        block_no,
                        claim_endian,
                        claimed_width,
                        role,
                        policy,
                        decision,
                        int(confirmed_delta),
                        json.dumps(detail or {}, ensure_ascii=False),
                    ),
                )
                conn.commit()
                return int(cur.lastrowid)
            finally:
                conn.close()

    # ---------------------------------------------------------- 规范并入
    def confirm_block(
        self,
        *,
        block_key: str,
        shift_id: str,
        block_no: str,
        verdict: dict[str, Any],
        claim_endian: str,
        claim_width: int,
        merge_mode: str = "auto_canonical",
        feed_id: int | None = None,
        trace_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """把裁决给出的 canonical_width 并入确认窗；同块重复调用零增量。

        返回 ``{block, merged_now, confirmed_delta, claim_id}``。
        """
        canonical_width = verdict.get("canonical_width")
        canonical_endian = verdict.get("canonical_endian")
        if canonical_width is None:
            raise ValueError("confirm_block requires canonical_width in verdict")
        with self._lock:
            conn = db.connect()
            try:
                existing = conn.execute(
                    "SELECT * FROM confirm_blocks WHERE block_key=?", (block_key,)
                ).fetchone()
                if existing is not None and existing["state"] == STATE_CONFIRMED:
                    claim_id = self._insert_claim(
                        conn,
                        block_key=block_key,
                        shift_id=shift_id,
                        block_no=block_no,
                        claim_endian=claim_endian,
                        claimed_width=claim_width,
                        role=ROLE_CANONICAL,
                        policy="auto",
                        decision=DEC_ALREADY,
                        confirmed_delta=0,
                        detail=detail,
                    )
                    conn.commit()
                    return {
                        "block": _row_to_block(existing),
                        "merged_now": False,
                        "confirmed_delta": 0,
                        "claim_id": claim_id,
                    }

                if existing is None:
                    cur = conn.execute(
                        "INSERT INTO confirm_blocks(block_key, shift_id, block_no, feed_id, trace_id, "
                        "canonical_width, canonical_endian, misread_width, misread_endian, state, "
                        "merge_mode, claim_endian, claim_width, verdict_json, detail_json, confirmed_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                        (
                            block_key,
                            shift_id,
                            block_no,
                            feed_id,
                            trace_id,
                            canonical_width,
                            canonical_endian,
                            verdict.get("misread_width"),
                            verdict.get("misread_endian"),
                            STATE_CONFIRMED,
                            merge_mode,
                            claim_endian,
                            claim_width,
                            json.dumps(verdict, ensure_ascii=False),
                            json.dumps(detail or {}, ensure_ascii=False),
                        ),
                    )
                    block_id = int(cur.lastrowid)
                    merged_now = True
                else:
                    conn.execute(
                        "UPDATE confirm_blocks SET feed_id=COALESCE(?, feed_id), trace_id=COALESCE(?, trace_id), "
                        "canonical_width=?, canonical_endian=?, misread_width=?, misread_endian=?, "
                        "state=?, merge_mode=?, claim_endian=?, claim_width=?, verdict_json=?, detail_json=?, "
                        "updated_at=datetime('now'), confirmed_at=COALESCE(confirmed_at, datetime('now')) "
                        "WHERE id=?",
                        (
                            feed_id,
                            trace_id,
                            canonical_width,
                            canonical_endian,
                            verdict.get("misread_width"),
                            verdict.get("misread_endian"),
                            STATE_CONFIRMED,
                            merge_mode,
                            claim_endian,
                            claim_width,
                            json.dumps(verdict, ensure_ascii=False),
                            json.dumps(detail or {}, ensure_ascii=False),
                            existing["id"],
                        ),
                    )
                    block_id = int(existing["id"])
                    merged_now = existing["state"] != STATE_CONFIRMED

                claim_id = self._insert_claim(
                    conn,
                    block_key=block_key,
                    shift_id=shift_id,
                    block_no=block_no,
                    claim_endian=claim_endian,
                    claimed_width=claim_width,
                    role=ROLE_CANONICAL,
                    policy="auto",
                    decision=DEC_ACCEPTED if merged_now else DEC_DUPLICATE,
                    confirmed_delta=1 if merged_now else 0,
                    detail={"merge_mode": merge_mode, "block_id": block_id, **(detail or {})},
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM confirm_blocks WHERE id=?", (block_id,)
                ).fetchone()
                return {
                    "block": _row_to_block(row),
                    "merged_now": merged_now,
                    "confirmed_delta": 1 if merged_now else 0,
                    "claim_id": claim_id,
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def reject_misread_claim(
        self,
        *,
        block_key: str,
        shift_id: str,
        block_no: str,
        verdict: dict[str, Any],
        claim_endian: str,
        claimed_width: int,
        policy: str = "reject",
        feed_id: int | None = None,
        trace_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """甲路径：误读宽在闸口被拒，确认计数零增；块账保持非确认态。"""
        with self._lock:
            conn = db.connect()
            try:
                existing = conn.execute(
                    "SELECT * FROM confirm_blocks WHERE block_key=?", (block_key,)
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO confirm_blocks(block_key, shift_id, block_no, feed_id, trace_id, "
                        "canonical_width, canonical_endian, misread_width, misread_endian, state, "
                        "claim_endian, claim_width, verdict_json, detail_json) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            block_key,
                            shift_id,
                            block_no,
                            feed_id,
                            trace_id,
                            verdict.get("canonical_width"),
                            verdict.get("canonical_endian"),
                            verdict.get("misread_width"),
                            verdict.get("misread_endian"),
                            STATE_REJECTED if policy == "reject" else STATE_QUARANTINED,
                            claim_endian,
                            claimed_width,
                            json.dumps(verdict, ensure_ascii=False),
                            json.dumps(detail or {}, ensure_ascii=False),
                        ),
                    )
                elif existing["state"] != STATE_CONFIRMED:
                    conn.execute(
                        "UPDATE confirm_blocks SET misread_width=COALESCE(?, misread_width), "
                        "misread_endian=COALESCE(?, misread_endian), claim_endian=?, claim_width=?, "
                        "verdict_json=?, updated_at=datetime('now') WHERE id=?",
                        (
                            verdict.get("misread_width"),
                            verdict.get("misread_endian"),
                            claim_endian,
                            claimed_width,
                            json.dumps(verdict, ensure_ascii=False),
                            existing["id"],
                        ),
                    )
                # 若该块已被规范路确认，误读主张只追加审计，绝不改动确认账。
                claim_id = self._insert_claim(
                    conn,
                    block_key=block_key,
                    shift_id=shift_id,
                    block_no=block_no,
                    claim_endian=claim_endian,
                    claimed_width=claimed_width,
                    role=ROLE_MISREAD,
                    policy=policy,
                    decision=DEC_REJECTED_MISREAD,
                    confirmed_delta=0,
                    detail=detail,
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM confirm_blocks WHERE block_key=?", (block_key,)
                ).fetchone()
                return {
                    "block": _row_to_block(row) if row else None,
                    "decision": DEC_REJECTED_MISREAD,
                    "confirmed_delta": 0,
                    "claim_id": claim_id,
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------- 乙路径草稿
    def open_draft(
        self,
        *,
        block_key: str,
        shift_id: str,
        block_no: str,
        verdict: dict[str, Any],
        claim_endian: str,
        claimed_width: int,
        feed_id: int | None = None,
        trace_id: int | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """把误读宽放进草稿侧隔离区；确认窗在复核前停住（计数零增）。"""
        with self._lock:
            conn = db.connect()
            try:
                cur = conn.execute(
                    "INSERT INTO confirm_drafts(block_key, shift_id, block_no, feed_id, trace_id, "
                    "misread_width, misread_endian, canonical_width, verdict_status, stage, review_note) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        block_key,
                        shift_id,
                        block_no,
                        feed_id,
                        trace_id,
                        claimed_width,
                        claim_endian,
                        verdict.get("canonical_width"),
                        verdict.get("status"),
                        DRAFT_AWAITING,
                        note,
                    ),
                )
                draft_id = int(cur.lastrowid)
                self._insert_claim(
                    conn,
                    block_key=block_key,
                    shift_id=shift_id,
                    block_no=block_no,
                    claim_endian=claim_endian,
                    claimed_width=claimed_width,
                    role=ROLE_MISREAD,
                    policy="quarantine",
                    decision=DEC_QUARANTINED,
                    confirmed_delta=0,
                    detail={"draft_id": draft_id},
                )
                conn.commit()
                row = conn.execute("SELECT * FROM confirm_drafts WHERE id=?", (draft_id,)).fetchone()
                return dict(row)
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def merge_draft(
        self,
        draft_id: int,
        *,
        verdict: dict[str, Any],
        reviewer: str = "loom01",
    ) -> dict[str, Any]:
        """复核通过后把草稿对应块的规范宽度**一次**并入确认窗。"""
        with self._lock:
            conn = db.connect()
            try:
                draft_row = conn.execute(
                    "SELECT * FROM confirm_drafts WHERE id=?", (draft_id,)
                ).fetchone()
                if draft_row is None:
                    raise KeyError(f"draft_missing:{draft_id}")
                draft = dict(draft_row)
                if draft["stage"] == DRAFT_MERGED:
                    block = conn.execute(
                        "SELECT * FROM confirm_blocks WHERE block_key=?", (draft["block_key"],)
                    ).fetchone()
                    return {
                        "draft": draft,
                        "block": _row_to_block(block) if block else None,
                        "merged_now": False,
                        "confirmed_delta": 0,
                        "already_merged": True,
                    }
                if not verdict.get("canonical_width") or verdict.get("review_required"):
                    raise ValueError("review_verdict_not_passed")

                existing = conn.execute(
                    "SELECT * FROM confirm_blocks WHERE block_key=?", (draft["block_key"],)
                ).fetchone()
                merged_now = existing is None or existing["state"] != STATE_CONFIRMED
                if existing is None:
                    cur = conn.execute(
                        "INSERT INTO confirm_blocks(block_key, shift_id, block_no, feed_id, trace_id, "
                        "canonical_width, canonical_endian, misread_width, misread_endian, state, "
                        "merge_mode, claim_endian, claim_width, verdict_json, confirmed_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                        (
                            draft["block_key"],
                            draft["shift_id"],
                            draft["block_no"],
                            draft["feed_id"],
                            draft["trace_id"],
                            verdict["canonical_width"],
                            verdict.get("canonical_endian"),
                            draft["misread_width"],
                            draft["misread_endian"],
                            STATE_CONFIRMED,
                            "review_once",
                            draft["misread_endian"],
                            draft["misread_width"],
                            json.dumps(verdict, ensure_ascii=False),
                        ),
                    )
                    block_id = int(cur.lastrowid)
                else:
                    conn.execute(
                        "UPDATE confirm_blocks SET feed_id=COALESCE(?, feed_id), trace_id=COALESCE(?, trace_id), "
                        "canonical_width=?, canonical_endian=?, misread_width=?, misread_endian=?, state=?, "
                        "merge_mode='review_once', verdict_json=?, updated_at=datetime('now'), "
                        "confirmed_at=COALESCE(confirmed_at, datetime('now')) WHERE id=?",
                        (
                            draft["feed_id"],
                            draft["trace_id"],
                            verdict["canonical_width"],
                            verdict.get("canonical_endian"),
                            draft["misread_width"],
                            draft["misread_endian"],
                            STATE_CONFIRMED,
                            json.dumps(verdict, ensure_ascii=False),
                            existing["id"],
                        ),
                    )
                    block_id = int(existing["id"])

                conn.execute(
                    "UPDATE confirm_drafts SET stage=?, review_note=?, reviewed_at=datetime('now') WHERE id=?",
                    (DRAFT_MERGED, f"review_pass:{reviewer}:canonical={verdict['canonical_width']}", draft_id),
                )
                self._insert_claim(
                    conn,
                    block_key=draft["block_key"],
                    shift_id=draft["shift_id"] or "",
                    block_no=draft["block_no"] or "",
                    claim_endian=verdict.get("canonical_endian"),
                    claimed_width=verdict["canonical_width"],
                    role=ROLE_CANONICAL,
                    policy="quarantine_review",
                    decision=DEC_REVIEW_PASS,
                    confirmed_delta=1 if merged_now else 0,
                    detail={"draft_id": draft_id, "reviewer": reviewer},
                )
                conn.commit()
                block = conn.execute("SELECT * FROM confirm_blocks WHERE id=?", (block_id,)).fetchone()
                updated_draft = conn.execute(
                    "SELECT * FROM confirm_drafts WHERE id=?", (draft_id,)
                ).fetchone()
                return {
                    "draft": dict(updated_draft),
                    "block": _row_to_block(block),
                    "merged_now": merged_now,
                    "confirmed_delta": 1 if merged_now else 0,
                    "already_merged": False,
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def attach_book(self, block_key: str, book_id: int) -> None:
        with self._lock:
            conn = db.connect()
            try:
                conn.execute(
                    "UPDATE confirm_blocks SET book_id=?, updated_at=datetime('now') WHERE block_key=?",
                    (book_id, block_key),
                )
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------- 内部工具
    def _insert_claim(
        self,
        conn: Any,
        *,
        block_key: str,
        shift_id: str,
        block_no: str,
        claim_endian: str | None,
        claimed_width: int | None,
        role: str,
        policy: str,
        decision: str,
        confirmed_delta: int,
        detail: dict[str, Any] | None,
    ) -> int:
        cur = conn.execute(
            "INSERT INTO confirm_claims(block_key, shift_id, block_no, claim_endian, claimed_width, "
            "role, policy, decision, confirmed_delta, detail_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                block_key,
                shift_id,
                block_no,
                claim_endian,
                claimed_width,
                role,
                policy,
                decision,
                int(confirmed_delta),
                json.dumps(detail or {}, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid)


#: 进程级单例 —— 路由 / 服务 / 测试共用同一把锁与同一台账。
window = ConfirmationWindow()
