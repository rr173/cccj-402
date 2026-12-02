# 山区巡护离线工时额度、断链重放与中心复通演示

工程目录：[`patrol-quota/`](patrol-quota/) —— 完整设计、记账模型、证据清单见
[`patrol-quota/README.md`](patrol-quota/README.md)。

## 一键复现

```bash
bash /workspace/run_patrol_demo.sh
# 或
cd /workspace/patrol-quota && bash run_demo.sh
```

脚本会运行完整剧本（58 项验收，其中 26 项为新增的“中心复通”剧本）、重放归还响应并
生成截图、导出按计划号的承诺台账与沿路线的复通状态/公告快照，运行 37 个测试
（15 个原有不变量 + 22 个复通用例）。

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

## 中心复通（新增）

值班员可查清哪些路段还不能走、哪些已具备条件但尚未开放，并签发真正改变通行状态的
《复通公告》。路线以整数桩号 `[起,止)` 表示，同一路可有多张重叠封闭单；维修挂在
封闭单下可更正（多版本），复核须引用中心已收到的该路线已出发计划现场回报，并在
`复核区间 ∩ 维修版本区间 ∩ 封闭单区间` 内提供证明。

- 更正只封回失去证据的那一段，其余仍具备条件的位置保持开放；补齐证据不自动开放，
  必须重新签发。
- 签发时区间内只要有一个位置不具备条件就整份拒绝，返回受阻区间与未满足封闭单。
- 公告冻结当时参与覆盖的维修版本、复核与回报编号，不随后续更正改变。
- 操作号原样重送返回原结果、改内容拒绝；重启后可核对旧公告并继续办理。

```bash
cd /workspace/patrol-quota
python3 -m patrol_quota.query route RT-SOUTH-01    # 沿路线状态与缺证封闭单
python3 -m patrol_quota.query notice N-1           # 不可变签发快照与部分封回
bash run_demo.sh                                   # 58 项验收 + 37 个测试
```

详见 [`patrol-quota/README.md`](patrol-quota/README.md#中心复通入口分段维修--重叠封闭单--公告签发)。

## 主要交付物

| 路径 | 说明 |
|---|---|
| `patrol-quota/patrol_quota/` | 全部源码（标准库实现） |
| `patrol-quota/tests/test_invariants.py` | 15 个端到端不变量测试 |
| `patrol-quota/tests/test_reopen.py` | 22 个中心复通不变量测试（重叠封闭、版本、批次、并发、重启） |
| `patrol-quota/patrol_quota/reopen.py` | 中心复通领域：区间/证据/公告/幂等/快照 |
| `patrol-quota/patrol_quota/reopen_scenario.py` | 可复跑复通剧本（部分封回与重新签发） |
| `patrol-quota/evidence/reopen_route_status.txt` | 沿路线连续通行状态（开放/缺证/待签发） |
| `patrol-quota/evidence/reopen_notice_N-1.txt` | 公告 N-1 冻结证据与 [3000,6000) 封回 |
| `patrol-quota/evidence/reopen_state.json` | 复通完整台账（版本/复核/公告/封回） |
| `patrol-quota/evidence/return_replay.png` | 归还响应重放截图 |
| `patrol-quota/evidence/return_replay.txt` | 重放输出（含 11 反例） |
| `patrol-quota/evidence/transcript.txt` | 24 步完整演示记录（58 项 OK，含复通剧本） |
| `patrol-quota/evidence/commitments_by_plan.csv` | 按计划号/人/路线/实际时长台账 |
| `patrol-quota/evidence/plan_JH-20261202-A003.txt` | A003 更正→归还→转 C 全链路 |
| `patrol-quota/evidence/network_capture.jsonl` | 显式网络模拟捕获 |
| `patrol-quota/run/demo/nodes/` | 四个独立节点库、操作日志、纸质简报 |
