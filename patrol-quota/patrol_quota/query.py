"""按计划号 / 日期查清承诺情况的 CLI。

用法：
  python -m patrol_quota.query plan  JH-20261202-A003 [--root run/demo]
  python -m patrol_quota.query commitments --day 2026-12-02 [--root run/demo] [--csv]
  python -m patrol_quota.query chain --plan JH-20261202-A001
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from pathlib import Path

from .config import DAY, DEFAULT_ROOT, NODE_LABELS
from .ledger import all_plan_rows, balance_sheet, plan_detail
from .reopen import ReopenNotFound, get_notice, route_status
from .store import NodeStore

CSV_COLUMNS = [
    ("plan_id", "计划号"),
    ("day", "日期"),
    ("station", "值班站"),
    ("ticket_id", "预领凭证号"),
    ("person_id", "人员工号"),
    ("person", "巡检人"),
    ("route_id", "路线编号"),
    ("route", "路线"),
    ("planned_units", "计划工时单位"),
    ("actual_units", "实际出发工时单位"),
    ("actual_start", "实际出发时间"),
    ("actual_minutes", "实际时长(分钟)"),
    ("status", "状态"),
    ("report_id", "现场回报编号"),
    ("report_event_ts", "回报现场时间"),
    ("corrected_ts", "更正时间"),
    ("correction_reason", "更正原因"),
]

STATUS_CN = {
    "ISSUED": "已签发(未出发)",
    "CORRECTED_VOID": "出发前更正作废",
    "DEPARTED": "已出发",
    "REPORTED": "已出发且现场回报在库",
}


def open_center(root: Path) -> NodeStore:
    return NodeStore(root / "nodes" / "center" / "state.db")


def print_plan(store: NodeStore, plan_id: str) -> int:
    detail = plan_detail(store, plan_id)
    if detail is None:
        print(f"未在中心台账查到计划号 {plan_id}")
        return 1
    p = detail["plan"]
    t = detail["ticket"] or {}
    ret = detail["return"]
    tr = detail["transfer_ticket"]
    print("=" * 76)
    print(f"计划号 PLAN : {p['plan_id']}   （可按此号查清全部承诺）")
    print("=" * 76)
    print(f"日期/日账   : {p['day']}（按日隔离，不跨日归账）")
    print(f"值班站      : {p['station']} {NODE_LABELS.get(p['station'], '')}")
    print(f"预领凭证    : {p['ticket_id']}（granted={t.get('units_granted')}，"
          f"returned={t.get('units_returned')}，"
          f"active={int(t.get('units_granted', 0)) - int(t.get('units_returned', 0))}）")
    print(f"巡检人      : {p['person']}（工号 {p['person_id']}）")
    print(f"路线        : {p['route_id']}  {p['route']}")
    print(f"计划工时    : {p['planned_units']} 单位（1 单位=1 工时）")
    if p["status"] == "CORRECTED_VOID":
        print(f"实际出发    : 未出发；更正时间 {p['corrected_ts']}")
        print(f"更正原因    : {p['correction_reason']}")
    else:
        print(f"实际出发    : {p['actual_start']}，时长 {p['actual_minutes']} 分钟 "
              f"= {p['actual_units']} 单位")
    if p.get("report_id"):
        print(f"现场回报    : {p['report_id']}（现场时间 {p['report_event_ts']}）")
        print(f"回报内容    : {p['report_summary']}")
    print(f"当前状态    : {p['status']} / {STATUS_CN.get(p['status'], p['status'])}")
    print("-" * 76)
    print("操作时间线（操作文件可重放）：")
    for e in detail["events"]:
        print(f"  {e['ts'] or '----':<5} {e['kind']:<22} {e['op_id']}")
        if e["detail"]:
            print(f"        └ {e['detail']}")
    print("-" * 76)
    if ret:
        print(f"归还链      : {ret['return_id']} — {ret['units']} 单位，状态 {ret['status']}")
        print(f"              依据计划 {ret['plan_id']}；中心入账操作 {ret['applied_op']}")
    else:
        print("归还链      : 无")
    if tr:
        print(f"转拨链      : {tr['ticket_id']}（{tr['station']}，{tr['units_granted']} 单位，"
              f"basis={tr['basis']}）")
        print(f"              transfer_id={tr['transfer_id']}，来源归还={tr['source_return_id']}")
        tp = store.query_one("SELECT plan_id,person,route,status FROM plans WHERE ticket_id=?",
                             (tr["ticket_id"],))
        if tp:
            print(f"              接收计划 {tp['plan_id']}：{tp['person']} / {tp['route']} "
                  f"/ {STATUS_CN.get(tp['status'], tp['status'])}")
    print("=" * 76)
    return 0


def commitments_table(store: NodeStore, day: str, as_csv: bool) -> int:
    rows = all_plan_rows(store, day)
    snap = balance_sheet(store, day)
    if as_csv:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([cn for _, cn in CSV_COLUMNS])
        for r in rows:
            writer.writerow([r.get(k, "") for k, _ in CSV_COLUMNS])
        writer.writerow([])
        writer.writerow(["# 额度快照", json.dumps(snap, ensure_ascii=False)])
        sys.stdout.write(buf.getvalue())
        return 0
    print(f"共享巡检工时额度台账 · 日期 {day} · 上限 cap={snap['cap']}")
    print(f"有效承诺合计 held_active={snap['held_active']}，空闲 free={snap['free']}，"
          f"累计归还冲销 returned_total={snap['returned_total']}")
    print("-" * 110)
    header = f"{'计划号':<22}{'站':<7}{'人':<5}{'路线':<16}{'计划':>4}{'实际':>4}  {'状态'}"
    print(header)
    for r in rows:
        print(f"{r['plan_id']:<22}{r['station']:<7}{r['person']:<5}{r['route']:<16}"
              f"{r['planned_units']:>4}{r['actual_units']:>4}  "
              f"{STATUS_CN.get(r['status'], r['status'])}")
    print("-" * 110)
    print("凭证级承诺：")
    for tid, t in snap["tickets"].items():
        print(f"  {tid:<22} {t['station']:<7} granted={t['granted']} "
              f"returned={t['returned']} active={t['active']} [{t['basis']}]"
              + (f" <- 归还 {t['source_return_id']}" if t["source_return_id"] else ""))
    return 0


def chain_json(store: NodeStore, plan_id: str) -> int:
    detail = plan_detail(store, plan_id)
    if detail is None:
        print(json.dumps({"error": "plan not found", "plan_id": plan_id}, ensure_ascii=False))
        return 1
    print(json.dumps(detail, ensure_ascii=False, indent=2, default=str))
    return 0


STATE_CN = {
    "OPEN": "已开放",
    "MISSING_EVIDENCE": "缺证",
    "PENDING_ISSUE": "待签发",
    "UNCLOSED": "未封闭可通行",
}


def print_route_status(store: NodeStore, route_id: str, as_json: bool) -> int:
    try:
        status = route_status(store, route_id)
    except ReopenNotFound as exc:
        print(f"错误：{exc}")
        return 1
    if as_json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    print("=" * 82)
    print(f"路线 {status['route_id']}  桩号范围 "
          f"[{status['route_start']}, {status['route_end']})  状态版本 "
          f"v{status['state_version']}")
    print("=" * 82)
    print(f"{'区间':<24}{'状态':<12}未满足封闭单")
    for seg in status["segments"]:
        unmet = ",".join(u["closure_id"] for u in seg.get("unmet_closures") or [])
        print(f"[{seg['start_m']:>6},{seg['end_m']:>6})".ljust(24)
              + STATE_CN.get(seg["state"], seg["state"]).ljust(12)
              + (unmet or "—"))
    print("-" * 82)
    print("说明：OPEN=已开放，MISSING_EVIDENCE=缺证，PENDING_ISSUE=证据齐备待签发，"
          "UNCLOSED=未封闭可通行")
    return 0


def print_notice(store: NodeStore, notice_id: str, as_json: bool) -> int:
    try:
        notice = get_notice(store, notice_id)
    except ReopenNotFound as exc:
        print(f"错误：{exc}")
        return 1
    if as_json:
        print(json.dumps(notice, ensure_ascii=False, indent=2))
        return 0
    print("=" * 82)
    print(f"复通公告 {notice['notice_id']}  路线 {notice['route_id']}  "
          f"签发 {notice['issued_ts']}  操作 {notice['op_id']}")
    print(f"签发范围：[{notice['start_m']}, {notice['end_m']})   "
          f"当前仍开放：{notice['currently_open']}")
    if notice["broken"]:
        print("已封回区间：" + ", ".join(
            f"[{b['start_m']},{b['end_m']})" for b in notice["broken"]))
    print("=" * 82)
    print("签发时实际参与覆盖的证据（不随后续更正改变）：")
    for c in notice["evidence"]["closures"]:
        print(f"  封闭单 {c['closure_id']} [{c['start']},{c['end']})  {c['reason']}")
        for p in c["proofs"]:
            print(f"    维修 {p['maintenance_id']} v{p['maintenance_version']} "
                  f"[{p['maintenance_start']},{p['maintenance_end']})  ← "
                  f"复核 {p['inspection_id']} / 回报 {p['report_id']} "
                  f"(计划 {p['plan_id']})  证明 [{p['proof_start']},{p['proof_end']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="patrol_quota.query")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_plan = sub.add_parser("plan", help="按计划号查清承诺情况")
    p_plan.add_argument("plan_id")
    p_plan.add_argument("--root", default=str(DEFAULT_ROOT))
    p_chain = sub.add_parser("chain", help="输出计划完整链路 JSON")
    p_chain.add_argument("plan_id")
    p_chain.add_argument("--root", default=str(DEFAULT_ROOT))
    p_list = sub.add_parser("commitments", help="按日列出承诺台账")
    p_list.add_argument("--day", default=DAY)
    p_list.add_argument("--csv", action="store_true")
    p_list.add_argument("--root", default=str(DEFAULT_ROOT))
    p_route = sub.add_parser("route", help="沿路线返回连续通行状态区间")
    p_route.add_argument("route_id")
    p_route.add_argument("--json", action="store_true")
    p_route.add_argument("--root", default=str(DEFAULT_ROOT))
    p_notice = sub.add_parser("notice", help="按公告号读取不可变签发快照")
    p_notice.add_argument("notice_id")
    p_notice.add_argument("--json", action="store_true")
    p_notice.add_argument("--root", default=str(DEFAULT_ROOT))
    args = parser.parse_args(argv)

    store = open_center(Path(args.root))
    try:
        if args.cmd == "plan":
            return print_plan(store, args.plan_id)
        if args.cmd == "chain":
            return chain_json(store, args.plan_id)
        if args.cmd == "commitments":
            return commitments_table(store, args.day, args.csv)
        if args.cmd == "route":
            return print_route_status(store, args.route_id, args.json)
        if args.cmd == "notice":
            return print_notice(store, args.notice_id, args.json)
    finally:
        store.close()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
