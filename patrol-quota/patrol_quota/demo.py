"""演示入口：运行完整剧本并生成 evidence/ 下的全部证据。

用法：
  python -m patrol_quota.demo                 # 重新生成 run/demo 与 evidence
  python -m patrol_quota.demo --root /tmp/x   # 自定义运行根目录
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from .config import DEFAULT_ROOT, EVIDENCE_DIR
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
    print(f"节点状态目录: {root / 'nodes'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
