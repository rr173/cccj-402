"""山区巡护 · 备用电池批次召回与封包流转服务（站点库房本地后端）。

每个目的站有一处库房。本服务运行在站点自己的 SQLite 本地库上，与中心
运输台账只通过只读的“送达查询”回调相连（``delivery_lookup``），因此
库房在断链时仍可办理除原包入库外的全部业务。覆盖的规则：

* 原包入库：运输物件经中心确认送达本站后，目的站凭物件号登记一次原包
  （从未使用过的封包编号、厂家批次、正整数件数）；同一物件只能入库一次；
* 分装：把一组在库封包的电池全部取出，分装成一个或多个新封包；新包
  编号从未使用、件数为正整数、总件数守恒；旧包退出流转（RETIRED），
  原编号保留用于追溯与核查；借出中的封包不能分装；
* 领用/归还：同一封包编号与内容整体借出/归还，借出登记领用人与领用
  单号，归还引用仍未结清的领用单；重复归还不能形成两份库存；
* 召回：每个库房同一时刻办理一个指定批次的召回；按原包入库、分装与
  已采纳核查单，对每个现存封包给出涉事批次件数的最少/最多整数值——
  即所有事实能同时成立时可达到的整数极值；
* 核查单：独立编号，报告某封包（含早已拆开的）曾确含涉事批次多少件；
  与既有事实合起来无法成立时整张拒收，任何封包、领用单和隔离状态都
  不受影响；
* 隔离/追回：涉事件数上限大于零的在库封包立即禁止领用（仍允许在库内
  受控分装以继续核查）；仍在外的可疑包进追回清单（封包/领用单/领用
  人）；收到原包归还后按当前判定进入在库隔离或可领用状态；后续证据
  排除嫌疑时按实际保管状态解除隔离或移出追回清单，原领用/归还记录
  照常留存；
* 幂等与持久化：操作号（request_id）原样重送返回原结果、改内容拒绝；
  成功写入重启后可查；全部写操作在单锁 + 事务内串行生效，并发办理
  等价于某个完整的先后顺序。
"""
from __future__ import annotations

import json
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable

from . import crypto
from .store import NodeStore

# 封包来源
PKG_INTAKE = "INTAKE"      # 原包入库
PKG_REPACK = "REPACK"      # 分装产出

# 封包状态
PKG_IN_STOCK = "IN_STOCK"  # 在库
PKG_ON_LOAN = "ON_LOAN"    # 借出在外
PKG_RETIRED = "RETIRED"    # 已拆分退出流转（保留追溯）

# 领用单状态
LOAN_OPEN = "OPEN"         # 未结清
LOAN_RETURNED = "RETURNED"  # 已归还结清

# 召回状态
RECALL_ACTIVE = "ACTIVE"

# 保管判定（由状态 + 涉事件数上限推导，不落库，保证与事实一致）
CUSTODY_LENDABLE = "LENDABLE"                    # 在库可领用
CUSTODY_QUARANTINED = "QUARANTINED"              # 在库隔离（禁止领用，可受控分装）
CUSTODY_ON_LOAN = "ON_LOAN"                      # 在外（未涉事）
CUSTODY_ON_LOAN_SUSPECT = "ON_LOAN_SUSPICIOUS"   # 在外可疑（列入追回清单）
CUSTODY_RETIRED = "RETIRED"                      # 已拆分

RECALL_SCHEMA = """
CREATE TABLE IF NOT EXISTS rc_packages (
    package_id TEXT PRIMARY KEY,
    station TEXT NOT NULL,
    kind TEXT NOT NULL,
    batch TEXT,
    units INTEGER NOT NULL,
    status TEXT NOT NULL,
    source_object_id TEXT,
    repack_id TEXT,
    created_request TEXT
);

-- 同一运输物件只能在同一库房登记一次原包入库
CREATE UNIQUE INDEX IF NOT EXISTS idx_rc_packages_object
    ON rc_packages(source_object_id) WHERE source_object_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS rc_repacks (
    repack_id TEXT PRIMARY KEY,
    station TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_request TEXT
);

CREATE TABLE IF NOT EXISTS rc_repack_inputs (
    repack_id TEXT NOT NULL,
    package_id TEXT NOT NULL,
    units INTEGER NOT NULL,
    PRIMARY KEY (repack_id, package_id)
);

CREATE TABLE IF NOT EXISTS rc_repack_outputs (
    repack_id TEXT NOT NULL,
    package_id TEXT NOT NULL,
    units INTEGER NOT NULL,
    PRIMARY KEY (repack_id, package_id)
);

CREATE TABLE IF NOT EXISTS rc_loans (
    loan_id TEXT PRIMARY KEY,
    station TEXT NOT NULL,
    package_id TEXT NOT NULL,
    borrower TEXT NOT NULL,
    status TEXT NOT NULL,
    loan_request TEXT,
    return_request TEXT
);

CREATE TABLE IF NOT EXISTS rc_recalls (
    recall_id TEXT PRIMARY KEY,
    station TEXT NOT NULL,
    batch TEXT NOT NULL,
    status TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_request TEXT
);

CREATE TABLE IF NOT EXISTS rc_audits (
    audit_id TEXT PRIMARY KEY,
    station TEXT NOT NULL,
    package_id TEXT NOT NULL,
    units INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_request TEXT
);

-- 幂等表：操作号 -> 规范化内容 + 原结果；原样重送返回原结果，改内容拒绝
CREATE TABLE IF NOT EXISTS rc_requests (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_canonical TEXT NOT NULL,
    result TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rc_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ref TEXT,
    detail TEXT NOT NULL DEFAULT '{}'
);
"""


