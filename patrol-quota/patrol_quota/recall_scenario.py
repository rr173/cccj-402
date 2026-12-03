"""可复跑的电池批次召回剧本：入库 → 多次分装 → 迟到的核查单。

剧本在同一个中心节点上依次使用四个入口，证明新增召回服务与原运输、
巡护工时、道路复通入口并存可用：

* 运输入口：三个电池物件经接力运输送达 ST-C（中心确认 DELIVERED）；
* 召回入口（ST-C 库房）：凭物件号原包入库 → 两次分装 → 召回前借出两包
  → 启用批次召回 → 在库隔离/追回清单 → 隔离包受控分装 → 三张迟到的
  核查单依次改变追回清单与领用判定 → 矛盾核查单整张拒收；
* 幂等与重启：操作号原样重送返回原结果、改内容拒绝、重启后状态可查；
* 复通/工时入口：路线登记与状态查询、当日限额与预领照常办理。

时间线（运输部分为整数分钟）：
  08:00 登记路线/班次/物件并排程；08:10 签发凭据；09:30 抵达回执入账，
  三个物件在 ST-C 确认送达；随后全部库房业务当天办理。
"""
from __future__ import annotations

import argparse
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import DAY, STATION_A
from .ledger import balance_sheet
from .nodes import CenterNode
from .recall import (
    CUSTODY_LENDABLE,
    CUSTODY_QUARANTINED,
    RecallConflict,
    RecallInfeasible,
    RecallNotFound,
    RecallOpConflict,
    RecallService,
    RecallStateError,
    RecallValidation,
    open_recall_service,
    render_recall_board,
)
from .reopen import route_status
from .report import Reporter
from .transport import OBJECT_DELIVERED, TransportStation

STATION_C = "ST-C"
ROUTE_ID = "RT-RECALL-01"
SHIFT_ID = "TR-RC-1"
BATCH_R7 = "LOT-R7-2026"   # 涉事（被召回）批次
BATCH_OK = "LOT-OK-2026"   # 安全批次
OBJ1, OBJ2, OBJ3, OBJ4 = "OBJ-BAT-1", "OBJ-BAT-2", "OBJ-BAT-3", "OBJ-BAT-4"
RECALL_ID = "RC-1"


@dataclass
class RecallScenarioResult:
    root: Path
    rep: Reporter
    center: CenterNode
    recall: RecallService
    board: dict[str, Any]


def _expect_error(exc_types: tuple, fn) -> str:
    """运行 fn 并断言抛出指定领域错误；返回错误消息用于证据记录。"""
    try:
        fn()
    except exc_types as exc:  # noqa: PERF203
        return str(exc)
    raise AssertionError(f"预期抛出 {exc_types}，但调用成功了")


