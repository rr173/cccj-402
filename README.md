# 山区巡护离线工时额度、断链重放与中心复通演示

工程目录：[`patrol-quota/`](patrol-quota/) —— 完整设计、记账模型、证据清单见
[`patrol-quota/README.md`](patrol-quota/README.md)。

## 一键复现

```bash
bash /workspace/run_patrol_demo.sh
# 或
cd /workspace/patrol-quota && bash run_demo.sh
```

脚本会运行完整剧本（原 32 项验收、26 项“中心复通”验收、35 项“接力运输”集成验收，
共 **93 项**）→ 重放归还响应并生成截图、导出按计划号的承诺台账与沿路线的复通状态/
公告快照、导出接力运输看板/台账/断链捕获，运行 **79 个测试**
（15 个原有不变量 + 22 个复通用例 + 18 个运输用例 + 24 个电池召回用例）。

也可只复跑新增的接力运输例子（36 项运输验收 + 18 个运输测试）：

```bash
bash /workspace/patrol-quota/run_transport_demo.sh
python3 -m patrol_quota.transport_cli board --root /workspace/patrol-quota/run/transport-demo
```

电池批次召回例子（37 项召回验收 + 全部 79 个测试，含原工时/复通/运输回归）：

```bash
bash /workspace/run_recall_demo.sh
python3 -m patrol_quota.recall_cli board --root /workspace/patrol-quota/run/recall-demo
```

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
bash run_demo.sh                                   # 93 项验收 + 55 个测试
```

详见 [`patrol-quota/README.md`](patrol-quota/README.md#中心复通入口分段维修--重叠封闭单--公告签发)。

## 接力运输与交接凭据（新增）

在同一巡护系统中增加电池/纸质记录接力服务（`patrol_quota/transport.py`）：登记班次
编号、起讫交接站、整数出发/到达分钟、车位容量、已登记路线与桩号区间；物件按
优先级降序、编号升序做可换乘接力排程，同方案按最终到达分钟和班次编号序列择优，
并可调整前面物件尚未签发凭据的预留。

- 只有所走区间全段当前可通行的班次能排程；运输通行判定直接复用中心复通台账的
  `OPEN/UNCLOSED` 状态，也支持运输服务自己的临时封闭块。
- 中心在交出前只对“当前安排的下一班次”签发 HMAC 凭据；签发时校验物件已在该站、
  已可交运、班次未过出发且道路仍可通行。
- 站点凭已收凭据可在断链时记录唯一最终回执：抵达回执不得早于班次到达分钟；
  未装运回执登记后该凭据不能再装运。中心幂等接收：抵达按班次到达分钟推进交接且
  车位永久计入；未装运才释放凭据车位，物件回原站重排。
- 等回执期间可查到未结清凭据；物件不能另交、车位不能再分，失联、班次过点或封路
  都不改变这一约束。封路/复核变更会让受影响物件的未签发整段接力失效；已签发凭据
  仍可回报真实结果。预留超过出发分钟未签发也会整段失效；复通后必须重新排程。
- 重启后安排与凭据仍在；重复投递凭据/回执、并发签发和并发回执均只生效一次。

可复跑例子演示主路线最快但中途封闭，电池 `BAT-001` 已凭 `TC-BAT-001-01` 交给
`TR-SH-P1`；它的备选 `TR-SH-A1+TR-SH-A2` 虽可换乘，却必须等 A 站离线登记并由
中心收到 `UNSHIPPED` 回执后才能改派。剧本还演示重启、断链阻塞、回执重送、
新凭据逐段抵达，以及另一纸质件预留超时后改到更晚班次。

```bash
cd /workspace/patrol-quota
bash run_transport_demo.sh                         # 36 项运输验收 + 18 个测试
python3 -m patrol_quota.transport_cli board --root run/transport-demo
python3 -m unittest tests.test_transport -v
```

证据：[`transport_board.txt`](patrol-quota/evidence/transport_board.txt)、
[`transport_state.json`](patrol-quota/evidence/transport_state.json)、
[`transport_transcript.txt`](patrol-quota/evidence/transport_transcript.txt)、
[`transport_network_capture.jsonl`](patrol-quota/evidence/transport_network_capture.jsonl)。

详见 [`patrol-quota/README.md`](patrol-quota/README.md#接力运输服务班次接力--交接凭据--断链回执)。

## 电池批次召回（新增）

在同一巡护系统增加站点库房召回后端（`patrol_quota/recall.py`）：运输物件经中心
确认送达后，目的站凭物件号登记一次原包入库（封包编号、厂家批次、正整数件数）；
库房可把一组在库封包分装成一个或多个新封包（编号从未使用、总件数守恒、旧编号
留痕追溯）；领用/归还保持同一封包编号与内容，归还引用未结清领用单，重复归还
不形成两份库存。

- 启用批次召回后，按原包入库、分装与已采纳核查单，用整数流网络 + 最小费用流
  给出每个现存封包涉事电池的**最少/最多件数**（所有事实同时成立时的整数极值）。
- 核查单有独立编号，可报告任意封包（含已拆开的）曾确含涉事批次多少件；与已有
  记录合起来无法成立时整张拒收，任何封包、领用单和隔离状态都不受影响。
- 上限大于零的在库封包立即禁止领用（可在库内受控分装继续核查）；在外可疑包进
  追回清单（封包/领用单/领用人）；归还后按当前判定进入隔离或可领用；后续证据
  排除嫌疑时按实际保管状态解除隔离或移出追回清单。
- 操作号原样重送返回原结果、改内容拒绝；成功写入重启后可查；召回、核查与实物
  流转并发办理等价于某个完整的先后顺序。

可复跑剧本演示：三个电池物件送达 ST-C → 原包入库 → 两次分装 → 召回前借出两包
→ 启用召回（PK-5∈[2,8]、PK-6∈[4,10]、PK-7∈[0,2]）→ 隔离包受控分装 → 迟到的
核查单 AUD-1/2/3 依次锁定 PK-5、解除 PK-9 隔离、把 PK-7 移出追回清单 → 矛盾
核查单整张拒收 → 幂等与重启 → 原运输/复通/工时入口在同一中心继续可用。

```bash
cd /workspace/patrol-quota
bash run_recall_demo.sh                          # 37 项召回验收 + 79 个测试
python3 -m patrol_quota.recall_cli board --root run/recall-demo
python3 -m unittest tests.test_recall -v
```

详见 [`patrol-quota/README.md`](patrol-quota/README.md#电池批次召回原包入库--分装--核查单--追回清单)。

## 主要交付物

| 路径 | 说明 |
|---|---|
| `patrol-quota/patrol_quota/` | 全部源码（标准库实现） |
| `patrol-quota/tests/test_invariants.py` | 15 个端到端不变量测试 |
| `patrol-quota/tests/test_reopen.py` | 22 个中心复通不变量测试（重叠封闭、版本、批次、并发、重启） |
| `patrol-quota/tests/test_transport.py` | 18 个接力运输/凭据/回执/封路/并发/重启测试 |
| `patrol-quota/tests/test_recall.py` | 24 个召回/分装/核查单/追回清单/并发/重启测试（含暴力枚举对照） |
| `patrol-quota/patrol_quota/reopen.py` | 中心复通领域：区间/证据/公告/幂等/快照 |
| `patrol-quota/patrol_quota/reopen_scenario.py` | 可复跑复通剧本（部分封回与重新签发） |
| `patrol-quota/patrol_quota/transport.py` | 接力排程、交接凭据、站点回执、道路失效与持久化 |
| `patrol-quota/patrol_quota/transport_scenario.py` | 可复跑运输剧本（备选换乘、断链、原站回执等待改派） |
| `patrol-quota/patrol_quota/recall.py` | 站点库房召回：入库/分装/领用/归还/核查单/上下限求解/追回清单 |
| `patrol-quota/patrol_quota/recall_scenario.py` | 可复跑召回剧本（迟到核查单改变追回清单与领用判定） |
| `patrol-quota/patrol_quota/recall_cli.py` | 库房看板/召回台账/单包追溯 CLI |
| `patrol-quota/run_recall_demo.sh` | 一键复跑召回例子、导出证据并运行全部测试 |
| `patrol-quota/run_transport_demo.sh` | 一键复跑运输例子、导出证据并运行运输测试 |
| `patrol-quota/evidence/reopen_route_status.txt` | 沿路线连续通行状态（开放/缺证/待签发） |
| `patrol-quota/evidence/reopen_notice_N-1.txt` | 公告 N-1 冻结证据与 [3000,6000) 封回 |
| `patrol-quota/evidence/reopen_state.json` | 复通完整台账（版本/复核/公告/封回） |
| `patrol-quota/evidence/transport_board.txt` | 运输调度看板（安排/未结清凭据/班次余位） |
| `patrol-quota/evidence/transport_state.json` | 运输完整台账（班次/物件/腿/凭据/回执/事件） |
| `patrol-quota/evidence/transport_transcript.txt` | 运输剧本 36 项验收记录 |
| `patrol-quota/evidence/transport_network_capture.jsonl` | 运输断链/阻断/恢复/重复投递捕获 |
| `patrol-quota/evidence/recall_transcript.txt` | 召回剧本 37 项验收记录 |
| `patrol-quota/evidence/recall_board.txt` | 库房看板（上下限/隔离/追回清单） |
| `patrol-quota/evidence/recall_state.json` | 库房完整台账（封包/分装/领用/核查/事件） |
| `patrol-quota/evidence/recall_events.txt` | 库房事件时间线 |
| `patrol-quota/evidence/recall_package_PK-4.txt` | 已拆分封包 PK-4 的追溯与核查 |
| `patrol-quota/evidence/return_replay.png` | 归还响应重放截图 |
| `patrol-quota/evidence/return_replay.txt` | 重放输出（含 11 反例） |
| `patrol-quota/evidence/transcript.txt` | 完整演示记录（93 项 OK，含复通与运输剧本） |
| `patrol-quota/evidence/commitments_by_plan.csv` | 按计划号/人/路线/实际时长台账 |
| `patrol-quota/evidence/plan_JH-20261202-A003.txt` | A003 更正→归还→转 C 全链路 |
| `patrol-quota/evidence/network_capture.jsonl` | 显式网络模拟捕获 |
| `patrol-quota/run/demo/nodes/` | 四个独立节点库、操作日志、纸质简报 |
