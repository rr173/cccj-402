# 山区巡护 · 离线工时额度、断链重放与中心复通演示

两个山区值班站 **A、B** 在网络中断时各自签发纸质巡检简报；每天有**共享巡检工时额度（限额 10 单位，1 单位 = 1 工时）**，按**人、路线、实际出发时长**登记。本工程用**四个互相独立的 SQLite 本地库 + 显式网络模拟器**完整演示题述场景，并提供操作文件（哈希链 JSONL）的重放工具与按计划号查清承诺的查询。

运行时核心**只依赖 Python 3.11 标准库**；PNG 截图生成可选依赖 Pillow（缺失时自动产出 SVG）。

## 一键复现

```bash
cd /workspace/patrol-quota
bash run_demo.sh
```

脚本会：运行完整剧本（32 项验收断言）与新增的“中心复通”剧本（26 项验收）→ 用操作文件重放归还响应 → 渲染截图 → 导出按计划号的台账文本、沿路线复通状态与公告快照 → 跑 37 个 unittest。

也可以分步执行：

```bash
python3 -m patrol_quota.demo                      # 生成 run/demo 与 evidence/
python3 -m patrol_quota.replay return-ack --root run/demo   # 重放归还响应
python3 -m patrol_quota.replay verify --root run/demo       # 校验四条哈希链
python3 -m patrol_quota.replay rebuild --root run/demo       # 仅靠 ops.jsonl 重建四库并比对
python3 -m patrol_quota.query plan JH-20261202-A003          # 按计划号查全链路
python3 -m patrol_quota.query commitments --day 2026-12-02 --csv
python3 -m patrol_quota.query route RT-SOUTH-01         # 沿路线复通状态
python3 -m patrol_quota.query notice N-1                # 不可变公告快照
python3 -m unittest discover -s tests -v
```

## 复通剧本可复跑证据

`run_demo.sh` 在原有 13 步（32 项）之后紧接 11 步“中心复通”剧本（26 项），
共 58 项验收；复通剧本的输出可直接查看：

```bash
cat evidence/transcript.txt            # 全部 58 项验收
cat evidence/reopen_route_status.txt   # 沿路线状态、缺证封闭单
cat evidence/reopen_notice_N-1.txt     # 公告 N-1 冻结证据与封回段
python3 -m patrol_quota.query notice N-1 --json
python3 -m unittest tests.test_reopen -v
```

## 演示结果（与题面数字严格对应）

| 时点 | 事件 | 中心台账 |
|---|---|---|
| 07:00 | 中心设定今日上限 `cap=10` | cap=10 |
| 07:05/07:10 | A、B 离线前分别预领 **4** 单位，取得中心 HMAC 签名离线凭证 | A=4, B=4，合计 **8 ≤ 10** |
| 07:15 | 显式断链：A、B 同时离线分区（C 链路保持） | — |
| 07:20–08:40 | A 离线签发 A001（王磊/东线鹰嘴崖/实际 2h=2）、A002（李娜/东线青石沟/1）、A003（赵强/西线乱石坡/1）；**A003 出发前由 A 当场更正作废** | A 实际承诺 3，可归还 1 |
| 07:50 | B 离线签发 B001（陈静/北线松涛谷/4）；本地硬约束拒绝第 5 单位 | B=4 用满 |
| 09:40 | A 恢复（B 仍离线），同步 BATCH-A-01，中心还原签发/更正/出发事实 | 凭证仍 A4+B4=8 |
| 09:45 | A 明确归还 **1**（`RET-A-001`，依据 A003 更正），中心**冲销** TKT-A：granted 4 → returned 1 → active **3** | 占用 7，free 3，**cap 仍 10** |
| 09:55 | 中心把该 1 单位**转拨 C**（`TR-RET-A-001` → `TKT-ST-C-20261202`，basis=TRANSFER）；C 签发 C001（周敏/南线云岭古道/1）并出发 | **A3 + B4 + C1 = 8 ≤ 10，free 2** |
| 10:15 | 重放捕获的归还响应 `MSG-RET-ACK-001`：严格幂等路径去重不改账；非幂等反例把 `10+1` 算成 **11** 并被对照拦截 | 额度**不会变成 11** |
| 10:20 | B 仍离线，**持原凭证 TKT-B** 为 B001 登记实际出发 240 分钟=4，本地校验通过 | B 原凭证始终有效 |
| 10:45 | B 重启后恢复链路，**12 个并发恢复**投递同一批次：恰好 1 次 APPLIED、11 次 DUPLICATE_BATCH | B001 仅 1 条计划/1 条出发事件，份额不重复 |
| 10:50–11:10 | A001/A002 现场回报（现场时间 09:32/09:15）随 BATCH-A-02 延迟 20 分钟；期间中心、A 先后重启；延迟回报投递到重启后的中心并保留 | A001=REPORTED，回报原文在库 |
| 11:15 | 中心收紧**次日 2026-12-03 上限为 8**；尝试把今日 A001 改挂次日被 `DayBoundaryError` 拒绝 | 今日 cap 仍 10、承诺仍 8；次日 cap=8、承诺 0 |

