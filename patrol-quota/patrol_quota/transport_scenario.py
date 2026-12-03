"""可复跑的接力运输剧本：可换乘备选班次 + 已交出件必须等原站回执。

剧本在既有巡护系统的中心库上运行，并复用 ``NetworkSim`` 做显式断链/重复投递。
时间从 13:00 开始，全部为整数分钟：

* 主接力 ``TR-SH-P1 + TR-SH-P2`` 13:20→15:20，最快送达；
* 备选换乘 ``TR-SH-A1 + TR-SH-A2`` 14:40→16:40，走另一条已登记路线；
* 高优先级电池 ``BAT-001`` 先排入主接力，并在 13:10 取得凭据 ``TC-BAT-001-01``；
* 13:15 既有复通入口对主路线提交封闭单 ``CL-TR-RELAY-1[2000,5000)``，
  主班次 P1/P2 均不可通行：P2 与纸质件 PAPER-001 的未签发整段接力失效；
  已签发的 BAT 凭据仍未结清，不能改派；
* 13:17 中心重启，凭据和失效安排仍可查到；
* 13:22 A 站断链，13:25 凭原凭据本地登记“未装运”回执；回执在断链期间滞留；
* 14:10 链路恢复，中心幂等收到未装运回执，释放 P1 车位，BAT 回到 A 站；
* 14:15 重新排程，BAT 与 PAPER 改走备选换乘；
* 随后 BAT 的新凭据逐段签发、抵达回执幂等入账，16:40 准时到达 C 站。
"""
from __future__ import annotations

import argparse
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import STATION_A, STATION_B
from .network import Clock, NetworkSim
from .nodes import CenterNode
from .report import Reporter
from .transport import (
    CENTER,
    OBJECT_DELIVERED,
    OBJECT_SCHEDULED,
    TransportError,
    TransportStation,
    fmt_minute,
    render_board,
)

ROUTE_MAIN = "RT-SOUTH-01"
ROUTE_ALT = "RT-BYPASS-RELAY-01"
P1 = "TR-SH-P1"
P2 = "TR-SH-P2"
A1 = "TR-SH-A1"
A2 = "TR-SH-A2"
C1 = "TR-SH-C1"
C2 = "TR-SH-C2"
BAT = "BAT-001"
PAPER = "PAPER-001"
CRED_OLD = "TC-BAT-001-01"
CRED_ALT_1 = "TC-BAT-001-02"
CRED_ALT_2 = "TC-BAT-001-03"


@dataclass
class TransportScenarioResult:
    root: Path
    rep: Reporter
    clock: Clock
    net: NetworkSim
    center: CenterNode
    station_a: TransportStation
    board: dict[str, Any]


def _status(center: CenterNode, object_id: str, shift_id: str) -> dict[str, Any] | None:
    return center.store.query_one(
        "SELECT status,credential_id FROM tr_legs "
        "WHERE object_id=? AND shift_id=? ORDER BY leg_no DESC LIMIT 1",
        (object_id, shift_id))


def _receipt_count(station: TransportStation) -> int:
    return int(station.store.query_one("SELECT COUNT(*) c FROM ts_receipts")["c"])