class RecallError(RuntimeError):
    """召回/库房领域可预期错误。"""


class RecallValidation(RecallError):
    """登记数据非法（编号为空、件数非正整数、总件数不守恒等）。"""


class RecallNotFound(RecallError):
    """引用的封包/领用单/物件不存在。"""


class RecallConflict(RecallError):
    """唯一编号冲突或状态冲突。"""


class RecallOpConflict(RecallConflict):
    """同一操作号被用于不同内容。"""


class RecallStateError(RecallError):
    """当前状态不允许该操作（隔离中领用、借出中分装、重复归还等）。"""


class RecallInfeasible(RecallError):
    """核查单与既有事实合起来无法成立，整张拒收（不产生任何写入）。"""

    def __init__(self, message: str, *, audit_id: str | None = None,
                 package_id: str | None = None):
        super().__init__(message)
        self.audit_id = audit_id
        self.package_id = package_id


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_pos_int(value: Any, field: str) -> int:
    if not _is_int(value) or value <= 0:
        raise RecallValidation(f"{field}必须是正整数，收到 {value!r}")
    return int(value)


def _require_nonneg_int(value: Any, field: str) -> int:
    if not _is_int(value) or value < 0:
        raise RecallValidation(f"{field}必须是非负整数，收到 {value!r}")
    return int(value)


def _row_to_dict(row: Any) -> dict[str, Any]:
    return dict(row) if row is not None else {}


def _pnode(package_id: str) -> str:
    return f"P:{package_id}"


def _rnode(repack_id: str) -> str:
    return f"R:{repack_id}"


# ---------------------------------------------------------------------------
# 涉事件数上下限求解（整数流网络 + 最小费用流）
# ---------------------------------------------------------------------------
# 把涉事批次电池的流向建成整数流网络：
#   S ==a_p==> 原包 p（a_p = 批次涉事时的全部件数，否则 0，属确定量）
#   包 p --≤n_p--> 分装 r（p 是 r 的投入）
#   分装 r --≤n_q--> 包 q（q 是 r 的产出）
#   现存包 p --≤n_p--> T（涉事电池留在包里）   T --∞--> S（回流闭合）
# 分装节点流量守恒 ⇒ 一次分装投入包合计涉事件数 = 产出包合计，但产出内部
# 可任意分配（无法逐件辨认流向）。核查单把对应封包的入边固定为报告值。
# 约束全是 0/±1 守恒方程 + 整数容量，整数极值 = 最小费用流极值。
# ---------------------------------------------------------------------------
class _MinCostFlow:
    """最小费用最大流（Bellman-Ford 逐轮最短路，支持负费用边的小图）。"""

    def __init__(self) -> None:
        self.graph: dict[str, list[list]] = defaultdict(list)

    def add_edge(self, u: str, v: str, cap: int, cost: int) -> None:
        fwd = [v, int(cap), int(cost), None]
        rev = [u, 0, -int(cost), fwd]
        fwd[3] = rev
        self.graph[u].append(fwd)
        self.graph[v].append(rev)

    def min_cost_max_flow(self, source: str, sink: str,
                          limit: int) -> tuple[int, int]:
        flow = 0
        cost = 0
        while flow < limit:
            dist: dict[str, int] = {source: 0}
            prev: dict[str, tuple[str, list]] = {}
            nodes = list(self.graph.keys())
            for _ in range(max(1, len(nodes) - 1)):
                updated = False
                for u in nodes:
                    du = dist.get(u)
                    if du is None:
                        continue
                    for e in self.graph[u]:
                        if e[1] <= 0:
                            continue
                        v = e[0]
                        nd = du + e[2]
                        if v not in dist or nd < dist[v]:
                            dist[v] = nd
                            prev[v] = (u, e)
                            updated = True
                if not updated:
                    break
            if sink not in dist:
                break
            add = limit - flow
            v = sink
            while v != source:
                u, e = prev[v]
                if e[1] < add:
                    add = e[1]
                v = u
            v = sink
            while v != source:
                u, e = prev[v]
                e[1] -= add
                e[3][1] += add
                cost += add * e[2]
                v = u
            flow += add
        return flow, cost