最终凭证级承诺（`evidence/commitments_by_plan.csv`）：

```
TKT-ST-A-20261202  ST-A  granted=4 returned=1 active=3 [PRECLAIM]
TKT-ST-B-20261202  ST-B  granted=4 returned=0 active=4 [PRECLAIM]
TKT-ST-C-20261202  ST-C  granted=1 returned=0 active=1 [TRANSFER] <- 归还 RET-A-001
有效承诺合计 held_active=8 <= cap=10；累计归还冲销 returned_total=1
```

## 为什么重放归还响应不会让额度变成 11

记账模型把“归还”建模为对**已有预领凭证的冲销**，而不是在限额之外增加额度：

- 每张凭证 `tickets.granted`（预领）与 `tickets.units_returned`（明确归还）分开记账，
  有效占用 `active = granted - returned`；每日 `cap` 是固定上限，**任何消息重放都不改 cap**。
- 归还链成对出现：中心操作 `QUOTA_RETURN(RET-A-001, units=1)` 让 TKT-A 的 returned +1；
  转拨是另一张新凭证 `TKT-C(1, basis=TRANSFER, source_return_id=RET-A-001)`。
  所以总账是 `(4-1) + 4 + 1 = 8`，而不是 `10 + 1`。
- 所有状态变更都有幂等键：操作 `op_id`（业务键确定性生成）、消息 `msg_id`、
  批次 `batch_id`、归还 `return_id`；SQLite 表 `applied_ops / applied_messages /
  ingested_batches` 以主键去重，中心摄入批次还有进程内锁 + 事务。
  归还响应重放时，已处理的 `MSG-RET-ACK-001` 直接返回 `DUP_MESSAGE`。
- `patrol_quota/replay.py` 同时实现了一个**故意错误的非幂等反例**
  `pool = cap + ack.units = 11`，测试与截图把它和正确路径并排展示，证明防护有效。

## 隔离与网络模拟

- 四个节点各有独立目录，互不共享数据库或文件：

  ```
  run/demo/nodes/
    center/state.db + journal/ops.jsonl + keys/self.key
    st-a/     state.db + journal/ops.jsonl + keys/self.key + paper/*.txt（纸质简报/更正/回报）
    st-b/     同上
    st-c/     同上
  ```

  A、B 的 `state.db` 是不同 inode 的两个 SQLite 文件；站点代码只打开自己目录。
  密钥按节点各自生成并存于各自 `keys/`；中心在内存中持有各站验签密钥（带外注册的模拟）。
- `patrol_quota/network.py` 是**显式网络模拟器**（非真实 socket）：星形拓扑，
  `set_link(node, up)` 控制 A/CENTER、B/CENTER 链路；支持分区阻断、模拟时钟、
  延迟队列（`delay_minutes` + `pump`）、重复投递（`deliver(duplicate=True)`）。
  全部链路事件与消息信封写入 `run/demo/network/capture.jsonl`，
  每条消息另存 `network/messages/<msg_id>.json`（含 `MSG-RET-ACK-001.json`），
  副本在 `evidence/network_capture.jsonl`。
- 离线签发路径 `StationNode.issue_brief / correct_brief / register_departure`
  只触碰本地 journal、SQLite 与纸质文件，**没有任何网络调用**；本地按凭证余量硬校验，
  已出发简报禁止更正、更正作废的简报不计占用。

## 操作文件如何“重放断链”

每个节点的 `journal/ops.jsonl` 是 append-only 哈希链：
`hash_i = SHA256(prev_hash + canonical(seq/op_id/node/type/ts/payload))`，
并用本节点 HMAC-SHA256 对哈希签名。SQLite 只是物化视图：

```bash
python3 -m patrol_quota.replay verify   # 校验四条链的哈希与签名
python3 -m patrol_quota.replay rebuild  # 删除/忽略原库，仅重放 ops.jsonl 重建四库并比对快照
python3 -m patrol_quota.replay return-ack
```

`return-ack` 会：校验链 → 重建中心/A 库并核对快照 → 用捕获的归还响应做
“全量重建库重放（DUP）”与“剔除回执操作后重放（APPLIED→DUP）”两组实验 →
运行 11 反例对照，输出即 `evidence/return_replay.txt`，并被渲染为
`evidence/return_replay.png`（终端风格截图）。

## 按计划号查清承诺

```bash
python3 -m patrol_quota.query plan JH-20261202-A003
```

