"""演示入口：运行完整剧本并生成 evidence/ 下的全部证据。

用法：
  python -m patrol_quota.demo                 # 重新生成 run/demo 与 evidence
  python -m patrol_quota.demo --root /tmp/x   # 自定义运行根目录
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from .config import DEFAULT_ROOT, EVIDENCE_DIR
from .nodes import CenterNode
from .reopen_scenario import run_reopen_scenario
from .transport_scenario import run_transport_scenario
from .replay import build_return_replay_lines
from .report import Reporter
from .scenario import run_full_scenario
from .screenshot import render_terminal_png


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="patrol_quota.demo")
    parser.add_argument("--root", default=str(DEFAULT_ROOT))
    parser.add_argument("--evidence", default=str(EVIDENCE_DIR))
    parser.add_argument("--no-screenshot", action="store_true")
    args = parser.parse_args(argv)

    root = Path(args.root)
    evidence = Path(args.evidence)
    evidence.mkdir(parents=True, exist_ok=True)
    transcript_path = evidence / "transcript.txt"

    with Reporter(transcript_path) as rep:
        result = run_full_scenario(root, rep)
        # 紧接着在同一中心节点上运行“中心复通”剧本（不改动工时记账与离线流程）
        reopen_result = run_reopen_scenario(root, rep)
        # 再在同一中心库上运行“接力运输/交接凭据/断链回执”剧本。
        # 复通剧本结束时会关闭其临时中心连接；这里按既有目录重新打开一个
        # 持久化中心节点，运输服务与复通数据仍在同一个 state.db 中。
        transport_center = CenterNode(root / "nodes" / "center")
        transport_result = run_transport_scenario(
            root, rep, center=transport_center)
        reopen_result.center = transport_result.center
        rep.summary()
        if not rep.checks or not all(c.ok for c in rep.checks):
            print("演示存在未通过验收项", file=sys.stderr)
            return 1

    # 证据拷贝 / 生成
    shutil.copyfile(root / "network" / "capture.jsonl",
                    evidence / "network_capture.jsonl")
    shutil.copyfile(root / "reports" / "commitments_by_plan.csv",
                    evidence / "commitments_by_plan.csv")
    shutil.copyfile(root / "reports" / "commitments_by_plan.json",
                    evidence / "commitments_by_plan.json")

    replay_rep = build_return_replay_lines(root)
    replay_txt = evidence / "return_replay.txt"
    replay_txt.write_text(replay_rep.text, encoding="utf-8")
    if not replay_rep.all_ok:
        print("归还响应重放验收未全部通过", file=sys.stderr)
        return 1

    _export_reopen_evidence(root, evidence, reopen_result)
    _export_transport_evidence(root, evidence, transport_result)

    png_path = evidence / "return_replay.png"
    if not args.no_screenshot:
        shot = render_terminal_png(
            replay_rep.text, png_path,
            title="归还响应重放 · A 还 1 转 C · 额度恒为 10",
        )
        print(f"截图已生成: {shot}")
    print(f"完整终端记录: {transcript_path}")
    print(f"重放文本:     {replay_txt}")
    print(f"承诺台账 CSV: {evidence / 'commitments_by_plan.csv'}")
    print(f"网络捕获:     {evidence / 'network_capture.jsonl'}")
    print(f"复通状态:     {evidence / 'reopen_route_status.txt'}")
    print(f"公告快照:     {evidence / 'reopen_notice_N-1.txt'}")
    print(f"复通台账:     {evidence / 'reopen_state.json'}")
    print(f"运输看板:     {evidence / 'transport_board.txt'}")
    print(f"运输台账:     {evidence / 'transport_state.json'}")
    print(f"运输断链捕获: {evidence / 'transport_network_capture.jsonl'}")
    print(f"节点状态目录: {root / 'nodes'}")
    return 0


def _export_reopen_evidence(root: Path, evidence: Path, result) -> None:
    """导出复通入口的可复跑证据：路线状态、公告快照、完整 JSON 台账。"""
    from .query import main as query_main
    from .reopen import get_notice, route_status
    from .store import NodeStore

    route = "RT-SOUTH-01"
    (evidence / "reopen_route_status.txt").write_text(
        _capture(lambda: query_main(["route", route, "--root", str(root)])),
        encoding="utf-8")
    for nid in ("N-1", "N-2"):
        try:
            text = _capture(lambda nid=nid: query_main(
                ["notice", nid, "--root", str(root)]))
        except SystemExit:
            continue
        (evidence / f"reopen_notice_{nid}.txt").write_text(text, encoding="utf-8")
    store = NodeStore(root / "nodes" / "center" / "state.db")
    try:
        notices = [get_notice(store, r["notice_id"])
                   for r in store.query("SELECT notice_id FROM reopen_notices "
                                        "ORDER BY notice_id")]
        state = {
            "route": route,
            "status": route_status(store, route),
            "notices": notices,
            "maintenance_versions": [dict(r) for r in store.query(
                "SELECT maintenance_id,version,closure_id,start_m,end_m,description,"
                "revoked FROM maint_versions ORDER BY maintenance_id,version")],
            "inspections": [dict(r) for r in store.query(
                "SELECT inspection_id,route_id,report_id,start_m,end_m,note "
                "FROM inspections ORDER BY inspection_id")],
            "voids": [dict(r) for r in store.query(
                "SELECT inspection_id,note FROM inspection_voids ORDER BY inspection_id")],
        }
    finally:
        store.close()
    (evidence / "reopen_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8")


def _export_transport_evidence(root: Path, evidence: Path, result) -> None:
    """导出接力运输看板、完整台账与显式断链捕获。"""
    from .transport import render_board

    board = result.board
    (evidence / "transport_board.txt").write_text(
        render_board(board), encoding="utf-8")
    (evidence / "transport_state.json").write_text(
        json.dumps(board, ensure_ascii=False, indent=2, sort_keys=True, default=str),
        encoding="utf-8")
    board_report = root / "reports" / "transport_board.txt"
    state_report = root / "reports" / "transport_state.json"
    board_report.parent.mkdir(parents=True, exist_ok=True)
    board_report.write_text(render_board(board), encoding="utf-8")
    state_report.write_text(
        json.dumps(board, ensure_ascii=False, indent=2, sort_keys=True, default=str),
        encoding="utf-8")
    capture = root / "transport-sim" / "network" / "capture.jsonl"
    if capture.exists():
        shutil.copyfile(capture, evidence / "transport_network_capture.jsonl")


def _capture(fn) -> str:
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue()


if __name__ == "__main__":
    raise SystemExit(main())
