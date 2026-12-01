"""SQLite 连接与建表脚本（仅针对本地 SQLite，不做通用方言迁移器）。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    id INTEGER PRIMARY KEY CHECK (id = 1),
    phase TEXT NOT NULL CHECK (phase IN ('LEGACY','TRIAL','FORMAL'))
);

CREATE TABLE IF NOT EXISTS partner(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store TEXT NOT NULL,
    partner_no TEXT NOT NULL,
    name TEXT NOT NULL,
    UNIQUE(store, partner_no)
);

-- 不建外键：旧契约允许孤儿明细（引用的合作方不存在）继续读
CREATE TABLE IF NOT EXISTS detail(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store TEXT NOT NULL,
    partner_no TEXT NOT NULL,
    title TEXT NOT NULL
);

-- 试行开始瞬间快照下来的违规关系；active=1 表示仍未清理
CREATE TABLE IF NOT EXISTS legacy_dup(
    store TEXT NOT NULL,
    partner_no TEXT NOT NULL,
    active INTEGER NOT NULL,
    PRIMARY KEY(store, partner_no)
);

CREATE TABLE IF NOT EXISTS legacy_orphan(
    detail_id INTEGER PRIMARY KEY,
    active INTEGER NOT NULL
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT phase FROM meta WHERE id=1").fetchone()
    if row is None:
        conn.execute("INSERT INTO meta(id, phase) VALUES (1, 'LEGACY')")
    conn.commit()
