#!/usr/bin/env bash
# 可独立复跑的电池批次召回 / 封包分装 / 核查单例子。
# 只依赖 Python 3.11 标准库；会重建 run/recall-demo 与召回证据。
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONPATH="$(pwd)${PYTHONPATH:+:$PYTHONPATH}"

echo "== [1/3] 运行电池召回剧本（37 项验收：入库/分装/迟到核查单/追回清单/幂等/重启） =="
python3 -m patrol_quota.recall_scenario \
  --root run/recall-demo \
  --report evidence/recall_transcript.txt

echo "== [2/3] 导出本地查询入口输出 =="
python3 -m patrol_quota.recall_cli board --root run/recall-demo > evidence/recall_board.txt
python3 -m patrol_quota.recall_cli state --root run/recall-demo > evidence/recall_state.json
python3 -m patrol_quota.recall_cli events --root run/recall-demo > evidence/recall_events.txt
python3 -m patrol_quota.recall_cli package PK-4 --root run/recall-demo > evidence/recall_package_PK-4.txt

echo "== [3/3] 运行全部不变量测试（含原工时/复通/运输 55 个用例 + 24 个召回用例） =="
python3 -m unittest discover -s tests -v

echo
echo "电池召回例子完成："
echo "  evidence/recall_transcript.txt   37 项剧本验收"
echo "  evidence/recall_board.txt        库房看板（库存/上下限/隔离/追回清单）"
echo "  evidence/recall_state.json       完整库房台账"
echo "  evidence/recall_events.txt       库房事件时间线"
echo "  evidence/recall_package_PK-4.txt 已拆分封包 PK-4 的追溯与核查"