def run_recall_scenario(root: Path | str, rep: Reporter | None = None, *,
                        center: CenterNode | None = None,
                        fresh: bool = False) -> RecallScenarioResult:
    root = Path(root)
    if fresh and root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    rep = rep or Reporter(echo=True)
    own_center = center is None
    center = center or CenterNode(root / "nodes" / "center")
    svc = center.transport

    def lookup(object_id: str) -> dict[str, Any] | None:
        row = center.store.query_one(
            "SELECT object_id,status,destination_station,object_type "
            "FROM tr_objects WHERE object_id=?", (object_id,))
        return dict(row) if row else None

    recall = open_recall_service(root, STATION_C, delivery_lookup=lookup)
    station_a = TransportStation(
        STATION_A, root / "nodes" / "st-a" / "transport", center_key=center.key)

    try:
        # ---- 1) 运输入口：三个电池物件送达 ST-C --------------------------
        rep.step(1, "运输入口：登记路线/班次/物件，三个电池物件送达 ST-C")
        svc.advance_to("08:00")
        svc.register_route(request_id="RC-ROUTE-1", route_id=ROUTE_ID,
                           name="山站电池补给线", start_m=0, end_m=9000)
        svc.register_shift(request_id="RC-SHIFT-1", shift_id=SHIFT_ID,
                           origin_station=STATION_A, destination_station=STATION_C,
                           depart_min="08:30", arrive_min="09:30", capacity=4,
                           route_id=ROUTE_ID, start_m=0, end_m=9000)
        for i, obj in enumerate((OBJ1, OBJ2, OBJ3, OBJ4)):
            svc.register_object(
                request_id=f"RC-OBJ-{i+1}", object_id=obj, object_type="BATTERY",
                name="巡护车同规格备用电池（原包）", origin_station=STATION_A,
                destination_station=STATION_C, available_min="08:00",
                deadline_min="12:00", priority=5)
        # OBJ-BAT-4 留在 A 站不发货，用于“未送达不能入库”反例
        plan = svc.schedule(request_id="RC-SCHED-1", object_ids=[OBJ1, OBJ2, OBJ3])
        rep.check("三个物件排入同一班次 TR-RC-1（08:30→09:30）",
                  plan["included"] == [OBJ1, OBJ2, OBJ3] and all(
                      plan["plans"][o]["shift_ids"] == [SHIFT_ID]
                      for o in (OBJ1, OBJ2, OBJ3)),
                  json.dumps(plan["plans"], ensure_ascii=False))
        svc.advance_to("08:10")
        creds = {}
        for obj in (OBJ1, OBJ2, OBJ3):
            creds[obj] = svc.issue_credential(
                credential_id=f"TC-{obj}-1", object_id=obj,
                request_id=f"RC-CRED-{obj}")
            station_a.receive_credential(
                svc.credential_message(creds[obj]).payload)
        svc.advance_to("09:30")
        for obj in (OBJ1, OBJ2, OBJ3):
            receipt = station_a.record_receipt(
                f"TC-{obj}-1", "ARRIVED", at_min="09:30",
                receipt_id=f"RCP-{obj}-1", note="电池原包随 TR-RC-1 抵达 ST-C")
            svc.accept_receipt(receipt)
        delivered = [o for o in svc.board()["objects"]
                     if o["status"] == OBJECT_DELIVERED]
        rep.check("OBJ-BAT-1/2/3 经中心确认送达 ST-C；OBJ-BAT-4 仍在 A 站未发",
                  sorted(o["object_id"] for o in delivered) == [OBJ1, OBJ2, OBJ3]
                  and all(o["current_station"] == STATION_C for o in delivered))

        # ---- 2) 原包入库 ------------------------------------------------
        rep.step(2, "目的站凭物件号登记原包入库（封包编号/厂家批次/正整数件数）")
        r1 = recall.register_intake(
            request_id="RC-IN-PK-1", object_id=OBJ1, package_id="PK-1",
            batch=BATCH_R7, units=10, note="涉事批次原包")
        r2 = recall.register_intake(
            request_id="RC-IN-PK-2", object_id=OBJ2, package_id="PK-2",
            batch=BATCH_OK, units=6, note="安全批次原包")
        r3 = recall.register_intake(
            request_id="RC-IN-PK-3", object_id=OBJ3, package_id="PK-3",
            batch=BATCH_R7, units=4, note="涉事批次原包")
        rep.check("三件原包入库：PK-1(LOT-R7,10)、PK-2(LOT-OK,6)、PK-3(LOT-R7,4)",
                  all(r["status"] == "APPLIED" for r in (r1, r2, r3))
                  and [p["package_id"] for p in recall.stock()] == ["PK-1", "PK-2", "PK-3"])
        msg = _expect_error((RecallStateError,), lambda: recall.register_intake(
            request_id="RC-IN-EARLY", object_id=OBJ4, package_id="PK-EARLY",
            batch=BATCH_OK, units=2))
        rep.check("物件未经中心确认送达（OBJ-BAT-4 仍在途）不能入库", "尚未经中心确认送达" in msg, msg)
        msg = _expect_error((RecallNotFound,), lambda: recall.register_intake(
            request_id="RC-IN-NOPE", object_id="OBJ-NOPE", package_id="PK-NOPE",
            batch=BATCH_OK, units=2))
        rep.check("不存在的物件号不能入库", "不存在" in msg, msg)
        msg = _expect_error((RecallConflict,), lambda: recall.register_intake(
            request_id="RC-IN-DUP-OBJ", object_id=OBJ1, package_id="PK-X",
            batch=BATCH_R7, units=10))
        rep.check("同一物件只能登记一次原包入库", "已登记过原包入库" in msg, msg)
        msg = _expect_error((RecallConflict,), lambda: recall.register_intake(
            request_id="RC-IN-DUP-PKG", object_id=OBJ2, package_id="PK-1",
            batch=BATCH_OK, units=6))
        rep.check("封包编号必须从未使用过", "已使用" in msg, msg)
        msg = _expect_error((RecallValidation,), lambda: recall.register_intake(
            request_id="RC-IN-ZERO", object_id=OBJ2, package_id="PK-Z",
            batch=BATCH_OK, units=0))
        rep.check("件数必须是正整数", "正整数" in msg, msg)

        # ---- 3) 多次分装（总件数守恒，旧编号留痕） -----------------------
        rep.step(3, "两次分装：PK-1+PK-2→PK-4/PK-5，PK-4+PK-3→PK-6/PK-7")
        msg = _expect_error((RecallValidation,), lambda: recall.repack(
            request_id="RC-RP-BAD", repack_id="RP-BAD", inputs=["PK-1"],
            outputs=[{"package_id": "PK-BAD", "units": 5}]))
        rep.check("分装总件数不守恒（10→5）被拒绝", "守恒" in msg, msg)
        msg = _expect_error((RecallConflict,), lambda: recall.repack(
            request_id="RC-RP-REUSE", repack_id="RP-REUSE", inputs=["PK-1"],
            outputs=[{"package_id": "PK-2", "units": 10}]))
        rep.check("产出封包编号不得复用旧编号", "已使用" in msg, msg)
        rp1 = recall.repack(
            request_id="RC-RP-1", repack_id="RP-1", inputs=["PK-1", "PK-2"],
            outputs=[{"package_id": "PK-4", "units": 8},
                     {"package_id": "PK-5", "units": 8}],
            note="拆两包重新分装")
        rp2 = recall.repack(
            request_id="RC-RP-2", repack_id="RP-2", inputs=["PK-4", "PK-3"],
            outputs=[{"package_id": "PK-6", "units": 10},
                     {"package_id": "PK-7", "units": 2}])
        rep.check("两次分装总件数守恒（16=8+8，12=10+2），旧包退出流转",
                  rp1["total_units"] == 16 and rp2["total_units"] == 12
                  and [p["package_id"] for p in recall.stock()]
                  == ["PK-5", "PK-6", "PK-7"])
        trace = recall.package_detail("PK-1")
        rep.check("旧编号 PK-1 仍可追溯：原包入库自 OBJ-BAT-1，经 RP-1 拆分",
                  trace["status"] == "RETIRED"
                  and trace["source_object_id"] == OBJ1
                  and trace["consumer_repack"]["repack_id"] == "RP-1")

        # ---- 4) 召回前领用两包 ------------------------------------------
        rep.step(4, "召回未启用：PK-5、PK-7 正常借出")
        ln1 = recall.loan(request_id="RC-LN-1", loan_id="LN-1",
                          package_id="PK-5", borrower="王五")
        ln2 = recall.loan(request_id="RC-LN-2", loan_id="LN-2",
                          package_id="PK-7", borrower="赵六")
        rep.check("LN-1（王五借 PK-5）、LN-2（赵六借 PK-7）登记成功",
                  ln1["status"] == "APPLIED" and ln2["status"] == "APPLIED")
        msg = _expect_error((RecallStateError,), lambda: recall.repack(
            request_id="RC-RP-LOAN", repack_id="RP-LOAN", inputs=["PK-5", "PK-6"],
            outputs=[{"package_id": "PK-L", "units": 18}]))
        rep.check("借出期间不能分装（PK-5 在外）", "借出期间不能分装" in msg, msg)

        # ---- 5) 启用批次召回：上下限、隔离与追回清单 ---------------------
        rep.step(5, "厂家批次召回：启用 LOT-R7 召回，给出每包涉事件数上下限")
        rc = recall.enable_recall(request_id="RC-RECALL-1", recall_id=RECALL_ID,
                                  batch=BATCH_R7, note="厂家批次召回")
        bounds = {k: tuple(v) for k, v in rc["bounds"].items()}
        rep.check("启用即给出整数极值：PK-5∈[2,8]、PK-6∈[4,10]、PK-7∈[0,2]",
                  bounds == {"PK-5": (2, 8), "PK-6": (4, 10), "PK-7": (0, 2)},
                  json.dumps(rc["bounds"], ensure_ascii=False))
        status = recall.recall_status()
        rep.check("上限大于零的在库封包 PK-6 立即隔离；在外可疑包 PK-5/PK-7 进追回清单",
                  status["quarantined"] == ["PK-6"]
                  and [(p["package_id"], p["loan_id"], p["borrower"])
                       for p in status["pursuit_list"]]
                  == [("PK-5", "LN-1", "王五"), ("PK-7", "LN-2", "赵六")],
                  json.dumps(status["pursuit_list"], ensure_ascii=False))
        msg = _expect_error((RecallStateError,), lambda: recall.loan(
            request_id="RC-LN-BLOCKED", loan_id="LN-BLOCKED",
            package_id="PK-6", borrower="王五"))
        rep.check("隔离中的 PK-6 禁止领用", "禁止领用" in msg, msg)
        msg = _expect_error((RecallConflict,), lambda: recall.enable_recall(
            request_id="RC-RECALL-2", recall_id="RC-2", batch="LOT-OTHER"))
        rep.check("同一库房同一时刻只办理一个指定批次的召回", "已启用" in msg, msg)

        # ---- 6) 隔离包受控分装，继续核查 --------------------------------
        rep.step(6, "在库隔离的 PK-6 允许受控分装：RP-3 产出 PK-8/PK-9")
        rp3 = recall.repack(
            request_id="RC-RP-3", repack_id="RP-3", inputs=["PK-6"],
            outputs=[{"package_id": "PK-8", "units": 6},
                     {"package_id": "PK-9", "units": 4}],
            note="隔离包受控分装以继续核查")
        status = recall.recall_status()
        rep.check("受控分装守恒（10=6+4）；新包 PK-8∈[0,6]、PK-9∈[0,4] 仍隔离",
                  rp3["total_units"] == 10
                  and status["quarantined"] == ["PK-8", "PK-9"]
                  and {p["package_id"]: (p["affected_min"], p["affected_max"])
                       for p in status["packages"]}
                  == {"PK-5": (2, 8), "PK-7": (0, 2),
                      "PK-8": (0, 6), "PK-9": (0, 4)})

        # ---- 7) 迟到的核查单：同时改变追回清单与领用判定 -----------------
        rep.step(7, "迟到的核查单：AUD-1 锁定已拆开的 PK-4，追回清单随之收窄")
        aud1 = recall.submit_audit(request_id="RC-AUD-1", audit_id="AUD-1",
                                   package_id="PK-4", units=2,
                                   note="迟到核查：已拆开的 PK-4 曾确含 2 件涉事电池")
        bounds = {k: tuple(v) for k, v in aud1["bounds"].items()}
        rep.check("AUD-1 采纳后：PK-5 锁定 [8,8]，PK-8∈[0,6]、PK-9∈[0,4]、PK-7∈[0,2]",
                  bounds == {"PK-5": (8, 8), "PK-7": (0, 2),
                             "PK-8": (0, 6), "PK-9": (0, 4)},
                  json.dumps(aud1["bounds"], ensure_ascii=False))
        ret1 = recall.return_loan(request_id="RC-RET-LN-1", loan_id="LN-1",
                                  note="王五交回 PK-5 原包")
        rep.check("在外可疑包 PK-5 归还后按当前判定进入在库隔离（上限 8>0）",
                  ret1["custody"] == CUSTODY_QUARANTINED
                  and ret1["affected_max"] == 8)
        aud2 = recall.submit_audit(request_id="RC-AUD-2", audit_id="AUD-2",
                                   package_id="PK-9", units=0,
                                   note="迟到核查：PK-9 不含涉事电池")
        rep.check("AUD-2 排除 PK-9 嫌疑：解除隔离，领用判定随之放开",
                  {p["package_id"]: (p["affected_min"], p["affected_max"])
                   for p in recall.recall_status()["packages"]}["PK-9"] == (0, 0)
                  and recall.recall_status()["quarantined"] == ["PK-5", "PK-8"])
        ln3 = recall.loan(request_id="RC-LN-3", loan_id="LN-3",
                          package_id="PK-9", borrower="孙七")
        rep.check("核查单改变领用判定：PK-9 现在可以借出（LN-3 孙七）",
                  ln3["status"] == "APPLIED")
        aud3 = recall.submit_audit(request_id="RC-AUD-3", audit_id="AUD-3",
                                   package_id="PK-7", units=0,
                                   note="迟到核查：PK-7 不含涉事电池")
        status = recall.recall_status()
        rep.check("AUD-3 把 PK-7 移出追回清单（仍在外，LN-2 未结清）",
                  status["pursuit_list"] == []
                  and {p["package_id"]: (p["affected_min"], p["affected_max"])
                       for p in status["packages"]}
                  == {"PK-5": (8, 8), "PK-7": (0, 0),
                      "PK-8": (6, 6), "PK-9": (0, 0)})
        rep.check("核查单同时改变追回清单与领用判定：现仅 PK-5、PK-8 隔离",
                  status["quarantined"] == ["PK-5", "PK-8"])

        # ---- 8) 矛盾核查单整张拒收，不产生任何写入 -----------------------
        rep.step(8, "矛盾核查单：AUD-X 称 PK-5 确含 3 件，与既有事实无法成立")
        before = (len(recall.audits()), len(recall.loans()),
                  recall.recall_status()["quarantined"])
        msg = _expect_error((RecallInfeasible,), lambda: recall.submit_audit(
            request_id="RC-AUD-X", audit_id="AUD-X", package_id="PK-5", units=3))
        after = (len(recall.audits()), len(recall.loans()),
                 recall.recall_status()["quarantined"])
        rep.check("AUD-X 整张拒收：核查单、领用单、隔离状态都不受影响",
                  "无法成立" in msg and before == after, msg)
        msg = _expect_error((RecallValidation,), lambda: recall.submit_audit(
            request_id="RC-AUD-OVER", audit_id="AUD-OVER",
            package_id="PK-8", units=99))
        rep.check("核查件数超过封包总件数被拒绝", "超过" in msg, msg)

        # ---- 9) 归还的两类判定 ------------------------------------------
        rep.step(9, "赵六归还 PK-7：当前判定无涉事，进入可领用状态")
        ret2 = recall.return_loan(request_id="RC-RET-LN-2", loan_id="LN-2")
        rep.check("归还后按当前判定可领用（上限 0）；原领用/归还记录照常留存",
                  ret2["custody"] == CUSTODY_LENDABLE
                  and ret2["affected_max"] == 0
                  and [(l["loan_id"], l["status"]) for l in recall.loans()]
                  == [("LN-1", "RETURNED"), ("LN-2", "RETURNED"), ("LN-3", "OPEN")])

        # ---- 10) 幂等：同号同内容不重复办理，改内容拒绝 ------------------
        rep.step(10, "操作号幂等：原样重送返回原结果，改内容拒绝")
        again = recall.register_intake(
            request_id="RC-IN-PK-1", object_id=OBJ1, package_id="PK-1",
            batch=BATCH_R7, units=10, note="涉事批次原包")
        rep.check("入库操作号原样重送：返回原结果且不新增封包",
                  again == r1 and len(recall.packages()) == 9)
        msg = _expect_error((RecallOpConflict,), lambda: recall.register_intake(
            request_id="RC-IN-PK-1", object_id=OBJ1, package_id="PK-1",
            batch=BATCH_R7, units=99))
        rep.check("同一操作号改内容重送被拒绝", "不同内容" in msg, msg)
        again_ret = recall.return_loan(request_id="RC-RET-LN-1", loan_id="LN-1",
                                       note="王五交回 PK-5 原包")
        in_stock_pk5 = [p for p in recall.packages()
                        if p["package_id"] == "PK-5"
                        and p["status"] == "IN_STOCK"]
        rep.check("归还操作号重送不形成两份库存（PK-5 仍在库一份）",
                  again_ret == ret1 and len(in_stock_pk5) == 1)
        msg = _expect_error((RecallStateError,), lambda: recall.return_loan(
            request_id="RC-RET-LN-1B", loan_id="LN-1"))
        rep.check("换个操作号重复归还已结清领用单被拒绝", "已结清" in msg, msg)

        # ---- 11) 重启后状态可查、幂等仍生效 ------------------------------
        rep.step(11, "库房进程重启：成功写入可查，操作号幂等跨重启生效")
        recall.store.close()
        recall = open_recall_service(root, STATION_C, delivery_lookup=lookup)
        status = recall.recall_status()
        rep.check("重启后隔离清单、追回清单、未结清领用单保持",
                  status["quarantined"] == ["PK-5", "PK-8"]
                  and status["pursuit_list"] == []
                  and [(l["loan_id"], l["status"]) for l in recall.loans()]
                  == [("LN-1", "RETURNED"), ("LN-2", "RETURNED"), ("LN-3", "OPEN")])
        replayed = recall.register_intake(
            request_id="RC-IN-PK-2", object_id=OBJ2, package_id="PK-2",
            batch=BATCH_OK, units=6, note="安全批次原包")
        rep.check("重启后同号同内容重送仍只返回原结果（不重复入库）",
                  replayed == r2 and len(recall.packages()) == 9)

        # ---- 12) 原运输/复通/工时入口继续可用 ----------------------------
        rep.step(12, "同一中心上原运输、道路复通、巡护工时入口继续可用")
        board = svc.board()
        rep.check("运输入口：三件电池保持 DELIVERED，班次/凭据台账可查",
                  sorted(o["object_id"] for o in board["objects"]
                         if o["status"] == OBJECT_DELIVERED)
                  == [OBJ1, OBJ2, OBJ3])
        road = center.reopen_request({
            "request_id": "RC-REOPEN-ROUTE-1", "kind": "ROUTE_REGISTER",
            "payload": {"route_id": ROUTE_ID, "name": "山站电池补给线（复通台账）",
                        "start_m": 0, "end_m": 9000, "ts": "10:00"}})
        rstatus = route_status(center.store, ROUTE_ID)
        rep.check("复通入口：路线登记成功，全段 UNCLOSED 可通行",
                  road["status"] == "APPLIED"
                  and rstatus["summary"]["UNCLOSED"] == 9000)
        center.set_cap(DAY, 10, "召回剧本：工时入口可用性抽查", "10:05")
        center.preclaim(STATION_A, 1, "10:06")
        sheet = balance_sheet(center.store, DAY)
        rep.check("工时入口：当日上限 10，ST-A 预领 1 单位后已承诺 1",
                  sheet["cap"] == 10 and sheet["held_active"] == 1)

        # ---- 13) 导出看板与完整台账 --------------------------------------
        final_board = recall.board()
        reports = root / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "recall_board.txt").write_text(
            render_recall_board(final_board), encoding="utf-8")
        (reports / "recall_state.json").write_text(
            json.dumps(final_board, ensure_ascii=False, indent=2, sort_keys=True,
                       default=str),
            encoding="utf-8")
        rep.emit()
        rep.emit(render_recall_board(final_board).rstrip())
        return RecallScenarioResult(root=root, rep=rep, center=center,
                                    recall=recall, board=final_board)
    finally:
        try:
            station_a.close()
        except Exception:
            pass
        try:
            recall.store.close()
        except Exception:
            pass
        if own_center:
            try:
                center.close()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="patrol_quota.recall_scenario")
    parser.add_argument("--root", default="run/recall-demo")
    parser.add_argument("--report", default="evidence/recall_transcript.txt")
    parser.add_argument("--no-report", action="store_true")
    args = parser.parse_args(argv)

    report_path = None if args.no_report else Path(args.report)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
    with Reporter(report_path) as rep:
        result = run_recall_scenario(Path(args.root), rep, fresh=True)
        rep.summary()
        ok = bool(rep.checks and all(c.ok for c in rep.checks))
    print(f"召回剧本看板: {result.root / 'reports' / 'recall_board.txt'}")
    print(f"召回台账 JSON: {result.root / 'reports' / 'recall_state.json'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
