"""中心复通：道路封闭单、维修登记（多版本）、现场回报引用、复核与复通公告。

坐标与区间
----------
路线登记整数桩号范围 ``[route_start, route_end)``，单位米。
所有区间均为**非空半开区间** ``[起, 止)``；同一条路线可有多张重叠封闭单。

证据模型
--------
* 一张封闭单封闭其 ``[start_m, end_m)``。
* 维修登记挂在封闭单下，每次更正产生新版本，旧版本留档。
* 复核引用一条中心已收到、该路线已出发计划的现场回报，并**显式**指向
  所见的维修版本与复核区间。每个引用在
  ``复核区间 ∩ 版本区间 ∩ 封闭单区间`` 内为该封闭单提供证明。
  只有“未撤销且仍为当前版本”的维修可以计入；旧版本不会因为桩号相同或
  回报迟到被自动算到新版本上。
* 可作废错误复核；不同复核的独立有效重复覆盖仍然算数（并集）。

复通条件
--------
一个位置只有在覆盖它的**每张**封闭单下都至少有一项有效证明时才具备条件。
原本未封闭的位置可通行；封闭过的位置即便证据齐备也要等值班员签发公告。
签发时区间内只要还有一个位置不具备条件，整份公告被拒绝并返回受阻区间与
未满足封闭单。签发成功后该范围可通行。

证据/封闭变更使已开放位置不再具备条件时，随该次提交立即封回（记录
``notice_breaks``）；其余仍具备条件的位置保持开放。之后补齐证据也不会自动
开放，必须重新签发。批次变更先整体应用，再按**生效后的最终状态**统一判断
是否封回，不会因为批次内部暂时缺证而误封。

幂等与持久化
------------
所有写操作都带 ``request_id`` 作为操作号：原样重送返回原业务结果；同一操作号
改内容被拒绝。业务事实写入中心哈希链 journal；SQLite 表是物化视图，可仅由
journal 重建，重启后可继续签发与核对旧公告。
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from . import crypto
from .config import ScenarioError
from .store import NodeStore


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------
class ReopenError(RuntimeError):
    """复通领域的可预期错误。"""


class ReopenRangeError(ReopenError):
    """桩号区间非法或超出路线范围。"""


class ReopenNotFound(ReopenError):
    """引用的实体不存在。"""


class ReopenConflict(ReopenError):
    """唯一编号冲突。"""


class OpIdConflict(ReopenConflict):
    """同一操作号被用于不同内容。"""


class ReopenStateError(ReopenError):
    """当前状态不允许该操作。"""


_ERRORS = {
    cls.__name__: cls
    for cls in (ReopenError, ReopenRangeError, ReopenNotFound, ReopenConflict,
                OpIdConflict, ReopenStateError)
}


# ---------------------------------------------------------------------------
# 半开区间工具（全部为 [start, end)）
# ---------------------------------------------------------------------------
Interval = tuple[int, int]


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def normalize_interval(start: Any, end: Any, *,
                       route_start: int | None = None,
                       route_end: int | None = None,
                       label: str = "区间") -> Interval:
    if not _is_int(start) or not _is_int(end):
        raise ReopenRangeError(f"{label} 的桩号必须是整数：[{start!r}, {end!r})")
    if start >= end:
        raise ReopenRangeError(f"{label} 必须是非空半开区间 [起,止)：[{start}, {end})")
    if route_start is not None and start < route_start:
        raise ReopenRangeError(f"{label} 起点 {start} 超出路线范围（>= {route_start}）")
    if route_end is not None and end > route_end:
        raise ReopenRangeError(f"{label} 终点 {end} 超出路线范围（<= {route_end}）")
    return int(start), int(end)


def intersect(a: Interval, b: Interval) -> Interval | None:
    s, e = max(a[0], b[0]), min(a[1], b[1])
    return (s, e) if s < e else None


def subtract(base: Iterable[Interval], cuts: Iterable[Interval]) -> list[Interval]:
    """base 减去 cuts，返回有序、不相交的半开区间列表。"""
    segs = list(base)
    for c in cuts:
        out: list[Interval] = []
        for a, b in segs:
            if c[1] <= a or c[0] >= b:
                out.append((a, b))
                continue
            if c[0] > a:
                out.append((a, c[0]))
            if c[1] < b:
                out.append((c[1], b))
        segs = out
    return _merge(segs)


def union(intervals: Iterable[Interval]) -> list[Interval]:
    return _merge(list(intervals))


def _merge(intervals: list[Interval]) -> list[Interval]:
    if not intervals:
        return []
    items = sorted((s, e) for s, e in intervals if s < e)
    out: list[Interval] = [items[0]]
    for s, e in items[1:]:
        ps, pe = out[-1]
        if s <= pe:  # 相邻的半开区间也合并
            out[-1] = (ps, max(pe, e))
        else:
            out.append((s, e))
    return out


def covers(intervals: Iterable[Interval], point: int) -> bool:
    return any(s <= point < e for s, e in intervals)


def total_length(intervals: Iterable[Interval]) -> int:
    return sum(e - s for s, e in intervals)


def _json(intervals: Iterable[Interval]) -> list[list[int]]:
    return [[s, e] for s, e in intervals]


def _intervals(raw: Iterable[Iterable[int]]) -> list[Interval]:
    return [(int(s), int(e)) for s, e in raw]


# ---------------------------------------------------------------------------
# 错误附带的受阻信息
# ---------------------------------------------------------------------------
class NoticeBlocked(ReopenStateError):
    """签发区间内仍有位置不具备复通条件。"""

    def __init__(self, message: str, blocked: list[dict[str, Any]],
                 unmet: list[dict[str, Any]], *, future_covered: bool = False):
        super().__init__(message)
        self.blocked = blocked
        self.unmet = unmet
        self.future_covered = future_covered


_ERRORS[NoticeBlocked.__name__] = NoticeBlocked


def error_to_dict(exc: BaseException) -> dict[str, Any]:
    d: dict[str, Any] = {"type": type(exc).__name__, "message": str(exc)}
    if isinstance(exc, NoticeBlocked):
        d["blocked"] = exc.blocked
        d["unmet"] = exc.unmet
        d["future_covered"] = exc.future_covered
    return d


def error_from_dict(d: dict[str, Any]) -> ReopenError:
    cls = _ERRORS.get(d.get("type", ""), ReopenError)
    exc = cls(d.get("message", ""))
    if isinstance(exc, NoticeBlocked):
        exc.blocked = d.get("blocked", [])
        exc.unmet = d.get("unmet", [])
        exc.future_covered = bool(d.get("future_covered"))
    return exc


# ---------------------------------------------------------------------------
# 只读查询辅助
# ---------------------------------------------------------------------------
def _route(store: NodeStore, route_id: str):
    row = store.query_one("SELECT * FROM routes WHERE route_id=?", (route_id,))
    if row is None:
        raise ReopenNotFound(f"未知路线 {route_id}")
    return row


def _closure(store: NodeStore, closure_id: str):
    row = store.query_one("SELECT * FROM closures WHERE closure_id=?", (closure_id,))
    if row is None:
        raise ReopenNotFound(f"未知封闭单 {closure_id}")
    return row


def _closure_ranges(store: NodeStore, route_id: str) -> list[dict[str, Any]]:
    rows = store.query(
        "SELECT closure_id,start_m,end_m FROM closures WHERE route_id=? "
        "ORDER BY start_m, closure_id", (route_id,))
    return [dict(r) for r in rows]


def _version(store: NodeStore, maintenance_id: str, version: int):
    row = store.query_one(
        "SELECT * FROM maint_versions WHERE maintenance_id=? AND version=?",
        (maintenance_id, int(version)))
    if row is None:
        raise ReopenNotFound(f"维修 {maintenance_id} 没有版本 v{version}")
    return row


def _current_version_no(store: NodeStore, maintenance_id: str) -> int | None:
    row = store.query_one(
        "SELECT version FROM maint_current WHERE maintenance_id=?", (maintenance_id,))
    return int(row["version"]) if row else None


def _inspection_row(store: NodeStore, inspection_id: str):
    return store.query_one(
        "SELECT * FROM inspections WHERE inspection_id=?", (inspection_id,))


def _is_voided(store: NodeStore, inspection_id: str) -> bool:
    return store.query_one(
        "SELECT 1 FROM inspection_voids WHERE inspection_id=?", (inspection_id,)) is not None


# ---------------------------------------------------------------------------
# 证据快照（以 state_version 显式截止，保证公告不可变）
# ---------------------------------------------------------------------------
def evidence_snapshot(store: NodeStore, route_id: str,
                      state_version: int | None = None) -> dict[str, Any]:
    """返回某路线在 state_version（含）之前的全部业务事实。

    只纳入 ``updated_seq <= state_version`` 的版本/作废/封回记录，
    因此公告签发时冻结的证据不会随之后的更正而改变。
    """
    if state_version is None:
        row = store.query_one(
            "SELECT COALESCE(MAX(updated_seq),0) v FROM "
            "(SELECT updated_seq FROM closures WHERE route_id=? "
            " UNION ALL SELECT updated_seq FROM maint_versions WHERE route_id=? "
            " UNION ALL SELECT updated_seq FROM inspections WHERE route_id=? "
            " UNION ALL SELECT v.updated_seq FROM inspection_voids v "
            " JOIN inspections i ON i.inspection_id=v.inspection_id "
            " WHERE i.route_id=? "
            " UNION ALL SELECT updated_seq FROM field_reports WHERE route_id=?)",
            (route_id, route_id, route_id, route_id, route_id))
        state_version = int(row["v"]) if row else 0
    sv = int(state_version)

    def before(seq: int | None) -> bool:
        return seq is None or int(seq) <= sv

    closures = []
    for r in store.query(
            "SELECT * FROM closures WHERE route_id=? ORDER BY start_m, closure_id",
            (route_id,)):
        if before(r["updated_seq"]):
            closures.append({
                "closure_id": r["closure_id"], "start": int(r["start_m"]),
                "end": int(r["end_m"]), "reason": r["reason"],
                "submitted_ts": r["submitted_ts"], "op_id": r["submit_op"],
            })

    maint_versions = []
    maint_current: dict[str, int] = {}
    for r in store.query(
            "SELECT * FROM maint_versions WHERE route_id=? ORDER BY maintenance_id, version",
            (route_id,)):
        if not before(r["updated_seq"]):
            continue
        item = {
            "maintenance_id": r["maintenance_id"], "version": int(r["version"]),
            "closure_id": r["closure_id"], "start": int(r["start_m"]),
            "end": int(r["end_m"]), "description": r["description"],
            "revoked": bool(r["revoked"]), "revoke_note": r["revoke_note"],
            "revoke_seq": r["revoke_seq"], "recorded_ts": r["recorded_ts"],
            "op_id": r["op_id"],
        }
        maint_versions.append(item)
        # “当前版本”只看版本号最大者，与是否撤销无关：撤销 v2 不会让 v1 复活。
        maint_current[r["maintenance_id"]] = max(
            maint_current.get(r["maintenance_id"], 0), int(r["version"]))
    latest_by_maint = dict(maint_current)

    inspections = []
    for r in store.query(
            "SELECT * FROM inspections WHERE route_id=? ORDER BY inspection_id",
            (route_id,)):
        if not before(r["updated_seq"]):
            continue
        void = store.query_one(
            "SELECT * FROM inspection_voids WHERE inspection_id=? AND updated_seq<=?",
            (r["inspection_id"], sv))
        refs = [dict(x) for x in store.query(
            "SELECT * FROM inspection_refs WHERE inspection_id=? "
            "ORDER BY maintenance_id, proof_start", (r["inspection_id"],))]
        inspections.append({
            "inspection_id": r["inspection_id"],
            "inspection_version": int(r["inspection_version"]),
            "route_id": r["route_id"], "report_id": r["report_id"],
            "sequence": int(r["updated_seq"]),
            "plan_id": r["plan_id"], "start": int(r["start_m"]),
            "end": int(r["end_m"]), "note": r["note"],
            "recorded_ts": r["recorded_ts"], "op_id": r["op_id"],
            "voided": void is not None,
            "void_note": void["note"] if void else None,
            "refs": [
                {"maintenance_id": x["maintenance_id"],
                 "maintenance_version": int(x["maintenance_version"]),
                 "closure_id": x["closure_id"],
                 "start": int(x["proof_start"]), "end": int(x["proof_end"])}
                for x in refs
            ],
        })

    reports = {}
    for r in store.query("SELECT * FROM field_reports WHERE route_id=?", (route_id,)):
        if before(r["updated_seq"]):
            reports[r["report_id"]] = {
                "report_id": r["report_id"], "route_id": r["route_id"],
                "plan_id": r["plan_id"], "plan_status": r["plan_status"],
                "event_ts": r["event_ts"], "summary": r["summary"],
                "received_ts": r["received_ts"], "op_id": r["op_id"],
            }

    return {
        "state_version": sv,
        "closures": closures,
        "maint_versions": maint_versions,
        "maint_current": maint_current,
        "latest_by_maint": latest_by_maint,
        "inspections": inspections,
        "reports": reports,
    }


# ---------------------------------------------------------------------------
# 条件判定：在给定快照上计算“每个位置具备复通条件”的区间
# ---------------------------------------------------------------------------
def closure_coverage(snapshot: dict[str, Any], closure_id: str,
                     satisfy: dict[tuple[str, int], bool]) -> list[Interval]:
    """某封闭单下有效证明覆盖的区间。

    一个证明引用在 ``复核区间 ∩ 版本区间 ∩ 封闭单区间`` 内有效。
    ``satisfy`` 由 :func:`qualifying_interval` 填充，供签发快照复用。
    """
    closure = next(c for c in snapshot["closures"] if c["closure_id"] == closure_id)
    cint = (closure["start"], closure["end"])
    versions = {(v["maintenance_id"], int(v["version"])): v
                for v in snapshot["maint_versions"]}
    covered: list[Interval] = []
    for ins in snapshot["inspections"]:
        if ins["voided"]:
            continue
        report = snapshot["reports"].get(ins["report_id"])
        if report is None or report.get("plan_status") not in ("DEPARTED", "REPORTED"):
            continue
        ins_range = (ins["start"], ins["end"])
        for ref in ins["refs"]:
            if ref["closure_id"] != closure_id:
                continue
            key = (ref["maintenance_id"], int(ref["maintenance_version"]))
            version = versions.get(key)
            if version is None or version["revoked"]:
                continue
            if snapshot["maint_current"].get(ref["maintenance_id"]) != int(
                    ref["maintenance_version"]):
                continue
            proof = intersect(intersect(ins_range, (version["start"], version["end"])), cint)
            if proof is None:
                continue
            satisfy[key] = True
            covered.append(proof)
    return union(covered)


def qualifying_interval(snapshot: dict[str, Any],
                        route_start: int, route_end: int) -> dict[str, Any]:
    """计算整条路线“每张封闭单都有有效证明”的区间。

    返回 ``qualified``（具备条件）、``closed``（被封闭单覆盖）、
    ``unqualified``（封闭但缺证）、``per_closure`` 明细。
    """
    closures = snapshot["closures"]
    if not closures:
        return {
            "qualified": [(route_start, route_end)],
            "closed": [], "unqualified": [], "per_closure": {},
        }
    closed = union([(c["start"], c["end"]) for c in closures])
    satisfy: dict[tuple[str, int], bool] = {}
    per_closure: dict[str, list[Interval]] = {}
    for c in closures:
        per_closure[c["closure_id"]] = closure_coverage(snapshot, c["closure_id"], satisfy)
    # 用整数切点把路线切成不重叠的候选段，再逐段判断。
    points = {route_start, route_end}
    for c in closures:
        points.add(c["start"])
        points.add(c["end"])
    for cov in per_closure.values():
        for s, e in cov:
            points.add(s)
            points.add(e)
    # 每张封闭单的证据边界都要参与切分，避免某张单调“缺证”的段掩盖另一张单的
    # “有证/缺证”变化。
    for cov in per_closure.values():
        for s, e in cov:
            for c in closures:
                lo, hi = intersect((c["start"], c["end"]), (s, e)) or (0, 0)
                if lo < hi:
                    points.add(lo)
                    points.add(hi)
    ordered = sorted(p for p in points if route_start <= p <= route_end)
    qualified: list[Interval] = []
    unqualified: list[Interval] = []
    for a, b in zip(ordered, ordered[1:]):
        if a >= b:
            continue
        if not covers(closed, a):
            qualified.append((a, b))
            continue
        ok = True
        for c in closures:
            cint = (c["start"], c["end"])
            if intersect(cint, (a, b)) is None:
                continue
            cov = per_closure[c["closure_id"]]
            # 本段可能同时被多张单覆盖；只判断本段落在本单范围内的部分。
            part = intersect((a, b), cint)
            if part is not None and total_length(subtract([part], cov)) > 0:
                ok = False
                break
        (qualified if ok else unqualified).append((a, b))
    return {
        "qualified": union(qualified),
        "closed": closed,
        "unqualified": union(unqualified),
        "per_closure": per_closure,
    }


def unmet_closures(snapshot: dict[str, Any], point: int) -> list[dict[str, Any]]:
    """某位置未满足的封闭单：覆盖它但没有有效证明的封闭单。"""
    per_closure = qualifying_interval(
        snapshot,
        min(c["start"] for c in snapshot["closures"]),
        max(c["end"] for c in snapshot["closures"]))["per_closure"]
    result = []
    for c in snapshot["closures"]:
        if not (c["start"] <= point < c["end"]):
            continue
        if not covers(per_closure.get(c["closure_id"], []), point):
            result.append({"closure_id": c["closure_id"],
                           "start": c["start"], "end": c["end"]})
    return result


# ---------------------------------------------------------------------------
# 复通服务：所有写操作都是一份“请求”，以 request_id 幂等
# ---------------------------------------------------------------------------
def _next_seq(store: NodeStore) -> int:
    cur = int(store.get_meta("reopen_seq", "0") or 0) + 1
    store.set_meta("reopen_seq", str(cur))
    return cur


def _canonical_payload(payload: Any) -> str:
    return crypto.canonical(payload)


class ReopenService:
    """中心复通入口（本地调用）。

    典型用法::

        svc = ReopenService(center.store)
        svc.register_route("REQ-R1", "RT-EAST-01", "东线·鹰嘴崖段", 0, 12000, "11:20")
        svc.submit_closure("REQ-C1", "CL-1", "RT-EAST-01", 2000, 5000, "落石", "11:21")
        ...
        status = svc.route_status("RT-EAST-01")
    """

    def __init__(self, store: NodeStore):
        self.store = store

    # -- 请求分发 -------------------------------------------------------
    def apply_request(self, request: dict[str, Any], *,
                      raise_on_reject: bool = False) -> dict[str, Any]:
        """执行一次复通请求。

        ``request_id`` 是该操作的幂等键：原样重送返回首次的业务结果（含拒绝
        结果），同一操作号改内容抛 :class:`OpIdConflict`。
        """
        request_id = request["request_id"]
        payload = request["payload"]
        kind = request["kind"]
        canonical = _canonical_payload({"kind": kind, "payload": payload})

        with self.store.lock:
            existing = self.store.query_one(
                "SELECT kind,payload,result FROM reopen_requests WHERE request_id=?",
                (request_id,))
            if existing is not None:
                if existing["kind"] != kind or existing["payload"] != canonical:
                    raise OpIdConflict(
                        f"操作号 {request_id} 已用于不同内容，拒绝改内容重送")
                result = json.loads(existing["result"])
                if raise_on_reject and result.get("status") == "REJECTED":
                    raise error_from_dict(result["error"])
                return result

            try:
                with self.store.transaction():
                    result, touched, new_notices = self._dispatch(kind, payload, request_id)
                    self._apply_breaks(touched, new_notices, request_id)
                    # 业务结果与请求记录、封回记录落在同一事务内
                    result = {"status": "APPLIED", "request_id": request_id,
                              "kind": kind, **result}
                    self.store.execute(
                        "INSERT INTO reopen_requests(request_id,kind,payload,result,"
                        "recorded_ts,op_id) VALUES(?,?,?,?,?,?)",
                        (request_id, kind, canonical, json.dumps(result, ensure_ascii=False),
                         payload.get("ts", ""), request_id))
            except ReopenError as exc:
                with self.store.transaction():
                    result = {"status": "REJECTED", "request_id": request_id,
                              "kind": kind, "error": error_to_dict(exc)}
                    self.store.execute(
                        "INSERT INTO reopen_requests(request_id,kind,payload,result,"
                        "recorded_ts,op_id) VALUES(?,?,?,?,?,?)",
                        (request_id, kind, canonical, json.dumps(result, ensure_ascii=False),
                         payload.get("ts", ""), request_id))
                if raise_on_reject:
                    raise
                return result
        if raise_on_reject and result.get("status") == "REJECTED":
            raise error_from_dict(result["error"])
        return result

    def _dispatch(self, kind: str, p: dict[str, Any], request_id: str
                  ) -> tuple[dict[str, Any], set[str], set[str]]:
        p = dict(p)
        p.setdefault("request_id", request_id)
        if kind == "ROUTE_REGISTER":
            return self._route_register(p)
        if kind == "CLOSURE_SUBMIT":
            return self._closure_submit(p)
        if kind == "MAINT_RECORD":
            return self._maint_record(p, corrected=False)
        if kind == "MAINT_CORRECT":
            return self._maint_record(p, corrected=True)
        if kind == "MAINT_REVOKE":
            return self._maint_revoke(p)
        if kind in ("REPORT_RECORD", "REPORT_MIRROR"):
            return self._report_record(p, require_route=(kind == "REPORT_RECORD"))
        if kind == "INSPECTION_RECORD":
            return self._inspection_record(p)
        if kind == "INSPECTION_VOID":
            return self._inspection_void(p)
        if kind == "NOTICE_ISSUE":
            return self._notice_issue(p)
        if kind == "BATCH":
            return self._batch(p, request_id)
        raise ReopenError(f"未知请求类型 {kind}")

    # -- 基础登记 -------------------------------------------------------
    def _route_register(self, p):
        rid = p["route_id"]
        if self.store.query_one("SELECT 1 FROM routes WHERE route_id=?", (rid,)):
            raise ReopenConflict(f"路线 {rid} 已登记")
        start, end = normalize_interval(p["start_m"], p["end_m"], label="路线范围")
        seq = _next_seq(self.store)
        self.store.execute(
            "INSERT INTO routes(route_id,name,route_start,route_end,created_op,updated_seq) "
            "VALUES(?,?,?,?,?,?)",
            (rid, p.get("name", rid), start, end, p.get("request_id"), seq))
        return ({"route_id": rid, "start_m": start, "end_m": end,
                 "name": p.get("name", rid)}, set(), set())

    def _closure_submit(self, p):
        cid = p["closure_id"]
        route = _route(self.store, p["route_id"])
        if self.store.query_one("SELECT 1 FROM closures WHERE closure_id=?", (cid,)):
            raise ReopenConflict(f"封闭单编号 {cid} 已存在（编号唯一）")
        start, end = normalize_interval(
            p["start_m"], p["end_m"], route_start=route["route_start"],
            route_end=route["route_end"], label=f"封闭单 {cid}")
        seq = _next_seq(self.store)
        self.store.execute(
            "INSERT INTO closures(closure_id,route_id,start_m,end_m,reason,submitted_ts,"
            "submit_op,updated_seq) VALUES(?,?,?,?,?,?,?,?)",
            (cid, p["route_id"], start, end, p.get("reason", ""),
             p.get("ts", ""), p.get("request_id"), seq))
        return ({"closure_id": cid, "route_id": p["route_id"],
                 "start_m": start, "end_m": end}, {p["route_id"]}, set())

    def _maint_record(self, p, *, corrected: bool):
        mid = p["maintenance_id"]
        closure = _closure(self.store, p["closure_id"])
        if corrected:
            if _current_version_no(self.store, mid) is None:
                raise ReopenNotFound(f"维修 {mid} 不存在，不能更正")
        else:
            if self.store.query_one(
                    "SELECT 1 FROM maint_versions WHERE maintenance_id=?", (mid,)):
                raise ReopenConflict(f"维修编号 {mid} 已存在；更正请使用更正入口")
        start, end = normalize_interval(p["start_m"], p["end_m"], label=f"维修 {mid}")
        # 维修范围必须落在所属封闭单的桩号区间内
        if intersect((start, end), (closure["start_m"], closure["end_m"])) != (start, end):
            raise ReopenRangeError(
                f"维修 {mid} 区间 [{start},{end}) 超出所属封闭单 "
                f"{closure['closure_id']} [{closure['start_m']},{closure['end_m']})")
        cur = _current_version_no(self.store, mid)
        version = (cur or 0) + 1
        seq = _next_seq(self.store)
        self.store.execute(
            "INSERT INTO maint_versions(maintenance_id,version,closure_id,route_id,"
            "start_m,end_m,description,revoked,revoke_note,revoke_seq,recorded_ts,op_id,"
            "updated_seq) VALUES(?,?,?,?,?,?,?,0,NULL,NULL,?,?,?)",
            (mid, version, closure["closure_id"], closure["route_id"], start, end,
             p.get("description", ""), p.get("ts", ""), p.get("request_id"), seq))
        self.store.execute(
            "INSERT INTO maint_current(maintenance_id,version,closure_id) VALUES(?,?,?) "
            "ON CONFLICT(maintenance_id) DO UPDATE SET version=excluded.version, "
            "closure_id=excluded.closure_id",
            (mid, version, closure["closure_id"]))
        return ({"maintenance_id": mid, "version": version,
                 "closure_id": closure["closure_id"], "start_m": start, "end_m": end,
                 "corrected": corrected}, {closure["route_id"]}, set())

    def _maint_revoke(self, p):
        mid = p["maintenance_id"]
        version = p.get("version", _current_version_no(self.store, mid))
        if version is None:
            raise ReopenNotFound(f"维修 {mid} 不存在")
        row = _version(self.store, mid, version)
        if row["revoked"]:
            raise ReopenStateError(f"维修 {mid} v{version} 已撤销")
        seq = _next_seq(self.store)
        self.store.execute(
            "UPDATE maint_versions SET revoked=1, revoke_note=?, revoke_seq=?, "
            "updated_seq=? WHERE maintenance_id=? AND version=?",
            (p.get("note", ""), seq, seq, mid, int(version)))
        return ({"maintenance_id": mid, "version": int(version), "revoked": True},
                {row["route_id"]}, set())

    def _report_record(self, p, *, require_route: bool = True):
        report_id = p["report_id"]
        if self.store.query_one("SELECT 1 FROM field_reports WHERE report_id=?", (report_id,)):
            raise ReopenConflict(f"现场回报编号 {report_id} 已存在")
        plan_id = p.get("plan_id")
        plan_status = None
        if plan_id:
            plan = self.store.query_one(
                "SELECT plan_id,route_id,status FROM plans WHERE plan_id=?", (plan_id,))
            if plan is None:
                raise ReopenNotFound(f"中心未收到计划 {plan_id}（现场回报必须引用已收到的出发计划）")
            if plan["status"] not in ("DEPARTED", "REPORTED"):
                raise ReopenStateError(
                    f"计划 {plan_id} 状态 {plan['status']}，尚未出发，不能作为复核回报")
            if plan["route_id"] != p["route_id"]:
                raise ReopenStateError(
                    f"计划 {plan_id} 属于路线 {plan['route_id']}，与回报路线 {p['route_id']} 不一致")
            plan_status = plan["status"]
        if require_route:
            _route(self.store, p["route_id"])
        seq = _next_seq(self.store)
        self.store.execute(
            "INSERT INTO field_reports(report_id,route_id,plan_id,plan_status,event_ts,"
            "summary,received_ts,op_id,updated_seq) VALUES(?,?,?,?,?,?,?,?,?)",
            (report_id, p["route_id"], plan_id, plan_status, p.get("event_ts", ""),
             p.get("summary", ""), p.get("ts", ""), p.get("request_id"), seq))
        return ({"report_id": report_id, "route_id": p["route_id"],
                 "plan_id": plan_id}, {p["route_id"]}, set())

    # -- 复核 -----------------------------------------------------------
    def _inspection_record(self, p):
        iid = p["inspection_id"]
        if _inspection_row(self.store, iid) is not None:
            raise ReopenConflict(f"复核编号 {iid} 已存在")
        report = self.store.query_one(
            "SELECT * FROM field_reports WHERE report_id=?", (p["report_id"],))
        if report is None:
            raise ReopenNotFound(
                f"中心尚未收到现场回报 {p['report_id']}（迟到的回报也不能提前引用）")
        if report["route_id"] != p["route_id"]:
            raise ReopenStateError(
                f"现场回报 {p['report_id']} 属于路线 {report['route_id']}，"
                f"与复核路线 {p['route_id']} 不一致")
        if report["plan_status"] not in ("DEPARTED", "REPORTED"):
            raise ReopenStateError(
                f"现场回报 {p['report_id']} 对应的计划未出发或不存在，不能作为复核依据")
        route = _route(self.store, p["route_id"])
        start, end = normalize_interval(
            p["start_m"], p["end_m"], route_start=route["route_start"],
            route_end=route["route_end"], label=f"复核 {iid}")
        refs = p.get("refs") or []
        if not refs:
            raise ReopenStateError(f"复核 {iid} 没有引用任何维修版本")
        prepared = []
        seen = set()
        for ref in refs:
            mid = ref["maintenance_id"]
            ver = int(ref["maintenance_version"])
            row = _version(self.store, mid, ver)
            if row["revoked"]:
                raise ReopenStateError(f"维修 {mid} v{ver} 已撤销，不能引用")
            if row["route_id"] != p["route_id"]:
                raise ReopenStateError(
                    f"维修 {mid} 属于路线 {row['route_id']}，与复核路线不一致")
            # 交集：复核区间 ∩ 版本区间 ∩ 封闭单区间
            closure = _closure(self.store, row["closure_id"])
            proof = intersect((start, end), (row["start_m"], row["end_m"]))
            proof = intersect(proof, (closure["start_m"], closure["end_m"])) if proof else None
            if proof is None:
                raise ReopenRangeError(
                    f"复核 {iid} 与维修 {mid} v{ver} 无交集，无法在交集内提供证明")
            key = (mid, ver)
            if key in seen:
                raise ReopenStateError(f"复核 {iid} 重复引用维修 {mid} v{ver}")
            seen.add(key)
            prepared.append({
                "maintenance_id": mid, "maintenance_version": ver,
                "closure_id": row["closure_id"],
                "proof_start": proof[0], "proof_end": proof[1],
            })
        seq = _next_seq(self.store)
        self.store.execute(
            "INSERT INTO inspections(inspection_id,inspection_version,route_id,report_id,"
            "plan_id,start_m,end_m,note,recorded_ts,op_id,updated_seq) "
            "VALUES(?,1,?,?,?,?,?,?,?,?,?)",
            (iid, p["route_id"], p["report_id"], report["plan_id"], start, end,
             p.get("note", ""), p.get("ts", ""), p.get("request_id"), seq))
        for item in prepared:
            self.store.execute(
                "INSERT INTO inspection_refs(inspection_id,inspection_version,"
                "maintenance_id,maintenance_version,closure_id,proof_start,proof_end) "
                "VALUES(?,1,?,?,?,?,?)",
                (iid, item["maintenance_id"], item["maintenance_version"],
                 item["closure_id"], item["proof_start"], item["proof_end"]))
        return ({"inspection_id": iid, "route_id": p["route_id"],
                 "report_id": p["report_id"],
                 "proofs": prepared}, {p["route_id"]}, set())

    def _inspection_void(self, p):
        iid = p["inspection_id"]
        row = _inspection_row(self.store, iid)
        if row is None:
            raise ReopenNotFound(f"未知复核 {iid}")
        if _is_voided(self.store, iid):
            raise ReopenStateError(f"复核 {iid} 已作废")
        seq = _next_seq(self.store)
        self.store.execute(
            "INSERT INTO inspection_voids(inspection_id,void_version,note,recorded_ts,"
            "op_id,updated_seq) VALUES(?,?,?,?,?,?)",
            (iid, int(row["inspection_version"]), p.get("note", ""),
             p.get("ts", ""), p.get("request_id"), seq))
        return ({"inspection_id": iid, "voided": True}, {row["route_id"]}, set())

    # -- 签发 -----------------------------------------------------------
    def _notice_evidence(self, p, route) -> tuple[dict[str, Any], dict[str, Any], Interval]:
        """在当前（本批次生效后）状态上评估证据，返回快照与冻结证据。"""
        start, end = normalize_interval(
            p["start_m"], p["end_m"], route_start=route["route_start"],
            route_end=route["route_end"], label=f"公告 {p['notice_id']}")
        snapshot = evidence_snapshot(self.store, p["route_id"])
        qual = qualifying_interval(snapshot, route["route_start"], route["route_end"])
        target = (start, end)
        closed = [tuple(x) for x in qual["closed"]]
        qualified = [tuple(x) for x in qual["qualified"]]
        blocked_int = subtract([target], qualified)
        # 本次公告本身不能替未来封闭单背书：若目标区间已被某张封闭单覆盖、
        # 而该封闭单没有任何证据，这些区间也必须在受阻明细里被点名（即便
        # 它们已被旧公告开放）。
        future_covered = bool(blocked_int) and any(
            intersect((c["start"], c["end"]), target) is not None
            and total_length(subtract(
                [intersect((c["start"], c["end"]), target)], qualified)) > 0
            for c in snapshot["closures"])
        if blocked_int:
            blocked = []
            unmet: dict[str, dict[str, Any]] = {}
            for a, b in blocked_int:
                missing = unmet_closures_for_range(snapshot, a, b)
                blocked.append({"start": a, "end": b, "unmet": missing})
                for m in missing:
                    unmet[m["closure_id"]] = m
            future = []
            for a, b in blocked_int:
                if covers(closed, a) and not covers(qualified, a):
                    continue
                future.append({"start": a, "end": b})
            raise NoticeBlocked(
                f"公告 {p['notice_id']} 区间 [{start},{end}) 内仍有位置不具备复通条件，整份拒绝",
                blocked, list(unmet.values()), future_covered=bool(future))
        evidence = _freeze_evidence(snapshot, target)
        return snapshot, evidence, (start, end)

    def _notice_issue(self, p):
        route = _route(self.store, p["route_id"])
        nid = p["notice_id"]
        if self.store.query_one(
                "SELECT 1 FROM reopen_notices WHERE notice_id=?", (nid,)):
            raise ReopenConflict(f"公告编号 {nid} 已存在")
        snapshot, evidence, (start, end) = self._notice_evidence(p, route)
        issued_ts = p.get("ts", "")
        self.store.execute(
            "INSERT INTO reopen_notices(notice_id,route_id,start_m,end_m,issued_ts,op_id,"
            "updated_seq,evidence) VALUES(?,?,?,?,?,?,?,?)",
            (nid, p["route_id"], start, end, issued_ts, p.get("request_id"),
             snapshot["state_version"], json.dumps(evidence, ensure_ascii=False)))
        return ({"notice_id": nid, "route_id": p["route_id"],
                 "start_m": start, "end_m": end,
                 "issued_ts": issued_ts,
                 "state_version": snapshot["state_version"],
                 "evidence": evidence}, {p["route_id"]}, {nid})

    # -- 批次 -----------------------------------------------------------
    def _batch(self, p, request_id: str):
        """批次内变更先整体应用；全部成功才生效，否则整批回滚。

        批次内各子操作按顺序执行，允许复核引用本批新建的维修版本。
        封回判定在整批生效后统一进行（见 :meth:`_apply_breaks`）。
        """
        actions = p.get("actions") or []
        if not actions:
            raise ReopenError("批次请求没有任何变更")
        touched: set[str] = set()
        notices: set[str] = set()
        results: list[dict[str, Any]] = []
        indexed = list(enumerate(actions))
        # 两阶段：先应用全部维修/复核变更，再按**生效后的最终状态**评估批次内
        # 的签发请求。这样批次内暂时缺证不会导致误拒或误封。
        ordered = ([(i, a) for i, a in indexed if a["kind"] != "NOTICE_ISSUE"]
                   + [(i, a) for i, a in indexed if a["kind"] == "NOTICE_ISSUE"])
        for i, action in ordered:
            kind = action["kind"]
            payload = dict(action["payload"])
            result, t, n = self._dispatch_batch_action(kind, payload, request_id, i)
            touched |= t
            notices |= n
            results.append({"kind": kind, **result})
        return ({"actions": results, "route_ids": sorted(touched),
                 "notices": sorted(notices)}, touched, notices)

    def _dispatch_batch_action(self, kind: str, p: dict[str, Any], request_id: str, idx: int):
        # 批次子操作不单独写 reopen_requests；其操作号派生自批次操作号
        sub_id = f"{request_id}#{idx}"
        p = dict(p)
        p.setdefault("request_id", sub_id)
        if kind == "ROUTE_REGISTER":
            return self._route_register(p)
        if kind == "CLOSURE_SUBMIT":
            return self._closure_submit(p)
        if kind == "MAINT_RECORD":
            return self._maint_record(p, corrected=False)
        if kind == "MAINT_CORRECT":
            return self._maint_record(p, corrected=True)
        if kind == "MAINT_REVOKE":
            return self._maint_revoke(p)
        if kind in ("REPORT_RECORD", "REPORT_MIRROR"):
            return self._report_record(p, require_route=(kind == "REPORT_RECORD"))
        if kind == "INSPECTION_RECORD":
            return self._inspection_record(p)
        if kind == "INSPECTION_VOID":
            return self._inspection_void(p)
        if kind == "NOTICE_ISSUE":
            return self._notice_issue(p)
        raise ReopenError(f"批次内不支持的操作类型 {kind}")

    # -- 封回：证据/封闭变更后，已开放位置若不再具备条件立即封闭 -----------
    def _apply_breaks(self, touched_routes: set[str], new_notices: set[str],
                      request_id: str) -> None:
        if not touched_routes:
            return
        for route_id in sorted(touched_routes):
            route = self.store.query_one(
                "SELECT * FROM routes WHERE route_id=?", (route_id,))
            if route is None:
                # 路线桩号范围尚未登记：不会有已签发公告需要封回
                continue
            snap = evidence_snapshot(self.store, route_id)
            qual = qualifying_interval(snap, route["route_start"], route["route_end"])
            qualified = [tuple(x) for x in qual["qualified"]]
            for notice in self.store.query(
                    "SELECT * FROM reopen_notices WHERE route_id=? ORDER BY notice_id",
                    (route_id,)):
                open_int = (int(notice["start_m"]), int(notice["end_m"]))
                lost = subtract([open_int], qualified)
                if not lost:
                    continue
                already = _breaks_for(self.store, notice["notice_id"])
                lost = subtract(lost, already)
                for a, b in lost:
                    self.store.execute(
                        "INSERT INTO notice_breaks(notice_id,route_id,start_m,end_m,"
                        "cause_request,cause_op,updated_seq) VALUES(?,?,?,?,?,?,?)",
                        (notice["notice_id"], route_id, a, b, request_id,
                         notice["op_id"], _next_seq(self.store)))


# ---------------------------------------------------------------------------
# 供签发与查询共用的冻结证据 / 受阻明细
# ---------------------------------------------------------------------------
def _freeze_evidence(snapshot: dict[str, Any], target: Interval) -> dict[str, Any]:
    """冻结公告区间内实际参与覆盖的证明（按封闭单分组）。

    只保留与目标区间有交集、且确实提供了证明的维修版本、复核、回报。
    """
    closures = [c for c in snapshot["closures"]
                if intersect((c["start"], c["end"]), target)]
    versions = {(v["maintenance_id"], int(v["version"])): v
                for v in snapshot["maint_versions"]}
    evidence_closures = []
    used_reports: dict[str, dict[str, Any]] = {}
    used_inspections: dict[str, dict[str, Any]] = {}
    used_versions: dict[str, dict[str, Any]] = {}
    for c in closures:
        cin = (c["start"], c["end"])
        if intersect(cin, target) is None:
            continue
        proofs = []
        for ins in snapshot["inspections"]:
            if ins["voided"]:
                continue
            report = snapshot["reports"].get(ins["report_id"])
            if report is None or report.get("plan_status") not in ("DEPARTED", "REPORTED"):
                continue
            for ref in ins["refs"]:
                if ref["closure_id"] != c["closure_id"]:
                    continue
                key = (ref["maintenance_id"], int(ref["maintenance_version"]))
                version = versions.get(key)
                if version is None or version["revoked"]:
                    continue
                if snapshot["maint_current"].get(ref["maintenance_id"]) != key[1]:
                    continue
                proof = intersect(
                    intersect(intersect((ins["start"], ins["end"]),
                                        (version["start"], version["end"])), cin),
                    target)
                if proof is None:
                    continue
                proofs.append({
                    "maintenance_id": key[0], "maintenance_version": key[1],
                    "maintenance_start": version["start"],
                    "maintenance_end": version["end"],
                    "inspection_id": ins["inspection_id"],
                    "inspection_version": ins["inspection_version"],
                    "report_id": ins["report_id"],
                    "plan_id": ins["plan_id"],
                    "report_event_ts": report.get("event_ts"),
                    "report_received_ts": report.get("received_ts"),
                    "proof_start": proof[0], "proof_end": proof[1],
                })
                used_reports[ins["report_id"]] = {
                    "report_id": ins["report_id"], "plan_id": ins["plan_id"],
                    "event_ts": report.get("event_ts"),
                    "received_ts": report.get("received_ts"),
                    "summary": report.get("summary"),
                }
                used_inspections[ins["inspection_id"]] = {
                    "inspection_id": ins["inspection_id"],
                    "route_id": ins["route_id"],
                    "report_id": ins["report_id"],
                    "start": ins["start"], "end": ins["end"],
                    "proof_start": proof[0], "proof_end": proof[1],
                    "maintenance_id": key[0], "maintenance_version": key[1],
                }
                used_versions[f"{key[0]}#v{key[1]}"] = {
                    "maintenance_id": key[0], "version": key[1],
                    "closure_id": c["closure_id"],
                    "start": version["start"], "end": version["end"],
                    "description": version["description"],
                }
        evidence_closures.append({
            "closure_id": c["closure_id"], "start": c["start"], "end": c["end"],
            "reason": c["reason"], "proofs": proofs,
        })
    return {
        "state_version": snapshot["state_version"],
        "target": [target[0], target[1]],
        "closures": evidence_closures,
        "maintenance_versions": [used_versions[k] for k in sorted(used_versions)],
        "inspections": [used_inspections[k] for k in sorted(used_inspections)],
        "field_reports": [used_reports[k] for k in sorted(used_reports)],
    }


def _breaks_for(store: NodeStore, notice_id: str) -> list[Interval]:
    return [(int(r["start_m"]), int(r["end_m"])) for r in store.query(
        "SELECT start_m,end_m FROM notice_breaks WHERE notice_id=?", (notice_id,))]


def unmet_closures_for_range(snapshot: dict[str, Any], a: int, b: int
                             ) -> list[dict[str, Any]]:
    """[a,b) 内每张覆盖它却缺证的封闭单（去重）。"""
    if not snapshot["closures"]:
        return []
    lo = min(c["start"] for c in snapshot["closures"])
    hi = max(c["end"] for c in snapshot["closures"])
    per = qualifying_interval(snapshot, lo, hi)["per_closure"]
    out: dict[str, dict[str, Any]] = {}
    for c in snapshot["closures"]:
        part = intersect((c["start"], c["end"]), (a, b))
        if part is None:
            continue
        if total_length(subtract([part], per.get(c["closure_id"], []))) == 0:
            continue
        out[c["closure_id"]] = {"closure_id": c["closure_id"],
                                "start": c["start"], "end": c["end"]}
    return list(out.values())


# ---------------------------------------------------------------------------
# 查询：沿路线返回连续通行状态；按公告号读取不可变快照
# ---------------------------------------------------------------------------
STATUS_OPEN = "OPEN"                 # 已开放（有已签发公告且未被封回）
STATUS_MISSING = "MISSING_EVIDENCE"  # 缺证
STATUS_PENDING = "PENDING_ISSUE"     # 证据齐备但尚未签发/需重新签发
STATUS_UNCLOSED = "UNCLOSED"         # 原本未封闭，可通行


def _notice_open_map(store: NodeStore, route_id: str
                     ) -> tuple[list[Interval], list[Interval]]:
    """返回（已开放区间，曾开放但已封回区间）。"""
    opened: list[Interval] = []
    for n in store.query("SELECT * FROM reopen_notices WHERE route_id=?", (route_id,)):
        base = [(int(n["start_m"]), int(n["end_m"]))]
        opened.extend(subtract(base, _breaks_for(store, n["notice_id"])))
    reopened = union(opened)
    return reopened, []


def route_status(store: NodeStore, route_id: str) -> dict[str, Any]:
    # 快照读：与并发签发/证据变更互斥，避免读到“半份公告”或跨版本拼接。
    with store.transaction():
        return _route_status_locked(store, route_id)


def _route_status_locked(store: NodeStore, route_id: str) -> dict[str, Any]:
    route = _route(store, route_id)
    snapshot = evidence_snapshot(store, route_id)
    qual = qualifying_interval(snapshot, route["route_start"], route["route_end"])
    qualified = [tuple(x) for x in qual["qualified"]]
    reopened, _ = _notice_open_map(store, route_id)
    unclosed = subtract([(route["route_start"], route["route_end"])], qual["closed"])

    # 分段：以所有端点切分，得到连续且状态一致的区间
    points = {route["route_start"], route["route_end"]}
    for group in (qualified, reopened, unclosed, qual["unqualified"], qual["closed"]):
        for s, e in group:
            points.add(s)
            points.add(e)
    for c in snapshot["closures"]:
        points.add(c["start"])
        points.add(c["end"])
    ordered = sorted(points)
    segments: list[dict[str, Any]] = []
    for a, b in zip(ordered, ordered[1:]):
        if a >= b:
            continue
        is_open = covers(reopened, a)
        is_closed = covers(qual["closed"], a)
        if is_open:
            segments.append({"start_m": a, "end_m": b, "state": "OPEN",
                             "label": "已开放"})
        elif not is_closed:
            segments.append({"start_m": a, "end_m": b, "state": "UNCLOSED",
                             "label": "未封闭可通行"})
        elif covers(qualified, a):
            segments.append({"start_m": a, "end_m": b, "state": "PENDING_ISSUE",
                             "label": "证据齐备待签发"})
        else:
            unmet = unmet_closures_for_range(snapshot, a, b)
            segments.append({"start_m": a, "end_m": b, "state": "MISSING_EVIDENCE",
                             "label": "缺证", "unmet_closures": unmet})
    merged = _merge_segments(segments)
    return {
        "route_id": route_id,
        "route_start": int(route["route_start"]),
        "route_end": int(route["route_end"]),
        "state_version": snapshot["state_version"],
        "segments": merged,
        "closures": snapshot["closures"],
        "summary": {
            "OPEN": total_length(reopened),
            "UNCLOSED": total_length(unclosed),
            "PENDING_ISSUE": total_length(
                subtract(subtract(qualified, reopened), unclosed)),
            "MISSING_EVIDENCE": total_length(qual["unqualified"]),
        },
    }


def _merge_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for seg in segments:
        if out and out[-1]["end_m"] == seg["start_m"] and _same_seg(out[-1], seg):
            out[-1]["end_m"] = seg["end_m"]
            continue
        out.append(dict(seg))
    return out


def _same_seg(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["state"] != b["state"]:
        return False
    if a["state"] == "MISSING_EVIDENCE":
        return a.get("unmet_closures") == b.get("unmet_closures")
    return True


def get_notice(store: NodeStore, notice_id: str) -> dict[str, Any]:
    with store.transaction():
        return _get_notice_locked(store, notice_id)


def _get_notice_locked(store: NodeStore, notice_id: str) -> dict[str, Any]:
    row = store.query_one("SELECT * FROM reopen_notices WHERE notice_id=?", (notice_id,))
    if row is None:
        raise ReopenNotFound(f"未知公告 {notice_id}")
    breaks = [{"start_m": int(r["start_m"]), "end_m": int(r["end_m"])}
              for r in store.query(
                  "SELECT start_m,end_m FROM notice_breaks WHERE notice_id=? "
                  "ORDER BY start_m", (notice_id,))]
    evidence = json.loads(row["evidence"])
    # 按签发时的证据计算“当时的开放范围”（不随后续更正改变）
    effective = subtract([(int(row["start_m"]), int(row["end_m"]))],
                         [(b["start_m"], b["end_m"]) for b in breaks])
    return {
        "notice_id": row["notice_id"],
        "route_id": row["route_id"],
        "start_m": int(row["start_m"]),
        "end_m": int(row["end_m"]),
        # 签发时的开放范围（不可变）：公告生效的那一刻区间内所有位置都可通行
        "issued_open_range": [[int(row["start_m"]), int(row["end_m"])]],
        "issued_ts": row["issued_ts"],
        "op_id": row["op_id"],
        "evidence_state_version": int(row["updated_seq"]),
        "evidence": evidence,
        # 之后因证据/封闭变更被封回的区间（只增不减；补证不自动恢复）
        "broken": breaks,
        # 当前仍然开放的区间 = 签发范围减去已封回
        "currently_open": _json(effective),
    }


# ---------------------------------------------------------------------------
# 从中心 journal 重放复通业务事实（SQLite 只是物化视图）
# ---------------------------------------------------------------------------
def replay_journaled(store: NodeStore, op) -> None:
    """把一条 ``REOPEN_<kind>`` 操作重放到 store（用于仅靠 journal 重建）。

    重放结果必须与当时记录的业务结果一致，否则说明重建不可复现。
    """
    payload = op.payload
    request = {
        "request_id": payload["request_id"],
        "kind": payload["kind"],
        "payload": payload["request"],
    }
    service = ReopenService(store)
    result = service.apply_request(request)
    expected = payload.get("result") or {}
    actual = {k: v for k, v in result.items()
              if k not in ("status", "request_id", "kind", "op_id")}
    if result.get("status") != "APPLIED" or actual != expected:
        raise ScenarioError(
            f"复通操作 {op.op_id} 重放结果不一致：{actual} != {expected}")
    store.execute("UPDATE reopen_requests SET op_id=? WHERE request_id=?",
                  (op.op_id, payload["request_id"]))


# ---------------------------------------------------------------------------
# 现场回报镜像：中心同步批次里的 FIELD_REPORT_CREATED 登记为复通回报事实
# ---------------------------------------------------------------------------
def mirror_field_reports(store: NodeStore, raw_ops: Iterable[dict[str, Any]]) -> None:
    """把中心已收到的现场回报登记为复通领域的 ``field_reports``。

    只做事实登记，不改变工时记账；站点离线流程与 syncable 操作集不变。
    重复同步按 ``report_id`` 幂等。路线未登记时跳过，待值班员登记路线后
    再由显式 REPORT_RECORD 补登。
    """
    service = ReopenService(store)
    for raw in raw_ops:
        if raw.get("type") != "FIELD_REPORT_CREATED":
            continue
        p = raw.get("payload", {})
        report_id = p.get("report_id")
        plan_id = p.get("plan_id")
        if not report_id or not plan_id:
            continue
        if store.query_one(
                "SELECT 1 FROM field_reports WHERE report_id=?", (report_id,)):
            continue
        plan = store.query_one(
            "SELECT plan_id,route_id,status FROM plans WHERE plan_id=?", (plan_id,))
        if plan is None:
            continue
        service.apply_request({
            "request_id": f"MIRROR-REPORT-{report_id}",
            "kind": "REPORT_MIRROR",
            "payload": {"report_id": report_id, "route_id": plan["route_id"],
                        "plan_id": plan_id, "event_ts": p.get("event_ts", ""),
                        "summary": p.get("summary", ""), "ts": raw.get("ts", "")},
        })
