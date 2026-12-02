"""中心复通演示剧本：山路分段维修、重叠封闭单、更正只封回部分路段。

剧本在既有巡护系统之上只新增“中心复通”入口，不改动工时记账与站点离线流程：
沿用同一套中心/A/B/C 节点、同一网络模拟器与同一操作文件哈希链。
C 站（南线·云岭古道，RT-SOUTH-01）作为真实“已出发计划”的现场回报来源：
它的现场回报经 SYNC_BATCH 到中心后被镜像为复通领域的 ``field_reports``，
值班员复核时引用它。

时间线（接在原剧本之后，模拟时钟继续走）：
  12:00 值班员只登记路线桩号范围 [0,12000)；C 的回报已在中心（路线可晚于回报登记）
  12:01 提交两张**重叠**封闭单 CL-1[0,4000)、CL-2[3000,8000)
  12:05 维修登记：CL-1 下 M-101[0,4000)；CL-2 下 M-201[3000,8000)、M-202[6000,8000)
  12:10 复核 INS-1 引用 C001 回报，一次确认三项维修（v1）
  12:15 签发 N-1 [0,8000)
  12:30 更正 M-201 为 v2[3000,5000)：[3000,6000) 立即封回，[6000,8000) 仍开放
        —— 这正是“更正只封回部分路段”：M-202 的独立证据仍支撑东段。
  12:35 补做复核 INS-2 覆盖 [3000,6000) 并引用 M-201 v2；不自动开放
  12:40 重新签发 N-2 [3000,6000) 后才恢复通行
  12:42 另一处封闭 CL-3 与两份独立复核，作废其中一份仍具备条件
  12:50 一次批次提交维修更正+复核，整批生效；失败批次整体回滚
  12:58 同一操作号原样重送返回原结果，改内容被拒；重启后仍可核对旧公告
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .network import Clock
from .nodes import CenterNode
from .report import Reporter
from .reopen import route_status

ROUTE = "RT-SOUTH-01"        # 南线·云岭古道段（C 站实际巡护路线）
ROUTE_START = 0
ROUTE_END = 12000


@dataclass
class ReopenResult:
    root: Path
    rep: Reporter
    clock: Clock
    center: CenterNode


def _req(center: CenterNode, rid: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    return center.reopen_request({"request_id": rid, "kind": kind, "payload": payload})


def _segs(center: CenterNode) -> dict[tuple[int, int], dict[str, Any]]:
    return {(s["start_m"], s["end_m"]): s
            for s in route_status(center.store, ROUTE)["segments"]}


def _covered(segs: list[dict[str, Any]], a: int, b: int, state: str) -> bool:
    """[a,b) 是否被状态为 state 的若干连续段完整覆盖。"""
    cur = a
    for seg in segs:
        if seg["end_m"] <= cur or seg["start_m"] >= b:
            continue
        if seg["start_m"] > cur or seg["state"] != state:
            return False
        cur = min(seg["end_m"], b)
        if cur >= b:
            return True
    return cur >= b


def _show(rep: Reporter, center: CenterNode, tag: str) -> None:
    rep.emit(f"  沿路线通行状态（{tag}）：")
    for seg in route_status(center.store, ROUTE)["segments"]:
        unmet = seg.get("unmet_closures") or []
        extra = (" 未满足：" + ",".join(u["closure_id"] for u in unmet)) if unmet else ""
        rep.emit(f"    [{seg['start_m']:>5},{seg['end_m']:>5})  {seg['label']}{extra}")


def run_reopen_scenario(root: Path | str, rep: Reporter | None = None,
                        *, clock: Clock | None = None,
                        center: CenterNode | None = None) -> ReopenResult:
    """在 ``root`` 上运行复通剧本。可传入已有中心节点（集成演示用）。"""
    root = Path(root)
    rep = rep or Reporter()
    clock = clock or Clock(start_hour=12, start_minute=0)
    own = center is None
    center = center or CenterNode(root / "nodes" / "center")
    try:
        # ---- 1) 登记路线与重叠封闭单 ---------------------------------
        rep.step(1, "值班员登记南线桩号范围，并提交两张相互重叠的封闭单")
        r = _req(center, "REOPEN-R1", "ROUTE_REGISTER",
                 {"route_id": ROUTE, "name": "南线·云岭古道段",
                  "start_m": ROUTE_START, "end_m": ROUTE_END, "ts": "12:00"})
        rep.check("登记路线 RT-SOUTH-01 桩号 [0,12000)", r["status"] == "APPLIED",
                  f"{r.get('start_m')}–{r.get('end_m')}")
        r1 = _req(center, "REOPEN-CL1", "CLOSURE_SUBMIT",
                  {"closure_id": "CL-1", "route_id": ROUTE, "start_m": 0,
                   "end_m": 4000, "reason": "K0+000–K4+000 边坡落石", "ts": "12:01"})
        r2 = _req(center, "REOPEN-CL2", "CLOSURE_SUBMIT",
                  {"closure_id": "CL-2", "route_id": ROUTE, "start_m": 3000,
                   "end_m": 8000, "reason": "K3+000–K8+000 路基塌方", "ts": "12:02"})
        rep.check("两张封闭单 CL-1[0,4000) 与 CL-2[3000,8000) 重叠区间为 [3000,4000)",
                  r1["status"] == "APPLIED" and r2["status"] == "APPLIED")
        _show(rep, center, "刚封闭，尚无维修/复核证据，全部缺证")

        # ---- 2) 维修登记 --------------------------------------------
        rep.step(2, "维修登记挂到各自封闭单下：CL-1 的 M-101；CL-2 的 M-201、M-202")
        _req(center, "REOPEN-M101", "MAINT_RECORD",
             {"maintenance_id": "M-101", "closure_id": "CL-1", "start_m": 0,
              "end_m": 4000, "description": "清除落石、加固边坡", "ts": "12:05"})
        _req(center, "REOPEN-M201", "MAINT_RECORD",
             {"maintenance_id": "M-201", "closure_id": "CL-2", "start_m": 3000,
              "end_m": 8000, "description": "路基注浆并回填（西段）", "ts": "12:05"})
        _req(center, "REOPEN-M202", "MAINT_RECORD",
             {"maintenance_id": "M-202", "closure_id": "CL-2", "start_m": 6000,
              "end_m": 8000, "description": "路基注浆并回填（东段）", "ts": "12:06"})

        # ---- 3) 复核引用真实现场回报 ---------------------------------
        rep.step(3, "复核引用 C 站已出发计划 C001 的现场回报，一次确认三项维修版本")
        report = center.store.query_one(
            "SELECT report_id,plan_id,event_ts FROM field_reports WHERE report_id=?",
            ("FR-C001-01",))
        rep.check("中心已收到该路线的现场回报 FR-C001-01（来自已出发计划 C001）",
                  report is not None, f"{dict(report) if report else '缺失'}")
        ins = _req(center, "REOPEN-INS1", "INSPECTION_RECORD",
                   {"inspection_id": "INS-1", "route_id": ROUTE,
                    "report_id": "FR-C001-01", "start_m": 0, "end_m": 8000,
                    "note": "现场复核三段维修", "ts": "12:10",
                    "refs": [{"maintenance_id": "M-101", "maintenance_version": 1},
                             {"maintenance_id": "M-201", "maintenance_version": 1},
                             {"maintenance_id": "M-202", "maintenance_version": 1}]})
        rep.check("复核 INS-1 在复核区间 ∩ 各版本区间内为两张封闭单提供证明",
                  ins["status"] == "APPLIED"
                  and {(p["maintenance_id"], p["proof_start"], p["proof_end"])
                       for p in ins["proofs"]}
                  == {("M-101", 0, 4000), ("M-201", 3000, 8000),
                      ("M-202", 6000, 8000)},
                  json.dumps(ins.get("proofs", []), ensure_ascii=False))
        _show(rep, center, "证据齐备但尚未签发 → 待签发")

        # ---- 4) 首次签发 --------------------------------------------
        rep.step(4, "签发复通公告 N-1，指定 [0,8000)")
        n1 = _req(center, "REOPEN-N1", "NOTICE_ISSUE",
                  {"notice_id": "N-1", "route_id": ROUTE, "start_m": 0,
                   "end_m": 8000, "ts": "12:15"})
        rep.check("公告 N-1 签发成功，0–8000 可通行", n1["status"] == "APPLIED")
        _show(rep, center, "签发后")
        frozen = center.get_notice("N-1")
        rep.check("公告冻结了签发时实际参与的维修版本、复核与现场回报编号",
                  sorted(x["version"] for x in frozen["evidence"]["maintenance_versions"])
                  == [1, 1, 1]
                  and {x["report_id"] for x in frozen["evidence"]["field_reports"]}
                  == {"FR-C001-01"}
                  and {x["inspection_id"] for x in frozen["evidence"]["inspections"]}
                  == {"INS-1"})

        # ---- 5) 更正维修：只封回部分路段 -----------------------------
        rep.step(5, "更正 M-201 为 v2（缩窄到 [3000,6000)）：v1 证据全部失效，"
                    "但 M-202 的独立证据仍支撑 [6000,8000)")
        r = _req(center, "REOPEN-M201-V2", "MAINT_CORRECT",
                 {"maintenance_id": "M-201", "closure_id": "CL-2", "start_m": 3000,
                  "end_m": 6000, "description": "复核后缩窄：西段只需 K3+000–K6+000",
                  "ts": "12:30"})
        rep.check("更正生成新版本 M-201 v2，旧版本 v1 留档",
                  r["status"] == "APPLIED" and r["version"] == 2
                  and center.store.query_one(
                      "SELECT COUNT(*) c FROM maint_versions WHERE maintenance_id='M-201'"
                  )["c"] == 2)
        seg = _segs(center)
        rep.check("更正只封回 [3000,6000)：该段缺证；[0,3000) 与 [6000,8000) 仍开放",
                  seg.get((0, 3000), {}).get("state") == "OPEN"
                  and seg.get((3000, 6000), {}).get("state") == "MISSING_EVIDENCE"
                  and seg.get((6000, 8000), {}).get("state") == "OPEN",
                  json.dumps({str(k): v["state"] for k, v in seg.items()},
                             ensure_ascii=False))
        rep.check("缺证处会指出未满足的封闭单 CL-2",
                  [u["closure_id"] for u in
                   seg.get((3000, 6000), {}).get("unmet_closures", [])] == ["CL-2"])
        notice_now = center.get_notice("N-1")
        rep.check("已签发公告 N-1 的开放效力随本次提交立即封回 [3000,6000)",
                  notice_now["currently_open"] == [[0, 3000], [6000, 8000]]
                  and notice_now["broken"] == [{"start_m": 3000, "end_m": 6000}],
                  json.dumps(notice_now, ensure_ascii=False)[:400])
        rep.check("公告 N-1 的冻结证据不随后续更正改变（仍记录 M-201 v1）",
                  next(x for x in notice_now["evidence"]["maintenance_versions"]
                       if x["maintenance_id"] == "M-201")["version"] == 1)
        rep.emit("  说明：INS-1 引用的是 M-201 v1；更正后 v1 不再是当前版本，")
        rep.emit("        中心不会因桩号重叠或回报迟到把旧复核自动算给 v2。")

        # ---- 5b) 补证前签发整段必须被拒 -------------------------------
        rep.step(6, "补证前试图签发 [0,8000)：整份拒绝并返回受阻区间与未满足封闭单")
        bad = _req(center, "REOPEN-NBAD", "NOTICE_ISSUE",
                   {"notice_id": "N-BAD", "route_id": ROUTE, "start_m": 0,
                    "end_m": 8000, "ts": "12:33"})
        rep.check("公告 N-BAD 被整份拒绝（NoticeBlocked），返回 [3000,6000) 与 CL-2",
                  bad["status"] == "REJECTED"
                  and bad["error"]["type"] == "NoticeBlocked"
                  and bad["error"]["blocked"][0]["start"] == 3000
                  and bad["error"]["blocked"][0]["end"] == 6000
                  and [u["closure_id"] for u in bad["error"]["unmet"]] == ["CL-2"],
                  json.dumps(bad["error"], ensure_ascii=False))

        # ---- 6) 补齐证据仍不自动开放 ----------------------------------
        rep.step(7, "补做复核 INS-2 覆盖 [3000,6000) 并引用 M-201 v2；仍不会自动开放")
        ins2 = _req(center, "REOPEN-INS2", "INSPECTION_RECORD",
                    {"inspection_id": "INS-2", "route_id": ROUTE,
                     "report_id": "FR-C001-01", "start_m": 3000, "end_m": 6000,
                     "note": "针对缩窄后的 v2 复核", "ts": "12:35",
                     "refs": [{"maintenance_id": "M-201", "maintenance_version": 2}]})
        rep.check("INS-2 明确引用 M-201 v2（不是靠桩号相同沿用 v1）",
                  ins2["status"] == "APPLIED"
                  and ins2["proofs"][0]["maintenance_version"] == 2)
        seg = _segs(center)
        rep.check("补齐证据后 [3000,6000) 变为“待签发”，不自动开放",
                  seg.get((3000, 6000), {}).get("state") == "PENDING_ISSUE")
        rep.check("原公告 N-1 仍只开放 [0,3000)∪[6000,8000)，不会自动恢复 [3000,6000)",
                  center.get_notice("N-1")["currently_open"] == [[0, 3000], [6000, 8000]])

        # ---- 7) 重新签发 -------------------------------------------------
        rep.step(8, "值班员重新签发公告 N-2，覆盖 [3000,6000)")
        n2 = _req(center, "REOPEN-N2", "NOTICE_ISSUE",
                  {"notice_id": "N-2", "route_id": ROUTE, "start_m": 3000,
                   "end_m": 6000, "ts": "12:40"})
        rep.check("重新签发 N-2 后 [3000,6000) 才恢复通行", n2["status"] == "APPLIED")
        segs = route_status(center.store, ROUTE)["segments"]
        rep.check("0–8000 全部开放（连续段可合并），8000–12000 未封闭可通行",
                  _covered(segs, 0, 8000, "OPEN")
                  and _covered(segs, 8000, 12000, "UNCLOSED"),
                  json.dumps([(x["start_m"], x["end_m"], x["state"]) for x in segs],
                             ensure_ascii=False))

        # ---- 8) 作废复核与独立重复覆盖 -----------------------------------
        rep.step(9, "另一处封闭；两份独立复核作废其中一份后，另一份覆盖仍然算数")
        _req(center, "REOPEN-CL3", "CLOSURE_SUBMIT",
             {"closure_id": "CL-3", "route_id": ROUTE, "start_m": 9000,
              "end_m": 10000, "reason": "K9+000–K10+000 涵洞破损", "ts": "12:42"})
        _req(center, "REOPEN-M301", "MAINT_RECORD",
             {"maintenance_id": "M-301", "closure_id": "CL-3", "start_m": 9000,
              "end_m": 10000, "description": "涵洞修复", "ts": "12:43"})
        for iid in ("INS-3a", "INS-3b"):
            _req(center, f"REOPEN-{iid}", "INSPECTION_RECORD",
                 {"inspection_id": iid, "route_id": ROUTE, "report_id": "FR-C001-01",
                  "start_m": 9000, "end_m": 10000, "ts": "12:44",
                  "refs": [{"maintenance_id": "M-301", "maintenance_version": 1}]})
        _req(center, "REOPEN-VOID-INS3A", "INSPECTION_VOID",
             {"inspection_id": "INS-3a", "note": "该次复核记录有误，作废", "ts": "12:45"})
        seg = _segs(center)
        rep.check("作废 INS-3a 后，INS-3b 的独立覆盖仍使 [9000,10000) 具备条件（待签发）",
                  seg.get((9000, 10000), {}).get("state") == "PENDING_ISSUE")

        # ---- 9) 批次：维修更正 + 复核整批生效 ----------------------------
        rep.step(10, "一次请求提交关联的维修更正与复核：整批有效才生效，可引用同批新版本")
        batch_ok = center.reopen_request({
            "request_id": "REOPEN-BATCH-OK", "kind": "BATCH", "ts": "12:50",
            "payload": {"actions": [
                {"kind": "MAINT_CORRECT", "payload": {
                    "maintenance_id": "M-301", "closure_id": "CL-3",
                    "start_m": 9000, "end_m": 9500, "description": "分两次修复，先西半段"}},
                {"kind": "INSPECTION_RECORD", "payload": {
                    "inspection_id": "INS-4", "route_id": ROUTE,
                    "report_id": "FR-C001-01", "start_m": 9000, "end_m": 9500,
                    "refs": [{"maintenance_id": "M-301", "maintenance_version": 2}]}},
            ]}})
        rep.check("批次内复核引用同批新建的 M-301 v2，整批生效",
                  batch_ok["status"] == "APPLIED"
                  and batch_ok["actions"][1]["proofs"][0]["maintenance_version"] == 2)
        v_before = center.store.query_one(
            "SELECT version FROM maint_current WHERE maintenance_id='M-301'")["version"]
        batch_bad = center.reopen_request({
            "request_id": "REOPEN-BATCH-BAD", "kind": "BATCH", "ts": "12:55",
            "payload": {"actions": [
                {"kind": "MAINT_CORRECT", "payload": {
                    "maintenance_id": "M-301", "closure_id": "CL-3",
                    "start_m": 9000, "end_m": 10000, "description": "会被回滚"}},
                {"kind": "INSPECTION_RECORD", "payload": {
                    "inspection_id": "INS-X", "route_id": ROUTE,
                    "report_id": "FR-C001-01", "start_m": 9000, "end_m": 10000,
                    "refs": [{"maintenance_id": "M-301", "maintenance_version": 99}]}},
            ]}})
        v_after = center.store.query_one(
            "SELECT version FROM maint_current WHERE maintenance_id='M-301'")["version"]
        rep.check("批次中任一变更无效则整批回滚（M-301 版本未变、INS-X 未落库）",
                  batch_bad["status"] == "REJECTED" and v_before == v_after
                  and center.store.query_one(
                      "SELECT 1 FROM inspections WHERE inspection_id='INS-X'") is None)
        rep.check("批次后 [9000,9500) 具备条件（待签发），[9500,10000) 因 v2 缩窄而缺证",
                  _segs(center).get((9000, 9500), {}).get("state") == "PENDING_ISSUE"
                  and _segs(center).get((9500, 10000), {}).get("state") == "MISSING_EVIDENCE")

        # ---- 10) 幂等重送与重启 -------------------------------------------
        rep.step(11, "同一操作号原样重送返回原结果；改内容被拒；重启后仍能核对旧公告")
        first = _req(center, "REOPEN-N2", "NOTICE_ISSUE",
                     {"notice_id": "N-2", "route_id": ROUTE, "start_m": 3000,
                      "end_m": 6000, "ts": "12:40"})
        rep.check("原样重送 N-2 返回同一签发结果（不重复签发）",
                  first["status"] == "APPLIED"
                  and first["notice_id"] == "N-2"
                  and center.store.query_one(
                      "SELECT COUNT(*) c FROM reopen_notices WHERE notice_id='N-2'"
                  )["c"] == 1)
        try:
            _req(center, "REOPEN-N2", "NOTICE_ISSUE",
                 {"notice_id": "N-2", "route_id": ROUTE, "start_m": 3000,
                  "end_m": 7000, "ts": "12:41"})
            conflict = None
        except Exception as exc:  # noqa: BLE001
            conflict = type(exc).__name__
        rep.check("同一操作号改内容重送被拒绝（OpIdConflict）", conflict == "OpIdConflict",
                  str(conflict))

        before_restart = [(s["start_m"], s["end_m"], s["state"])
                          for s in route_status(center.store, ROUTE)["segments"]]
        center.store.close()
        revived = CenterNode(root / "nodes" / "center")
        old = revived.get_notice("N-1")
        rep.check("重启后可继续核对旧公告 N-1（冻结证据与封回记录都在）",
                  old["evidence"]["maintenance_versions"][0]["version"] == 1
                  and old["currently_open"] == [[0, 3000], [6000, 8000]])
        after_restart = [(s["start_m"], s["end_m"], s["state"])
                         for s in route_status(revived.store, ROUTE)["segments"]]
        rep.check("重启后沿路线通行状态不变", before_restart == after_restart,
                  json.dumps(after_restart, ensure_ascii=False))
        rep.check("重启后仍可按当前状态继续办理（待签发位置仍在）",
                  any(st == "PENDING_ISSUE" for _, _, st in after_restart))
        # 保留重启后的节点作为返回值，便于调用方继续查询/导出证据
        result_center = revived
        return ReopenResult(root=root, rep=rep, clock=clock, center=result_center)
    finally:
        if own:
            try:
                (locals().get("revived") or center).close()
            except Exception:
                pass
