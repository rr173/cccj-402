"""台账应用层：把哈希链操作物化到 SQLite，并维护共享额度不变量。

记账原则（防止“额度变成 11”）：
  * 每日共享上限 cap 是固定常量（今日 10），归还不是在 cap 之外新增额度；
  * 一张预领凭证 ticket 有 granted（预领）与 returned（明确归还冲销），
    有效占用 active = granted - returned；
  * 转拨给 C 是一张新的 TICKET_GRANT（basis=TRANSFER，source_return_id 指向归还），
    与归还冲销成对出现，总占用 = 各票 active 之和，永远 <= cap；
  * 所有状态变更以 op_id / msg_id / batch_id / return_id 幂等去重，
    重放或并发恢复不会第二次生效。
"""
from __future__ import annotations

import json
from typing import Any

from .config import DAY, ScenarioError
from .journal import Op
from .store import NodeStore


# ---------------------------------------------------------------------------
# 操作应用
# ---------------------------------------------------------------------------
def apply_operation(store: NodeStore, op: Op) -> str:
    """把一条操作应用到本地库。返回 'APPLIED' 或 'SKIP_DUP_OP'。"""
    if store.op_applied(op.op_id):
        return "SKIP_DUP_OP"

    t = op.type
    p = op.payload
    if t == "CAP_SET":
        store.execute(
            "INSERT INTO caps(day,cap,reason,updated_op) VALUES(?,?,?,?) "
            "ON CONFLICT(day) DO UPDATE SET cap=excluded.cap, reason=excluded.reason, "
            "updated_op=excluded.updated_op",
            (p["day"], int(p["cap"]), p.get("reason", ""), op.op_id),
        )

    elif t == "TICKET_GRANT":
        store.execute(
            "INSERT INTO tickets(ticket_id,day,station,units_granted,units_returned,status,"
            "basis,source_return_id,transfer_id,grant_op,created_ts) "
            "VALUES(?,?,?,?,0,'ACTIVE',?,?,?,?,?) "
            "ON CONFLICT(ticket_id) DO UPDATE SET units_granted=excluded.units_granted, "
            "basis=excluded.basis, source_return_id=excluded.source_return_id, "
            "transfer_id=excluded.transfer_id, grant_op=excluded.grant_op",
            (
                p["ticket_id"], p["day"], p["station"], int(p["units"]),
                p.get("basis", "PRECLAIM"), p.get("source_return_id"),
                p.get("transfer_id"), op.op_id, p.get("issued_ts", op.ts),
            ),
        )

    elif t == "QUOTA_RETURN":
        store.execute(
            "INSERT INTO returns(return_id,ticket_id,station,plan_id,units,reason,"
            "request_op_id,applied_op,ts,status) VALUES(?,?,?,?,?,?,?,?,?,'APPLIED') "
            "ON CONFLICT(return_id) DO UPDATE SET units=excluded.units, "
            "applied_op=excluded.applied_op, status='APPLIED'",
            (
                p["return_id"], p["ticket_id"], p["station"], p.get("plan_id"),
                int(p["units"]), p.get("reason", ""), p.get("request_op_id"),
                op.op_id, p.get("ts", op.ts),
            ),
        )
        store.execute(
            "UPDATE tickets SET units_returned = units_returned + ? WHERE ticket_id=?",
            (int(p["units"]), p["ticket_id"]),
        )

    elif t == "STATION_BATCH_INGESTED":
        for raw in p.get("ops", []):
            apply_operation(store, Op.from_dict(raw))
        from .reopen import mirror_field_reports
        mirror_field_reports(store, p.get("ops", []))
        store.execute(
            "INSERT OR IGNORE INTO ingested_batches(batch_id,station,msg_id,op_count,applied_ts) "
            "VALUES(?,?,?,?,?)",
            (p["batch_id"], p.get("station", op.node), p.get("msg_id"),
             len(p.get("ops", [])), op.ts),
        )

    elif t == "TICKET_RECEIVED":
        grant = p["grant_op"]
        gp = grant["payload"]
        store.execute(
            "INSERT INTO tickets(ticket_id,day,station,units_granted,units_returned,status,"
            "basis,source_return_id,transfer_id,grant_op,created_ts) "
            "VALUES(?,?,?,?,0,'ACTIVE',?,?,?,?,?) "
            "ON CONFLICT(ticket_id) DO UPDATE SET units_granted=excluded.units_granted",
            (
                gp["ticket_id"], gp["day"], gp["station"], int(gp["units"]),
                gp.get("basis", "PRECLAIM"), gp.get("source_return_id"),
                gp.get("transfer_id"), grant["op_id"], gp.get("issued_ts", grant.get("ts")),
            ),
        )
        if p.get("msg_id"):
            store.mark_message(p["msg_id"], "TICKET_GRANTED", "CENTER", op.ts)

    elif t == "BRIEF_ISSUED":
        store.execute(
            "INSERT INTO plans(plan_id,day,station,ticket_id,paper_no,person_id,person,"
            "route_id,route,planned_units,actual_units,status,issued_ts,current_op,updated_seq) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,0,'ISSUED',?,?,?) "
            "ON CONFLICT(plan_id) DO UPDATE SET status='ISSUED', current_op=excluded.current_op, "
            "updated_seq=excluded.updated_seq",
            (
                p["plan_id"], p["day"], p["station"], p["ticket_id"], p.get("paper_no"),
                p.get("person_id"), p.get("person"), p.get("route_id"), p.get("route"),
                int(p["planned_units"]), p.get("issued_ts", op.ts), op.op_id, op.seq,
            ),
        )
        _add_event(store, p["plan_id"], op, "BRIEF_ISSUED",
                   f"纸质简报签发 {p.get('paper_no','')}；计划 {p['planned_units']} 单位")

    elif t == "BRIEF_CORRECTED":
        plan = store.query_one("SELECT plan_id,status FROM plans WHERE plan_id=?", (p["plan_id"],))
        if plan is None:
            raise ScenarioError(f"更正失败：找不到计划 {p['plan_id']}")
        if plan["status"] in ("DEPARTED", "REPORTED"):
            raise ScenarioError(f"更正被拒绝：{p['plan_id']} 已出发，不能更正")
        store.execute(
            "UPDATE plans SET status='CORRECTED_VOID', corrected_ts=?, correction_reason=?, "
            "current_op=?, updated_seq=? WHERE plan_id=?",
            (p.get("corrected_ts", op.ts), p.get("reason", ""), op.op_id, op.seq, p["plan_id"]),
        )
        _add_event(store, p["plan_id"], op, "BRIEF_CORRECTED",
                   f"出发前本站更正作废：{p.get('reason','')}")

    elif t == "DEPARTURE_REGISTERED":
        plan = store.query_one("SELECT status FROM plans WHERE plan_id=?", (p["plan_id"],))
        if plan is None:
            raise ScenarioError(f"出发登记失败：找不到计划 {p['plan_id']}")
        if plan["status"] == "CORRECTED_VOID":
            raise ScenarioError(f"出发登记失败：{p['plan_id']} 已更正作废")
        store.execute(
            "UPDATE plans SET status='DEPARTED', actual_start=?, actual_minutes=?, "
            "actual_units=?, depart_ts=?, current_op=?, updated_seq=? WHERE plan_id=?",
            (p.get("actual_start"), int(p.get("actual_minutes", 0)),
             int(p.get("actual_units", 0)), p.get("departure_ts", op.ts),
             op.op_id, op.seq, p["plan_id"]),
        )
        _add_event(store, p["plan_id"], op, "DEPARTURE_REGISTERED",
                   f"实际出发 {p.get('actual_start')}，时长 {p.get('actual_minutes')} 分钟 "
                   f"= {p.get('actual_units')} 单位（原凭证 {p.get('ticket_id','')}）")

    elif t == "FIELD_REPORT_CREATED":
        store.execute(
            "UPDATE plans SET status='REPORTED', report_id=?, report_event_ts=?, "
            "report_summary=?, current_op=?, updated_seq=? WHERE plan_id=?",
            (p.get("report_id"), p.get("event_ts"), p.get("summary", ""),
             op.op_id, op.seq, p["plan_id"]),
        )
        _add_event(store, p["plan_id"], op, "FIELD_REPORT_CREATED",
                   f"现场回报 {p.get('report_id')}（现场时间 {p.get('event_ts')}）："
                   f"{p.get('summary','')}")

    elif t == "RETURN_REQUESTED":
        # 站点侧/中心侧都只登记请求；真正的额度冲销以中心 QUOTA_RETURN 为准
        store.execute(
            "INSERT OR IGNORE INTO returns(return_id,ticket_id,station,plan_id,units,reason,"
            "request_op_id,applied_op,ts,status) VALUES(?,?,?,?,?,?,?,?,?,'REQUESTED')",
            (p["return_id"], p["ticket_id"], p["station"], p.get("plan_id"),
             int(p["units"]), p.get("reason", ""), op.op_id, None, p.get("ts", op.ts)),
        )
        _add_event(store, p.get("plan_id", ""), op, "RETURN_REQUESTED",
                   f"申请归还 {p['units']} 单位（{p['return_id']}）")

    elif t == "RETURN_ACK_RECEIVED":
        store.execute(
            "UPDATE tickets SET units_returned=? WHERE ticket_id=?",
            (int(p["units"]), p["ticket_id"]),
        )
        store.execute(
            "UPDATE returns SET status='CONFIRMED', applied_op=? WHERE return_id=?",
            (op.op_id, p["return_id"]),
        )
        if p.get("msg_id"):
            store.mark_message(p["msg_id"], "RETURN_ACK", "CENTER", op.ts)
        store.set_meta("last_return_ack", p["return_id"])

    elif t.startswith("REOPEN_"):
        from .reopen import replay_journaled
        replay_journaled(store, op)

    elif t == "SYNC_ACK_RECEIVED":
        if p.get("msg_id"):
            store.mark_message(p["msg_id"], "SYNC_ACK", "CENTER", op.ts)
        store.set_meta(f"last_synced_seq_{p['batch_id']}", str(p.get("max_seq", op.seq)))
        store.execute(
            "UPDATE outbox SET status='ACKED' WHERE msg_id=?", (p.get("msg_id"),)
        )

    else:  # 未知类型：记录但不报错（向前兼容）
        pass

    store.mark_op(op.op_id, op.seq, op.ts)
    return "APPLIED"