输出包含：日期/日账、值班站、凭证 granted/returned/active、人员、路线、
计划与实际出发时长、状态、完整操作时间线（含 op_id）、归还链
（`RET-A-001 → OP-RET-RET-A-001`）与转拨链（`→ TKT-ST-C-20261202 / JH-20261202-C001`）。
`query chain <plan>` 输出同样内容的 JSON；`query commitments --csv` 导出全量台账。

## 证据清单（`evidence/`）

| 文件 | 内容 |
|---|---|
| `return_replay.png` | **归还响应重放截图**（终端风格，中英混排） |
| `return_replay.txt` | 重放命令完整输出（12 项检查全过，含 11 反例） |
| `transcript.txt` | 完整剧本终端记录（13 步 32 项 + 复通 11 步 26 项，共 58 项） |
| `reopen_route_status.txt` | 沿路线连续通行状态与缺证封闭单 |
| `reopen_notice_N-1.txt` | 公告 N-1 冻结证据与 [3000,6000) 部分封回 |
| `reopen_state.json` | 复通台账（维修版本/复核/公告/封回） |
| `commitments_by_plan.csv/.json` | 5 份计划按人/路线/计划与实际工时/状态/回报/更正的台账 + 各时点快照 |
| `commitments.txt` | 台账表文本 |
| `plan_JH-20261202-A003.txt` / `-B001.txt` / `-C001.txt` | 三个关键计划的按号追溯 |
| `network_capture.jsonl` | 网络模拟全量事件（断链/恢复/延迟/重复/投递/处理结果） |

运行态产物在 `run/demo/`：四个节点库与日志、`network/messages/`、
`reports/`、`rebuild/`（操作文件重建库）、`replay-build/`（重放实验库）。

## 测试

`tests/test_reopen.py`（22 个用例）独立核验复通语义：重叠封闭单逐单满足、
半开区间边界、更正只封回部分路段、新版证据不可复用、整份签发拒绝与受阻明细、
批次原子性、操作号幂等、重启/重建一致、并发签发与证据变更。可通过
`python3 -m unittest tests.test_reopen -v` 单独运行。

`tests/test_invariants.py`（15 个用例，3.5 秒）在临时目录跑完整剧本后独立核验：
32 项剧本验收、A/B 库独立性与 inode、所有快照不超限、A/B 各 4、
归还转拨链、重放幂等与 11 反例、B 原凭证有效、12 并发仅一份份额、
延迟回报在重启后保留、哈希链与重建等价、次日上限隔离与跨日改挂拒绝、
计划号链路、纸质简报、网络捕获时间线、CLI 输出。

## 中心复通入口（分段维修 · 重叠封闭单 · 公告签发）

在原有工时记账与站点离线流程**完全不变**的前提下，中心新增一套“道路复通”业务
（`patrol_quota/reopen.py`），值班员可以查清哪些路段还不能走、哪些已具备条件但
尚未开放，并签发真正改变通行状态的《复通公告》。不需要真实地图，路线以整数桩号
表示。

### 数据口径

- 路线登记整数桩号范围 `[起, 止)`；**所有区间都是非空半开区间**（单位：米）。
- 封闭单有唯一编号，提交即封闭其区间；同一条路线可有多张**重叠**封闭单。
- 维修登记挂在某张封闭单下（维修编号 + 单内区间 + 说明）；可更正（产生新版本，
  旧版本留档）或撤销。
- 复核引用一条**中心已收到、该路线已出发计划**的现场回报，并显式写明亲自复核的
  区间与所见的维修版本；一次复核可确认多项维修。每个引用在
  `复核区间 ∩ 版本区间 ∩ 封闭单区间` 内为该封闭单提供证明。
- 只有“未撤销且仍是当前版本”的维修计入。旧版本的复核不会因回报迟到或桩号相同
  被自动算给新版本；必须重新引用新版本。

### 通行判定

一个位置只有在覆盖它的**每一张**封闭单下都至少有一项有效维修+复核时，才具备
复通条件。原本未封闭的路段可通行；封闭过的路段即使证据齐备，也要等值班员签发。
签发指定路线与区间：

- 区间内只要还有一个位置不具备条件，**整份公告被拒绝**，返回受阻区间与未满足的
  封闭单（`NoticeBlocked.blocked / unmet`）。
- 签发成功后该范围可通行。
- 新封闭单或证据变更（更正、撤销、作废复核）使已开放位置不再具备条件时，该位置
  **随该次提交立即封闭**，其余仍具备条件的位置保持开放（`notice_breaks` 只记录
  被封回的那一段）。之后补证也**不会自动开放**，必须重新签发。
- 整批变更（`BATCH`）先整体应用、整批有效才生效；封回判定按**生效后的最终状态**
  统一执行，不会因为批次内部暂时缺证而误封。

### 查询与幂等

