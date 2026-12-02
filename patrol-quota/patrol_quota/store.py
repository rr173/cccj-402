"""每个节点独立的 SQLite 本地库（操作文件的物化视图 + 幂等表）。

A、B 各有自己的 state.db 文件与目录，互不共享；中心、C 也各自独立。
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applied_ops (
    op_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    applied_ts TEXT
);

CREATE TABLE IF NOT EXISTS applied_messages (
    msg_id TEXT PRIMARY KEY,
    kind TEXT,
    from_node TEXT,
    applied_ts TEXT
);

CREATE TABLE IF NOT EXISTS ingested_batches (
    batch_id TEXT PRIMARY KEY,
    station TEXT,
    msg_id TEXT,
    op_count INTEGER,
    applied_ts TEXT
);

CREATE TABLE IF NOT EXISTS caps (
    day TEXT PRIMARY KEY,
    cap INTEGER NOT NULL,
    reason TEXT,
    updated_op TEXT
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    station TEXT NOT NULL,
    units_granted INTEGER NOT NULL,
    units_returned INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    basis TEXT NOT NULL DEFAULT 'PRECLAIM',
    source_return_id TEXT,
    transfer_id TEXT,
    grant_op TEXT,
    created_ts TEXT
);

CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    station TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    paper_no TEXT,
    person_id TEXT,
    person TEXT,
    route_id TEXT,
    route TEXT,
    planned_units INTEGER NOT NULL DEFAULT 0,
    actual_units INTEGER NOT NULL DEFAULT 0,
    actual_start TEXT,
    actual_minutes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    issued_ts TEXT,
    depart_ts TEXT,
    corrected_ts TEXT,
    correction_reason TEXT,
    report_id TEXT,
    report_event_ts TEXT,
    report_summary TEXT,
    current_op TEXT,
    updated_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS plan_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL,
    op_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    ts TEXT,
    detail TEXT,
    seq INTEGER
);

CREATE TABLE IF NOT EXISTS returns (
    return_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    station TEXT NOT NULL,
    plan_id TEXT,
    units INTEGER NOT NULL,
    reason TEXT,
    request_op_id TEXT,
    applied_op TEXT,
    ts TEXT,
    status TEXT NOT NULL DEFAULT 'APPLIED'
);

CREATE TABLE IF NOT EXISTS outbox (
    msg_id TEXT PRIMARY KEY,
    kind TEXT,
    payload TEXT,
    created_ts TEXT,
    status TEXT DEFAULT 'QUEUED',
    attempts INTEGER DEFAULT 0
);
"""


class NodeStore:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False + 锁，支持并发恢复线程安全地写入
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.lock = threading.RLock()
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    # -- 基础辅助 -------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, tuple(params))
            self.conn.commit()
            return cur

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self.lock:
            cur = self.conn.execute(sql, tuple(params))
            return cur.fetchall()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self.lock:
            cur = self.conn.execute(sql, tuple(params))
            return cur.fetchone()

    def transaction(self):
        """返回一个事务上下文（持锁）；异常回滚。"""
        return _Tx(self)

    def set_meta(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.query_one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def op_applied(self, op_id: str) -> bool:
        return self.query_one("SELECT 1 FROM applied_ops WHERE op_id=?", (op_id,)) is not None

    def mark_op(self, op_id: str, seq: int, ts: str | None) -> None:
        self.execute(
            "INSERT OR IGNORE INTO applied_ops(op_id,seq,applied_ts) VALUES(?,?,?)",
            (op_id, seq, ts),
        )

    def message_seen(self, msg_id: str) -> bool:
        return (
            self.query_one("SELECT 1 FROM applied_messages WHERE msg_id=?", (msg_id,))
            is not None
        )

    def mark_message(self, msg_id: str, kind: str, from_node: str, ts: str | None) -> None:
        self.execute(
            "INSERT OR IGNORE INTO applied_messages(msg_id,kind,from_node,applied_ts) "
            "VALUES(?,?,?,?)",
            (msg_id, kind, from_node, ts),
        )

    def batch_seen(self, batch_id: str) -> bool:
        return (
            self.query_one("SELECT 1 FROM ingested_batches WHERE batch_id=?", (batch_id,))
            is not None
        )


class _Tx:
    def __init__(self, store: NodeStore):
        self.store = store

    def __enter__(self) -> NodeStore:
        self.store.lock.acquire()
        self.store.conn.execute("BEGIN IMMEDIATE")
        return self.store

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self.store.conn.commit()
            else:
                self.store.conn.rollback()
        finally:
            self.store.lock.release()