def _add_event(store: NodeStore, plan_id: str, op: Op, kind: str, detail: str) -> None:
    if not plan_id:
        return
    store.execute(
        "INSERT INTO plan_events(plan_id,op_id,kind,ts,detail,seq) VALUES(?,?,?,?,?,?)",
        (plan_id, op.op_id, kind, op.ts, detail, op.seq),
    )


# ---------------------------------------------------------------------------
# 台账查询与不变量
# ---------------------------------------------------------------------------
def get_cap(store: NodeStore, day: str = DAY) -> int | None:
    row = store.query_one("SELECT cap FROM caps WHERE day=?", (day,))
    return int(row["cap"]) if row else None


def ticket_row(store: NodeStore, ticket_id: str):
    return store.query_one("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,))


def committed_units(store: NodeStore, ticket_id: str) -> int:
    """凭证下已承诺占用：已出发按实际时长，已签发未出发按计划时长；更正作废不计。"""
    row = store.query_one(
        "SELECT COALESCE(SUM(CASE WHEN status IN ('DEPARTED','REPORTED') "
        "THEN actual_units ELSE planned_units END),0) AS u "
        "FROM plans WHERE ticket_id=? AND status <> 'CORRECTED_VOID'",
        (ticket_id,),
    )
    return int(row["u"]) if row else 0


def returnable_units(store: NodeStore, ticket_id: str) -> int:
    t = ticket_row(store, ticket_id)
    if t is None:
        raise ScenarioError(f"凭证不存在：{ticket_id}")
    return int(t["units_granted"]) - int(t["units_returned"]) - committed_units(store, ticket_id)


def balance_sheet(store: NodeStore, day: str = DAY) -> dict[str, Any]:
    cap = get_cap(store, day)
    rows = store.query(
        "SELECT ticket_id,station,units_granted,units_returned,status,basis,"
        "source_return_id,transfer_id FROM tickets WHERE day=? ORDER BY ticket_id",
        (day,),
    )
    tickets: dict[str, Any] = {}
    held = 0
    returned_total = 0
    for r in rows:
        active = int(r["units_granted"]) - int(r["units_returned"])
        held += active
        returned_total += int(r["units_returned"])
        tickets[r["ticket_id"]] = {
            "station": r["station"],
            "granted": int(r["units_granted"]),
            "returned": int(r["units_returned"]),
            "active": active,
            "status": r["status"],
            "basis": r["basis"],
            "source_return_id": r["source_return_id"],
            "transfer_id": r["transfer_id"],
        }
    return {
        "day": day,
        "cap": cap,
        "held_active": held,
        "returned_total": returned_total,
        "free": (cap - held) if cap is not None else None,
        "tickets": tickets,
    }


def assert_quota_invariant(store: NodeStore, day: str = DAY, label: str = "") -> dict[str, Any]:
    snap = balance_sheet(store, day)
    if snap["cap"] is None:
        raise ScenarioError(f"{label}: 缺少 {day} 的上限设置")
    if snap["held_active"] > snap["cap"]:
        raise ScenarioError(
            f"{label}: 共享额度超限！held={snap['held_active']} cap={snap['cap']}"
        )
    for tid, t in snap["tickets"].items():
        if t["active"] < 0:
            raise ScenarioError(f"{label}: 凭证 {tid} 有效占用为负（归还重复？）")
    return snap


def plan_detail(store: NodeStore, plan_id: str) -> dict[str, Any] | None:
    row = store.query_one("SELECT * FROM plans WHERE plan_id=?", (plan_id,))
    if row is None:
        return None
    plan = dict(row)
    events = [dict(e) for e in store.query(
        "SELECT kind,ts,detail,op_id FROM plan_events WHERE plan_id=? ORDER BY id", (plan_id,)
    )]
    ret = store.query_one("SELECT * FROM returns WHERE plan_id=?", (plan_id,))
    ret_dict = dict(ret) if ret else None
    transfer = None
    if ret is not None:
        tr = store.query_one(
            "SELECT * FROM tickets WHERE source_return_id=?", (ret["return_id"],)
        )
        transfer = dict(tr) if tr else None
    ticket = ticket_row(store, plan["ticket_id"])
    return {
        "plan": plan,
        "events": events,
        "return": ret_dict,
        "transfer_ticket": dict(transfer) if transfer else None,
        "ticket": dict(ticket) if ticket else None,
    }


def all_plan_rows(store: NodeStore, day: str = DAY) -> list[dict[str, Any]]:
    rows = store.query(
        "SELECT * FROM plans WHERE day=? ORDER BY plan_id", (day,)
    )
    return [dict(r) for r in rows]


def snapshot_jsonable(snap: dict[str, Any]) -> str:
    return json.dumps(snap, ensure_ascii=False, indent=2, sort_keys=True)