```bash
# 沿路线返回连续通行状态区间（OPEN / UNCLOSED / PENDING_ISSUE / MISSING_EVIDENCE）
python3 -m patrol_quota.query route RT-SOUTH-01
# 按公告号读取当时的开放范围与冻结证据（不随之后的更正改变）
python3 -m patrol_quota.query notice N-1
```

- 每个写操作带操作号 `request_id`：**原样重送返回原业务结果**（含拒绝结果）；
  同一操作号改内容被拒绝（`OpIdConflict`）。
- 成功的业务事实写入中心哈希链（`REOPEN_<kind>`），SQLite 只是物化视图；
  `replay rebuild` 会额外核对中心重建库与运行库的**复通状态、公告快照、封回记录**
  完全一致，因此重启后既能核对旧公告，又能继续按当前状态办理。
- 并发签发与证据变更由中心复通锁串行化；查询使用快照事务，不会读到半份公告或
  不符合任一完整处理顺序的通行状态。

### 本地调用

```python
from patrol_quota.nodes import CenterNode
center = CenterNode("run/demo/nodes/center")
center.reopen_request({"request_id": "C-1", "kind": "CLOSURE_SUBMIT",
                       "payload": {"closure_id": "CL-1", "route_id": "RT-SOUTH-01",
                                   "start_m": 0, "end_m": 4000, "reason": "落石"}})
center.reopen_request({"request_id": "N-1", "kind": "NOTICE_ISSUE",
                       "payload": {"notice_id": "N-1", "route_id": "RT-SOUTH-01",
                                   "start_m": 0, "end_m": 4000}})
```

请求类型：`ROUTE_REGISTER`、`CLOSURE_SUBMIT`、`MAINT_RECORD`、`MAINT_CORRECT`、
`MAINT_REVOKE`、`REPORT_RECORD`、`INSPECTION_RECORD`、`INSPECTION_VOID`、
`NOTICE_ISSUE`、`BATCH`（`actions` 数组，可引用同批新建的维修版本）。

### 可复跑例子（`patrol_quota/reopen_scenario.py`，随 `run_demo.sh` 自动运行）

路线 `RT-SOUTH-01`（南线·云岭古道，桩号 `[0,12000)`），C 站已出发计划 `C001` 的
现场回报 `FR-C001-01` 经原有 `SYNC_BATCH` 到中心后被登记为复通回报：

| 时点 | 操作 | 结果 |
|---|---|---|
| 12:01 | 提交重叠封闭单 `CL-1[0,4000)`、`CL-2[3000,8000)` | 全段缺证 |
| 12:05 | `M-101` 挂 CL-1、`M-201`/`M-202` 挂 CL-2 | — |
| 12:10 | 复核 `INS-1` 引用 C001 回报，确认三项 v1 | `[0,8000)` 待签发 |
| 12:15 | 签发 `N-1 [0,8000)` | `[0,8000)` 开放，冻结证据 |
| 12:30 | 更正 `M-201 → v2[3000,6000)` | **只封回 `[3000,6000)`**；`[0,3000)`、`[6000,8000)` 仍开放 |
| 12:35 | 补复核 `INS-2` 引用 v2 | `[3000,6000)` 待签发，但**不自动开放** |
| 12:40 | 重新签发 `N-2 [3000,6000)` | `[0,8000)` 恢复全部开放 |
| 12:44 | CL-3 两份独立复核，作废 `INS-3a` | `INS-3b` 覆盖仍算数 |
| 12:50 | 批次：更正 M-301 + 复核新版本 | 整批生效，可引用同批新版本 |
| 12:55 | 批次引用不存在的版本 | 整批回滚 |
| 12:58 | 重送 N-2 / 改内容 / 重启 | 返回原结果 / 拒绝 / 旧公告可核对 |

运行后查看：

```bash
cat evidence/reopen_route_status.txt   # 沿路线状态与未满足封闭单
cat evidence/reopen_notice_N-1.txt     # 公告 N-1 的冻结证据与 [3000,6000) 封回
python3 -m patrol_quota.query notice N-1 --json
```

## 设计取舍

- 签名使用 HMAC-SHA256（标准库即可确定性复现），演示的核心是**配额记账、
  分区语义与幂等重放**，不是密码学对抗；真实部署可把 HMAC 换成 Ed25519/证书，
  操作信封与哈希链结构不变。
- 模拟时钟与网络事件均为确定性驱动（无真实 sleep/socket），保证截图、测试与
  台账数字可重复；延迟通过模拟器队列显式表达。
- 复通领域与工时记账是同一中心库里的两套独立事实：复通写操作使用自己的
  `reopen_seq` 记录版本序号，绝不复用/改动额度、凭证与承诺；现场回报仅作为
  复核的事实来源被镜像进 `field_reports`，不参与工时计算。
