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

-- ---------------------------------------------------------------------------
-- 中心复通（道路封闭单 / 维修登记 / 现场回报引用 / 复核 / 复通公告）
-- 半开区间 [起始桩号, 终止桩号)，单位：米，整数。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS routes (
    route_id TEXT PRIMARY KEY,
    name TEXT,
    route_start INTEGER NOT NULL,
    route_end INTEGER NOT NULL,
    created_op TEXT,
    updated_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS closures (
    closure_id TEXT PRIMARY KEY,
    route_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    reason TEXT,
    submitted_ts TEXT,
    submit_op TEXT,
    updated_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS maint_versions (
    maintenance_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    closure_id TEXT NOT NULL,
    route_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    description TEXT,
    revoked INTEGER NOT NULL DEFAULT 0,
    revoke_note TEXT,
    revoke_seq INTEGER,
    recorded_ts TEXT,
    op_id TEXT NOT NULL,
    updated_seq INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (maintenance_id, version)
);

CREATE TABLE IF NOT EXISTS maint_current (
    maintenance_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    closure_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inspections (
    inspection_id TEXT PRIMARY KEY,
    inspection_version INTEGER NOT NULL,
    route_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    plan_id TEXT,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    note TEXT,
    recorded_ts TEXT,
    op_id TEXT NOT NULL,
    updated_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS inspection_refs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inspection_id TEXT NOT NULL,
    inspection_version INTEGER NOT NULL,
    maintenance_id TEXT NOT NULL,
    maintenance_version INTEGER NOT NULL,
    closure_id TEXT NOT NULL,
    proof_start INTEGER NOT NULL,
    proof_end INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS inspection_voids (
    inspection_id TEXT PRIMARY KEY,
    void_version INTEGER NOT NULL,
    note TEXT,
    recorded_ts TEXT,
    op_id TEXT NOT NULL,
    updated_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS field_reports (
    report_id TEXT PRIMARY KEY,
    route_id TEXT NOT NULL,
    plan_id TEXT,
    plan_status TEXT,
    event_ts TEXT,
    summary TEXT,
    received_ts TEXT,
    op_id TEXT NOT NULL,
    updated_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS reopen_notices (
    notice_id TEXT PRIMARY KEY,
    route_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    issued_ts TEXT,
    op_id TEXT NOT NULL,
    updated_seq INTEGER NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL
);

-- 公告在某段位置被“封回”的记录：证据/封闭变更使已开放位置不再具备条件时，
-- 该公告在这段区间上的开放效力随提交立即失效；之后补证也不会自动恢复。
CREATE TABLE IF NOT EXISTS notice_breaks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    notice_id TEXT NOT NULL,
    route_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    cause_request TEXT,
    cause_op TEXT,
    updated_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS reopen_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    notice_id TEXT NOT NULL,
    route_id TEXT NOT NULL,
    req_start INTEGER NOT NULL,
    req_end INTEGER NOT NULL,
    blocked TEXT NOT NULL,
    unmet TEXT NOT NULL,
    recorded_ts TEXT,
    op_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reopen_requests (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    result TEXT NOT NULL,
    recorded_ts TEXT,
    op_id TEXT NOT NULL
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
        self._tx_depth = 0
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    # -- 基础辅助 -------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, tuple(params))
            if self._tx_depth == 0:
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
        """返回一个事务上下文（持锁、可嵌套）；最外层异常整体回滚。"""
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
        if self.store._tx_depth == 0:
            self.store.conn.execute("BEGIN IMMEDIATE")
        self.store._tx_depth += 1
        return self.store

    def __exit__(self, exc_type, exc, tb) -> None:
        self.store._tx_depth -= 1
        try:
            if self.store._tx_depth == 0:
                if exc_type is None:
                    self.store.conn.commit()
                else:
                    self.store.conn.rollback()
        finally:
            self.store.lock.release()
