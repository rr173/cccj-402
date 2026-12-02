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

echo "== [5/5] 运行不变量测试 =="
python3 -m unittest discover -s tests -v

echo
echo "全部完成。关键证据："
echo "  evidence/return_replay.png      归还响应重放截图（额度不会变成 11）"
echo "  evidence/return_replay.txt      重放命令完整输出"
echo "  evidence/transcript.txt         完整演示终端记录（32 项验收）"
echo "  evidence/commitments_by_plan.csv 按计划号/人/路线/实际时长的承诺台账"
echo "  evidence/plan_JH-20261202-A003.txt  计划号 A003 全链路（更正→归还→转 C）"
echo "  evidence/network_capture.jsonl  显式网络模拟全量事件捕获"
echo "  run/demo/nodes/<node>/          四个独立本地库 + 操作文件 + 纸质简报"
