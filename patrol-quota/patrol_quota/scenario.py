"""完整演示剧本（确定性、可重复运行）。

时间线（模拟时钟从 07:00 起）：
  07:00 中心设置今日共享限额 10
  07:05/07:10 A、B 在连通时分别预领 4 单位（合计 8 ≤ 10），取得离线签名凭证
  07:15 显式断链：A、B 同时离线分区（C 链路保持）
  07:20-08:40 A 离线签发 A001(2,已出发)/A002(1,已出发)/A003(1,签发后出发前更正作废)
  07:50      B 离线签发 B001(4)；本地额度硬约束拒绝超额签发
  09:40 A 恢复，同步批次1（签发/更正/出发），中心台账还原
  09:45 A 明确归还 1 单位（RET-A-001，依据 A003 更正），中心冲销 TKT-A 4→3
  09:55 中心把该 1 单位转拨 C（TR-RET-A-001），TKT-C=1；A3+B4+C1=8
  09:58-10:05 C 签发 C001(1) 并出发
  10:15 重放归还响应（幂等）+ 非幂等反例（11）
  10:20 B 仍离线，持原凭证为 B001 登记 4 单位实际出发，本地校验有效
  10:45 B 重启 + 链路恢复，12 个并发恢复投递同一批次 → 仅生效一次，不另造份额
  10:50 A 产生延迟现场回报（现场时间 09:15/09:32），批次延迟 20 分钟
  11:00/11:02 中心、A 先后重启；11:06 C 回报同步；11:10 延迟回报投递给重启后的中心
  11:12 中心再次重启，延迟回报仍在库
  11:15 中心收紧次日(12-03)上限为 8；尝试把今日 A001 改挂次日被拒绝
  末尾  哈希链校验 + 操作文件重建比对 + 导出承诺台账
"""
from __future__ import annotations

import csv
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import crypto
from .config import (
    BATCH_A1, BATCH_A2, BATCH_B1, BATCH_C1, CAP_NEXT_TIGHTENED, CAP_TODAY,
    DAY, DAY_NEXT, EVIDENCE_DIR, PLANS, RETURN_A_001, STATION_A, STATION_B,
    STATION_C, CENTER, TICKET_A, TICKET_B, TICKET_C, TRANSFER_AC,
    QuotaExceededError, ScenarioError,
)
from .ledger import balance_sheet, committed_units, returnable_units
from .network import Clock, NetworkSim, Message
from .nodes import CenterNode, StationNode
from .replay import build_return_replay_lines, verify_and_rebuild
from .report import Reporter
from .query import CSV_COLUMNS


@dataclass
class ScenarioResult:
    root: Path
    rep: Reporter
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    replay_report_text: str = ""
    checks_total: int = 0
    checks_passed: int = 0


def _plan(plan_id: str) -> dict[str, Any]:
    for p in PLANS:
        if p["plan_id"] == plan_id:
            return p
    raise KeyError(plan_id)