def run_transport_scenario(root: Path | str, rep: Reporter | None = None, *,
                          center: CenterNode | None = None,
                          clock: Clock | None = None,
                          fresh: bool = False) -> TransportScenarioResult:
    root = Path(root)
    if fresh and root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    rep = rep or Reporter(echo=True)
    own_center = center is None
    center = center or CenterNode(root / "nodes" / "center")
    svc = center.transport
    clock = clock or Clock(start_hour=13, start_minute=0)

    net = NetworkSim(root / "transport-sim", clock)
    station_a = TransportStation(
        STATION_A, root / "nodes" / "st-a" / "transport", center_key=center.key)
    station_b = TransportStation(
        STATION_B, root / "nodes" / "st-b" / "transport", center_key=center.key)
    holder: dict[str, CenterNode] = {"center": center}

    net.register(STATION_A, station_a.handle_message)
    net.register(STATION_B, station_b.handle_message)

    def center_receipt_handler(msg):
        return holder["center"].transport.accept_receipt(msg.payload["receipt"])

    net.register(CENTER, center_receipt_handler)
    net.set_link(STATION_A, True, "运输剧本开始：A 站链路连通")
    net.set_link(STATION_B, True, "B 中继交接站链路连通")

    def goto(hhmm: str) -> int:
        h, m = (int(x) for x in hhmm.split(":"))
        clock.t = h * 60 + m
        return svc.advance_to(clock.t, reason=f"剧本时钟到 {hhmm}")

    try:
        # ---- 1) 登记路线、班次和物件 ------------------------------------
        rep.step(1, "登记两条已登记路线与四个巡护车班次（含同分钟换乘）")
        svc.register_route(
            request_id="TR-ROUTE-MAIN", route_id=ROUTE_MAIN,
            name="南线·云岭古道（复用复通路线）", start_m=0, end_m=12000)
        svc.register_route(
            request_id="TR-ROUTE-ALT", route_id=ROUTE_ALT,
            name="东线备选绕行线", start_m=0, end_m=8000)
        # 主路线同时进入既有“中心复通”路线台账；集成演示中它已由复通剧本登记。
        if center.store.query_one(
                "SELECT 1 FROM routes WHERE route_id=?", (ROUTE_MAIN,)) is None:
            route_mirror = center.reopen_request({
                "request_id": "TR-REOPEN-ROUTE-MAIN", "kind": "ROUTE_REGISTER",
                "payload": {"route_id": ROUTE_MAIN, "name": "南线·云岭古道（运输主路线）",
                            "start_m": 0, "end_m": 12000, "ts": "13:00"}})
            rep.check("运输主路线登记到既有中心复通路线台账",
                      route_mirror["status"] == "APPLIED", str(route_mirror)[:160])
        else:
            rep.emit("  主路线 RT-SOUTH-01 已存在于既有复通台账，运输服务直接读取其通行状态")

        shifts = [
            dict(request_id="TR-SH-P1", shift_id=P1, origin_station=STATION_A,
                 destination_station="ST-B", depart_min="13:20", arrive_min="14:20",
                 capacity=2, route_id=ROUTE_MAIN, start_m=1000, end_m=4000),
            dict(request_id="TR-SH-P2", shift_id=P2, origin_station="ST-B",
                 destination_station="ST-C", depart_min="14:20", arrive_min="15:20",
                 capacity=2, route_id=ROUTE_MAIN, start_m=4000, end_m=7000),
            dict(request_id="TR-SH-A1", shift_id=A1, origin_station=STATION_A,
                 destination_station="ST-B", depart_min="14:40", arrive_min="15:40",
                 capacity=2, route_id=ROUTE_ALT, start_m=0, end_m=6000),
            dict(request_id="TR-SH-A2", shift_id=A2, origin_station="ST-B",
                 destination_station="ST-C", depart_min="15:40", arrive_min="16:40",
                 capacity=2, route_id=ROUTE_ALT, start_m=0, end_m=6000),
            dict(request_id="TR-SH-C1", shift_id=C1, origin_station=STATION_A,
                 destination_station="ST-B", depart_min="17:30", arrive_min="18:30",
                 capacity=2, route_id=ROUTE_ALT, start_m=0, end_m=7000),
            dict(request_id="TR-SH-C2", shift_id=C2, origin_station="ST-B",
                 destination_station="ST-C", depart_min="18:30", arrive_min="19:30",
                 capacity=2, route_id=ROUTE_ALT, start_m=0, end_m=7000),
        ]
        for s in shifts:
            r = svc.register_shift(**s)
            rep.check(f"班次 {s['shift_id']} 登记成功", r["status"] == "APPLIED",
                      f"{s['origin_station']}→{s['destination_station']} "
                      f"{fmt_minute(parse(s['depart_min']))}-{fmt_minute(parse(s['arrive_min']))}")

        goto("13:00")
        svc.register_object(
            request_id="TR-OBJ-BAT", object_id=BAT, object_type="BATTERY",
            name="山区值班站备用电池组", origin_station=STATION_A,
            destination_station="ST-C", available_min="13:00", deadline_min="17:00",
            priority=10)
        svc.register_object(
            request_id="TR-OBJ-PAPER", object_id=PAPER, object_type="PAPER_RECORD",
            name="纸质运行记录箱", origin_station=STATION_A,
            destination_station="ST-C", available_min="13:00", deadline_min="20:00",
            priority=5)
        rep.check("两个待送物件按优先级 10 的电池在前、优先级 5 的记录在后",
                  [o["object_id"] for o in svc.board()["objects"][:2]] == [BAT, PAPER])

        # ---- 2) 首次排程：主接力更快，两件都能纳入 -----------------------
        rep.step(2, "按优先级/编号排程：选择最快主接力，P1/P2 各占两件车位")
        plan1 = svc.schedule(request_id="TR-SCHED-INITIAL")
        rep.check("电池 BAT-001 纳入主接力 P1→P2，15:20 送达",
                  plan1["included"] == [BAT, PAPER]
                  and plan1["plans"][BAT]["shift_ids"] == [P1, P2]
                  and plan1["plans"][BAT]["final_arrive_min"] == 920,
                  json.dumps(plan1["plans"], ensure_ascii=False))
        board = svc.board()
        p1 = next(s for s in board["shifts"] if s["shift_id"] == P1)
        p2 = next(s for s in board["shifts"] if s["shift_id"] == P2)
        rep.check("主班次 P1/P2 各被两件预留占满：used=2/capacity=2/free=0",
                  p1["used_seats"] == 2 and p1["free_seats"] == 0
                  and p2["used_seats"] == 2 and p2["free_seats"] == 0)

        # ---- 3) 签发第一件的下一班凭据并经显式网络送达站点 ----------------
        rep.step(3, "13:10 中心为 BAT-001 的当前下一班 P1 签发凭据，A 站本地收存")
        goto("13:10")
        cred_old = svc.issue_credential(
            credential_id=CRED_OLD, object_id=BAT,
            request_id="TR-CRED-BAT-OLD")
        cred_msg = svc.credential_message(cred_old)
        ack = net.send(cred_msg)
        dup_ack = net.deliver(cred_msg, duplicate=True)
        station_cred_count = station_a.store.query_one(
            "SELECT COUNT(*) c FROM ts_credentials")["c"]
        rep.check("A 站收到验签凭据并落本地库；重复凭据投递只保留一份",
                  isinstance(ack, dict) and ack["status"] == "CREDENTIAL_RECEIVED"
                  and isinstance(dup_ack, dict)
                  and dup_ack["status"] == "CREDENTIAL_DUPLICATE"
                  and station_cred_count == 1,
                  f"ack={ack}; dup={dup_ack}")
        rep.check("凭据只能签给当前下一班 P1；腿状态转为 CREDENTIALED",
                  cred_old["shift_id"] == P1
                  and _status(center, BAT, P1)["status"] == "CREDENTIALED"
                  and _status(center, BAT, P1)["credential_id"] == CRED_OLD)

        # ---- 4) 既有复通入口封路，运输服务联动失效 -----------------------
        rep.step(4, "13:15 通过既有中心复通入口提交 CL-TR-RELAY-1[2000,5000)")
        road = center.reopen_request({
            "request_id": "TR-REOPEN-CL-RELAY", "kind": "CLOSURE_SUBMIT",
            "payload": {"closure_id": "CL-TR-RELAY-1", "route_id": ROUTE_MAIN,
                        "start_m": 2000, "end_m": 5000,
                        "reason": "运输剧本：K2+000–K5+000 临时道路封闭",
                        "ts": "13:15"}})
        rep.check("复通封闭单提交成功（原工时/复通入口未被改动）",
                  road["status"] == "APPLIED", str(road)[:200])
        change = svc.note_road_change(
            ROUTE_MAIN, reason="CL-TR-RELAY-1[2000,5000)",
            request_id="TR-ROAD-CHANGE-1")
        rep.check("全段判定使 P1[1000,4000) 与 P2[4000,7000) 均不可通行",
                  set(change["affected_shift_ids"]) == {P1, P2},
                  json.dumps(change, ensure_ascii=False))
        bat_p1 = _status(center, BAT, P1)
        bat_p2 = _status(center, BAT, P2)
        paper_p1 = _status(center, PAPER, P1)
        paper_p2 = _status(center, PAPER, P2)
        rep.check("BAT 已签发的 P1 凭据保留为未结清；其未签发 P2 整段接力失效",
                  bat_p1["status"] == "CREDENTIALED" and bat_p1["credential_id"] == CRED_OLD
                  and bat_p2["status"] == "INVALIDATED")
        rep.check("PAPER 尚未签发的 P1/P2 整条接力全部失效并释放预留",
                  paper_p1["status"] == "INVALIDATED" and paper_p2["status"] == "INVALIDATED")
        rep.check("封路后 P1 只剩 BAT 凭据车位 1 个，P2 无占用",
                  next(s for s in svc.board()["shifts"] if s["shift_id"] == P1)[
                      "used_seats"] == 1
                  and next(s for s in svc.board()["shifts"] if s["shift_id"] == P2)[
                      "used_seats"] == 0)

        # ---- 5) 中心重启：未结清凭据和有效状态仍可查 ----------------------
        rep.step(5, "13:17 中心进程重启，核验运输安排与未结清凭据持久化")
        goto("13:17")
        center.store.close()
        center = CenterNode(root / "nodes" / "center", key=center.key)
        holder["center"] = center
        net.handlers[CENTER] = center_receipt_handler
        svc = center.transport
        outstanding = svc.outstanding_credentials()
        rep.check("重启后仍能查到唯一未结清凭据 TC-BAT-001-01",
                  len(outstanding) == 1 and outstanding[0]["credential_id"] == CRED_OLD
                  and outstanding[0]["status"] == "ISSUED")
        rep.check("重启后失效腿状态仍在，PAPER 回到在站待排程",
                  _status(center, PAPER, P1)["status"] == "INVALIDATED"
                  and center.store.query_one(
                      "SELECT status FROM tr_objects WHERE object_id=?", (PAPER,))[
                      "status"] == "PENDING")

        # ---- 6) 先重排剩余物件；BAT 因回执未结不参与 ---------------------
        rep.step(6, "13:20 重新排程：PAPER 改用可换乘备选 A1→A2；BAT 仍被凭据锁住")
        goto("13:20")
        plan_paper = svc.schedule(request_id="TR-SCHED-PAPER-ALT")
        rep.check("PAPER 纳入备选接力 A1→A2（16:40 到达，早于其 20:00 截止）",
                  plan_paper["included"] == [PAPER]
                  and plan_paper["plans"][PAPER]["shift_ids"] == [A1, A2]
                  and plan_paper["plans"][PAPER]["final_arrive_min"] == 1000,
                  json.dumps(plan_paper["plans"], ensure_ascii=False))
        bat_wait = svc.schedule(request_id="TR-SCHED-BAT-WAIT", object_ids=[BAT])
        rep.check("等待回执的 BAT 不参与排程，返回 WAITING_RECEIPT",
                  bat_wait["included"] == []
                  and bat_wait["waiting"][0]["object_id"] == BAT
                  and bat_wait["waiting"][0]["credential_id"] == CRED_OLD)
        rejected_alt = False
        try:
            svc.issue_credential(
                credential_id="TC-BAT-ALT-REJECT", object_id=BAT,
                request_id="TR-CRED-BAT-ALT-REJECT")
        except TransportError:
            rejected_alt = True
        rep.check("未结清期间不能为 BAT 的备选班次另签凭据/另行交出", rejected_alt)

        # ---- 7) 断链：站点凭原凭据登记未装运最终回执 ---------------------
        rep.step(7, "13:22 A 站断链；13:25 站点本地登记“确认未装运”")
        net.set_link(STATION_A, False, "运输回执链路中断：A 站进入离线模式")
        goto("13:25")
        unship = station_a.record_receipt(
            CRED_OLD, "UNSHIPPED", at_min="13:25",
            receipt_id="RCP-BAT-UNSHIP-1",
            note="CL-TR-RELAY-1 封路覆盖 P1 全段，车辆未装运电池")
        unship_dup = station_a.record_receipt(
            CRED_OLD, "UNSHIPPED", at_min="13:25",
            receipt_id="RCP-BAT-UNSHIP-1")
        rep.check("A 站本地生成唯一最终未装运回执；重复登记不新增回执",
                  unship["status"] == "RECEIPT_RECORDED"
                  and unship["kind"] == "UNSHIPPED"
                  and unship_dup.get("duplicate_delivery") is True
                  and _receipt_count(station_a) == 1)
        receipt_msg = station_a.receipt_message(unship)
        blocked = net.send(receipt_msg)
        center_receipt_rows = center.store.query_one(
            "SELECT COUNT(*) c FROM tr_receipts")["c"]
        center_cred_status = center.store.query_one(
            "SELECT status FROM tr_credentials WHERE credential_id=?", (CRED_OLD,))[
            "status"]
        rep.check("断链期间回执投递被模拟器阻断，中心仍只见 ISSUED 凭据且无回执入账",
                  blocked is None and center_receipt_rows == 0
                  and center_cred_status == "ISSUED"
                  and len(svc.outstanding_credentials()) == 1)
        goto("14:00")
        rep.check("即使班次已过/时钟继续，未结清凭据仍可查询，车位不释放",
                  len(svc.outstanding_credentials()) == 1
                  and next(s for s in svc.board()["shifts"] if s["shift_id"] == P1)[
                      "used_seats"] == 1)

        # ---- 8) 链路恢复，迟到/重送回执幂等入账 ---------------------------
        rep.step(8, "14:10 链路恢复，原站未装运回执送达中心并幂等重放")
        goto("14:10")
        net.set_link(STATION_A, True, "A 站运输回执链路恢复")
        accepted = net.deliver(receipt_msg)
        accepted_dup = net.deliver(receipt_msg, duplicate=True)
        rep.check("中心接受 UNSHIPPED：释放 P1 凭据车位，BAT 回到 A 站可重排",
                  isinstance(accepted, dict) and accepted["status"] == "APPLIED"
                  and accepted["kind"] == "UNSHIPPED"
                  and accepted["seat_effect"] == "CREDENTIAL_SEAT_RELEASED",
                  str(accepted))
        rep.check("同一回执重送只去重，不第二次释放车位",
                  isinstance(accepted_dup, dict)
                  and accepted_dup["status"] == "DUPLICATE_RECEIPT"
                  and center.store.query_one("SELECT COUNT(*) c FROM tr_receipts")["c"] == 1
                  and center.store.query_one(
                      "SELECT status FROM tr_credentials WHERE credential_id=?",
                      (CRED_OLD,))["status"] == "UNSHIPPED"
                  and next(s for s in svc.board()["shifts"] if s["shift_id"] == P1)[
                      "used_seats"] == 0
                  and center.store.query_one(
                      "SELECT current_station,status FROM tr_objects WHERE object_id=?",
                      (BAT,))["current_station"] == STATION_A)

        # ---- 9) 复通未发生：重新排程才会得到备选新安排 -------------------
        rep.step(9, "14:15 道路仍封闭；一次重新排程替换所有未签发预留，BAT 改走备选")
        goto("14:15")
        replan = svc.schedule(request_id="TR-SCHED-BAT-REPLAN")
        rep.check("重新排程同时纳入 BAT(优先级10) 与 PAPER(优先级5)，均选 A1→A2",
                  replan["included"] == [BAT, PAPER]
                  and replan["plans"][BAT]["shift_ids"] == [A1, A2]
                  and replan["plans"][PAPER]["shift_ids"] == [A1, A2]
                  and replan["plans"][BAT]["final_arrive_min"] == 1000,
                  json.dumps(replan["plans"], ensure_ascii=False))
        alt_a1 = next(s for s in svc.board()["shifts"] if s["shift_id"] == A1)
        alt_a2 = next(s for s in svc.board()["shifts"] if s["shift_id"] == A2)
        rep.check("备选班次容量 2：BAT 与 PAPER 各一位，余位 0；主路线仍不可用",
                  alt_a1["used_seats"] == 2 and alt_a2["used_seats"] == 2
                  and alt_a1["free_seats"] == 0 and alt_a1["passable_now"] is True
                  and next(s for s in svc.board()["shifts"] if s["shift_id"] == P1)[
                      "passable_now"] is False)

        # ---- 10) 新凭据逐段交接并完成送达 --------------------------------
        rep.step(10, "14:20 为 BAT 的备选第一段签发新凭据；15:40 抵达回执推进换乘")
        goto("14:20")
        cred2 = svc.issue_credential(
            credential_id=CRED_ALT_1, object_id=BAT, request_id="TR-CRED-BAT-A1")
        net.send(svc.credential_message(cred2))
        rep.check("新凭据签给当前下一班 A1，且封路中的主班次不会被选择",
                  cred2["shift_id"] == A1 and cred2["from_station"] == STATION_A)

        goto("15:40")
        arr2 = station_a.record_receipt(
            CRED_ALT_1, "ARRIVED", at_min="15:40",
            receipt_id="RCP-BAT-ARRIVE-A1-1", note="电池随 A1 抵达 ST-B，同分钟换乘 A2")
        acc2 = center.transport.accept_receipt(arr2)
        rep.check("A1 抵达回执在到达分钟起登记并被中心接受，BAT 确认在 ST-B@15:40",
                  acc2["status"] == "APPLIED" and acc2["kind"] == "ARRIVED"
                  and acc2["handover_station"] == "ST-B"
                  and acc2["handover_min"] == 940
                  and center.store.query_one(
                      "SELECT current_station,current_ready_min FROM tr_objects "
                      "WHERE object_id=?", (BAT,))["current_station"] == "ST-B")
        cred3 = svc.issue_credential(
            credential_id=CRED_ALT_2, object_id=BAT, request_id="TR-CRED-BAT-A2")
        cred3_ack = net.send(svc.credential_message(cred3))
        rep.check("同分钟可接 A2 出发；第二张凭据签给当前交接站 ST-B 的 A2，B 站本地收存",
                  cred3["shift_id"] == A2 and cred3["depart_min"] == 940
                  and cred3["from_station"] == "ST-B"
                  and isinstance(cred3_ack, dict)
                  and cred3_ack["status"] == "CREDENTIAL_RECEIVED")

        goto("16:40")
        arr3 = station_b.record_receipt(
            CRED_ALT_2, "ARRIVED", at_min="16:40",
            receipt_id="RCP-BAT-ARRIVE-A2-1", note="电池随 A2 抵达 ST-C")
        acc3 = net.send(station_b.receipt_message(arr3))
        dup_arr3 = center.transport.accept_receipt(arr3)
        bat_row = center.store.query_one(
            "SELECT status,current_station,current_ready_min FROM tr_objects "
            "WHERE object_id=?", (BAT,))
        rep.check("BAT 于 16:40 准时送达 ST-C（截止 17:00），抵达回执重送不重复交付",
                  acc3["status"] == "APPLIED" and acc3["object_status"] == OBJECT_DELIVERED
                  and bat_row["status"] == OBJECT_DELIVERED
                  and bat_row["current_station"] == "ST-C"
                  and bat_row["current_ready_min"] == 1000
                  and dup_arr3["status"] == "DUPLICATE_RECEIPT"
                  and center.store.query_one(
                      "SELECT COUNT(*) c FROM tr_receipts WHERE credential_id=?",
                      (CRED_ALT_2,))["c"] == 1)
        # PAPER 的 A1 预留 14:40 已过且始终未签发；时钟到 15:40 时整段安排
        # 已按规则失效。16:40 BAT 完成后，为 PAPER 重新排到更晚的 C1→C2。
        paper_a1 = _status(center, PAPER, A1)
        paper_a2 = _status(center, PAPER, A2)
        rep.check("PAPER 未签发的 A1/A2 预留超过出发分钟后整段失效并释放车位",
                  paper_a1["status"] == "INVALIDATED" and paper_a2["status"] == "INVALIDATED")
        paper_final = svc.schedule(request_id="TR-SCHED-PAPER-LATE")
        rep.check("PAPER 16:40 重新排程到更晚可换乘 C1→C2，19:30 送达且不超 20:00",
                  paper_final["included"] == [PAPER]
                  and paper_final["plans"][PAPER]["shift_ids"] == [C1, C2]
                  and paper_final["plans"][PAPER]["final_arrive_min"] == 1170,
                  json.dumps(paper_final["plans"], ensure_ascii=False))
        final_board = svc.board()
        a1_view = next(s for s in final_board["shifts"] if s["shift_id"] == A1)
        a2_view = next(s for s in final_board["shifts"] if s["shift_id"] == A2)
        c1_view = next(s for s in final_board["shifts"] if s["shift_id"] == C1)
        c2_view = next(s for s in final_board["shifts"] if s["shift_id"] == C2)
        rep.check("终态无未结清凭据；BAT 在 A1/A2 的抵达车位永久计入（各 1），"
                  "PAPER 新 C1/C2 预留各占 1 位",
                  final_board["outstanding_credentials"] == []
                  and a1_view["used_seats"] == 1 and a2_view["used_seats"] == 1
                  and c1_view["used_seats"] == 1 and c2_view["used_seats"] == 1
                  and next(o for o in final_board["objects"] if o["object_id"] == PAPER)[
                      "status"] == OBJECT_SCHEDULED)

        # ---- 11) 导出看板与完整台账 --------------------------------------
        reports = root / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "transport_board.txt").write_text(
            render_board(final_board), encoding="utf-8")
        (reports / "transport_state.json").write_text(
            json.dumps(final_board, ensure_ascii=False, indent=2, sort_keys=True,
                       default=str),
            encoding="utf-8")
        rep.emit()
        rep.emit(render_board(final_board).rstrip())
        return TransportScenarioResult(
            root=root, rep=rep, clock=clock, net=net, center=center,
            station_a=station_a, board=final_board)
    finally:
        net.close()
        if own_center:
            try:
                center.close()
            except Exception:
                pass
        try:
            station_a.close()
        except Exception:
            pass
        try:
            station_b.close()
        except Exception:
            pass


def parse(value: str) -> int:
    h, m = (int(x) for x in value.split(":"))
    return h * 60 + m


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="patrol_quota.transport_scenario")
    parser.add_argument("--root", default="run/transport-demo")
    parser.add_argument("--report", default="evidence/transport_transcript.txt")
    parser.add_argument("--no-report", action="store_true")
    args = parser.parse_args(argv)

    report_path = None if args.no_report else Path(args.report)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
    with Reporter(report_path) as rep:
        result = run_transport_scenario(Path(args.root), rep, fresh=True)
        rep.summary()
        ok = bool(rep.checks and all(c.ok for c in rep.checks))
    print(f"运输剧本看板: {result.root / 'reports' / 'transport_board.txt'}")
    print(f"运输台账 JSON: {result.root / 'reports' / 'transport_state.json'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