def compute_affected_bounds(packages: Iterable[dict[str, Any]],
                            repacks: Iterable[dict[str, Any]],
                            audits: Iterable[dict[str, Any]],
                            batch: str) -> dict[str, tuple[int, int]] | None:
    """按全部事实计算每个现存封包涉事批次件数的 (最少, 最多) 整数极值。

    ``packages`` 需含 package_id/kind/batch/units/status/repack_id（产出它的
    分装单，原包为 None）；``repacks`` 需含 repack_id/inputs/outputs；
    ``audits`` 需含 package_id/units。事实合起来无法成立时返回 None。
    """
    packages = list(packages)
    repacks = list(repacks)
    pkg = {p["package_id"]: p for p in packages}
    audit_map: dict[str, int] = {}
    for a in audits:
        pid = a["package_id"]
        v = int(a["units"])
        if pid in audit_map and audit_map[pid] != v:
            return None  # 同一封包两份不同件数的核查单不可能同时成立
        audit_map[pid] = v
        if pid not in pkg:
            return None  # 核查的封包不在台账中
        if v > int(pkg[pid]["units"]):
            return None  # 核查件数超过封包总件数，不可能成立

    S, T = "S", "T"
    demand: dict[str, int] = defaultdict(int)
    edges: list[tuple[str, str, int, tuple[str, str] | None]] = []

    for p in packages:
        pid = p["package_id"]
        if p["kind"] == PKG_INTAKE:
            a = int(p["units"]) if p.get("batch") == batch else 0
            if pid in audit_map and audit_map[pid] != a:
                return None  # 原包批次确定，核查值与厂家批次矛盾
            demand[S] -= a
            demand[_pnode(pid)] += a
        else:
            rid = p["repack_id"]
            if pid in audit_map:
                v = audit_map[pid]
                demand[_rnode(rid)] -= v
                demand[_pnode(pid)] += v
            else:
                edges.append((_rnode(rid), _pnode(pid), int(p["units"]),
                              ("in", pid)))

    for r in repacks:
        rn = _rnode(r["repack_id"])
        for pid in r["inputs"]:
            if pid in audit_map:
                v = audit_map[pid]
                demand[_pnode(pid)] -= v
                demand[rn] += v
            else:
                edges.append((_pnode(pid), rn, int(pkg[pid]["units"]), None))

    existing = [p for p in packages
                if p["status"] in (PKG_IN_STOCK, PKG_ON_LOAN)]
    for p in existing:
        pid = p["package_id"]
        if pid in audit_map:
            v = audit_map[pid]
            demand[_pnode(pid)] -= v
            demand[T] += v
        else:
            edges.append((_pnode(pid), T, int(p["units"]), None))

    total_units = sum(int(p["units"]) for p in packages)
    edges.append((T, S, total_units + 1, None))

    def solve(cost_key: tuple[str, str] | None, sign: int) -> int | None:
        mcf = _MinCostFlow()
        for (u, v, cap, key) in edges:
            c = sign if (key is not None and key == cost_key) else 0
            mcf.add_edge(u, v, cap, c)
        need = 0
        for n, d in demand.items():
            if d > 0:
                mcf.add_edge("SS", n, d, 0)
                need += d
            elif d < 0:
                mcf.add_edge(n, "TT", -d, 0)
        flow, cost = mcf.min_cost_max_flow("SS", "TT", need)
        if flow < need:
            return None
        return cost

    if solve(None, 0) is None:
        return None

    bounds: dict[str, tuple[int, int]] = {}
    for p in existing:
        pid = p["package_id"]
        if p["kind"] == PKG_INTAKE:
            a = int(p["units"]) if p.get("batch") == batch else 0
            bounds[pid] = (a, a)
        elif pid in audit_map:
            v = audit_map[pid]
            bounds[pid] = (v, v)
        else:
            lo = solve(("in", pid), +1)
            hi_cost = solve(("in", pid), -1)
            if lo is None or hi_cost is None:
                return None
            bounds[pid] = (lo, -hi_cost)
    return bounds


