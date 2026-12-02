# 山区巡护离线工时额度与断链重放演示

工程目录：[`patrol-quota/`](patrol-quota/) —— 完整设计、记账模型、证据清单见
[`patrol-quota/README.md`](patrol-quota/README.md)。

## 一键复现

```bash
bash /workspace/run_patrol_demo.sh
# 或
cd /workspace/patrol-quota && bash run_demo.sh
```

脚本会运行完整剧本（32 项验收）、重放归还响应并生成截图、导出按计划号的承诺台账、
运行 15 个不变量测试。

## 题面关键结果

- A、B 离线前各预领 **4** 单位，共享限额 **10**（合计 8，不超限）；两站使用各自独立的
  SQLite 本地库与操作文件，网络仅经显式模拟器（可断链/延迟/重复投递）。
- A 离线签发 3 份简报，其中 `JH-20261202-A003`（1 单位）在出发前由 A 当场更正作废；
  A 恢复后明确归还 **1** 单位（`RET-A-001`），中心冲销 TKT-A 4→3。
- 中心在 B 仍离线时把该 1 单位转拨 C（`TKT-ST-C-20261202`）：终态
  **A3 + B4 + C1 = 8 ≤ 10**；归还响应重放幂等去重，非幂等反例的“11”被对照拦截，
  截图：[`patrol-quota/evidence/return_replay.png`](patrol-quota/evidence/return_replay.png)。
- B 持原凭证为 `JH-20261202-B001`（4 单位/240 分钟）离线出发有效；
  12 路并发恢复同一批次仅生效一次，不另造份额；延迟现场回报在中心/A 重启后保留。
- 次日（2026-12-03）上限收紧为 8；今日已签发出发跨日改挂被拒绝。
- 操作文件（哈希链 JSONL）可重建全部本地库并重放断链；按计划号查询：
  `python3 -m patrol_quota.query plan JH-20261202-A003`。

## 主要交付物

| 路径 | 说明 |
|---|---|
| `patrol-quota/patrol_quota/` | 全部源码（标准库实现） |
| `patrol-quota/tests/test_invariants.py` | 15 个端到端不变量测试 |
| `patrol-quota/evidence/return_replay.png` | 归还响应重放截图 |
| `patrol-quota/evidence/return_replay.txt` | 重放输出（含 11 反例） |
| `patrol-quota/evidence/transcript.txt` | 13 步完整演示记录（32 项 OK） |
| `patrol-quota/evidence/commitments_by_plan.csv` | 按计划号/人/路线/实际时长台账 |
| `patrol-quota/evidence/plan_JH-20261202-A003.txt` | A003 更正→归还→转 C 全链路 |
| `patrol-quota/evidence/network_capture.jsonl` | 显式网络模拟捕获 |
| `patrol-quota/run/demo/nodes/` | 四个独立节点库、操作日志、纸质简报 |
