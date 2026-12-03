"""山区巡护 · 电池/纸质记录接力运输与交接凭据服务。

本模块在既有巡护中心 SQLite 台账上增加一套独立但同库的运输领域：

* 登记已排班次（起讫交接站、整数分钟、车位、已登记路线与半开桩号区间）；
* 登记待送物件（唯一编号、起讫站、可交运分钟、最晚送达分钟、优先级）；
* 按 ``优先级降序、编号升序`` 做确定性接力排程，允许重新调整已纳入物件
  尚未签发凭据的预留；
* 中心向交出站签发“本件 + 当前下一班次”的交接凭据；
* 站点凭已收凭据离线登记 ``ARRIVED`` / ``UNSHIPPED`` 最终回执；
* 中心幂等接收回执，按班次到达分钟推进交接、保留或释放车位；
* 道路不可通行、预留超时、重启和重复投递均有一致状态。

时间全部是整数分钟；``TransportService`` 持有只向前推进的模拟时钟。
"""
from __future__ import annotations

import json
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import crypto
from .network import Message
from .reopen import route_status
from .store import NodeStore

CENTER = "CENTER"

# 腿状态
LEG_RESERVED = "RESERVED"            # 已排程但尚未签发凭据，占预留车位
LEG_CREDENTIALED = "CREDENTIALED"    # 凭据已签发，等待最终回执，占车位
LEG_ARRIVED = "ARRIVED"               # 中心已收到抵达回执，车位永久计入
LEG_UNSHIPPED = "UNSHIPPED"          # 未装运回执已入账，释放车位
LEG_INVALIDATED = "INVALIDATED"      # 封路/超时/无可行方案，预留失效
LEG_SUPERSEDED = "SUPERSEDED"         # 被一次新排程替换，释放预留

ACTIVE_LEG_STATUSES = (
    LEG_RESERVED, LEG_CREDENTIALED, LEG_ARRIVED,
)
OCCUPYING_LEG_STATUSES = (
    LEG_RESERVED, LEG_CREDENTIALED, LEG_ARRIVED,
)

CRED_ISSUED = "ISSUED"
CRED_ARRIVED = "ARRIVED"
CRED_UNSHIPPED = "UNSHIPPED"

RECEIPT_ARRIVED = "ARRIVED"
RECEIPT_UNSHIPPED = "UNSHIPPED"

OBJECT_PENDING = "PENDING"
OBJECT_SCHEDULED = "SCHEDULED"
OBJECT_AWAITING = "AWAITING_RECEIPT"
OBJECT_DELIVERED = "DELIVERED"

PASSABLE_ROAD_STATES = {"OPEN", "UNCLOSED"}

CREDENTIAL_SIGNED_KEYS = (
    "credential_id", "object_id", "plan_id", "leg_id", "shift_id",
    "from_station", "to_station", "depart_min", "arrive_min", "ready_min",
    "route_id", "start_m", "end_m", "issued_min", "request_id",
)


def credential_signing_body(credential: dict[str, Any]) -> dict[str, Any]:
    return {k: credential[k] for k in CREDENTIAL_SIGNED_KEYS if k in credential}


def verify_credential_signature(center_key: bytes | None,
                                credential: dict[str, Any]) -> bool:
    if center_key is None:
        return True
    return crypto.verify(
        center_key, crypto.canonical(credential_signing_body(credential)),
        str(credential.get("sig", "")))

TRANSPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS tr_routes (
    route_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    route_start INTEGER NOT NULL,
    route_end INTEGER NOT NULL,
    created_min INTEGER NOT NULL DEFAULT 0,
    request_id TEXT
);

CREATE TABLE IF NOT EXISTS tr_road_blocks (
    block_id TEXT PRIMARY KEY,
    route_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_min INTEGER NOT NULL,
    request_id TEXT,
    cleared_min INTEGER,
    clear_request_id TEXT
);

CREATE TABLE IF NOT EXISTS tr_shifts (
    shift_id TEXT PRIMARY KEY,
    origin_station TEXT NOT NULL,
    destination_station TEXT NOT NULL,
    depart_min INTEGER NOT NULL,
    arrive_min INTEGER NOT NULL,
    capacity INTEGER NOT NULL,
    route_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    registered_min INTEGER NOT NULL DEFAULT 0,
    request_id TEXT
);

CREATE TABLE IF NOT EXISTS tr_objects (
    object_id TEXT PRIMARY KEY,
    object_type TEXT NOT NULL DEFAULT 'OBJECT',
    name TEXT NOT NULL DEFAULT '',
    origin_station TEXT NOT NULL,
    destination_station TEXT NOT NULL,
    available_min INTEGER NOT NULL,
    deadline_min INTEGER NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT OBJECT_PENDING,
    current_station TEXT NOT NULL,
    current_ready_min INTEGER NOT NULL,
    created_min INTEGER NOT NULL DEFAULT 0,
    request_id TEXT
);

