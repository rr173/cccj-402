"""站点库房电池召回服务的本地查询入口。

用法：
  python3 -m patrol_quota.recall_cli board   --root run/recall-demo
  python3 -m patrol_quota.recall_cli recall  --root run/recall-demo
  python3 -m patrol_quota.recall_cli package PK-4 --root run/recall-demo
  python3 -m patrol_quota.recall_cli state   --root run/recall-demo --json
  python3 -m patrol_quota.recall_cli events  --root run/recall-demo
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .recall import open_recall_service, render_recall_board


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default="run/recall-demo")
    common.add_argument("--station", default="ST-C")
    parser = argparse.ArgumentParser(prog="patrol_quota.recall_cli",
                                   parents=[common])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_board = sub.add_parser("board", help="打印库房看板：库存/上下限/隔离/追回清单",
                             parents=[common])
    p_board.add_argument("--json", action="store_true")

    p_recall = sub.add_parser("recall", help="打印召回台账（上下限/隔离/追回清单）",
                              parents=[common])
    p_recall.add_argument("--json", action="store_true")

    p_pkg = sub.add_parser("package", help="单包追溯（含已拆分旧编号）",
                           parents=[common])
    p_pkg.add_argument("package_id")

    sub.add_parser("state", help="导出完整库房台账 JSON", parents=[common])

    p_events = sub.add_parser("events", help="查看库房事件时间线", parents=[common])
    p_events.add_argument("--limit", type=int, default=100)

    args = parser.parse_args(argv)
    svc = open_recall_service(Path(args.root), args.station)
    try:
        if args.cmd == "board":
            board = svc.board()
            if args.json:
                print(json.dumps(board, ensure_ascii=False, indent=2, default=str))
            else:
                print(render_recall_board(board), end="")
            return 0
        if args.cmd == "recall":
            print(json.dumps(svc.recall_status(), ensure_ascii=False, indent=2,
                             default=str))
            return 0
        if args.cmd == "package":
            print(json.dumps(svc.package_detail(args.package_id),
                             ensure_ascii=False, indent=2, default=str))
            return 0
        if args.cmd == "state":
            print(json.dumps(svc.board(), ensure_ascii=False, indent=2,
                             default=str))
            return 0
        if args.cmd == "events":
            for e in svc.events(limit=args.limit):
                detail = json.dumps(e["detail"], ensure_ascii=False, sort_keys=True)
                print(f"{e['id']:>4} {e['kind']:<14} ref={e['ref'] or '-':<10} {detail}")
            return 0
    finally:
        svc.store.close()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
