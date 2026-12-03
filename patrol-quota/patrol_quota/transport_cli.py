"""接力运输服务的本地查询入口。

用法：
  python3 -m patrol_quota.transport_cli board --root run/demo
  python3 -m patrol_quota.transport_cli state --root run/demo --json
  python3 -m patrol_quota.transport_cli events --root run/demo
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import crypto
from .config import DEFAULT_ROOT
from .store import NodeStore
from .transport import TransportService, render_board


def open_service(root: Path) -> TransportService:
    center_dir = Path(root) / "nodes" / "center"
    store = NodeStore(center_dir / "state.db")
    key = None
    key_path = center_dir / "keys" / "self.key"
    if key_path.exists():
        key = crypto.key_from_hex(key_path.read_text(encoding="utf-8").strip())
    return TransportService(store, signing_key=key)


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=str(DEFAULT_ROOT))
    parser = argparse.ArgumentParser(prog="patrol_quota.transport_cli", parents=[common])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_board = sub.add_parser("board", help="打印调度看板：安排、等候凭据、班次余位",
                             parents=[common])
    p_board.add_argument("--json", action="store_true")

    p_state = sub.add_parser("state", help="导出完整运输台账 JSON", parents=[common])
    p_state.add_argument("--json", action="store_true", default=True)

    p_events = sub.add_parser("events", help="查看运输领域事件时间线", parents=[common])
    p_events.add_argument("--limit", type=int, default=100)

    args = parser.parse_args(argv)
    svc = open_service(Path(args.root))
    try:
        if args.cmd == "board":
            board = svc.board()
            if args.json:
                print(json.dumps(board, ensure_ascii=False, indent=2, default=str))
            else:
                print(render_board(board), end="")
            return 0
        if args.cmd == "state":
            print(json.dumps(svc.board(), ensure_ascii=False, indent=2, default=str))
            return 0
        if args.cmd == "events":
            for e in svc.events(limit=args.limit):
                detail = json.dumps(e["detail"], ensure_ascii=False, sort_keys=True)
                print(f"{e['at_min']:>4} {e['kind']:<28} "
                      f"obj={e['object_id'] or '-':<12} shift={e['shift_id'] or '-':<12} "
                      f"cred={e['credential_id'] or '-':<16} {detail}")
            return 0
    finally:
        svc.store.close()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
