"""山区巡护离线额度与断链重放演示（仅依赖 Python 标准库）。

模块划分：
  config    场景常量（日期、限额、计划号、路线/人员）
  crypto    规范 JSON、SHA-256 哈希链、HMAC-SHA256 签名
  journal   每个节点各自的 append-only 操作文件（ops.jsonl，哈希链）
  store     每个节点各自的 SQLite 本地库（state.db，操作文件的物化视图）
  ledger    操作应用、共享额度台账与不变量
  network   显式网络模拟（链路通断、分区、延迟、重复投递、捕获文件）
  nodes     CenterNode / StationNode（A、B、C 各自独立目录与库）
  scenario  完整演示剧本（A/B 离线各承诺 4、限额 10、归还 1 转 C、重放、并发恢复）
  replay    由操作文件重建库、重放归还响应、非幂等反例（11）
  reopen    中心复通：分段维修、重叠封闭单、复核与公告
  transport 接力运输排程、交接凭据、站点回执、封路失效与幂等
  recall    站点库房电池批次召回：原包入库、分装、核查单、追回清单
  query     按计划号 / 日期查清承诺情况的 CLI
  transport_cli 接力运输调度看板与台账 CLI
  recall_cli   站点库房召回看板与台账 CLI
  screenshot 终端风格“截图”PNG 渲染（Pillow 可选，缺失时回退 SVG）
  demo      入口：python -m patrol_quota.demo
"""

__version__ = "1.0.0"