class RecallService:
    """站点库房召回/封包流转服务（线程安全，SQLite 持久化，可本地调用）。"""

    def __init__(self, store: NodeStore, station_id: str,
                 delivery_lookup: Callable[[str], dict[str, Any] | None] | None = None):
        self.store = store
        self.station_id = station_id
        # 只读回调：object_id -> {status, destination_station, ...} | None
        self.delivery_lookup = delivery_lookup
        self.lock = threading.RLock()
        self.store.conn.executescript(RECALL_SCHEMA)
        self.store.conn.commit()

    # ------------------------------------------------------------------
    # 幂等请求包装：同号同内容返回原结果，同号不同内容拒绝
    # ------------------------------------------------------------------
    def _execute(self, kind: str, payload: dict[str, Any],
                 action: Callable[[], dict[str, Any]],
                 request_id: str | None) -> dict[str, Any]:
        with self.lock:
            with self.store.transaction():
                if request_id:
                    canonical = crypto.canonical({"kind": kind, "payload": payload})
                    old = self.store.query_one(
                        "SELECT payload_canonical,result FROM rc_requests "
                        "WHERE request_id=?", (request_id,))
                    if old is not None:
                        if old["payload_canonical"] != canonical:
                            raise RecallOpConflict(
                                f"操作号 {request_id} 已用于不同内容，拒绝改内容重送")
                        return json.loads(old["result"])
                result = action()
                if request_id:
                    self.store.execute(
                        "INSERT INTO rc_requests(request_id,kind,payload_canonical,"
                        "result) VALUES(?,?,?,?)",
                        (request_id, kind,
                         crypto.canonical({"kind": kind, "payload": payload}),
                         json.dumps(result, ensure_ascii=False, sort_keys=True)))
                return result

    def _event_locked(self, kind: str, ref: str | None,
                      detail: dict[str, Any]) -> None:
        self.store.execute(
            "INSERT INTO rc_events(kind,ref,detail) VALUES(?,?,?)",
            (kind, ref, json.dumps(detail, ensure_ascii=False, sort_keys=True)))

    # ------------------------------------------------------------------
    # 内部读取
    # ------------------------------------------------------------------
    def _package_row(self, package_id: str) -> Any:
        return self.store.query_one(
            "SELECT * FROM rc_packages WHERE package_id=?", (package_id,))

    def _get_package(self, package_id: str) -> dict[str, Any]:
        row = self._package_row(package_id)
        if row is None:
            raise RecallNotFound(f"封包 {package_id} 不存在")
        return _row_to_dict(row)

    def _active_recall_locked(self) -> dict[str, Any] | None:
        row = self.store.query_one(
            "SELECT * FROM rc_recalls WHERE station=? AND status=? "
            "ORDER BY rowid DESC LIMIT 1", (self.station_id, RECALL_ACTIVE))
        return _row_to_dict(row) if row is not None else None

    def _all_packages_locked(self) -> list[dict[str, Any]]:
        return [_row_to_dict(r) for r in self.store.query(
            "SELECT * FROM rc_packages WHERE station=? ORDER BY rowid",
            (self.station_id,))]

    def _all_repacks_locked(self) -> list[dict[str, Any]]:
        out = []
        for r in self.store.query(
                "SELECT * FROM rc_repacks WHERE station=? ORDER BY rowid",
                (self.station_id,)):
            d = _row_to_dict(r)
            d["inputs"] = [x["package_id"] for x in self.store.query(
                "SELECT package_id FROM rc_repack_inputs WHERE repack_id=? "
                "ORDER BY package_id", (d["repack_id"],))]
            d["outputs"] = [x["package_id"] for x in self.store.query(
                "SELECT package_id FROM rc_repack_outputs WHERE repack_id=? "
                "ORDER BY package_id", (d["repack_id"],))]
            out.append(d)
        return out

    def _all_audits_locked(self) -> list[dict[str, Any]]:
        return [_row_to_dict(r) for r in self.store.query(
            "SELECT * FROM rc_audits WHERE station=? ORDER BY rowid",
            (self.station_id,))]

    def _current_bounds_locked(self) -> dict[str, tuple[int, int]] | None:
        """现行事实下每个现存封包的涉事件数上下限；未启用召回时返回 None。"""
        recall = self._active_recall_locked()
        if recall is None:
            return None
        bounds = compute_affected_bounds(
            self._all_packages_locked(), self._all_repacks_locked(),
            self._all_audits_locked(), recall["batch"])
        if bounds is None:  # 已采纳事实恒可满足；出现即数据损坏
            raise RecallError("既有召回事实不可同时成立（台账数据损坏）")
        return bounds

    def _custody(self, pkg: dict[str, Any],
                 bounds: dict[str, tuple[int, int]] | None) -> str:
        status = pkg["status"]
        if status == PKG_RETIRED:
            return CUSTODY_RETIRED
        hi = bounds[pkg["package_id"]][1] if bounds else 0
        if status == PKG_ON_LOAN:
            return CUSTODY_ON_LOAN_SUSPECT if hi > 0 else CUSTODY_ON_LOAN
        return CUSTODY_QUARANTINED if hi > 0 else CUSTODY_LENDABLE

    # ------------------------------------------------------------------
    # 原包入库
    # ------------------------------------------------------------------
    def register_intake(self, *, object_id: str, package_id: str, batch: str,
                        units: int, note: str = "",
                        request_id: str | None = None) -> dict[str, Any]:
        """运输物件经中心确认送达本站后，凭物件号登记一次原包入库。"""
        payload = {"object_id": object_id, "package_id": package_id,
                   "batch": batch, "units": units, "note": note}

        def action() -> dict[str, Any]:
            if not object_id or not package_id or not batch:
                raise RecallValidation("物件号、封包编号、厂家批次均不能为空")
            units_v = _require_pos_int(units, "原包件数")
            if self.delivery_lookup is None:
                raise RecallStateError("本库房未接入中心送达查询，无法办理原包入库")
            info = self.delivery_lookup(object_id)
            if info is None:
                raise RecallNotFound(f"运输物件 {object_id} 不存在")
            if info.get("status") != "DELIVERED":
                raise RecallStateError(
                    f"运输物件 {object_id} 尚未经中心确认送达"
                    f"（当前状态 {info.get('status')}），不能登记原包入库")
            if info.get("destination_station") != self.station_id:
                raise RecallStateError(
                    f"物件 {object_id} 的送达站是 {info.get('destination_station')}，"
                    f"不属于本库房 {self.station_id}")
            if self._package_row(package_id) is not None:
                raise RecallConflict(f"封包编号 {package_id} 已使用，须换未用过的编号")
            if self.store.query_one(
                    "SELECT 1 FROM rc_packages WHERE source_object_id=?",
                    (object_id,)) is not None:
                raise RecallConflict(f"物件 {object_id} 已登记过原包入库")
            self.store.execute(
                "INSERT INTO rc_packages(package_id,station,kind,batch,units,status,"
                "source_object_id,repack_id,created_request) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (package_id, self.station_id, PKG_INTAKE, batch, units_v,
                 PKG_IN_STOCK, object_id, None, request_id))
            self._event_locked("INTAKE", package_id, {
                "object_id": object_id, "batch": batch, "units": units_v,
                "note": note})
            return {"status": "APPLIED", "request_id": request_id,
                    "package_id": package_id, "kind": PKG_INTAKE,
                    "batch": batch, "units": units_v, "custody": PKG_IN_STOCK}

        return self._execute("INTAKE", payload, action, request_id)

    # ------------------------------------------------------------------
    # 分装
    # ------------------------------------------------------------------
    def repack(self, *, repack_id: str, inputs: list[str],
               outputs: list[dict[str, Any]], note: str = "",
               request_id: str | None = None) -> dict[str, Any]:
        """把一组在库封包全部取出，分装成一个或多个新封包（总件数守恒）。"""
        norm_inputs = sorted(str(x) for x in (inputs or []))
        norm_outputs = sorted(
            ({"package_id": str(o.get("package_id")), "units": o.get("units")}
             for o in (outputs or [])),
            key=lambda o: o["package_id"])
        payload = {"repack_id": repack_id, "inputs": norm_inputs,
                   "outputs": norm_outputs, "note": note}

        def action() -> dict[str, Any]:
            if not repack_id:
                raise RecallValidation("分装单编号不能为空")
            if not norm_inputs:
                raise RecallValidation("分装至少要投入一个在库封包")
            if not norm_outputs:
                raise RecallValidation("分装至少要产出一个新封包")
            if self.store.query_one(
                    "SELECT 1 FROM rc_repacks WHERE repack_id=?",
                    (repack_id,)) is not None:
                raise RecallConflict(f"分装单 {repack_id} 已存在")
            rows = []
            for pid in norm_inputs:
                row = self._get_package(pid)  # 不存在 -> RecallNotFound
                if row["status"] == PKG_ON_LOAN:
                    raise RecallStateError(
                        f"封包 {pid} 借出在外（领用单未结清），借出期间不能分装")
                if row["status"] != PKG_IN_STOCK:
                    raise RecallStateError(
                        f"封包 {pid} 当前状态 {row['status']}，只有在库封包可分装")
                rows.append(row)
            total_in = sum(int(r["units"]) for r in rows)
            total_out = 0
            seen: set[str] = set()
            for o in norm_outputs:
                pid = o["package_id"]
                u = _require_pos_int(o.get("units"), f"产出封包 {pid or '?'} 件数")
                if not pid:
                    raise RecallValidation("产出封包编号不能为空")
                if pid in seen or self._package_row(pid) is not None:
                    raise RecallConflict(f"封包编号 {pid} 已使用，须换未用过的编号")
                seen.add(pid)
                total_out += u
            if total_in != total_out:
                raise RecallValidation(
                    f"分装总件数须守恒：投入 {total_in} 件，产出 {total_out} 件")
            self.store.execute(
                "INSERT INTO rc_repacks(repack_id,station,note,created_request) "
                "VALUES(?,?,?,?)",
                (repack_id, self.station_id, note, request_id))
            for r in rows:
                self.store.execute(
                    "INSERT INTO rc_repack_inputs(repack_id,package_id,units) "
                    "VALUES(?,?,?)", (repack_id, r["package_id"], r["units"]))
                self.store.execute(
                    "UPDATE rc_packages SET status=? WHERE package_id=?",
                    (PKG_RETIRED, r["package_id"]))
            for o in norm_outputs:
                self.store.execute(
                    "INSERT INTO rc_repack_outputs(repack_id,package_id,units) "
                    "VALUES(?,?,?)", (repack_id, o["package_id"], o["units"]))
                self.store.execute(
                    "INSERT INTO rc_packages(package_id,station,kind,batch,units,"
                    "status,source_object_id,repack_id,created_request) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (o["package_id"], self.station_id, PKG_REPACK, None,
                     o["units"], PKG_IN_STOCK, None, repack_id, request_id))
            self._event_locked("REPACK", repack_id, {
                "inputs": norm_inputs, "outputs": norm_outputs, "note": note})
            return {"status": "APPLIED", "request_id": request_id,
                    "repack_id": repack_id, "inputs": norm_inputs,
                    "outputs": norm_outputs, "total_units": total_in}

        return self._execute("REPACK", payload, action, request_id)

    # ------------------------------------------------------------------
    # 领用 / 归还
    # ------------------------------------------------------------------
    def loan(self, *, loan_id: str, package_id: str, borrower: str,
             note: str = "", request_id: str | None = None) -> dict[str, Any]:
        """登记一笔领用：同一封包编号与内容整体借出。"""
        payload = {"loan_id": loan_id, "package_id": package_id,
                   "borrower": borrower, "note": note}

        def action() -> dict[str, Any]:
            if not loan_id or not package_id or not borrower:
                raise RecallValidation("领用单号、封包编号、领用人均不能为空")
            if self.store.query_one(
                    "SELECT 1 FROM rc_loans WHERE loan_id=?",
                    (loan_id,)) is not None:
                raise RecallConflict(f"领用单 {loan_id} 已存在")
            pkg = self._get_package(package_id)
            if pkg["status"] == PKG_ON_LOAN:
                raise RecallStateError(f"封包 {package_id} 已借出在外，不能重复领用")
            if pkg["status"] != PKG_IN_STOCK:
                raise RecallStateError(
                    f"封包 {package_id} 当前状态 {pkg['status']}，不能领用")
            bounds = self._current_bounds_locked()
            if bounds is not None and bounds[package_id][1] > 0:
                raise RecallStateError(
                    f"封包 {package_id} 涉事件数上限为 "
                    f"{bounds[package_id][1]}（>0），在库隔离中，禁止领用；"
                    f"可在库内受控分装继续核查")
            self.store.execute(
                "INSERT INTO rc_loans(loan_id,station,package_id,borrower,status,"
                "loan_request,return_request) VALUES(?,?,?,?,?,?,NULL)",
                (loan_id, self.station_id, package_id, borrower, LOAN_OPEN,
                 request_id))
            self.store.execute(
                "UPDATE rc_packages SET status=? WHERE package_id=?",
                (PKG_ON_LOAN, package_id))
            self._event_locked("LOAN", loan_id, {
                "package_id": package_id, "borrower": borrower, "note": note})
            return {"status": "APPLIED", "request_id": request_id,
                    "loan_id": loan_id, "package_id": package_id,
                    "borrower": borrower, "loan_status": LOAN_OPEN}

        return self._execute("LOAN", payload, action, request_id)

    def return_loan(self, *, loan_id: str, note: str = "",
                    request_id: str | None = None) -> dict[str, Any]:
        """按仍未结清的领用单归还原包；归还后按当前判定进入隔离或可领用。"""
        payload = {"loan_id": loan_id, "note": note}

        def action() -> dict[str, Any]:
            row = self.store.query_one(
                "SELECT * FROM rc_loans WHERE loan_id=?", (loan_id,))
            if row is None:
                raise RecallNotFound(f"领用单 {loan_id} 不存在，归还须引用未结清领用单")
            loan = _row_to_dict(row)
            if loan["status"] != LOAN_OPEN:
                raise RecallStateError(
                    f"领用单 {loan_id} 已结清，重复归还不能形成两份库存")
            package_id = loan["package_id"]
            self.store.execute(
                "UPDATE rc_loans SET status=?, return_request=? WHERE loan_id=?",
                (LOAN_RETURNED, request_id, loan_id))
            self.store.execute(
                "UPDATE rc_packages SET status=? WHERE package_id=?",
                (PKG_IN_STOCK, package_id))
            bounds = self._current_bounds_locked()
            hi = bounds[package_id][1] if bounds else 0
            custody = CUSTODY_QUARANTINED if hi > 0 else CUSTODY_LENDABLE
            self._event_locked("RETURN", loan_id, {
                "package_id": package_id, "custody": custody,
                "affected_max": hi, "note": note})
            return {"status": "APPLIED", "request_id": request_id,
                    "loan_id": loan_id, "package_id": package_id,
                    "loan_status": LOAN_RETURNED, "custody": custody,
                    "affected_max": hi}

        return self._execute("RETURN", payload, action, request_id)

    # ------------------------------------------------------------------
    # 召回与核查单
    # ------------------------------------------------------------------
    def enable_recall(self, *, recall_id: str, batch: str, note: str = "",
                      request_id: str | None = None) -> dict[str, Any]:
        """启用本库房对一个指定批次的召回（同一时刻只办理一个批次）。"""
        payload = {"recall_id": recall_id, "batch": batch, "note": note}

        def action() -> dict[str, Any]:
            if not recall_id or not batch:
                raise RecallValidation("召回编号与厂家批次均不能为空")
            active = self._active_recall_locked()
            if active is not None:
                raise RecallConflict(
                    f"本库房已启用批次 {active['batch']} 的召回 "
                    f"{active['recall_id']}，同一时刻只办理一个指定批次")
            if self.store.query_one(
                    "SELECT 1 FROM rc_recalls WHERE recall_id=?",
                    (recall_id,)) is not None:
                raise RecallConflict(f"召回编号 {recall_id} 已使用")
            self.store.execute(
                "INSERT INTO rc_recalls(recall_id,station,batch,status,note,"
                "created_request) VALUES(?,?,?,?,?,?)",
                (recall_id, self.station_id, batch, RECALL_ACTIVE, note,
                 request_id))
            bounds = self._current_bounds_locked()
            self._event_locked("RECALL_ENABLE", recall_id,
                               {"batch": batch, "note": note})
            return {"status": "APPLIED", "request_id": request_id,
                    "recall_id": recall_id, "batch": batch,
                    "bounds": {k: list(v) for k, v in (bounds or {}).items()}}

        return self._execute("RECALL_ENABLE", payload, action, request_id)

    def submit_audit(self, *, audit_id: str, package_id: str, units: int,
                     note: str = "", request_id: str | None = None) -> dict[str, Any]:
        """采纳一张核查单：报告某封包（含已拆开的）曾确含涉事批次多少件。

        与既有事实合起来无法成立时整张拒收：任何封包、领用单和隔离状态
        都不受影响（事务整体回滚）。
        """
        payload = {"audit_id": audit_id, "package_id": package_id,
                   "units": units, "note": note}

        def action() -> dict[str, Any]:
            if not audit_id or not package_id:
                raise RecallValidation("核查单编号与封包编号均不能为空")
            units_v = _require_nonneg_int(units, "核查件数")
            recall = self._active_recall_locked()
            if recall is None:
                raise RecallStateError("本库房尚未启用召回，核查单无从采纳")
            pkg = self._get_package(package_id)  # 含已拆开的旧编号
            if units_v > int(pkg["units"]):
                raise RecallValidation(
                    f"核查件数 {units_v} 超过封包 {package_id} 总件数 "
                    f"{pkg['units']}")
            if self.store.query_one(
                    "SELECT 1 FROM rc_audits WHERE audit_id=?",
                    (audit_id,)) is not None:
                raise RecallConflict(f"核查单 {audit_id} 已存在")
            candidate = self._all_audits_locked() + [
                {"package_id": package_id, "units": units_v}]
            bounds = compute_affected_bounds(
                self._all_packages_locked(), self._all_repacks_locked(),
                candidate, recall["batch"])
            if bounds is None:
                raise RecallInfeasible(
                    f"核查单 {audit_id}（封包 {package_id} 确含 {units_v} 件）"
                    f"与既有入库、分装、核查记录合起来无法成立，整张拒收",
                    audit_id=audit_id, package_id=package_id)
            self.store.execute(
                "INSERT INTO rc_audits(audit_id,station,package_id,units,note,"
                "created_request) VALUES(?,?,?,?,?,?)",
                (audit_id, self.station_id, package_id, units_v, note,
                 request_id))
            self._event_locked("AUDIT", audit_id, {
                "package_id": package_id, "units": units_v, "note": note})
            return {"status": "APPLIED", "request_id": request_id,
                    "audit_id": audit_id, "package_id": package_id,
                    "units": units_v,
                    "bounds": {k: list(v) for k, v in bounds.items()}}

        return self._execute("AUDIT", payload, action, request_id)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def _package_view(self, pkg: dict[str, Any],
                      bounds: dict[str, tuple[int, int]] | None) -> dict[str, Any]:
        view = {"package_id": pkg["package_id"], "kind": pkg["kind"],
                "batch": pkg["batch"], "units": pkg["units"],
                "status": pkg["status"],
                "custody": self._custody(pkg, bounds),
                "source_object_id": pkg["source_object_id"],
                "repack_id": pkg["repack_id"]}
        if bounds is not None and pkg["status"] in (PKG_IN_STOCK, PKG_ON_LOAN):
            lo, hi = bounds[pkg["package_id"]]
            view["affected_min"] = lo
            view["affected_max"] = hi
        return view

    def stock(self) -> list[dict[str, Any]]:
        """现存（在库 + 借出）封包及当前保管判定、涉事件数上下限。"""
        with self.lock:
            bounds = self._current_bounds_locked()
            return [self._package_view(p, bounds)
                    for p in self._all_packages_locked()
                    if p["status"] in (PKG_IN_STOCK, PKG_ON_LOAN)]

    def packages(self) -> list[dict[str, Any]]:
        """全部封包（含已拆分旧编号，供追溯核查）。"""
        with self.lock:
            bounds = self._current_bounds_locked()
            return [self._package_view(p, bounds)
                    for p in self._all_packages_locked()]

    def recall_status(self) -> dict[str, Any]:
        """召回台账：上下限、在库隔离清单、追回清单（封包/领用单/领用人）。"""
        with self.lock:
            recall = self._active_recall_locked()
            bounds = self._current_bounds_locked()
            packages = [self._package_view(p, bounds)
                        for p in self._all_packages_locked()
                        if p["status"] in (PKG_IN_STOCK, PKG_ON_LOAN)]
            quarantined = sorted(p["package_id"] for p in packages
                                 if p["custody"] == CUSTODY_QUARANTINED)
            pursuit = []
            if bounds is not None:
                open_loans = {_row_to_dict(r)["package_id"]: _row_to_dict(r)
                              for r in self.store.query(
                                  "SELECT * FROM rc_loans WHERE station=? "
                                  "AND status=?", (self.station_id, LOAN_OPEN))}
                for p in packages:
                    if p["custody"] != CUSTODY_ON_LOAN_SUSPECT:
                        continue
                    loan = open_loans.get(p["package_id"], {})
                    pursuit.append({
                        "package_id": p["package_id"],
                        "loan_id": loan.get("loan_id"),
                        "borrower": loan.get("borrower"),
                        "units": p["units"],
                        "affected_min": p["affected_min"],
                        "affected_max": p["affected_max"]})
                pursuit.sort(key=lambda x: x["package_id"])
            return {"station": self.station_id,
                    "recall": recall,
                    "packages": packages,
                    "quarantined": quarantined,
                    "pursuit_list": pursuit}

    def loans(self, status: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            if status:
                rows = self.store.query(
                    "SELECT * FROM rc_loans WHERE station=? AND status=? "
                    "ORDER BY rowid", (self.station_id, status))
            else:
                rows = self.store.query(
                    "SELECT * FROM rc_loans WHERE station=? ORDER BY rowid",
                    (self.station_id,))
            return [_row_to_dict(r) for r in rows]

    def audits(self) -> list[dict[str, Any]]:
        with self.lock:
            return self._all_audits_locked()

    def repacks(self) -> list[dict[str, Any]]:
        with self.lock:
            return self._all_repacks_locked()

    def package_detail(self, package_id: str) -> dict[str, Any]:
        """单包追溯：来源、分装去向、领用记录、核查单与当前上下限。"""
        with self.lock:
            pkg = self._get_package(package_id)
            bounds = self._current_bounds_locked()
            view = self._package_view(pkg, bounds)
            repacks = self._all_repacks_locked()
            creator = next((r for r in repacks
                            if r["repack_id"] == pkg["repack_id"]), None)
            consumer = next((r for r in repacks
                             if package_id in r["inputs"]), None)
            view["creator_repack"] = creator
            view["consumer_repack"] = consumer
            view["loans"] = [_row_to_dict(r) for r in self.store.query(
                "SELECT * FROM rc_loans WHERE package_id=? ORDER BY rowid",
                (package_id,))]
            view["audits"] = [_row_to_dict(r) for r in self.store.query(
                "SELECT * FROM rc_audits WHERE package_id=? ORDER BY rowid",
                (package_id,))]
            return view

    def events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.store.query(
                "SELECT * FROM rc_events ORDER BY id DESC LIMIT ?",
                (int(limit),))
            out = []
            for r in rows:
                d = _row_to_dict(r)
                d["detail"] = json.loads(d.get("detail") or "{}")
                out.append(d)
            return list(reversed(out))

    def board(self) -> dict[str, Any]:
        """库房看板：库存、召回判定、追回清单、领用单、核查单、分装记录。"""
        with self.lock:
            status = self.recall_status()
            return {"station": self.station_id,
                    "recall": status["recall"],
                    "stock": status["packages"],
                    "quarantined": status["quarantined"],
                    "pursuit_list": status["pursuit_list"],
                    "packages": self.packages(),
                    "loans": self.loans(),
                    "audits": self.audits(),
                    "repacks": self.repacks(),
                    "events": self.events(limit=200)}


CUSTODY_LABELS = {
    CUSTODY_LENDABLE: "在库可领用",
    CUSTODY_QUARANTINED: "在库隔离·禁止领用",
    CUSTODY_ON_LOAN: "在外",
    CUSTODY_ON_LOAN_SUSPECT: "在外可疑·追回",
    CUSTODY_RETIRED: "已拆分（仅追溯）",
}


def render_recall_board(board: dict[str, Any]) -> str:
    """把库房看板渲染成文本（CLI 与证据导出共用）。"""
    lines: list[str] = []
    bar = "=" * 76
    lines.append(bar)
    lines.append(f"山区巡护 · 站点库房电池召回看板 — 库房 {board['station']}")
    lines.append(bar)
    recall = board.get("recall")
    if recall:
        lines.append(f"召回单 {recall['recall_id']}  涉事批次 {recall['batch']}  "
                     f"状态 {recall['status']}")
    else:
        lines.append("未启用召回：全部在库封包可领用")
    lines.append("-" * 76)
    lines.append("现存封包（涉事件数上下限 / 保管判定）：")
    if not board["stock"]:
        lines.append("  （无现存封包）")
    for p in board["stock"]:
        rng = ""
        if "affected_min" in p:
            rng = f"  涉事 {p['affected_min']}..{p['affected_max']} 件"
        batch = p["batch"] or "（混合）"
        lines.append(f"  {p['package_id']:<10} {p['units']:>3} 件  "
                     f"{p['status']:<9} {CUSTODY_LABELS[p['custody']]:<14} "
                     f"批次 {batch}{rng}")
    lines.append("-" * 76)
    lines.append(f"在库隔离（禁止领用，可受控分装）："
                 f"{', '.join(board['quarantined']) or '无'}")
    lines.append("追回清单（在外可疑封包）：")
    if not board["pursuit_list"]:
        lines.append("  无")
    for item in board["pursuit_list"]:
        lines.append(f"  {item['package_id']:<10} 领用单 {item['loan_id']:<10} "
                     f"领用人 {item['borrower']:<8} "
                     f"涉事 {item['affected_min']}..{item['affected_max']} 件")
    lines.append("-" * 76)
    lines.append("领用单：")
    if not board["loans"]:
        lines.append("  （无）")
    for ln in board["loans"]:
        lines.append(f"  {ln['loan_id']:<10} 封包 {ln['package_id']:<10} "
                     f"领用人 {ln['borrower']:<8} 状态 {ln['status']}")
    lines.append("核查单（已采纳）：")
    if not board["audits"]:
        lines.append("  （无）")
    for a in board["audits"]:
        lines.append(f"  {a['audit_id']:<10} 封包 {a['package_id']:<10} "
                     f"确含涉事 {a['units']} 件")
    lines.append("分装记录：")
    if not board["repacks"]:
        lines.append("  （无）")
    for r in board["repacks"]:
        lines.append(f"  {r['repack_id']:<10} 投入 {','.join(r['inputs'])}"
                     f" -> 产出 {','.join(r['outputs'])}")
    lines.append(bar)
    return "\n".join(lines) + "\n"


def default_store_path(root: Path | str, station_id: str) -> Path:
    """库房本地库的约定路径（剧本与 CLI 共用）。"""
    return Path(root) / "nodes" / station_id.lower() / "recall" / "state.db"


def open_recall_service(root: Path | str, station_id: str,
                        delivery_lookup: Callable[[str], dict[str, Any] | None]
                        | None = None) -> RecallService:
    """按约定路径打开（或创建）一个站点库房服务；重启后状态仍在。"""
    return RecallService(NodeStore(default_store_path(root, station_id)),
                         station_id, delivery_lookup)
