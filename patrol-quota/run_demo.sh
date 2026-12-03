#!/usr/bin/env bash
# 一键复现：完整演示 + 归还响应重放 + 截图 + 计划号查询证据 + 测试
# 运行时核心仅依赖 Python 3.11 标准库；截图 PNG 可选依赖 Pillow（缺失时自动回退 SVG）。
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONPATH="$(pwd)${PYTHONPATH:+:$PYTHONPATH}"

echo "== [1/5] 运行完整演示剧本（A/B 离线各承诺 4，限额 10，归还 1 转 C） =="
python3 -m patrol_quota.demo

echo "== [2/5] 从操作文件重放归还响应，生成 evidence/return_replay.txt =="
python3 -m patrol_quota.replay return-ack --root run/demo > evidence/return_replay.txt

echo "== [3/5] 渲染重放截图 evidence/return_replay.png =="
python3 -m patrol_quota.screenshot \
  --input evidence/return_replay.txt \
  --output evidence/return_replay.png \
  --title "归还响应重放 · A 还 1 转 C · 额度恒为 10"

echo "== [4/5] 按日期/计划号查清承诺，落文本证据 =="
python3 -m patrol_quota.query commitments --day 2026-12-02 > evidence/commitments.txt
python3 -m patrol_quota.query plan JH-20261202-A003 > evidence/plan_JH-20261202-A003.txt
python3 -m patrol_quota.query plan JH-20261202-B001 > evidence/plan_JH-20261202-B001.txt
python3 -m patrol_quota.query plan JH-20261202-C001 > evidence/plan_JH-20261202-C001.txt

echo "== [4b/5] 中心复通入口：沿路线状态与不可变公告快照 =="
python3 -m patrol_quota.query route RT-SOUTH-01 > evidence/reopen_route_status.txt
python3 -m patrol_quota.query notice N-1 > evidence/reopen_notice_N-1.txt
python3 -m patrol_quota.query notice N-2 > evidence/reopen_notice_N-2.txt

echo "== [4c/5] 接力运输入口：调度看板、未结清凭据与完整台账 =="
python3 -m patrol_quota.transport_cli board --root run/demo > evidence/transport_board_cli.txt
python3 -m patrol_quota.transport_cli state --root run/demo --json > evidence/transport_state_cli.json
python3 -m patrol_quota.transport_cli events --root run/demo --limit 120 > evidence/transport_events.txt

echo "== [5/5] 运行不变量测试 =="
python3 -m unittest discover -s tests -v

echo
echo "全部完成。关键证据："
echo "  evidence/return_replay.png      归还响应重放截图（额度不会变成 11）"
echo "  evidence/return_replay.txt      重放命令完整输出"
echo "  evidence/transcript.txt         完整演示终端记录（93 项验收，含复通与运输剧本）"
echo "  evidence/commitments_by_plan.csv 按计划号/人/路线/实际时长的承诺台账"
echo "  evidence/plan_JH-20261202-A003.txt  计划号 A003 全链路（更正→归还→转 C）"
echo "  evidence/network_capture.jsonl  显式网络模拟全量事件捕获"
echo "  evidence/reopen_route_status.txt 沿路线连续通行状态（开放/缺证/待签发）"
echo "  evidence/reopen_notice_N-1.txt  公告 N-1 不可变签发证据与部分封回"
echo "  evidence/reopen_state.json      复通完整台账（版本/复核/公告/封回）"
echo "  evidence/transport_board.txt   接力运输看板（安排/等候凭据/班次余位）"
echo "  evidence/transport_state.json   接力运输完整台账（凭据/回执/事件）"
echo "  evidence/transport_network_capture.jsonl 运输断链与重复投递捕获"
echo "  run/demo/nodes/<node>/          四个独立本地库 + 操作文件 + 纸质简报"