def run_full_scenario(root: Path | str = "run/demo",
                      rep: Reporter | None = None) -> ScenarioResult:
    root = Path(root)
    if root.exists():
        shutil.rmtree(root)
    (root / "nodes").mkdir(parents=True)
    (root / "reports").mkdir(parents=True)

    rep = rep or Reporter()
    result = ScenarioResult(root=root, rep=rep)
    clock = Clock()
    net = NetworkSim(root, clock)

    keys = {n: crypto.generate_key() for n in (CENTER, STATION_A, STATION_B, STATION_C)}
    # 目录名统一小写：nodes/center、nodes/st-a、nodes/st-b、nodes/st-c
    center = CenterNode(root / "nodes" / "center", key=keys[CENTER],
                       peer_keys={STATION_A: keys[STATION_A], STATION_B: keys[STATION_B],
                                  STATION_C: keys[STATION_C]})
    a = StationNode(STATION_A, root / "nodes" / "st-a", key=keys[STATION_A],
                    peer_keys={CENTER: keys[CENTER]})
    b = StationNode(STATION_B, root / "nodes" / "st-b", key=keys[STATION_B],
                    peer_keys={CENTER: keys[CENTER]})
    c = StationNode(STATION_C, root / "nodes" / "st-c", key=keys[STATION_C],
                    peer_keys={CENTER: keys[CENTER]})
    net.register(CENTER, center.handle_message)
    net.register(STATION_A, a.handle_message)
    net.register(STATION_B, b.handle_message)
    net.register(STATION_C, c.handle_message)
    for n in (STATION_A, STATION_B, STATION_C):
        net.set_link(n, True, "演示开始：链路连通")

    def goto(hhmm: str) -> None:
        h, m = (int(x) for x in hhmm.split(":"))
        clock.t = h * 60 + m

    def snapshot(label: str, store=None) -> dict[str, Any]:
        s = balance_sheet(store or center.store, DAY)
        rec = {"step": label, "clock": clock.hm, **s}
        result.snapshots.append(rec)
        return s

    try:
        # ---- 步骤 1：中心设置今日上限 ------------------------------------
        rep.step(1, "中心设置今日共享巡检工时额度上限")
        goto("07:00")
        center.set_cap(DAY, CAP_TODAY, "山区巡护共享工时额度（演示限额 10 单位）", clock.hm)
        s = snapshot("CAP_SET_TODAY")
        rep.check("今日限额 cap=10", s["cap"] == 10, f"cap={s['cap']}")
        rep.emit("  （次日上限稍后单独收紧；今日账目与次日严格隔离）")

        # ---- 步骤 2：离线前预领 A=4、B=4 --------------------------------
        rep.step(2, "A、B 在离线前分别向中心预领 4 单位（审批接口在线）")
        goto("07:05")
        ack_a_ticket = net.send(center.preclaim(STATION_A, 4, clock.hm))
        goto("07:10")
        ack_b_ticket = net.send(center.preclaim(STATION_B, 4, clock.hm))
        s = snapshot("PRECLAIM_A4_B4")
        rep.check("A 本地独立库收到中心签名凭证 TKT-A=4",
                  ack_a_ticket and ack_a_ticket.get("status") == "TICKET_RECEIVED"
                  and a.store.query_one("SELECT units_granted FROM tickets WHERE ticket_id=?",
                                         (TICKET_A,))["units_granted"] == 4)
        rep.check("B 本地独立库收到中心签名凭证 TKT-B=4",
                  ack_b_ticket and ack_b_ticket.get("status") == "TICKET_RECEIVED"
                  and b.store.query_one("SELECT units_granted FROM tickets WHERE ticket_id=?",
                                         (TICKET_B,))["units_granted"] == 4)
        rep.check("A、B 预领合计 8 ≤ 限额 10（离线承诺上限由中心事前审批保证）",
                  s["held_active"] == 8 and s["free"] == 2,
                  f"held={s['held_active']} free={s['free']}")
        rep.emit("  两个值班站使用各自目录下的 state.db / ops.jsonl / 密钥，互不共享文件。")

        # ---- 步骤 3：显式断链，A、B 同时离线 -----------------------------
        rep.step(3, "显式网络模拟：切断 A、B 与中心的链路（两站同时离线）")
        goto("07:15")
        net.set_link(STATION_A, False, "山区链路中断：A 站进入离线模式")
        net.set_link(STATION_B, False, "山区链路中断：B 站进入离线模式")
        rep.check("网络状态：A-B? 不，A/CENTER 与 B/CENTER 均 DOWN，C/CENTER 仍 UP",
                  (not net.link_up(STATION_A, CENTER))
                  and (not net.link_up(STATION_B, CENTER))
                  and net.link_up(STATION_C, CENTER))
        rep.emit("  离线期间简报签发/更正/出发登记全部在站点本地完成，审批接口不连中心。")

        # ---- 步骤 4：A 离线签发、更正、出发 ------------------------------
        rep.step(4, "A 离线签发 3 份纸质简报；A003 出发前自行更正作废；A001/A002 出发")
        goto("07:20")
        a.issue_brief(_plan("JH-20261202-A001"), clock.hm)
        rep.emit("  07:20 签发 JH-20261202-A001 王磊 / 东线·鹰嘴崖段 / 计划 2 单位 → paper/A001.brief.txt")
        goto("07:30")
        a.register_departure(_plan("JH-20261202-A001"), clock.hm)
        rep.emit("  07:30 A001 实际出发 120 分钟 = 2 单位（按实际出发时长登记）")
        goto("07:40")
        a.issue_brief(_plan("JH-20261202-A002"), clock.hm)
        rep.emit("  07:40 签发 JH-20261202-A002 李娜 / 东线·青石沟段 / 计划 1 单位")

        goto("07:50")
        b.issue_brief(_plan("JH-20261202-B001"), clock.hm)
        rep.emit("  07:50 B 离线签发 JH-20261202-B001 陈静 / 北线·松涛谷段 / 计划 4 单位")

        goto("08:05")
        a.issue_brief(_plan("JH-20261202-A003"), clock.hm)
        rep.emit("  08:05 签发 JH-20261202-A003 赵强 / 西线·乱石坡段 / 计划 1 单位")
        goto("08:10")
        a.register_departure(_plan("JH-20261202-A002"), clock.hm)
        rep.emit("  08:10 A002 实际出发 60 分钟 = 1 单位")
        goto("08:40")
        a.correct_brief(_plan("JH-20261202-A003"),
                        "西线乱石坡临时封控，签发后、出发前由本站当场更正作废", clock.hm)
        rep.emit("  08:40 A 当场更正自己的未出发简报 A003 → CORRECTED_VOID（生成更正纸质件）")

        a_committed = committed_units(a.store, TICKET_A)
        a_returnable = returnable_units(a.store, TICKET_A)
        rep.check("A 离线台账：A001(2)+A002(1) 已出发承诺 3，A003 作废不计 → 可归还 1",
                  a_committed == 3 and a_returnable == 1,
                  f"committed={a_committed} returnable={a_returnable}")
        b_committed = __import__("patrol_quota.ledger", fromlist=["committed_units"]).committed_units(
            b.store, TICKET_B)
        rep.check("B 离线台账：B001 已签发占用 4，恰好用满原凭证", b_committed == 4,
                  f"committed={b_committed}")
        try:
            b.issue_brief({**_plan("JH-20261202-B001"), "plan_id": "JH-20261202-B002",
                            "person_id": "P-202", "person": "马超",
                            "route_id": "RT-NORTH-02", "route": "北线·回风坡段",
                            "planned_units": 1}, clock.hm)
            over_ok = False
        except Exception as exc:  # noqa: BLE001
            over_ok = type(exc).__name__ == "QuotaExceededError"
            rep.emit(f"  本地审批接口拒绝超额签发 B002：{type(exc).__name__}")
        rep.check("离线状态下 B 本地凭证硬约束生效（第 5 单位签不出来）", over_ok)
        rep.check("A、B 两份独立本地库文件互不相同且各自存在",
                  (root / "nodes" / "st-a" / "state.db").exists()
                  and (root / "nodes" / "st-b" / "state.db").exists()
                  and (root / "nodes" / "st-a" / "state.db").resolve()
                  != (root / "nodes" / "st-b" / "state.db").resolve())

        # ---- 步骤 5：A 恢复并同步批次 1 ----------------------------------
        rep.step(5, "A 链路恢复（B 仍离线）：同步离线操作批次 BATCH-A-01")
        goto("09:40")
        net.set_link(STATION_A, True, "A 站链路恢复；B 站仍离线")
        batch_a1 = a.build_sync_batch(BATCH_A1, clock.hm)
        ack_a1 = net.send(batch_a1)
        ra = net.send(ack_a1)
        s = snapshot("A_SYNC_BATCH1")
        a001 = center.store.query_one("SELECT status,actual_units FROM plans WHERE plan_id=?",
                                       ("JH-20261202-A001",))
        a003 = center.store.query_one("SELECT status FROM plans WHERE plan_id=?",
                                       ("JH-20261202-A003",))
        rep.check("中心收到并验签 A 批次，A001/A002=DEPARTED，A003=CORRECTED_VOID",
                  ack_a1 is not None and ack_a1.payload["status"] == "APPLIED"
                  and a001["status"] == "DEPARTED" and a003["status"] == "CORRECTED_VOID",
                  f"sync_ack={ra.get('status') if isinstance(ra, dict) else ra}")
        rep.check("同步只还原计划事实，额度凭证仍为 A4+B4=8（未重复计额）",
                  s["held_active"] == 8)

        # ---- 步骤 6：A 明确归还 1 ----------------------------------------
        rep.step(6, "A 确认 A003 对应 1 单位未占用，明确归还中心（RET-A-001）")
        goto("09:45")
        req_ret = a.request_return(
            TICKET_A, "JH-20261202-A003", 1,
            "A003 签发后出发前更正作废，确认 1 单位未占用，明确申请归还",
            clock.hm, RETURN_A_001)
        ack_ret = net.send(req_ret)
        ret_to_a = net.send(ack_ret)
        s = snapshot("A_RETURN_1")
        ret_row = center.store.query_one("SELECT status,units FROM returns WHERE return_id=?",
                                         (RETURN_A_001,))
        rep.check("中心受理归还并冲销 TKT-A：granted=4 returned=1 active=3",
                  ret_row is not None and ret_row["status"] == "APPLIED"
                  and s["tickets"][TICKET_A]["active"] == 3,
                  f"snapshot held={s['held_active']} free={s['free']}")
        rep.check("归还后中心总占用 7（A3+B4），cap 仍是 10（没有变成 11）",
                  s["cap"] == CAP_TODAY and s["held_active"] == 7 and s["free"] == 3)
        rep.check("A 收到签名归还响应并本地确认（TKT-A returned=1）",
                  isinstance(ret_to_a, dict) and ret_to_a.get("status") == "RETURN_ACK_CONFIRMED"
                  and a.store.query_one("SELECT units_returned FROM tickets WHERE ticket_id=?",
                                        (TICKET_A,))["units_returned"] == 1)
        rep.emit(f"  归还响应已捕获：network/messages/MSG-RET-ACK-001.json（稍后重放截图）")

        # ---- 步骤 7：中心转 C -------------------------------------------
        rep.step(7, "中心在 B 仍离线时，把 A 明确归还的 1 单位及时转拨给 C")
        goto("09:55")
        tkt_c_msg = center.grant_transfer(STATION_C, 1, clock.hm, RETURN_A_001, TRANSFER_AC)
        rc = net.send(tkt_c_msg)
        s = snapshot("TRANSFER_TO_C_1")
        rep.check("C 收到转拨凭证 TKT-C=1（basis=TRANSFER，来源 RET-A-001）",
                  rc and rc.get("status") == "TICKET_RECEIVED"
                  and s["tickets"][TICKET_C]["basis"] == "TRANSFER"
                  and s["tickets"][TICKET_C]["source_return_id"] == RETURN_A_001)
        rep.check("转拨后 A3+B4+C1=8 ≤ 10；归还冲销与转拨成对，总额不是 11",
                  s["held_active"] == 8 and s["cap"] == 10 and s["free"] == 2,
                  f"held={s['held_active']} cap={s['cap']}")
        goto("09:58")
        c.issue_brief(_plan("JH-20261202-C001"), clock.hm)
        goto("10:05")
        c.register_departure(_plan("JH-20261202-C001"), clock.hm)
        rep.emit("  09:58/10:05 C 签发 JH-20261202-C001 周敏 / 南线·云岭古道段 / 1 单位并出发 60 分钟")

        # ---- 步骤 8：重放归还响应（截图内容同源） -------------------------
        rep.step(8, "重放断链操作文件中的“归还响应”，验证幂等且额度不变 11")
        goto("10:15")
        rr = build_return_replay_lines(root)
        result.replay_report_text = rr.text
        for ln in rr.lines:
            rep.emit(ln)
        rep.check("归还响应重放全套检查通过（链校验/重建/幂等/11 反例）", rr.all_ok,
                  f"{sum(1 for _, ok, _ in rr.checks if ok)}/{len(rr.checks)} 项")

        # ---- 步骤 9：B 持原凭证出发（仍离线） ----------------------------
        rep.step(9, "B 后续仍离线，持原凭证 TKT-B 为 B001 登记实际出发，原凭证持续有效")
        goto("10:20")
        b.register_departure(_plan("JH-20261202-B001"), clock.hm)
        bplan = b.store.query_one("SELECT status,actual_units FROM plans WHERE plan_id=?",
                                  ("JH-20261202-B001",))
        rep.check("B001 以原凭证离线出发成功：DEPARTED，实际 240 分钟=4 单位",
                  bplan["status"] == "DEPARTED" and bplan["actual_units"] == 4)
        rep.check("中心转拨 C 未触碰 B 的原凭证：TKT-B 仍 granted=4 returned=0 active=4",
                  center.store.query_one("SELECT units_granted,units_returned FROM tickets "
                                        "WHERE ticket_id=?", (TICKET_B,))["units_returned"] == 0
                  and balance_sheet(center.store, DAY)["tickets"][TICKET_B]["active"] == 4)
        try:
            b.issue_brief({**_plan("JH-20261202-B001"), "plan_id": "JH-20261202-B003",
                            "person_id": "P-203", "person": "孙丽",
                            "route_id": "RT-NORTH-03", "route": "北线·鹰嘴回线段",
                            "planned_units": 1}, clock.hm)
            b_over = False
        except QuotaExceededError:
            b_over = True
        rep.check("B 出发用满 4 单位后重启前再签 1 单位仍被本地拒绝（承诺不恢复/不重置）", b_over)

        # ---- 步骤 10：B 重启 + 并发恢复 ----------------------------------
        rep.step(10, "B 站点重启后恢复链路，12 个并发恢复投递同一同步批次")
        goto("10:45")
        b.close()
        b = StationNode(STATION_B, root / "nodes" / "st-b", key=keys[STATION_B],
                        peer_keys={CENTER: keys[CENTER]})
        net.handlers[STATION_B] = b.handle_message
        rep.check("重启后 B 从操作文件+本地库恢复：B001 出发承诺仍在、已用 4 单位",
                  b.store.query_one("SELECT status,actual_units FROM plans WHERE plan_id=?",
                                     ("JH-20261202-B001",))["status"] == "DEPARTED"
                  and committed_units(b.store, TICKET_B) == 4)
        net.set_link(STATION_B, True, "B 站重启完成，链路恢复；并发重发同一批次")
        batch_b1 = b.build_sync_batch(BATCH_B1, clock.hm)
        net._save_message_file(batch_b1)
        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = [pool.submit(net.deliver, batch_b1, duplicate=True) for _ in range(12)]
            results = [f.result() for f in futures]
        statuses = [r.payload.get("status") for r in results if isinstance(r, Message)]
        applied_acks = [r for r in results if isinstance(r, Message)
                        and r.payload.get("status") == "APPLIED"]
        dup_count = statuses.count("DUPLICATE_BATCH")
        rep.check("12 次并发恢复中恰好 1 次 APPLIED，其余 11 次 DUPLICATE_BATCH",
                  len(applied_acks) == 1 and dup_count == 11,
                  f"applied={len(applied_acks)} duplicate={dup_count}")
        ack_b = net.send(applied_acks[0])
        rep.check("B 收到同步回执并记录位点", isinstance(ack_b, dict)
                  and ack_b.get("status") == "APPLIED"
                  and b.store.get_meta("last_synced_seq") is not None)
        b_plan_cnt = center.store.query_one(
            "SELECT COUNT(*) c FROM plans WHERE plan_id=?", ("JH-20261202-B001",))["c"]
        b_dep_events = center.store.query_one(
            "SELECT COUNT(*) c FROM plan_events WHERE plan_id=? AND kind='DEPARTURE_REGISTERED'",
            ("JH-20261202-B001",))["c"]
        s = snapshot("B_CONCURRENT_RECOVERY")
        rep.check("并发恢复没有另造份额：中心 B001 仅 1 条计划、出发事件仅 1 条，总占用仍 8",
                  b_plan_cnt == 1 and b_dep_events == 1 and s["held_active"] == 8
                  and s["tickets"][TICKET_B]["active"] == 4)

        # ---- 步骤 11：A 延迟现场回报 + 重启 + 延迟投递 --------------------
        rep.step(11, "A 已出发路线的现场回报延迟生成/延迟投递；中心与 A 重启后仍必须保留")
        goto("10:50")
        a.create_field_report(_plan("JH-20261202-A001"), "FR-A001-01",
                              _plan("JH-20261202-A001")["report_event_at"],
                              _plan("JH-20261202-A001")["report_summary"], clock.hm)
        a.create_field_report(_plan("JH-20261202-A002"), "FR-A002-01",
                              _plan("JH-20261202-A002")["report_event_at"],
                              _plan("JH-20261202-A002")["report_summary"], clock.hm)
        batch_a2 = a.build_sync_batch(BATCH_A2, clock.hm)
        net.send(batch_a2, delay_minutes=20)
        rep.emit("  BATCH-A-02（含两份延迟现场回报）进入网络延迟队列，20 分钟后投递")

        goto("11:00")
        center.close()
        center = CenterNode(root / "nodes" / "center", key=keys[CENTER],
                             peer_keys={STATION_A: keys[STATION_A], STATION_B: keys[STATION_B],
                                         STATION_C: keys[STATION_C]})
        net.handlers[CENTER] = center.handle_message
        rep.emit("  11:00 中心进程重启（state.db 与 ops.jsonl 持久化，在途延迟消息仍在模拟器队列）")
        goto("11:02")
        a.close()
        a = StationNode(STATION_A, root / "nodes" / "st-a", key=keys[STATION_A],
                         peer_keys={CENTER: keys[CENTER]})
        net.handlers[STATION_A] = a.handle_message
        rep.emit("  11:02 A 站重启")

        goto("11:06")
        c.create_field_report(_plan("JH-20261202-C001"), "FR-C001-01", "11:06",
                             _plan("JH-20261202-C001")["report_summary"], clock.hm)
        batch_c1 = c.build_sync_batch(BATCH_C1, clock.hm)
        ack_c = net.send(batch_c1)
        net.send(ack_c)
        rep.check("C 批次（签发/出发/回报）在中心重启后正常入账",
                  ack_c is not None and ack_c.payload["status"] == "APPLIED")

        goto("11:10")
        pump_results = net.pump()
        ack_a2 = pump_results[0] if pump_results else None
        if isinstance(ack_a2, Message):
            net.send(ack_a2)
        a001_after = center.store.query_one(
            "SELECT status,report_id,report_event_ts,report_summary FROM plans WHERE plan_id=?",
            ("JH-20261202-A001",))
        rep.check("延迟 20 分钟的 A001 现场回报投递到重启后的中心并保留（含现场时间 09:32）",
                  a001_after["status"] == "REPORTED"
                  and a001_after["report_id"] == "FR-A001-01"
                  and a001_after["report_event_ts"] == "09:32"
                  and "落石" in (a001_after["report_summary"] or ""))

        goto("11:12")
        center.close()
        center = CenterNode(root / "nodes" / "center", key=keys[CENTER],
                             peer_keys={STATION_A: keys[STATION_A], STATION_B: keys[STATION_B],
                                         STATION_C: keys[STATION_C]})
        net.handlers[CENTER] = center.handle_message
        a001_restart = center.store.query_one(
            "SELECT report_id,report_summary FROM plans WHERE plan_id=?",
            ("JH-20261202-A001",))
        rep.check("中心再次重启后，延迟现场回报仍在库（重启不丢已出发回报）",
                  a001_restart["report_id"] == "FR-A001-01" and "落石" in a001_restart["report_summary"])
        s = snapshot("LATE_REPORTS_PERSISTED")

        # ---- 步骤 12：次日上限收紧 + 跨日归账被拒 -----------------------
        rep.step(12, "中心收紧次日（2026-12-03）上限为 8；今日已签发出发不得归到次日")
        goto("11:15")
        center.set_cap(DAY_NEXT, CAP_NEXT_TIGHTENED, "次日天气预警，收紧共享工时上限", clock.hm)
        next_snap = balance_sheet(center.store, DAY_NEXT)
        today_snap = balance_sheet(center.store, DAY)
        rep.check("次日 cap=8 且次日无任何承诺（今日计划不串日）",
                  next_snap["cap"] == 8 and next_snap["held_active"] == 0)
        rep.check("今日 cap 仍为 10、今日承诺合计仍为 8",
                  today_snap["cap"] == 10 and today_snap["held_active"] == 8)
        try:
            center.reject_day_reassignment("JH-20261202-A001", DAY_NEXT)
            rejected = False
        except Exception as exc:  # noqa: BLE001
            rejected = type(exc).__name__ == "DayBoundaryError"
            rep.emit(f"  跨日改挂被拒绝：{type(exc).__name__}: {exc}")
        rep.check("把今日已签发出发临时归到次日的操作被 DayBoundaryError 拒绝", rejected)

        # ---- 步骤 13：最终不变量 + 操作文件重建 ---------------------------
        rep.step(13, "终态核对：不变量、哈希链、由操作文件重建四个独立库")
        final_snap = balance_sheet(center.store, DAY)
        result.snapshots.append({"step": "FINAL", "clock": clock.hm, **final_snap})
        rep.check("终态共享额度不变量：cap=10，A3+B4+C1=8 ≤ 10，无负占用",
                  final_snap["cap"] == 10 and final_snap["held_active"] == 8
                  and all(t["active"] >= 0 for t in final_snap["tickets"].values()),
                  json.dumps({k: final_snap["tickets"][k]["active"]
                              for k in sorted(final_snap["tickets"])}, ensure_ascii=False))
        rebuild_rep = verify_and_rebuild(root)
        for ln in rebuild_rep.lines:
            rep.emit(ln)
        rep.check("全部节点哈希链完整且可由操作文件重建、快照一致", rebuild_rep.all_ok)

        # ---- 导出承诺台账 ------------------------------------------------
        plans_rows = [dict(r) for r in center.store.query(
            "SELECT * FROM plans ORDER BY plan_id")]
        reports_dir = root / "reports"
        (reports_dir / "commitments_by_plan.json").write_text(
            json.dumps({"day": DAY, "cap_today": CAP_TODAY,
                        "cap_next": {DAY_NEXT: CAP_NEXT_TIGHTENED},
                        "balance": final_snap, "plans": plans_rows,
                        "snapshots": result.snapshots},
                       ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")
        with (reports_dir / "commitments_by_plan.csv").open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow([cn for _, cn in CSV_COLUMNS])
            for r in plans_rows:
                writer.writerow([r.get(k, "") for k, _ in CSV_COLUMNS])
        rep.emit()
        rep.emit(f"承诺台账已导出：{reports_dir / 'commitments_by_plan.csv'}")
        rep.emit(f"网络捕获文件：{root / 'network' / 'capture.jsonl'}")
        rep.emit(f"各站纸质简报：{root / 'nodes' / 'st-a' / 'paper'}/ 与 st-b、st-c")

        result.checks_total = len(rep.checks)
        result.checks_passed = sum(1 for c in rep.checks if c.ok)
        return result

    finally:
        net.close()
        try:
            center.close()
        except Exception:
            pass
