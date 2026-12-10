"""SQLite 访问 — 环境变量 XORLOOM_DB 默认 data/xorloom.sqlite。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = Path("data/xorloom.sqlite")


def db_path() -> Path:
    raw = os.environ.get("XORLOOM_DB", str(DEFAULT_DB))
    return Path(raw)


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def connect() -> sqlite3.Connection:
    path = db_path()
    ensure_parent(path)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 8000")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    display_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comb_feeds (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    raw_hex TEXT NOT NULL,
    byte_len INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS cut_traces (
    id INTEGER PRIMARY KEY,
    feed_id INTEGER REFERENCES comb_feeds(id),
    tooth_count INTEGER NOT NULL,
    spindle_id INTEGER NOT NULL,
    summary_json TEXT NOT NULL,
    preview_ok INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS formal_cuts (
    id INTEGER PRIMARY KEY,
    trace_id INTEGER REFERENCES cut_traces(id),
    book_no TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    promoted_at TEXT
);

CREATE TABLE IF NOT EXISTS scrap_blocks (
    id INTEGER PRIMARY KEY,
    feed_id INTEGER,
    reason_code TEXT NOT NULL,
    detail TEXT,
    boxed_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS thermal_samples (
    id INTEGER PRIMARY KEY,
    loom_id INTEGER NOT NULL,
    mem_kb INTEGER NOT NULL,
    threshold_kb INTEGER NOT NULL,
    xor_digest_hex TEXT NOT NULL,
    kit_green INTEGER NOT NULL DEFAULT 0,
    sampled_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS weave_logs (
    id INTEGER PRIMARY KEY,
    loom_id INTEGER NOT NULL,
    block_no INTEGER NOT NULL,
    half_write INTEGER NOT NULL DEFAULT 0,
    recovered INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    logged_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS loom_sessions (
    id INTEGER PRIMARY KEY,
    loom_name TEXT NOT NULL,
    buffer_token TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    started_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS blackbox_versions (
    version INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    registered INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS cut_runs (
    id INTEGER PRIMARY KEY,
    cut_no INTEGER NOT NULL,
    payload_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 第 7 刀：端序确认窗 —— 每个块身份（班次/块号）至多一条已确认账，
-- UNIQUE(block_key) 是争用双提交下“只并入一次”的最终约束。
CREATE TABLE IF NOT EXISTS confirm_blocks (
    id INTEGER PRIMARY KEY,
    block_key TEXT UNIQUE NOT NULL,
    shift_id TEXT NOT NULL,
    block_no TEXT NOT NULL,
    feed_id INTEGER,
    trace_id INTEGER,
    canonical_width INTEGER,
    canonical_endian TEXT,
    misread_width INTEGER,
    misread_endian TEXT,
    state TEXT NOT NULL DEFAULT 'pending_review',
    merge_mode TEXT,
    claim_endian TEXT,
    claim_width INTEGER,
    book_id INTEGER,
    verdict_json TEXT,
    detail_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    confirmed_at TEXT
);

-- 确认窗的每一次端序主张（含被拦截的误读宽），只追加审计，不承载并入计数。
CREATE TABLE IF NOT EXISTS confirm_claims (
    id INTEGER PRIMARY KEY,
    block_key TEXT NOT NULL,
    shift_id TEXT,
    block_no TEXT,
    claim_endian TEXT,
    claimed_width INTEGER,
    role TEXT,
    policy TEXT,
    decision TEXT,
    confirmed_delta INTEGER NOT NULL DEFAULT 0,
    detail_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_confirm_claims_key ON confirm_claims(block_key);

-- 乙路径草稿侧隔离区：误读宽在端序复核通过前只许住在这里。
CREATE TABLE IF NOT EXISTS confirm_drafts (
    id INTEGER PRIMARY KEY,
    block_key TEXT NOT NULL,
    shift_id TEXT,
    block_no TEXT,
    feed_id INTEGER,
    trace_id INTEGER,
    misread_width INTEGER,
    misread_endian TEXT,
    canonical_width INTEGER,
    verdict_status TEXT,
    stage TEXT NOT NULL DEFAULT 'awaiting_review',
    review_note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    reviewed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_confirm_drafts_stage ON confirm_drafts(stage);
"""

#: 旧库 formal_cuts 缺少块宽 / 端序溯源列时的轻量迁移。
FORMAL_BOOK_EXTRA_COLUMNS = {
    "block_width": "INTEGER",
    "width_status": "TEXT",
    "block_key": "TEXT",
    "shift_id": "TEXT",
    "block_no": "TEXT",
    "guard_json": "TEXT",
}


def _migrate(conn: sqlite3.Connection) -> None:
    """为旧版库补齐第 7 刀所需的册内块宽溯源列与唯一约束。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(formal_cuts)").fetchall()}
    for name, decl in FORMAL_BOOK_EXTRA_COLUMNS.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE formal_cuts ADD COLUMN {name} {decl}")
    # 同一块身份在正式册至多一条正式刀（NULL 不参与唯一约束，兼容旧行）。
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_formal_cuts_block_key "
        "ON formal_cuts(block_key) WHERE block_key IS NOT NULL"
    )


def init_schema(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    c = conn or connect()
    try:
        c.executescript(SCHEMA_SQL)
        _migrate(c)
        c.commit()
    finally:
        if own:
            c.close()


@contextmanager
def transaction():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()