CREATE TABLE IF NOT EXISTS tr_plans (
    object_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_min INTEGER NOT NULL,
    request_id TEXT,
    summary TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS tr_legs (
    leg_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    object_id TEXT NOT NULL,
    leg_no INTEGER NOT NULL,
    shift_id TEXT NOT NULL,
    from_station TEXT NOT NULL,
    to_station TEXT NOT NULL,
    depart_min INTEGER NOT NULL,
    arrive_min INTEGER NOT NULL,
    ready_min INTEGER NOT NULL,
    route_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    status TEXT NOT NULL,
    credential_id TEXT,
    updated_min INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_tr_legs_object ON tr_legs(object_id, leg_no);
CREATE INDEX IF NOT EXISTS idx_tr_legs_shift_status ON tr_legs(shift_id, status);
CREATE INDEX IF NOT EXISTS idx_tr_legs_credential ON tr_legs(credential_id);

CREATE TABLE IF NOT EXISTS tr_credentials (
    credential_id TEXT PRIMARY KEY,
    object_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    leg_id TEXT NOT NULL,
    shift_id TEXT NOT NULL,
    from_station TEXT NOT NULL,
    to_station TEXT NOT NULL,
    depart_min INTEGER NOT NULL,
    arrive_min INTEGER NOT NULL,
    ready_min INTEGER NOT NULL,
    route_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    issued_min INTEGER NOT NULL,
    request_id TEXT,
    status TEXT NOT NULL DEFAULT CRED_ISSUED,
    sig TEXT NOT NULL DEFAULT '',
    receipt_id TEXT,
    receipt_kind TEXT,
    receipt_recorded_min INTEGER,
    received_min INTEGER
);

CREATE INDEX IF NOT EXISTS idx_tr_cred_object_status
    ON tr_credentials(object_id, status);

CREATE TABLE IF NOT EXISTS tr_receipts (
    receipt_id TEXT PRIMARY KEY,
    credential_id TEXT NOT NULL,
    object_id TEXT NOT NULL,
    station_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    recorded_min INTEGER NOT NULL,
    payload TEXT NOT NULL,
    received_min INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tr_requests (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_canonical TEXT NOT NULL,
    result TEXT NOT NULL,
    created_min INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tr_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at_min INTEGER NOT NULL,
    kind TEXT NOT NULL,
    object_id TEXT,
    shift_id TEXT,
    credential_id TEXT,
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_tr_events_time ON tr_events(at_min, id);
"""

STATION_TRANSPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS ts_credentials (
    credential_id TEXT PRIMARY KEY,
    object_id TEXT NOT NULL,
    shift_id TEXT NOT NULL,
    from_station TEXT NOT NULL,
    to_station TEXT NOT NULL,
    depart_min INTEGER NOT NULL,
    arrive_min INTEGER NOT NULL,
    payload TEXT NOT NULL,
    sig TEXT NOT NULL DEFAULT '',
    received_min INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ts_receipts (
    receipt_id TEXT PRIMARY KEY,
    credential_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    recorded_min INTEGER NOT NULL,
    station_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_min INTEGER NOT NULL
);
"""


class TransportError(RuntimeError):
    """运输领域可预期错误。"""


class TransportValidation(TransportError):
    """登记数据或时间条件非法。"""


class TransportNotFound(TransportError):
    """引用的运输实体不存在。"""


class TransportConflict(TransportError):
    """唯一编号、状态或幂等内容冲突。"""


class TransportOpConflict(TransportConflict):
    """同一 request_id 被用于不同内容。"""


class CredentialStateError(TransportError):
    """凭据当前状态不允许该操作。"""


class RoadUnavailable(TransportError):
    """班次所走区间当前不全段可通行。"""


def fmt_minute(value: int) -> str:
    value = int(value)
    return f"{value // 60:02d}:{value % 60:02d}"


def parse_minute(value: Any) -> int:
    if isinstance(value, bool):
        raise TransportValidation("分钟必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and ":" in value:
        try:
            h, m = value.split(":", 1)
            return int(h) * 60 + int(m)
        except ValueError as exc:
            raise TransportValidation(f"无法解析分钟 {value!r}") from exc
    return int(value)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _interval_covered(segments: list[dict[str, Any]], start: int, end: int,
                      allowed: set[str]) -> bool:
    """判断半开区间 [start,end) 是否被状态属于 allowed 的分段完整覆盖。"""
    if start >= end:
        return False
    cur = start
    for seg in sorted(segments, key=lambda x: (int(x["start_m"]), int(x["end_m"]))):
        s, e = int(seg["start_m"]), int(seg["end_m"])
        if e <= cur or s >= end:
            continue
        if s > cur or seg.get("state") not in allowed:
            return False
        cur = min(end, e)
        if cur >= end:
            return True
    return cur >= end


def _row_to_dict(row: Any) -> dict[str, Any]:
    return dict(row) if row is not None else {}


@dataclass
class TransportResult:
    board: dict[str, Any]


class TransportService:
    """中心运输调度/凭据/回执服务（线程安全，SQLite 持久化）。"""

    def __init__(self, store: NodeStore, signing_key: bytes | None = None):
        self.store = store
        self.signing_key = signing_key
        self.lock = threading.RLock()
        self.store.conn.executescript(TRANSPORT_SCHEMA)
        self.store.conn.commit()
        if self.store.get_meta("tr_clock_min") is None:
            self.store.set_meta("tr_clock_min", "0")

    # ------------------------------------------------------------------
    # 时钟与事件
    # ------------------------------------------------------------------
    def clock_min(self) -> int:
        return int(self.store.get_meta("tr_clock_min", "0") or 0)

    def clock_hm(self) -> str:
        return fmt_minute(self.clock_min())

    def advance_to(self, target: int | str, *, reason: str = "CLOCK_ADVANCE") -> int:
        target_min = parse_minute(target)
        with self.lock, self.store.transaction():
            current = self.clock_min()
            if target_min < current:
                raise TransportValidation(
                    f"模拟时钟只向前推进：当前 {fmt_minute(current)}，"
                    f"不能回到 {fmt_minute(target_min)}")
            self.store.set_meta("tr_clock_min", str(target_min))
            expired = self._sweep_expired_locked(target_min)
            self._event_locked(
                target_min, "CLOCK_ADVANCE",
                detail={"from_min": current, "to_min": target_min,
                        "reason": reason, "expired": expired})
            return target_min

    def advance_minutes(self, minutes: int) -> int:
        if not _is_int(minutes) or minutes < 0:
            raise TransportValidation("推进分钟数必须是非负整数")
        return self.advance_to(self.clock_min() + minutes)

    def _event_locked(self, at_min: int, kind: str, *, object_id: str | None = None,
                      shift_id: str | None = None, credential_id: str | None = None,
                      detail: dict[str, Any] | None = None) -> None:
        self.store.execute(
            "INSERT INTO tr_events(at_min,kind,object_id,shift_id,credential_id,detail) "
            "VALUES(?,?,?,?,?,?)",
            (int(at_min), kind, object_id, shift_id, credential_id,
             json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)))

    def events(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT * FROM tr_events ORDER BY id DESC LIMIT ?", (int(limit),))
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.get("detail") or "{}")
            out.append(d)
        return list(reversed(out))

    # ------------------------------------------------------------------
    # 幂等请求包装
    # ------------------------------------------------------------------
    def _execute(self, kind: str, payload: dict[str, Any], action: Callable[[], dict[str, Any]],
                 request_id: str | None) -> dict[str, Any]:
        with self.lock:
            with self.store.transaction():
                if request_id:
                    canonical = crypto.canonical({"kind": kind, "payload": payload})
                    old = self.store.query_one(
                        "SELECT payload_canonical,result FROM tr_requests "
                        "WHERE request_id=?", (request_id,))
                    if old is not None:
                        if old["payload_canonical"] != canonical:
                            raise TransportOpConflict(
                                f"运输操作号 {request_id} 已用于不同内容，拒绝改内容重送")
                        return json.loads(old["result"])
                result = action()
                if request_id:
                    self.store.execute(
                        "INSERT INTO tr_requests(request_id,kind,payload_canonical,result,"
                        "created_min) VALUES(?,?,?,?,?)",
                        (request_id, kind,
                         crypto.canonical({"kind": kind, "payload": payload}),
                         json.dumps(result, ensure_ascii=False, sort_keys=True),
                         self.clock_min()))
                return result

    # ------------------------------------------------------------------
    # 基础登记
    # ------------------------------------------------------------------
    def register_route(self, *, route_id: str, name: str, start_m: int, end_m: int,
                       request_id: str | None = None) -> dict[str, Any]:
        payload = {"route_id": route_id, "name": name, "start_m": start_m,
                   "end_m": end_m}

        def action() -> dict[str, Any]:
            if not route_id or not name:
                raise TransportValidation("路线编号与名称不能为空")
            if not _is_int(start_m) or not _is_int(end_m) or start_m >= end_m:
                raise TransportValidation(f"路线桩号必须是非空半开区间：[{start_m},{end_m})")
            if self.store.query_one("SELECT 1 FROM tr_routes WHERE route_id=?", (route_id,)):
                raise TransportConflict(f"运输路线 {route_id} 已登记")
            self.store.execute(
                "INSERT INTO tr_routes(route_id,name,route_start,route_end,created_min,"
                "request_id) VALUES(?,?,?,?,?,?)",
                (route_id, name, start_m, end_m, self.clock_min(), request_id))
            self._event_locked(self.clock_min(), "ROUTE_REGISTERED",
                               detail=payload, )
            return {"status": "APPLIED", **payload}

        return self._execute("TR_ROUTE_REGISTER", payload, action, request_id)

    def register_shift(self, *, shift_id: str, origin_station: str,
                       destination_station: str, depart_min: int | str,
                       arrive_min: int | str, capacity: int, route_id: str,
                       start_m: int, end_m: int,
                       request_id: str | None = None) -> dict[str, Any]:
        depart = parse_minute(depart_min)
        arrive = parse_minute(arrive_min)
        payload = {
            "shift_id": shift_id, "origin_station": origin_station,
            "destination_station": destination_station, "depart_min": depart,
            "arrive_min": arrive, "capacity": capacity, "route_id": route_id,
            "start_m": start_m, "end_m": end_m,
        }

        def action() -> dict[str, Any]:
            if not shift_id or not origin_station or not destination_station:
                raise TransportValidation("班次编号与起讫交接站不能为空")
            if origin_station == destination_station:
                raise TransportValidation(f"班次 {shift_id} 的起讫交接站不能相同")
            if arrive <= depart:
                raise TransportValidation(
                    f"班次 {shift_id} 到达分钟 {fmt_minute(arrive)} 必须晚于出发 "
                    f"{fmt_minute(depart)}")
            if not _is_int(capacity) or capacity <= 0:
                raise TransportValidation(f"班次 {shift_id} 车位容量必须是正整数")
            route = self.store.query_one("SELECT * FROM tr_routes WHERE route_id=?",
                                         (route_id,))
            route_start = int(route["route_start"]) if route is not None else None
            route_end = int(route["route_end"]) if route is not None else None
            if route is None:
                # 也允许直接使用既有“中心复通”台账中已登记的路线；通行判定会
                # 优先读取该路线的复通状态。
                reopen_route = self.store.query_one(
                    "SELECT route_start,route_end FROM routes WHERE route_id=?",
                    (route_id,))
                if reopen_route is None:
                    raise TransportNotFound(
                        f"班次 {shift_id} 引用的已登记路线 {route_id} 不存在")
                route_start = int(reopen_route["route_start"])
                route_end = int(reopen_route["route_end"])
            if not _is_int(start_m) or not _is_int(end_m) or start_m >= end_m:
                raise TransportValidation("班次所走桩号区间必须是非空半开区间")
            if start_m < route_start or end_m > route_end:
                raise TransportValidation(
                    f"班次区间 [{start_m},{end_m}) 超出路线 {route_id} 范围 "
                    f"[{route_start},{route_end})")
            if self.store.query_one("SELECT 1 FROM tr_shifts WHERE shift_id=?", (shift_id,)):
                raise TransportConflict(f"班次编号 {shift_id} 已登记")
            self.store.execute(
                "INSERT INTO tr_shifts(shift_id,origin_station,destination_station,"
                "depart_min,arrive_min,capacity,route_id,start_m,end_m,registered_min,"
                "request_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (shift_id, origin_station, destination_station, depart, arrive, capacity,
                 route_id, start_m, end_m, self.clock_min(), request_id))
            self._event_locked(self.clock_min(), "SHIFT_REGISTERED", shift_id=shift_id,
                               detail=payload)
            return {"status": "APPLIED", **payload, "depart_hm": fmt_minute(depart),
                    "arrive_hm": fmt_minute(arrive)}

        return self._execute("TR_SHIFT_REGISTER", payload, action, request_id)

    def register_object(self, *, object_id: str, origin_station: str,
                        destination_station: str, available_min: int | str,
                        deadline_min: int | str, priority: int,
                        object_type: str = "OBJECT", name: str = "",
                        request_id: str | None = None) -> dict[str, Any]:
        available = parse_minute(available_min)
        deadline = parse_minute(deadline_min)
        payload = {
            "object_id": object_id, "object_type": object_type, "name": name,
            "origin_station": origin_station, "destination_station": destination_station,
            "available_min": available, "deadline_min": deadline, "priority": priority,
        }

        def action() -> dict[str, Any]:
            if not object_id or not origin_station or not destination_station:
                raise TransportValidation("物件编号与起讫站不能为空")
            if origin_station == destination_station:
                raise TransportValidation(f"物件 {object_id} 的起讫站不能相同")
            if not _is_int(priority):
                raise TransportValidation("优先级必须是整数（数值越大越优先）")
            if deadline < available:
                raise TransportValidation(
                    f"物件 {object_id} 最晚送达 {fmt_minute(deadline)} 不能早于可交运 "
                    f"{fmt_minute(available)}")
            if self.store.query_one("SELECT 1 FROM tr_objects WHERE object_id=?",
                                    (object_id,)):
                raise TransportConflict(f"物件编号 {object_id} 已登记")
            self.store.execute(
                "INSERT INTO tr_objects(object_id,object_type,name,origin_station,"
                "destination_station,available_min,deadline_min,priority,status,"
                "current_station,current_ready_min,created_min,request_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (object_id, object_type, name, origin_station, destination_station,
                 available, deadline, int(priority), OBJECT_PENDING, origin_station,
                 available, self.clock_min(), request_id))
            self._event_locked(self.clock_min(), "OBJECT_REGISTERED", object_id=object_id,
                               detail=payload)
            return {"status": "APPLIED", **payload}

        return self._execute("TR_OBJECT_REGISTER", payload, action, request_id)

    # ------------------------------------------------------------------
    # 通行状态：优先复用既有“中心复通”路线状态；未进入复通台账的路线使用
    # 运输服务自己的临时道路封闭块。
    # ------------------------------------------------------------------
    def interval_passable(self, route_id: str, start_m: int, end_m: int) -> bool:
        reopen_route = self.store.query_one(
            "SELECT route_id FROM routes WHERE route_id=?", (route_id,))
        if reopen_route is not None:
            status = route_status(self.store, route_id)
            return _interval_covered(status["segments"], int(start_m), int(end_m),
                                     PASSABLE_ROAD_STATES)
        blocks = self.store.query(
            "SELECT start_m,end_m FROM tr_road_blocks "
            "WHERE route_id=? AND active=1 ORDER BY start_m", (route_id,))
        for b in blocks:
            if max(int(start_m), int(b["start_m"])) < min(int(end_m), int(b["end_m"])):
                return False
        return True

    def register_road_block(self, *, block_id: str, route_id: str, start_m: int,
                            end_m: int, reason: str = "",
                            request_id: str | None = None) -> dict[str, Any]:
        payload = {"block_id": block_id, "route_id": route_id, "start_m": start_m,
                   "end_m": end_m, "reason": reason}

        def action() -> dict[str, Any]:
            if not _is_int(start_m) or not _is_int(end_m) or start_m >= end_m:
                raise TransportValidation("道路封闭区间必须是非空半开区间")
            if self.store.query_one("SELECT 1 FROM tr_road_blocks WHERE block_id=?",
                                    (block_id,)):
                raise TransportConflict(f"道路封闭块 {block_id} 已存在")
            self.store.execute(
                "INSERT INTO tr_road_blocks(block_id,route_id,start_m,end_m,reason,"
                "active,created_min,request_id) VALUES(?,?,?,?,?,1,?,?)",
                (block_id, route_id, start_m, end_m, reason, self.clock_min(), request_id))
            changed = self._note_road_change_locked(route_id, reason=reason,
                                                   request_id=request_id)
            return {"status": "APPLIED", **payload, **changed}

        return self._execute("TR_ROAD_BLOCK", payload, action, request_id)

    def clear_road_block(self, block_id: str, *, request_id: str | None = None,
                        note: str = "") -> dict[str, Any]:
        payload = {"block_id": block_id, "note": note}

        def action() -> dict[str, Any]:
            row = self.store.query_one("SELECT * FROM tr_road_blocks WHERE block_id=?",
                                      (block_id,))
            if row is None:
                raise TransportNotFound(f"道路封闭块 {block_id} 不存在")
            self.store.execute(
                "UPDATE tr_road_blocks SET active=0,cleared_min=?,clear_request_id=? "
                "WHERE block_id=?", (self.clock_min(), request_id, block_id))
            self._event_locked(self.clock_min(), "ROAD_BLOCK_CLEARED",
                               detail={"block_id": block_id, "note": note})
            return {"status": "APPLIED", "block_id": block_id}

        return self._execute("TR_ROAD_CLEAR", payload, action, request_id)

    def note_road_change(self, route_id: str, *, reason: str = "",
                         request_id: str | None = None) -> dict[str, Any]:
        """既有复通入口提交封闭/复核变更后调用：按当前通行状态失效受影响预留。"""
        payload = {"route_id": route_id, "reason": reason}
        return self._execute(
            "TR_ROAD_CHANGE_NOTE", payload,
            lambda: self._note_road_change_locked(route_id, reason=reason,
                                                  request_id=request_id),
            request_id)

    def reconcile_all_roads(self, *, reason: str = "ROAD_RECONCILE",
                            request_id: str | None = None) -> dict[str, Any]:
        """对所有已有班次的路线重新核对通行状态并失效受影响预留。"""
        payload = {"reason": reason}

        def action() -> dict[str, Any]:
            routes = [r["route_id"] for r in self.store.query(
                "SELECT DISTINCT route_id FROM tr_shifts ORDER BY route_id")]
            changes = [
                self._note_road_change_locked(
                    route_id, reason=reason, request_id=request_id)
                for route_id in routes
            ]
            return {"status": "APPLIED", "reason": reason, "changes": changes}

        return self._execute("TR_ROAD_RECONCILE", payload, action, request_id)

    def _note_road_change_locked(self, route_id: str, *, reason: str,
                                 request_id: str | None) -> dict[str, Any]:
        shifts = self.store.query(
            "SELECT * FROM tr_shifts WHERE route_id=? ORDER BY shift_id", (route_id,))
        affected = []
        for s in shifts:
            if not self.interval_passable(route_id, int(s["start_m"]), int(s["end_m"])):
                affected.append(s["shift_id"])
        invalidated_objects: list[str] = []
        invalidated_legs: list[str] = []
        if affected:
            placeholders = ",".join("?" for _ in affected)
            leg_rows = self.store.query(
                f"SELECT DISTINCT object_id FROM tr_legs "
                f"WHERE shift_id IN ({placeholders}) "
                f"AND status IN (?,?)",
                (*affected, LEG_RESERVED, LEG_CREDENTIALED))
            object_ids = [r["object_id"] for r in leg_rows]
            inv = self._invalidate_objects_locked(
                object_ids, f"ROAD_UNAVAILABLE:{reason or route_id}",
                request_id=request_id)
            invalidated_objects = inv["objects"]
            invalidated_legs = inv["legs"]
            for sid in affected:
                self._event_locked(
                    self.clock_min(), "SHIFT_IMPASSABLE", shift_id=sid,
                    detail={"route_id": route_id, "reason": reason,
                            "request_id": request_id})
        self._event_locked(
            self.clock_min(), "ROAD_CHANGE_APPLIED",
            detail={"route_id": route_id, "reason": reason,
                    "affected_shifts": affected,
                    "invalidated_objects": invalidated_objects,
                    "invalidated_legs": invalidated_legs,
                    "request_id": request_id})
        return {"route_id": route_id, "affected_shift_ids": affected,
                "invalidated_object_ids": invalidated_objects,
                "invalidated_leg_ids": invalidated_legs}

    # ------------------------------------------------------------------
    # 失效与超时清扫
    # ------------------------------------------------------------------
    def _invalidate_objects_locked(self, object_ids: list[str], reason: str,
                                   *, request_id: str | None = None) -> dict[str, Any]:
        object_ids = list(dict.fromkeys(oid for oid in object_ids if oid))
        leg_ids: list[str] = []
        for oid in object_ids:
            legs = self.store.query(
                "SELECT * FROM tr_legs WHERE object_id=? AND status=? ORDER BY leg_no",
                (oid, LEG_RESERVED))
            for leg in legs:
                self.store.execute(
                    "UPDATE tr_legs SET status=?,updated_min=?,note=? WHERE leg_id=?",
                    (LEG_INVALIDATED, self.clock_min(), reason, leg["leg_id"]))
                leg_ids.append(leg["leg_id"])
            if legs:
                self.store.execute(
                    "UPDATE tr_objects SET status=? WHERE object_id=? AND status<>?",
                    (OBJECT_PENDING, oid, OBJECT_DELIVERED))
            self._event_locked(
                self.clock_min(), "RESERVATION_INVALIDATED", object_id=oid,
                detail={"reason": reason, "leg_ids": [l["leg_id"] for l in legs],
                        "request_id": request_id})
        return {"objects": object_ids, "legs": leg_ids}

    def _sweep_expired_locked(self, now_min: int) -> dict[str, Any]:
        rows = self.store.query(
            "SELECT DISTINCT object_id FROM tr_legs "
            "WHERE status=? AND depart_min < ?", (LEG_RESERVED, now_min))
        return self._invalidate_objects_locked(
            [r["object_id"] for r in rows], "RESERVATION_DEPARTURE_PASSED")

    # ------------------------------------------------------------------
    # 排程
    # ------------------------------------------------------------------
    def schedule(self, *, request_id: str | None = None,
                  object_ids: list[str] | None = None) -> dict[str, Any]:
        payload = {"object_ids": object_ids}
        return self._execute("TR_SCHEDULE", payload,
                             lambda: self._schedule_locked(object_ids, request_id),
                             request_id)

    def _schedule_locked(self, target_ids: list[str] | None,
                          request_id: str | None = None) -> dict[str, Any]:
        now = self.clock_min()
        swept = self._sweep_expired_locked(now)

        all_objects = [dict(r) for r in self.store.query(
            "SELECT * FROM tr_objects ORDER BY priority DESC, object_id ASC")]
        by_id = {o["object_id"]: o for o in all_objects}
        target_set = set(target_ids or [])
        if target_ids:
            missing = [oid for oid in target_ids if oid not in by_id]
            if missing:
                raise TransportNotFound(f"待排程物件不存在：{', '.join(missing)}")

        eligible: list[dict[str, Any]] = []
        waiting: list[dict[str, Any]] = []
        for obj in all_objects:
            oid = obj["object_id"]
            if obj["status"] == OBJECT_DELIVERED:
                continue
            outstanding = self.store.query_one(
                "SELECT credential_id FROM tr_credentials WHERE object_id=? AND status=?",
                (oid, CRED_ISSUED))
            if outstanding is not None:
                waiting.append({"object_id": oid,
                                "credential_id": outstanding["credential_id"],
                                "reason": "WAITING_RECEIPT"})
                continue
            if target_set and oid not in target_set:
                continue
            eligible.append(obj)

        eligible_ids = {o["object_id"] for o in eligible}
        occupancy = Counter()
        for leg in self.store.query(
                "SELECT shift_id,status,object_id FROM tr_legs "
                "WHERE status IN (?,?,?)",
                OCCUPYING_LEG_STATUSES):
            # 本次将重算这些物件的全部未签发预留；其旧 RESERVED 不进入基线。
            if leg["status"] == LEG_RESERVED and leg["object_id"] in eligible_ids:
                continue
            occupancy[leg["shift_id"]] += 1

        accepted: dict[str, list[dict[str, Any]]] = {}
        included: list[str] = []
        skipped: list[dict[str, Any]] = []
        for obj in eligible:
            mandatory = [by_id[oid] for oid in accepted.keys()] + [obj]
            solution = self._solve_joint(mandatory, occupancy, now)
            if solution is None:
                skipped.append({"object_id": obj["object_id"],
                                "priority": int(obj["priority"]),
                                "reason": "NO_FEASIBLE_ON_TIME_RELAY"})
                continue
            accepted = solution
            included = list(accepted.keys())

        # 持久化最终入选方案；每个物件的旧 RESERVED 整体被新版本替换。
        plans: dict[str, Any] = {}
        for oid, path in accepted.items():
            obj = by_id[oid]
            old_reserved = self.store.query(
                "SELECT leg_id FROM tr_legs WHERE object_id=? AND status=?",
                (oid, LEG_RESERVED))
            for r in old_reserved:
                self.store.execute(
                    "UPDATE tr_legs SET status=?,updated_min=?,note='REPLACED_BY_SCHEDULE' "
                    "WHERE leg_id=?", (LEG_SUPERSEDED, now, r["leg_id"]))

            version_row = self.store.query_one(
                "SELECT version FROM tr_plans WHERE object_id=?", (oid,))
            version = int(version_row["version"]) + 1 if version_row else 1
            plan_id = f"PLAN-{oid}-V{version}"
            max_no_row = self.store.query_one(
                "SELECT COALESCE(MAX(leg_no),-1) AS m FROM tr_legs WHERE object_id=?",
                (oid,))
            next_no = int(max_no_row["m"]) + 1

            leg_ids: list[str] = []
            for i, shift in enumerate(path):
                leg_no = next_no + i
                leg_id = f"LEG-{oid}-V{version}-{i + 1}-{shift['shift_id']}"
                ready_min = int(obj["current_ready_min"]) if i == 0 else int(path[i - 1]["arrive_min"])
                self.store.execute(
                    "INSERT INTO tr_legs(leg_id,plan_id,object_id,leg_no,shift_id,"
                    "from_station,to_station,depart_min,arrive_min,ready_min,route_id,"
                    "start_m,end_m,status,credential_id,updated_min,note) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (leg_id, plan_id, oid, leg_no, shift["shift_id"],
                     shift["origin_station"], shift["destination_station"],
                     shift["depart_min"], shift["arrive_min"], ready_min,
                     shift["route_id"], shift["start_m"], shift["end_m"],
                     LEG_RESERVED, None, now, ""))
                leg_ids.append(leg_id)

            sequence = [s["shift_id"] for s in path]
            final_arrive = int(path[-1]["arrive_min"])
            summary = {"shift_ids": sequence, "leg_ids": leg_ids,
                       "final_arrive_min": final_arrive,
                       "final_arrive_hm": fmt_minute(final_arrive)}
            self.store.execute(
                "INSERT INTO tr_plans(object_id,plan_id,version,status,created_min,"
                "request_id,summary) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(object_id) DO UPDATE SET plan_id=excluded.plan_id,"
                "version=excluded.version,status='ACTIVE',created_min=excluded.created_min,"
                "request_id=excluded.request_id,summary=excluded.summary",
                (oid, plan_id, version, "ACTIVE", now, request_id,
                 json.dumps(summary, ensure_ascii=False, sort_keys=True)))
            self.store.execute(
                "UPDATE tr_objects SET status=? WHERE object_id=?",
                (OBJECT_SCHEDULED, oid))
            self._event_locked(now, "PLAN_COMMITTED", object_id=oid,
                               detail={"plan_id": plan_id, **summary,
                                       "request_id": request_id})
            plans[oid] = summary

        # 本次参与但未找到整条准时接力的物件：不保留可能误导调度的旧预留。
        for obj in eligible:
            if obj["object_id"] not in accepted:
                self._invalidate_objects_locked(
                    [obj["object_id"]], "SCHEDULE_NO_FEASIBLE_ON_TIME_RELAY")

        self._event_locked(
            now, "SCHEDULE_RUN",
            detail={"included": included, "skipped": skipped, "waiting": waiting,
                    "swept": swept, "request_id": request_id})
        return {"status": "APPLIED", "clock_min": now, "clock_hm": fmt_minute(now),
                "included": included, "skipped": skipped, "waiting": waiting,
                "plans": plans, "expired_invalidated": swept}

    def _solve_joint(self, objects: list[dict[str, Any]], base_occupancy: Counter,
                     now: int) -> dict[str, list[dict[str, Any]]] | None:
        """枚举前缀物件的全部可行联合方案，返回字典序最优赋值。

        比较键严格按物件处理顺序，逐个比较 ``(最终到达分钟, 班次编号序列)``。
        """
        shifts = [dict(r) for r in self.store.query("SELECT * FROM tr_shifts")]
        by_origin: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for s in shifts:
            by_origin[s["origin_station"]].append(s)
        for lst in by_origin.values():
            lst.sort(key=lambda s: (int(s["depart_min"]), s["shift_id"]))

        base = Counter(base_occupancy)
        best_key: tuple[Any, ...] | None = None
        best_assignment: dict[str, list[dict[str, Any]]] | None = None
        assignment: dict[str, list[dict[str, Any]]] = {}

        def enumerate_paths(obj: dict[str, Any], occ: Counter) -> list[list[dict[str, Any]]]:
            paths: list[list[dict[str, Any]]] = []
            start_station = obj["current_station"]
            earliest = max(now, int(obj["current_ready_min"] or obj["available_min"]))
            deadline = int(obj["deadline_min"])

            def dfs(station: str, earliest_time: int, path: list[dict[str, Any]],
                    local_usage: Counter) -> None:
                for sh in by_origin.get(station, []):
                    depart = int(sh["depart_min"])
                    arrive = int(sh["arrive_min"])
                    if depart < earliest_time or arrive > deadline:
                        continue
                    if not self.interval_passable(sh["route_id"], int(sh["start_m"]),
                                                  int(sh["end_m"])):
                        continue
                    sid = sh["shift_id"]
                    if occ[sid] + local_usage[sid] >= int(sh["capacity"]):
                        continue
                    if any(x["shift_id"] == sid for x in path):
                        continue
                    new_path = path + [sh]
                    new_usage = Counter(local_usage)
                    new_usage[sid] += 1
                    if sh["destination_station"] == obj["destination_station"]:
                        paths.append(new_path)
                    else:
                        dfs(sh["destination_station"], arrive, new_path, new_usage)

            dfs(start_station, earliest, [], Counter())
            # 确定性枚举；最终仍由统一比较键选优。
            paths.sort(key=lambda p: (int(p[-1]["arrive_min"]),
                                      tuple(s["shift_id"] for s in p)))
            return paths

        def dfs_objects(i: int, occ: Counter) -> None:
            nonlocal best_key, best_assignment
            if i == len(objects):
                key = tuple(
                    (int(assignment[o["object_id"]][-1]["arrive_min"]),
                     tuple(s["shift_id"] for s in assignment[o["object_id"]]))
                    for o in objects)
                if best_key is None or key < best_key:
                    best_key = key
                    best_assignment = {oid: list(path) for oid, path in assignment.items()}
                return
            obj = objects[i]
            for path in enumerate_paths(obj, occ):
                for sh in path:
                    occ[sh["shift_id"]] += 1
                assignment[obj["object_id"]] = path
                dfs_objects(i + 1, occ)
                del assignment[obj["object_id"]]
                for sh in path:
                    occ[sh["shift_id"]] -= 1

        dfs_objects(0, base)
        return best_assignment

    # ------------------------------------------------------------------
    # 中心签发交接凭据
    # ------------------------------------------------------------------
    def issue_credential(self, *, credential_id: str, object_id: str,
                         request_id: str | None = None,
                         leg_id: str | None = None) -> dict[str, Any]:
        payload = {"credential_id": credential_id, "object_id": object_id,
                   "leg_id": leg_id}
        return self._execute(
            "TR_CREDENTIAL_ISSUE", payload,
            lambda: self._issue_credential_locked(
                credential_id=credential_id, object_id=object_id,
                leg_id=leg_id, request_id=request_id),
            request_id or f"REQ-CRED-{credential_id}")

    def _issue_credential_locked(self, *, credential_id: str, object_id: str,
                                 leg_id: str | None, request_id: str | None) -> dict[str, Any]:
        now = self.clock_min()
        self._sweep_expired_locked(now)

        existing = self.store.query_one(
            "SELECT * FROM tr_credentials WHERE credential_id=?", (credential_id,))
        if existing is not None:
            if existing["object_id"] != object_id:
                raise TransportConflict(
                    f"凭据号 {credential_id} 已属于物件 {existing['object_id']}")
            return self.credential_public(existing)

        obj = self.store.query_one("SELECT * FROM tr_objects WHERE object_id=?",
                                   (object_id,))
        if obj is None:
            raise TransportNotFound(f"物件 {object_id} 不存在")
        if obj["status"] == OBJECT_DELIVERED:
            raise CredentialStateError(f"物件 {object_id} 已送达，不能再签发凭据")
        outstanding = self.store.query_one(
            "SELECT credential_id FROM tr_credentials WHERE object_id=? AND status=?",
            (object_id, CRED_ISSUED))
        if outstanding is not None:
            raise CredentialStateError(
                f"物件 {object_id} 尚有未结清凭据 {outstanding['credential_id']}；"
                "必须等原站最终回执，不能另行交出或改派")

        next_leg = self.store.query_one(
            "SELECT * FROM tr_legs WHERE object_id=? AND status=? ORDER BY leg_no "
            "LIMIT 1", (object_id, LEG_RESERVED))
        if leg_id is not None:
            leg = self.store.query_one("SELECT * FROM tr_legs WHERE leg_id=?", (leg_id,))
            if leg is None or leg["object_id"] != object_id:
                raise TransportNotFound(f"腿 {leg_id} 不属于物件 {object_id}")
            if next_leg is None or leg["leg_id"] != next_leg["leg_id"]:
                raise CredentialStateError(
                    f"凭据只能签给当前安排中的下一班次 {next_leg['leg_id'] if next_leg else '（无）'}")
        else:
            leg = next_leg
        if leg is None:
            raise CredentialStateError(
                f"物件 {object_id} 当前安排没有可签发的下一班次预留")
        if leg["status"] != LEG_RESERVED:
            raise CredentialStateError(
                f"凭据只能签给当前安排中的下一班次；腿 {leg['leg_id']} 状态为 {leg['status']}")

        shift = self.store.query_one("SELECT * FROM tr_shifts WHERE shift_id=?",
                                    (leg["shift_id"],))
        if shift is None:
            raise TransportNotFound(f"班次 {leg['shift_id']} 不存在")
        if leg["from_station"] != shift["origin_station"] or \
                leg["to_station"] != shift["destination_station"]:
            raise TransportConflict(f"腿 {leg['leg_id']} 与班次 {shift['shift_id']} 起讫不一致")
        if obj["current_station"] != leg["from_station"]:
            raise CredentialStateError(
                f"物件尚未确认在交出站 {leg['from_station']}（当前确认站 "
                f"{obj['current_station']}）")
        if now < int(obj["current_ready_min"]):
            raise CredentialStateError(
                f"当前时间 {fmt_minute(now)} 早于物件可交运时间 "
                f"{fmt_minute(int(obj['current_ready_min']))}")
        if now > int(shift["depart_min"]):
            raise CredentialStateError(
                f"班次 {shift['shift_id']} 出发时间 {fmt_minute(shift['depart_min'])} "
                f"已过（当前 {fmt_minute(now)}）")
        if not self.interval_passable(shift["route_id"], int(shift["start_m"]),
                                     int(shift["end_m"])):
            raise RoadUnavailable(
                f"班次 {shift['shift_id']} 所走区间 "
                f"[{shift['start_m']},{shift['end_m']}) 当前不全段可通行")

        cur = self.store.execute(
            "UPDATE tr_legs SET status=?,credential_id=?,updated_min=? "
            "WHERE leg_id=? AND status=?",
            (LEG_CREDENTIALED, credential_id, now, leg["leg_id"], LEG_RESERVED))
        if cur.rowcount != 1:
            raise CredentialStateError(f"腿 {leg['leg_id']} 已被并发签发或状态已变更")

        cred_fields = {
            "credential_id": credential_id,
            "object_id": object_id,
            "plan_id": leg["plan_id"],
            "leg_id": leg["leg_id"],
            "shift_id": shift["shift_id"],
            "from_station": shift["origin_station"],
            "to_station": shift["destination_station"],
            "depart_min": int(shift["depart_min"]),
            "arrive_min": int(shift["arrive_min"]),
            "ready_min": int(obj["current_ready_min"]),
            "route_id": shift["route_id"],
            "start_m": int(shift["start_m"]),
            "end_m": int(shift["end_m"]),
            "issued_min": now,
            "request_id": request_id,
        }
        sig = ""
        if self.signing_key is not None:
            sig = crypto.sign(self.signing_key, crypto.canonical(cred_fields))
        self.store.execute(
            "INSERT INTO tr_credentials(credential_id,object_id,plan_id,leg_id,shift_id,"
            "from_station,to_station,depart_min,arrive_min,ready_min,route_id,start_m,"
            "end_m,issued_min,request_id,status,sig) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*cred_fields.values(), CRED_ISSUED, sig))
        self.store.execute(
            "UPDATE tr_objects SET status=? WHERE object_id=?",
            (OBJECT_AWAITING, object_id))
        self._event_locked(
            now, "CREDENTIAL_ISSUED", object_id=object_id,
            shift_id=shift["shift_id"], credential_id=credential_id,
            detail={**cred_fields, "sig": sig})
        row = self.store.query_one(
            "SELECT * FROM tr_credentials WHERE credential_id=?", (credential_id,))
        return self.credential_public(row)

    @staticmethod
    def credential_public(row: Any) -> dict[str, Any]:
        d = _row_to_dict(row)
        for key in ("depart_min", "arrive_min", "ready_min", "start_m", "end_m",
                    "issued_min", "receipt_recorded_min", "received_min"):
            if d.get(key) is not None:
                d[key] = int(d[key])
        d["issued_hm"] = fmt_minute(d["issued_min"]) if d.get("issued_min") is not None else None
        d["depart_hm"] = fmt_minute(d["depart_min"])
        d["arrive_hm"] = fmt_minute(d["arrive_min"])
        return d

    def credential_message(self, credential: dict[str, Any], *,
                           msg_id: str | None = None) -> Message:
        cid = credential["credential_id"]
        return Message(
            msg_id=msg_id or f"MSG-TR-CRED-{cid}",
            kind="TRANSPORT_CREDENTIAL", src=CENTER,
            dst=credential["from_station"], ts=fmt_minute(credential["issued_min"]),
            payload={"credential": credential})

    def outstanding_credentials(self) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT * FROM tr_credentials WHERE status=? ORDER BY issued_min,credential_id",
            (CRED_ISSUED,))
        return [self.credential_public(r) for r in rows]

    # ------------------------------------------------------------------
    # 中心接收站点最终回执
    # ------------------------------------------------------------------
    def accept_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            with self.store.transaction():
                return self._accept_receipt_locked(receipt)

    def _accept_receipt_locked(self, receipt: dict[str, Any]) -> dict[str, Any]:
        now = self.clock_min()
        receipt_id = receipt.get("receipt_id") or f"RCP-UNKNOWN-{now}"
        credential_id = receipt["credential_id"]
        kind = (receipt.get("kind") or receipt.get("result") or "").upper()
        recorded_min = parse_minute(receipt.get("recorded_min", receipt.get("at_min", now)))
        station_id = receipt.get("station_id", "STATION")

        old_receipt = self.store.query_one(
            "SELECT * FROM tr_receipts WHERE receipt_id=?", (receipt_id,))
        if old_receipt is not None:
            cred = self.store.query_one(
                "SELECT status FROM tr_credentials WHERE credential_id=?",
                (credential_id,))
            return {"status": "DUPLICATE_RECEIPT", "applied": False,
                    "receipt_id": receipt_id, "credential_id": credential_id,
                    "credential_status": cred["status"] if cred else None}

        cred_row = self.store.query_one(
            "SELECT * FROM tr_credentials WHERE credential_id=?", (credential_id,))
        if cred_row is None:
            raise TransportNotFound(f"回执引用的凭据 {credential_id} 不存在")
        if cred_row["status"] != CRED_ISSUED:
            return {"status": "CREDENTIAL_ALREADY_SETTLED", "applied": False,
                    "receipt_id": receipt_id, "credential_id": credential_id,
                    "credential_status": cred_row["status"]}
        if kind not in (RECEIPT_ARRIVED, RECEIPT_UNSHIPPED):
            raise TransportValidation(f"回执类型必须是 ARRIVED 或 UNSHIPPED：{kind!r}")
        if kind == RECEIPT_ARRIVED and recorded_min < int(cred_row["arrive_min"]):
            raise TransportValidation(
                f"抵达回执只能在班次到达分钟 {fmt_minute(cred_row['arrive_min'])} "
                f"起登记，收到登记时间 {fmt_minute(recorded_min)}")

        if kind == RECEIPT_ARRIVED:
            cur = self.store.execute(
                "UPDATE tr_credentials SET status=?,receipt_id=?,receipt_kind=?,"
                "receipt_recorded_min=?,received_min=? WHERE credential_id=? AND status=?",
                (CRED_ARRIVED, receipt_id, kind, recorded_min, now, credential_id,
                 CRED_ISSUED))
            if cur.rowcount != 1:
                return {"status": "DUPLICATE_RECEIPT", "applied": False,
                        "receipt_id": receipt_id, "credential_id": credential_id}
            self.store.execute(
                "UPDATE tr_legs SET status=?,credential_id=? WHERE leg_id=?",
                (LEG_ARRIVED, credential_id, cred_row["leg_id"]))
            self.store.execute(
                "UPDATE tr_objects SET current_station=?,current_ready_min=? "
                "WHERE object_id=?",
                (cred_row["to_station"], int(cred_row["arrive_min"]),
                 cred_row["object_id"]))
            obj = self.store.query_one("SELECT * FROM tr_objects WHERE object_id=?",
                                       (cred_row["object_id"],))
            if obj["destination_station"] == cred_row["to_station"]:
                self.store.execute(
                    "UPDATE tr_objects SET status=? WHERE object_id=?",
                    (OBJECT_DELIVERED, cred_row["object_id"]))
                object_status = OBJECT_DELIVERED
            else:
                next_count = self.store.query_one(
                    "SELECT COUNT(*) AS c FROM tr_legs WHERE object_id=? AND status=?",
                    (cred_row["object_id"], LEG_RESERVED))["c"]
                object_status = OBJECT_SCHEDULED if next_count else OBJECT_PENDING
                self.store.execute(
                    "UPDATE tr_objects SET status=? WHERE object_id=?",
                    (object_status, cred_row["object_id"]))
            result = {"status": "APPLIED", "applied": True, "receipt_id": receipt_id,
                      "kind": kind, "credential_id": credential_id,
                      "object_id": cred_row["object_id"],
                      "handover_station": cred_row["to_station"],
                      "handover_min": int(cred_row["arrive_min"]),
                      "handover_hm": fmt_minute(cred_row["arrive_min"]),
                      "object_status": object_status,
                      "seat_effect": "ARRIVED_SEAT_RETAINED"}
        else:
            cur = self.store.execute(
                "UPDATE tr_credentials SET status=?,receipt_id=?,receipt_kind=?,"
                "receipt_recorded_min=?,received_min=? WHERE credential_id=? AND status=?",
                (CRED_UNSHIPPED, receipt_id, kind, recorded_min, now, credential_id,
                 CRED_ISSUED))
            if cur.rowcount != 1:
                return {"status": "DUPLICATE_RECEIPT", "applied": False,
                        "receipt_id": receipt_id, "credential_id": credential_id}
            self.store.execute(
                "UPDATE tr_legs SET status=?,credential_id=? WHERE leg_id=?",
                (LEG_UNSHIPPED, credential_id, cred_row["leg_id"]))
            # 首段未装运，整条已排接力不能继续；释放该物件其余未签发预留。
            self._invalidate_objects_locked(
                [cred_row["object_id"]], "CREDENTIAL_UNSHIPPED")
            self.store.execute(
                "UPDATE tr_objects SET status=?,current_station=?,current_ready_min=? "
                "WHERE object_id=?",
                (OBJECT_PENDING, cred_row["from_station"],
                 int(cred_row["ready_min"]), cred_row["object_id"]))
            result = {"status": "APPLIED", "applied": True, "receipt_id": receipt_id,
                      "kind": kind, "credential_id": credential_id,
                      "object_id": cred_row["object_id"],
                      "retained_station": cred_row["from_station"],
                      "released_credential_shift": cred_row["shift_id"],
                      "seat_effect": "CREDENTIAL_SEAT_RELEASED",
                      "object_status": OBJECT_PENDING}

        self.store.execute(
            "INSERT INTO tr_receipts(receipt_id,credential_id,object_id,station_id,"
            "kind,recorded_min,payload,received_min) VALUES(?,?,?,?,?,?,?,?)",
            (receipt_id, credential_id, cred_row["object_id"], station_id, kind,
             recorded_min, json.dumps(receipt, ensure_ascii=False, sort_keys=True), now))
        self._event_locked(
            now, "RECEIPT_ACCEPTED", object_id=cred_row["object_id"],
            shift_id=cred_row["shift_id"], credential_id=credential_id, detail=result)
        return result

    # ------------------------------------------------------------------
    # 查询看板
    # ------------------------------------------------------------------
    def board(self) -> dict[str, Any]:
        with self.store.transaction():
            clock = self.clock_min()
            shifts = [dict(r) for r in self.store.query(
                "SELECT * FROM tr_shifts ORDER BY depart_min,shift_id")]
            legs = [dict(r) for r in self.store.query(
                "SELECT * FROM tr_legs ORDER BY object_id,leg_no,leg_id")]
            objects = [dict(r) for r in self.store.query(
                "SELECT * FROM tr_objects ORDER BY priority DESC,object_id")]
            credentials = [self.credential_public(r) for r in self.store.query(
                "SELECT * FROM tr_credentials ORDER BY issued_min,credential_id")]
            receipts = [dict(r) for r in self.store.query(
                "SELECT receipt_id,credential_id,kind,recorded_min,received_min,"
                "station_id FROM tr_receipts ORDER BY received_min,rowid")]

            legs_by_shift: dict[str, list[dict[str, Any]]] = defaultdict(list)
            legs_by_object: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for leg in legs:
                leg["status_cn"] = LEG_STATUS_CN.get(leg["status"], leg["status"])
                legs_by_object[leg["object_id"]].append(leg)
                if leg["status"] in OCCUPYING_LEG_STATUSES:
                    legs_by_shift[leg["shift_id"]].append(leg)

            shift_views = []
            for s in shifts:
                occupants = [{
                    "object_id": l["object_id"], "leg_id": l["leg_id"],
                    "status": l["status"], "status_cn": l["status_cn"],
                    "credential_id": l["credential_id"],
                } for l in legs_by_shift.get(s["shift_id"], [])]
                used = len(occupants)
                shift_views.append({
                    **s,
                    "depart_hm": fmt_minute(s["depart_min"]),
                    "arrive_hm": fmt_minute(s["arrive_min"]),
                    "used_seats": used,
                    "free_seats": int(s["capacity"]) - used,
                    "passable_now": self.interval_passable(
                        s["route_id"], int(s["start_m"]), int(s["end_m"])),
                    "occupants": occupants,
                })

            object_views = []
            for o in objects:
                obj_legs = legs_by_object.get(o["object_id"], [])
                active_sequence = [
                    {"leg_no": l["leg_no"], "leg_id": l["leg_id"],
                     "shift_id": l["shift_id"], "from_station": l["from_station"],
                     "to_station": l["to_station"],
                     "depart_hm": fmt_minute(l["depart_min"]),
                     "arrive_hm": fmt_minute(l["arrive_min"]),
                     "status": l["status"], "status_cn": l["status_cn"],
                     "credential_id": l["credential_id"],
                     "route_id": l["route_id"], "start_m": l["start_m"],
                     "end_m": l["end_m"]}
                    for l in obj_legs
                ]
                object_views.append({
                    **o,
                    "available_hm": fmt_minute(o["available_min"]),
                    "deadline_hm": fmt_minute(o["deadline_min"]),
                    "current_ready_hm": fmt_minute(o["current_ready_min"]),
                    "status_cn": OBJECT_STATUS_CN.get(o["status"], o["status"]),
                    "legs": active_sequence,
                })

            outstanding = [c for c in credentials if c["status"] == CRED_ISSUED]
            return {
                "clock_min": clock,
                "clock_hm": fmt_minute(clock),
                "shifts": shift_views,
                "objects": object_views,
                "credentials": credentials,
                "outstanding_credentials": outstanding,
                "receipts": receipts,
                "events": self.events(limit=80),
            }

    def object_detail(self, object_id: str) -> dict[str, Any]:
        board = self.board()
        obj = next((o for o in board["objects"] if o["object_id"] == object_id), None)
        if obj is None:
            raise TransportNotFound(f"物件 {object_id} 不存在")
        return obj


LEG_STATUS_CN = {
    LEG_RESERVED: "已预留待签发",
    LEG_CREDENTIALED: "凭据已签发待回执",
    LEG_ARRIVED: "已抵达交接",
    LEG_UNSHIPPED: "确认未装运已释放",
    LEG_INVALIDATED: "接力失效",
    LEG_SUPERSEDED: "被新排程替换",
}

OBJECT_STATUS_CN = {
    OBJECT_PENDING: "在站待排程",
    OBJECT_SCHEDULED: "已有接力安排",
    OBJECT_AWAITING: "已交出待回执",
    OBJECT_DELIVERED: "已送达",
}


def render_board(board: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("=" * 104)
    lines.append(f"接力运输调度看板 · 模拟时钟 {board['clock_hm']}（整数分钟）")
    lines.append("=" * 104)
    lines.append("【班次余位 / 当前可通行】")
    lines.append(f"{'班次':<14}{'交接':<13}{'出发-到达':<14}{'路线/桩号':<28}"
                 f"{'车位':<10}{'通行':<8}")
    for s in board["shifts"]:
        route = f"{s['route_id']}[{s['start_m']},{s['end_m']})"
        handover = f"{s['origin_station']}→{s['destination_station']}"
        time = f"{s['depart_hm']}-{s['arrive_hm']}"
        seats = f"{s['used_seats']}/{s['capacity']} 余{s['free_seats']}"
        road = "可通行" if s["passable_now"] else "不可通行"
        lines.append(f"{s['shift_id']:<14}{handover:<13}{time:<14}{route:<28}"
                     f"{seats:<10}{road:<8}")
        for occ in s["occupants"]:
            lines.append(f"    └ {occ['object_id']:<12} {occ['status_cn']} "
                         f"{occ['credential_id'] or ''}")
    lines.append("-" * 104)
    lines.append("【物件接力安排 / 等候项】（优先级降序、编号升序）")
    for o in board["objects"]:
        head = (f"{o['object_id']:<14} P{o['priority']:<3} "
                f"{o['origin_station']}→{o['destination_station']}  "
                f"可交 {o['available_hm']} / 截止 {o['deadline_hm']}  "
                f"当前：{o['current_station']}@{o['current_ready_hm']}  "
                f"状态：{o['status_cn']}")
        lines.append(head)
        if not o["legs"]:
            lines.append("    └ 暂无有效接力安排")
        for l in o["legs"]:
            lines.append(
                f"    └ #{l['leg_no']} {l['shift_id']} {l['from_station']}→"
                f"{l['to_station']} {l['depart_hm']}-{l['arrive_hm']} "
                f"[{l['route_id']} {l['start_m']},{l['end_m']})] "
                f"{l['status_cn']} {l['credential_id'] or ''}")
    lines.append("-" * 104)
    lines.append("【未结清交接凭据】（等待原站最终回执期间，物件不得另交、车位不得再分）")
    if not board["outstanding_credentials"]:
        lines.append("  无")
    for c in board["outstanding_credentials"]:
        lines.append(
            f"  {c['credential_id']} 物件={c['object_id']} 下一班={c['shift_id']} "
            f"{c['from_station']}→{c['to_station']} {c['depart_hm']}-{c['arrive_hm']} "
            f"签发={c['issued_hm']}")
    lines.append("=" * 104)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 站点侧：独立本地运输库，可在断链时凭已收凭据登记最终回执
# ---------------------------------------------------------------------------
class TransportStation:
    def __init__(self, station_id: str, directory: Path | str,
                 center_key: bytes | None = None):
        self.station_id = station_id
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cred_dir = self.dir / "transport_credentials"
        self.receipt_dir = self.dir / "transport_receipts"
        self.cred_dir.mkdir(parents=True, exist_ok=True)
        self.receipt_dir.mkdir(parents=True, exist_ok=True)
        self.center_key = center_key
        self.store = NodeStore(self.dir / "transport.db")
        self.lock = threading.RLock()
        self.store.conn.executescript(STATION_TRANSPORT_SCHEMA)
        self.store.conn.commit()

    def close(self) -> None:
        self.store.close()

    def receive_credential(self, envelope: dict[str, Any]) -> dict[str, Any]:
        with self.lock, self.store.transaction():
            cred = envelope.get("credential", envelope)
            cid = cred.get("credential_id")
            if not cid:
                raise TransportValidation("凭据缺少 credential_id")
            if self.center_key is not None and not verify_credential_signature(
                    self.center_key, cred):
                raise TransportError(f"站点 {self.station_id} 拒绝验签失败的凭据 {cid}")
            existing = self.store.query_one(
                "SELECT credential_id FROM ts_credentials WHERE credential_id=?", (cid,))
            if existing is not None:
                return {"status": "CREDENTIAL_DUPLICATE", "credential_id": cid,
                        "station_id": self.station_id}
            self.store.execute(
                "INSERT INTO ts_credentials(credential_id,object_id,shift_id,"
                "from_station,to_station,depart_min,arrive_min,payload,sig,received_min) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (cid, cred["object_id"], cred["shift_id"], cred["from_station"],
                 cred["to_station"], int(cred["depart_min"]), int(cred["arrive_min"]),
                 json.dumps(cred, ensure_ascii=False, sort_keys=True),
                 cred.get("sig", ""), int(cred.get("issued_min", 0))))
            (self.cred_dir / f"{cid}.json").write_text(
                json.dumps(cred, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8")
            return {"status": "CREDENTIAL_RECEIVED", "credential_id": cid,
                    "object_id": cred["object_id"], "shift_id": cred["shift_id"],
                    "station_id": self.station_id}

    def record_receipt(self, credential_id: str, kind: str, at_min: int | str,
                       *, receipt_id: str | None = None, note: str = "") -> dict[str, Any]:
        kind = kind.upper()
        at = parse_minute(at_min)
        with self.lock, self.store.transaction():
            cred_row = self.store.query_one(
                "SELECT * FROM ts_credentials WHERE credential_id=?", (credential_id,))
            if cred_row is None:
                raise TransportNotFound(f"站点未收到凭据 {credential_id}")
            existing = self.store.query_one(
                "SELECT payload FROM ts_receipts WHERE credential_id=?", (credential_id,))
            if existing is not None:
                receipt = json.loads(existing["payload"])
                receipt["duplicate_delivery"] = True
                return receipt
            if kind not in (RECEIPT_ARRIVED, RECEIPT_UNSHIPPED):
                raise TransportValidation("站点回执类型必须是 ARRIVED 或 UNSHIPPED")
            if kind == RECEIPT_ARRIVED and at < int(cred_row["arrive_min"]):
                raise TransportValidation(
                    f"抵达回执最早只能在到达分钟 {fmt_minute(cred_row['arrive_min'])} "
                    f"登记，当前登记时间 {fmt_minute(at)}")
            rid = receipt_id or f"RCP-{credential_id}-{kind}"
            receipt = {
                "receipt_id": rid,
                "credential_id": credential_id,
                "station_id": self.station_id,
                "kind": kind,
                "recorded_min": at,
                "recorded_hm": fmt_minute(at),
                "note": note,
                "status": "RECEIPT_RECORDED",
                "duplicate_delivery": False,
            }
            self.store.execute(
                "INSERT INTO ts_receipts(receipt_id,credential_id,kind,recorded_min,"
                "station_id,payload,created_min) VALUES(?,?,?,?,?,?,?)",
                (rid, credential_id, kind, at, self.station_id,
                 json.dumps(receipt, ensure_ascii=False, sort_keys=True), at))
            (self.receipt_dir / f"{rid}.json").write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8")
            return receipt

    def receipt_message(self, receipt: dict[str, Any]) -> Message:
        return Message(
            msg_id=f"MSG-{receipt['receipt_id']}",
            kind="TRANSPORT_RECEIPT", src=self.station_id, dst=CENTER,
            ts=receipt.get("recorded_hm", fmt_minute(receipt["recorded_min"])),
            payload={"receipt": receipt})

    def handle_message(self, msg: Message) -> dict[str, Any] | None:
        if msg.kind == "TRANSPORT_CREDENTIAL":
            return self.receive_credential(msg.payload)
        return None
