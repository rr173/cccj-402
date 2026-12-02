"""场景常量与路径约定。

所有节点（中心、A、B、C）都有各自独立的目录：
    <root>/nodes/center/state.db
    <root>/nodes/st-a/state.db
    <root>/nodes/st-b/state.db
    <root>/nodes/st-c/state.db
每个目录内还有自己的 journal/ops.jsonl、keys/self.key、paper/ 等，
站点之间不共享任何数据库或文件；唯一耦合是显式网络模拟器。
"""
from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROOT = PROJECT_ROOT / "run" / "demo"
EVIDENCE_DIR = PROJECT_ROOT / "evidence"
FONT_CANDIDATES = [
    PROJECT_ROOT / "assets" / "fonts" / "wqy-microhei.ttc",
    Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
]

# 业务日期（“今天”）与次日
DAY = "2026-12-02"
DAY_COMPACT = "20261202"
DAY_NEXT = "2026-12-03"

# 共享巡检工时额度：1 单位 = 1 工时
CAP_TODAY = 10
CAP_NEXT_TIGHTENED = 8  # 中心收紧次日上限（不得改动今日）

STATION_A = "ST-A"
STATION_B = "ST-B"
STATION_C = "ST-C"
CENTER = "CENTER"

NODE_LABELS = {
    CENTER: "中心台账与审批接口",
    STATION_A: "山区巡护值班站 A",
    STATION_B: "山区巡护值班站 B",
    STATION_C: "巡护队 C（接收转拨额度）",
}

# 幂等键 / 凭证号
TICKET_A = f"TKT-{STATION_A}-{DAY_COMPACT}"
TICKET_B = f"TKT-{STATION_B}-{DAY_COMPACT}"
TICKET_C = f"TKT-{STATION_C}-{DAY_COMPACT}"
RETURN_A_001 = "RET-A-001"
TRANSFER_AC = "TR-RET-A-001"
MSG_RETURN_ACK = "MSG-RET-ACK-001"
MSG_RETURN_REQ = "MSG-RET-REQ-001"
BATCH_A1 = "BATCH-A-01"
BATCH_A2 = "BATCH-A-02"
BATCH_B1 = "BATCH-B-01"
BATCH_C1 = "BATCH-C-01"

# 计划（纸质巡检简报）主数据：按人、路线、实际出发时长登记
PLANS = [
    {
        "plan_id": f"JH-{DAY_COMPACT}-A001",
        "station": STATION_A,
        "ticket": TICKET_A,
        "person_id": "P-101",
        "person": "王磊",
        "route_id": "RT-EAST-01",
        "route": "东线·鹰嘴崖段",
        "planned_units": 2,
        "actual_start": "07:30",
        "actual_minutes": 120,
        "issued_at": "07:20",
        "depart_at": "07:30",
        "report_event_at": "09:32",
        "report_summary": "鹰嘴崖段巡护正常，两处落石已标记，现场回报延迟送达",
    },
    {
        "plan_id": f"JH-{DAY_COMPACT}-A002",
        "station": STATION_A,
        "ticket": TICKET_A,
        "person_id": "P-102",
        "person": "李娜",
        "route_id": "RT-EAST-02",
        "route": "东线·青石沟段",
        "planned_units": 1,
        "actual_start": "08:10",
        "actual_minutes": 60,
        "issued_at": "07:40",
        "depart_at": "08:10",
        "report_event_at": "09:15",
        "report_summary": "青石沟步道无异常，清点工具齐全",
    },
    {
        "plan_id": f"JH-{DAY_COMPACT}-A003",
        "station": STATION_A,
        "ticket": TICKET_A,
        "person_id": "P-103",
        "person": "赵强",
        "route_id": "RT-WEST-01",
        "route": "西线·乱石坡段",
        "planned_units": 1,
        "actual_start": None,
        "actual_minutes": 0,
        "issued_at": "08:05",
        "depart_at": None,
        "corrected_at": "08:40",
        "correct_reason": "西线乱石坡临时封控，签发后、出发前由本站当场更正作废",
    },
    {
        "plan_id": f"JH-{DAY_COMPACT}-B001",
        "station": STATION_B,
        "ticket": TICKET_B,
        "person_id": "P-201",
        "person": "陈静",
        "route_id": "RT-NORTH-01",
        "route": "北线·松涛谷段",
        "planned_units": 4,
        "actual_start": "10:20",
        "actual_minutes": 240,
        "issued_at": "07:50",
        "depart_at": "10:20",
        "report_event_at": "14:05",
        "report_summary": "松涛谷全线巡护完成，通信盲区已记录",
    },
    {
        "plan_id": f"JH-{DAY_COMPACT}-C001",
        "station": STATION_C,
        "ticket": TICKET_C,
        "person_id": "P-301",
        "person": "周敏",
        "route_id": "RT-SOUTH-01",
        "route": "南线·云岭古道段",
        "planned_units": 1,
        "actual_start": "10:05",
        "actual_minutes": 60,
        "issued_at": "09:58",
        "depart_at": "10:05",
        "report_event_at": "11:10",
        "report_summary": "云岭古道段巡查完成，转拨额度当日使用完毕",
    },
]

# 仅在本站日志中出现、不需要同步给中心的操作类型
LOCAL_ONLY_TYPES = {"TICKET_RECEIVED", "SYNC_ACK_RECEIVED", "RETURN_ACK_RECEIVED"}
SYNCABLE_TYPES = {
    "BRIEF_ISSUED",
    "BRIEF_CORRECTED",
    "DEPARTURE_REGISTERED",
    "FIELD_REPORT_CREATED",
    "RETURN_REQUESTED",
}


class ScenarioError(RuntimeError):
    """剧本不变量被破坏时抛出。"""


class QuotaExceededError(RuntimeError):
    """本地凭证额度不足。"""


class DayBoundaryError(RuntimeError):
    """试图把今日已签发出发归到次日。"""
