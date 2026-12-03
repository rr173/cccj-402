#!/usr/bin/env bash
# 可独立复跑的接力运输 / 交接凭据 / 断链回执例子。
# 只依赖 Python 3.11 标准库；会重建 run/transport-demo 与运输证据。
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONPATH="$(pwd)${PYTHONPATH:+:$PYTHONPATH}"

echo "== [1/3] 运行接力运输剧本（36 项验收，含断链/重送/重启/备选换乘） =="
python3 -m patrol_quota.transport_scenario \
  --root run/transport-demo \
  --report evidence/transport_transcript.txt

echo "== [2/3] 导出本地查询入口输出 =="
python3 -m patrol_quota.transport_cli board --root run/transport-demo > evidence/transport_board.txt
python3 -m patrol_quota.transport_cli state --root run/transport-demo --json > evidence/transport_state.json
python3 -m patrol_quota.transport_cli events --root run/transport-demo --limit 120 > evidence/transport_events.txt
cp run/transport-demo/transport-sim/network/capture.jsonl evidence/transport_network_capture.jsonl

echo "== [3/3] 运行接力运输不变量测试（18 个用例） =="
python3 -m unittest tests.test_transport -v

echo
echo "接力运输例子完成："
echo "  evidence/transport_transcript.txt      36 项剧本验收"
echo "  evidence/transport_board.txt            调度看板"
echo "  evidence/transport_state.json           完整台账"
echo "  evidence/transport_events.txt           事件时间线"
echo "  evidence/transport_network_capture.jsonl 显式断链/重复投递捕获"
