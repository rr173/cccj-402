"""节点实现：CenterNode（中心台账）与 StationNode（A/B/C 值班站/巡护队）。

每个节点只读写自己目录下的 journal 与 state.db；站点签发简报的路径
（issue_brief / correct_brief / register_departure）完全不经过网络，
审批接口在离线期间只依赖本地凭证与本地日志。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from . import crypto
from .config import (
    CENTER, DAY, DAY_COMPACT, EVIDENCE_DIR, LOCAL_ONLY_TYPES, SYNCABLE_TYPES,
    DayBoundaryError, QuotaExceededError, ScenarioError,
)
from .journal import Journal, Op
from .ledger import (
    apply_operation, assert_quota_invariant, balance_sheet, committed_units,
    returnable_units, ticket_row,
)
from .network import Message
from .reopen import ReopenError, ReopenService, error_from_dict
from .store import NodeStore
from .transport import TransportService

# 复通入口的写操作类型：写入中心哈希链 journal，SQLite 只是物化视图。
REOPEN_KINDS = {
    "ROUTE_REGISTER", "CLOSURE_SUBMIT", "MAINT_RECORD", "MAINT_CORRECT",
    "MAINT_REVOKE", "REPORT_RECORD", "REPORT_MIRROR", "INSPECTION_RECORD",
    "INSPECTION_VOID", "NOTICE_ISSUE", "BATCH",
}


def load_or_create_key(node_dir: Path, key: bytes | None) -> bytes:
    kdir = node_dir / "keys"
    kdir.mkdir(parents=True, exist_ok=True)
    kp = kdir / "self.key"
    if key is not None:
        kp.write_text(crypto.key_to_hex(key), encoding="utf-8")
        return key
    if kp.exists():
        return crypto.key_from_hex(kp.read_text(encoding="utf-8").strip())
    key = crypto.generate_key()
    kp.write_text(crypto.key_to_hex(key), encoding="utf-8")
    return key


class Node:
    def __init__(self, node_id: str, node_dir: Path | str,
                 key: bytes | None = None, peer_keys: dict[str, bytes] | None = None):
        self.node_id = node_id
        self.dir = Path(node_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.key = load_or_create_key(self.dir, key)
        self.journal = Journal(self.dir / "journal" / "ops.jsonl", node_id, self.key)
        self.store = NodeStore(self.dir / "state.db")
        self.peer_keys = peer_keys or {}

    def commit(self, op_type: str, payload: dict[str, Any], ts: str,
               op_id: str | None = None) -> Op:
        op = self.journal.append(op_type, payload, ts, op_id=op_id)
        apply_operation(self.store, op)
        return op

    def close(self) -> None:
        self.store.close()


# ---------------------------------------------------------------------------
# 纸质巡检简报（站点本地文件，模拟离线纸质签发）
# ---------------------------------------------------------------------------
def paper_brief_text(plan: dict[str, Any], op: Op, *, corrected: bool = False) -> str:
    border = "=" * 72
    rule = "-" * 72
    status_line = "【更正作废件】" if corrected else "【离线签发 · 纸质巡检简报】"
    lines = [
        border,
        f"山区巡护 · 纸质巡检简报 {status_line}",
        border,
        f"计划号(PLAN) : {plan['plan_id']}",
        f"日期         : {plan.get('day', DAY)}",
        f"签发值班站   : {plan['station']}（独立本地库 / 离线审批接口）",
        f"预领凭证号   : {plan['ticket']}（中心离线前签发，HMAC 凭证）",
        rule,
        f"巡检人       : {plan['person']}（工号 {plan['person_id']}）",
        f"巡护路线     : {plan['route_id']}  {plan['route']}",
        f"登记口径     : 按人 / 路线 / 实际出发时长（1 单位 = 1 工时）",
        f"计划工时     : {plan['planned_units']} 单位",
        f"签发时间     : {plan.get('issued_at', op.ts)}",
    ]
    if corrected:
        lines += [
            rule,
            f"更正时间     : {plan.get('corrected_at', op.ts)}（出发前，本站自行更正）",
            f"更正原因     : {plan.get('correct_reason', '')}",
            "更正结论     : 本简报作废，不计入已承诺占用；对应额度明确归还中心",
        ]
    lines += [
        rule,
        f"签发操作号   : {op.op_id}",
        f"哈希链摘要   : {op.hash[:24]}…",
        f"站方签发码   : {op.sig[:24]}…（HMAC-SHA256，中心复连后可验）",
        border,
    ]
    return "\n".join(lines) + "\n"


def paper_departure_stamp(plan: dict[str, Any], op: Op) -> str:
    return "\n".join([
        "",
        "-" * 72,
        "【出发登记 · 现场据实登记实际出发时长】",
        f"计划号       : {plan['plan_id']}",
        f"实际出发时间 : {plan['actual_start']}",
        f"实际时长     : {plan['actual_minutes']} 分钟 = {plan['actual_minutes'] // 60} 单位",
        f"登记操作号   : {op.op_id}（哈希 {op.hash[:20]}…）",
        f"登记时间     : {op.ts}",
        "-" * 72,
    ]) + "\n"


def paper_report_text(plan: dict[str, Any], report_id: str, event_ts: str,
                      summary: str, op: Op) -> str:
    return "\n".join([
        "=" * 72,
        "【现场回报 · 即使延迟也必须保留】",
        f"计划号       : {plan['plan_id']}",
        f"巡检人       : {plan['person']}（{plan['person_id']}）",
        f"路线         : {plan['route_id']} {plan['route']}",
        f"现场发生时间 : {event_ts}",
        f"回报编号     : {report_id}",
        f"回报内容     : {summary}",
        f"入库操作号   : {op.op_id}",
        f"哈希摘要     : {op.hash[:24]}…",
        "=" * 72,
    ]) + "\n"


# ---------------------------------------------------------------------------
# 中心节点
# ---------------------------------------------------------------------------
def _canonical_request(kind: str, payload: dict[str, Any]) -> str:
    return crypto.canonical({"kind": kind, "payload": payload})


class CenterNode(Node):
    def __init__(self, node_dir: Path | str, key: bytes | None = None,
                 peer_keys: dict[str, bytes] | None = None):
        super().__init__(CENTER, node_dir, key, peer_keys)
        self.ingest_lock = threading.RLock()
        # 复通入口的串行化锁：签发与证据变更按提交顺序整体生效，journal 顺序
        # 与 SQLite 结果一致；读取端另有快照事务，不会看到半份公告。
        self.reopen_lock = threading.RLock()
        self.reopen = ReopenService(self.store)
        # 接力运输 / 交接凭据服务与中心复通共用同一中心 SQLite 台账；
        # 道路通行判定会读取复通路线的当前开放状态。
        self.transport = TransportService(self.store, signing_key=self.key)

    # -- 中心复通入口 --------------------------------------------------
    def reopen_request(self, request: dict[str, Any], *,
                       raise_on_reject: bool = False) -> dict[str, Any]:
        """本地调用：登记路线/封闭单/维修/复核，或签发复通公告。

        成功的业务事实先追加到中心哈希链（类型 ``REOPEN_<kind>``），再把
        该操作号登记到 ``applied_ops``，最后把请求映射到对应真实操作。
        结果同时保存在 ``reopen_requests``，原样重送返回同一业务结果。
        """
        kind = request["kind"]
        if kind not in REOPEN_KINDS:
            raise ReopenError(f"未知复通请求类型 {kind}")
        request_id = request["request_id"]
        auto_reconcile = False
        with self.reopen_lock, self.store.lock:
            existing = self.store.query_one(
                "SELECT kind,payload,result FROM reopen_requests WHERE request_id=?",
                (request_id,))
            if existing is not None:
                if existing["kind"] != kind or existing["payload"] != _canonical_request(
                        kind, request["payload"]):
                    raise error_from_dict({
                        "type": "OpIdConflict",
                        "message": f"操作号 {request_id} 已用于不同内容，拒绝改内容重送"})
                result = json.loads(existing["result"])
                if raise_on_reject and result.get("status") == "REJECTED":
                    raise error_from_dict(result["error"])
                return result
            result = self.reopen.apply_request(request, raise_on_reject=False)
            if result.get("status") == "APPLIED":
                payload = {"request_id": request_id, "kind": kind,
                           "request": request["payload"],
                           "result": {k: v for k, v in result.items()
                                      if k not in ("status", "request_id", "kind")}}
                op = self.journal.append(
                    f"REOPEN_{kind}", payload, request.get("ts", ""),
                    op_id=f"OP-REOPEN-{request_id}")
                self.store.mark_op(op.op_id, op.seq, op.ts)
                result = {**result, "op_id": op.op_id}
                self.store.execute(
                    "UPDATE reopen_requests SET op_id=?, result=? WHERE request_id=?",
                    (op.op_id, json.dumps(result, ensure_ascii=False), request_id))
                auto_reconcile = True
            if raise_on_reject and result.get("status") == "REJECTED":
                raise error_from_dict(result["error"])

        # 不在持有中心 store 锁时调用运输服务，避免“复通锁→store 锁→运输锁”
        # 与“运输锁→store 锁”形成锁序反转；运输对账本身幂等且串行化。
        if auto_reconcile:
            self.transport.reconcile_all_roads(
                reason=f"REOPEN_{kind}", request_id=f"TR-AUTO-{request_id}")
        return result

    def set_cap(self, day: str, cap: int, reason: str, ts: str) -> Op:
        op = self.commit(
            "CAP_SET",
            {"day": day, "cap": int(cap), "reason": reason},
            ts, op_id=f"OP-CAP-{day}",
        )
        assert_quota_invariant(self.store, day, label="CAP_SET")
        return op

    def preclaim(self, station: str, units: int, ts: str) -> Message:
        """离线前预领额度：中心在连通时按共享上限审批并签发离线凭证。"""
        snap = balance_sheet(self.store, DAY)
        if snap["cap"] is None:
            raise ScenarioError("中心尚未设置当日上限")
        if snap["held_active"] + units > snap["cap"]:
            raise QuotaExceededError(
                f"{station} 预领 {units} 后合计 {snap['held_active'] + units} "
                f"超过限额 {snap['cap']}"
            )
        ticket_id = f"TKT-{station}-{DAY_COMPACT}"
        op = self.commit(
            "TICKET_GRANT",
            {"ticket_id": ticket_id, "day": DAY, "station": station,
             "units": int(units), "basis": "PRECLAIM", "issued_ts": ts},
            ts, op_id=f"OP-GRANT-{ticket_id}",
        )
        assert_quota_invariant(self.store, DAY, label=f"PRECLAIM-{station}")
        return Message(
            msg_id=f"MSG-TKT-{station}", kind="TICKET_GRANTED",
            src=CENTER, dst=station, ts=ts, payload={"grant_op": op.to_dict()},
        )

    def grant_transfer(self, station: str, units: int, ts: str,
                       source_return_id: str, transfer_id: str) -> Message:
        """把 A 明确归还的未占用额度转拨给 C（新凭证，与归还冲销成对）。"""
        snap = balance_sheet(self.store, DAY)
        if snap["held_active"] + units > snap["cap"]:
            raise QuotaExceededError(
                f"转拨 {units} 后合计 {snap['held_active'] + units} 超过限额 {snap['cap']}"
            )
        ticket_id = f"TKT-{station}-{DAY_COMPACT}"
        op = self.commit(
            "TICKET_GRANT",
            {"ticket_id": ticket_id, "day": DAY, "station": station,
             "units": int(units), "basis": "TRANSFER",
             "source_return_id": source_return_id, "transfer_id": transfer_id,
             "issued_ts": ts},
            ts, op_id=f"OP-GRANT-{ticket_id}",
        )
        assert_quota_invariant(self.store, DAY, label=f"TRANSFER-{station}")
        return Message(
            msg_id=f"MSG-TKT-{station}", kind="TICKET_GRANTED",
            src=CENTER, dst=station, ts=ts, payload={"grant_op": op.to_dict()},
        )

    def handle_message(self, msg: Message) -> Message | dict[str, Any] | None:
        if msg.kind == "SYNC_BATCH":
            return self.ingest_sync_batch(msg)
        if msg.kind == "QUOTA_RETURN_REQUEST":
            return self.handle_return_request(msg)
        return {"status": "IGNORED", "kind": msg.kind}

    def ingest_sync_batch(self, msg: Message) -> Message:
        p = msg.payload
        batch_id = p["batch_id"]
        with self.ingest_lock:
            if self.store.batch_seen(batch_id):
                return self._sync_ack(msg, status="DUPLICATE_BATCH", applied=[])
            for raw in p.get("ops", []):
                op = Op.from_dict(raw)
                key = self.peer_keys.get(op.node)
                if key is None or not crypto.verify(key, op.hash, op.sig):
                    raise ScenarioError(f"批次 {batch_id} 中 {op.op_id} 签名验证失败")
                if op.node != msg.src:
                    raise ScenarioError(f"批次 {batch_id} 来源 {msg.src} 与操作节点 {op.node} 不一致")
            op_ids = [o["op_id"] for o in p.get("ops", [])]
            self.commit(
                "STATION_BATCH_INGESTED",
                {"batch_id": batch_id, "station": msg.src, "msg_id": msg.msg_id,
                 "op_ids": op_ids, "ops": p.get("ops", [])},
                msg.ts, op_id=f"OP-BATCH-{batch_id}",
            )
            assert_quota_invariant(self.store, DAY, label=f"SYNC-{batch_id}")
            return self._sync_ack(msg, status="APPLIED", applied=op_ids)

    def register_route(self, route_id: str, name: str, start_m: int, end_m: int,
                       ts: str, request_id: str | None = None) -> dict[str, Any]:
        return self.reopen_request({
            "request_id": request_id or f"ROUTE-{route_id}",
            "kind": "ROUTE_REGISTER",
            "payload": {"route_id": route_id, "name": name,
                        "start_m": start_m, "end_m": end_m, "ts": ts},
        }, raise_on_reject=True)

    def route_status(self, route_id: str) -> dict[str, Any]:
        from .reopen import route_status
        return route_status(self.store, route_id)

    def get_notice(self, notice_id: str) -> dict[str, Any]:
        from .reopen import get_notice
        return get_notice(self.store, notice_id)

    def _sync_ack(self, msg: Message, status: str, applied: list[str]) -> Message:
        p = msg.payload
        payload = {
            "batch_id": p["batch_id"], "request_msg_id": msg.msg_id,
            "status": status, "applied_op_ids": applied,
            "max_seq": p.get("max_seq"), "ack_ts": msg.ts,
        }
        payload["sig"] = crypto.sign_payload(self.key, payload)
        return Message(
            msg_id=f"MSG-ACK-{p['batch_id']}", kind="SYNC_ACK",
            src=CENTER, dst=msg.src, ts=msg.ts, payload=payload,
        )

    def handle_return_request(self, msg: Message) -> Message:
        p = msg.payload
        return_id = p["return_id"]
        req_op = Op.from_dict(p["request_op"])
        key = self.peer_keys.get(req_op.node)
        if key is None or not crypto.verify(key, req_op.hash, req_op.sig):
            raise ScenarioError(f"归还请求 {return_id} 签名验证失败")

        existing = self.store.query_one("SELECT status FROM returns WHERE return_id=?", (return_id,))
        if existing is None:
            ticket = ticket_row(self.store, p["ticket_id"])
            if ticket is None or ticket["station"] != p["station"]:
                raise ScenarioError(f"归还请求 {return_id} 凭证/站点不匹配")
            rb = returnable_units(self.store, p["ticket_id"])
            units = int(p["units"])
            if units <= 0 or units > rb:
                raise QuotaExceededError(
                    f"归还 {units} 超出可归还量 {rb}（{p['ticket_id']}）"
                )
            plan_id = p.get("plan_id")
            if plan_id:
                plan = self.store.query_one("SELECT status FROM plans WHERE plan_id=?", (plan_id,))
                if plan is None or plan["status"] != "CORRECTED_VOID":
                    raise ScenarioError(
                        f"归还依据计划 {plan_id} 不是出发前更正作废状态（{plan['status'] if plan else '缺失'}）"
                    )
            self.commit(
                "QUOTA_RETURN",
                {"return_id": return_id, "ticket_id": p["ticket_id"],
                 "station": p["station"], "units": units, "plan_id": plan_id,
                 "reason": p.get("reason", ""), "request_op_id": req_op.op_id,
                 "ts": msg.ts},
                msg.ts, op_id=f"OP-RET-{return_id}",
            )
            snap = assert_quota_invariant(self.store, DAY, label=f"RETURN-{return_id}")
        else:
            snap = balance_sheet(self.store, DAY)

        payload = {
            "return_id": return_id, "ticket_id": p["ticket_id"],
            "station": p["station"], "units": int(p["units"]),
            "status": "ACCEPTED", "day": DAY, "ack_ts": msg.ts,
            "snapshot": snap,
        }
        payload["sig"] = crypto.sign_payload(self.key, payload)
        return Message(
            msg_id="MSG-RET-ACK-001", kind="RETURN_ACK",
            src=CENTER, dst=p["station"], ts=msg.ts, payload=payload,
        )

    def reject_day_reassignment(self, plan_id: str, new_day: str) -> None:
        """中心可以收紧次日上限，但无权把今日已签发出发归到次日。"""
        plan = self.store.query_one("SELECT day,status FROM plans WHERE plan_id=?", (plan_id,))
        if plan is not None and plan["day"] == DAY and new_day != DAY:
            raise DayBoundaryError(
                f"拒绝把今日({DAY})已签发/出发计划 {plan_id}（状态 {plan['status']}）"
                f"改挂到次日 {new_day}；次日上限只对次日计划生效"
            )
        raise DayBoundaryError(f"拒绝跨日改挂 {plan_id} -> {new_day}")


# ---------------------------------------------------------------------------
# 站点节点（A / B / C）
# ---------------------------------------------------------------------------
class StationNode(Node):
    def __init__(self, node_id: str, node_dir: Path | str,
                 key: bytes | None = None, peer_keys: dict[str, bytes] | None = None):
        super().__init__(node_id, node_dir, key, peer_keys)
        self.paper_dir = self.dir / "paper"
        self.paper_dir.mkdir(parents=True, exist_ok=True)

    # -- 入站消息（幂等） ----------------------------------------------
    def handle_message(self, msg: Message) -> dict[str, Any]:
        if msg.kind == "TICKET_GRANTED":
            return self.receive_ticket(msg)
        if msg.kind == "RETURN_ACK":
            return self.receive_return_ack(msg)
        if msg.kind == "SYNC_ACK":
            return self.receive_sync_ack(msg)
        return {"status": "IGNORED", "kind": msg.kind}

    def receive_ticket(self, msg: Message) -> dict[str, Any]:
        if self.store.message_seen(msg.msg_id):
            return {"status": "DUP_MESSAGE", "msg_id": msg.msg_id}
        grant = msg.payload["grant_op"]
        center_key = self.peer_keys.get(CENTER)
        if center_key is None or not crypto.verify(center_key, grant["hash"], grant["sig"]):
            raise ScenarioError(f"{self.node_id} 无法验证中心凭证签名")
        ticket_id = grant["payload"]["ticket_id"]
        self.commit(
            "TICKET_RECEIVED",
            {"msg_id": msg.msg_id, "grant_op": grant},
            msg.ts, op_id=f"OP-{self.node_id}-TICKET-RCV-{ticket_id}",
        )
        return {"status": "TICKET_RECEIVED", "ticket_id": ticket_id}

    def receive_return_ack(self, msg: Message) -> dict[str, Any]:
        if self.store.message_seen(msg.msg_id):
            return {"status": "DUP_MESSAGE", "msg_id": msg.msg_id,
                    "return_id": msg.payload.get("return_id")}
        center_key = self.peer_keys.get(CENTER)
        if center_key is None or not crypto.verify_payload(center_key, msg.payload):
            raise ScenarioError(f"{self.node_id} 归还响应签名验证失败")
        p = msg.payload
        self.commit(
            "RETURN_ACK_RECEIVED",
            {"msg_id": msg.msg_id, "return_id": p["return_id"],
             "ticket_id": p["ticket_id"], "units": int(p["units"]),
             "center_snapshot": p.get("snapshot"), "ack_sig": p.get("sig"),
             "ack_ts": p.get("ack_ts", msg.ts)},
            msg.ts, op_id=f"OP-{self.node_id}-ACKRET-{p['return_id']}",
        )
        return {"status": "RETURN_ACK_CONFIRMED", "return_id": p["return_id"],
                "units": p["units"]}

    def receive_sync_ack(self, msg: Message) -> dict[str, Any]:
        if self.store.message_seen(msg.msg_id):
            return {"status": "DUP_MESSAGE", "msg_id": msg.msg_id}
        center_key = self.peer_keys.get(CENTER)
        if center_key is None or not crypto.verify_payload(center_key, msg.payload):
            raise ScenarioError(f"{self.node_id} 同步回执签名验证失败")
        p = msg.payload
        self.commit(
            "SYNC_ACK_RECEIVED",
            {"msg_id": msg.msg_id, "batch_id": p["batch_id"],
             "max_seq": p.get("max_seq"), "ack_ts": msg.ts,
             "status": p.get("status")},
            msg.ts, op_id=f"OP-{self.node_id}-SYNCACK-{p['batch_id']}",
        )
        self.store.set_meta("last_synced_seq", str(p.get("max_seq", 0)))
        return {"status": p.get("status", "SYNC_ACK"), "batch_id": p["batch_id"]}

    # -- 离线业务操作（不触网） ----------------------------------------
    def _available_for_new_brief(self, ticket_id: str) -> int:
        t = ticket_row(self.store, ticket_id)
        if t is None:
            raise ScenarioError(f"{self.node_id} 本地没有凭证 {ticket_id}")
        used = committed_units(self.store, ticket_id)
        return int(t["units_granted"]) - int(t["units_returned"]) - used

    def issue_brief(self, plan: dict[str, Any], ts: str) -> Op:
        ticket_id = plan["ticket"]
        available = self._available_for_new_brief(ticket_id)
        if int(plan["planned_units"]) > available:
            raise QuotaExceededError(
                f"{self.node_id} 签发 {plan['plan_id']} 需要 {plan['planned_units']} 单位，"
                f"凭证 {ticket_id} 本地可用仅 {available}"
            )
        paper_no = f"PAPER-{plan['plan_id']}"
        payload = {
            "plan_id": plan["plan_id"], "day": "2026-12-02", "station": self.node_id,
            "ticket_id": ticket_id, "paper_no": paper_no,
            "person_id": plan["person_id"], "person": plan["person"],
            "route_id": plan["route_id"], "route": plan["route"],
            "planned_units": int(plan["planned_units"]),
            "issued_ts": plan.get("issued_at", ts),
            "note": plan.get("report_summary", ""),
        }
        op = self.commit(
            "BRIEF_ISSUED", payload, ts, op_id=f"OP-{self.node_id}-BRIEF-{plan['plan_id']}"
        )
        text = paper_brief_text({**plan, "day": "2026-12-02"}, op)
        (self.paper_dir / f"{plan['plan_id']}.brief.txt").write_text(text, encoding="utf-8")
        return op

    def correct_brief(self, plan: dict[str, Any], reason: str, ts: str) -> Op:
        plan_id = plan["plan_id"]
        row = self.store.query_one("SELECT status,current_op FROM plans WHERE plan_id=?", (plan_id,))
        if row is None:
            raise ScenarioError(f"{self.node_id} 更正失败：无计划 {plan_id}")
        if row["status"] not in ("ISSUED",):
            raise ScenarioError(
                f"{self.node_id} 只能更正自己未出发的简报；{plan_id} 当前 {row['status']}"
            )
        payload = {
            "plan_id": plan_id, "original_op_id": row["current_op"],
            "kind": "CANCEL_BEFORE_DEPARTURE", "reason": reason,
            "corrected_ts": plan.get("corrected_at", ts),
            "new_status": "CORRECTED_VOID",
        }
        op = self.commit(
            "BRIEF_CORRECTED", payload, ts,
            op_id=f"OP-{self.node_id}-CORR-{plan_id}",
        )
        corrected_plan = {**plan, "correct_reason": reason}
        (self.paper_dir / f"{plan_id}.correction.txt").write_text(
            paper_brief_text(corrected_plan, op, corrected=True), encoding="utf-8"
        )
        return op

    def register_departure(self, plan: dict[str, Any], ts: str) -> Op:
        plan_id = plan["plan_id"]
        row = self.store.query_one("SELECT status,ticket_id FROM plans WHERE plan_id=?", (plan_id,))
        if row is None:
            raise ScenarioError(f"{self.node_id} 出发登记失败：无计划 {plan_id}")
        if row["status"] != "ISSUED":
            raise ScenarioError(f"{self.node_id} {plan_id} 状态 {row['status']}，不能登记出发")
        minutes = int(plan["actual_minutes"])
        if minutes % 60 != 0:
            raise ScenarioError("演示口径以整工时登记实际出发时长")
        actual_units = minutes // 60
        # 实际时长不得突破凭证（含本简报原计划占用的替换）
        t = ticket_row(self.store, row["ticket_id"])
        used_other = committed_units(self.store, row["ticket_id"]) - int(plan["planned_units"])
        if used_other + actual_units > int(t["units_granted"]) - int(t["units_returned"]):
            raise QuotaExceededError(
                f"{plan_id} 实际 {actual_units} 单位将突破凭证 {row['ticket_id']}"
            )
        payload = {
            "plan_id": plan_id, "ticket_id": row["ticket_id"],
            "actual_start": plan["actual_start"], "actual_minutes": minutes,
            "actual_units": actual_units,
            "departure_ts": plan.get("depart_at", ts),
        }
        op = self.commit(
            "DEPARTURE_REGISTERED", payload, ts,
            op_id=f"OP-{self.node_id}-DEP-{plan_id}",
        )
        brief_path = self.paper_dir / f"{plan_id}.brief.txt"
        with brief_path.open("a", encoding="utf-8") as fh:
            fh.write(paper_departure_stamp(plan, op))
        return op

    def create_field_report(self, plan: dict[str, Any], report_id: str,
                            event_ts: str, summary: str, ts: str) -> Op:
        plan_id = plan["plan_id"]
        row = self.store.query_one("SELECT status FROM plans WHERE plan_id=?", (plan_id,))
        if row is None or row["status"] not in ("DEPARTED", "REPORTED"):
            raise ScenarioError(f"{plan_id} 尚未出发，不能产生现场回报")
        op = self.commit(
            "FIELD_REPORT_CREATED",
            {"report_id": report_id, "plan_id": plan_id, "event_ts": event_ts,
             "summary": summary, "conditions": plan.get("route", "")},
            ts, op_id=f"OP-{self.node_id}-FR-{report_id}",
        )
        (self.paper_dir / f"{plan_id}.report.txt").write_text(
            paper_report_text(plan, report_id, event_ts, summary, op), encoding="utf-8"
        )
        return op

    def request_return(self, ticket_id: str, plan_id: str, units: int,
                       reason: str, ts: str, return_id: str) -> Message:
        rb = returnable_units(self.store, ticket_id)
        if units <= 0 or units > rb:
            raise QuotaExceededError(
                f"{self.node_id} 可归还量 {rb}，申请归还 {units} 不合法"
            )
        payload = {
            "return_id": return_id, "ticket_id": ticket_id, "station": self.node_id,
            "units": int(units), "plan_id": plan_id, "reason": reason, "ts": ts,
        }
        op = self.commit(
            "RETURN_REQUESTED", payload, ts,
            op_id=f"OP-{self.node_id}-RET-REQ-{return_id}",
        )
        return Message(
            msg_id="MSG-RET-REQ-001", kind="QUOTA_RETURN_REQUEST",
            src=self.node_id, dst=CENTER, ts=ts,
            payload={**payload, "request_op": op.to_dict()},
        )

    def build_sync_batch(self, batch_id: str, ts: str, msg_id: str | None = None) -> Message:
        last_seq = int(self.store.get_meta("last_synced_seq", "0") or 0)
        ops = [op for op in self.journal.read_all()
               if op.type in SYNCABLE_TYPES and op.seq > last_seq]
        if not ops:
            raise ScenarioError(f"{self.node_id} 批次 {batch_id} 没有待同步操作")
        max_seq = max(op.seq for op in ops)
        payload = {
            "batch_id": batch_id, "station": self.node_id, "created_ts": ts,
            "max_seq": max_seq, "ops": [op.to_dict() for op in ops],
        }
        msg = Message(
            msg_id=msg_id or f"MSG-SYNC-{batch_id}", kind="SYNC_BATCH",
            src=self.node_id, dst=CENTER, ts=ts, payload=payload,
        )
        self.store.execute(
            "INSERT OR REPLACE INTO outbox(msg_id,kind,payload,created_ts,status,attempts) "
            "VALUES(?,?,?,?,'QUEUED',0)",
            (msg.msg_id, "SYNC_BATCH", json.dumps(payload, ensure_ascii=False), ts),
        )
        return msg

    def local_balance(self, day: str = "2026-12-02") -> dict[str, Any]:
        return balance_sheet(self.store, day)
