"""中心复通不变量测试：重叠封闭单、维修版本、复核、签发与并发/重启。

这些用例不改动工时记账与站点离线流程：只在一个独立临时目录里建立中心节点，
用中心自身的哈希链登记计划事实（模拟中心已收到已出发计划的现场回报），
再通过 ReopenService 入口办理复通业务。
"""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path

from patrol_quota.config import CENTER
from patrol_quota.nodes import CenterNode
from patrol_quota.query import main as query_main
from patrol_quota.reopen import (
    OpIdConflict, ReopenNotFound, ReopenRangeError, ReopenStateError,
    get_notice, route_status,
)
from patrol_quota.replay import verify_and_rebuild
from patrol_quota.scenario import run_full_scenario
from patrol_quota.reopen_scenario import run_reopen_scenario
from patrol_quota.report import Reporter
from patrol_quota.store import NodeStore


class ReopenEnv:
    """每个用例独立中心节点 + 一条路线 + 一个已出发计划的现场回报。"""

    ROUTE = "RT-TEST-01"

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="reopen-test-")
        self.root = Path(self._tmp.name) / "run"
        self.center = CenterNode(self.root / "nodes" / "center")
        self.seq = 0
        # 中心已收到一份已出发计划，并有该路线的现场回报
        self.center.commit("BRIEF_ISSUED", {
            "plan_id": "PLAN-1", "day": "2026-12-02", "station": "ST-C",
            "ticket_id": "TKT-C", "route_id": self.ROUTE, "route": "测试线",
            "planned_units": 1, "person_id": "P-1", "person": "周敏",
            "issued_ts": "07:00"}, "07:00", op_id="OP-PLAN-1")
        self.center.commit("DEPARTURE_REGISTERED", {
            "plan_id": "PLAN-1", "ticket_id": "TKT-C", "actual_start": "07:10",
            "actual_minutes": 60, "actual_units": 1, "departure_ts": "07:10",
        }, "07:10", op_id="OP-DEP-1")
        self.req("R-0", "ROUTE_REGISTER", {
            "route_id": self.ROUTE, "name": "测试线", "start_m": 0, "end_m": 12000})
        self.req("FR-1", "REPORT_RECORD", {
            "report_id": "REPORT-1", "route_id": self.ROUTE, "plan_id": "PLAN-1",
            "event_ts": "09:00", "summary": "现场核实"})

    def req(self, rid, kind, payload):
        return self.center.reopen_request(
            {"request_id": rid, "kind": kind, "payload": payload})

    def ok(self, rid, kind, payload):
        result = self.req(rid, kind, payload)
        assert result["status"] == "APPLIED", result
        return result

    def rej(self, rid, kind, payload):
        result = self.req(rid, kind, payload)
        assert result["status"] == "REJECTED", result
        return result["error"]

    def closure(self, cid, a, b):
        return self.ok(f"C-{cid}", "CLOSURE_SUBMIT", {
            "closure_id": cid, "route_id": self.ROUTE, "start_m": a, "end_m": b,
            "reason": f"{cid} 封闭"})

    def maint(self, mid, cid, a, b, rid=None):
        return self.ok(rid or f"M-{mid}", "MAINT_RECORD", {
            "maintenance_id": mid, "closure_id": cid, "start_m": a, "end_m": b,
            "description": f"{mid} 维修"})

    def correct(self, mid, cid, a, b, rid):
        return self.ok(rid, "MAINT_CORRECT", {
            "maintenance_id": mid, "closure_id": cid, "start_m": a, "end_m": b,
            "description": f"{mid} 更正"})

    def inspect(self, iid, refs, a=0, b=12000, report="REPORT-1", rid=None):
        return self.ok(rid or f"I-{iid}", "INSPECTION_RECORD", {
            "inspection_id": iid, "route_id": self.ROUTE, "report_id": report,
            "start_m": a, "end_m": b,
            "refs": [{"maintenance_id": m, "maintenance_version": v} for m, v in refs]})

    def issue(self, nid, a, b, rid=None):
        return self.req(rid or f"N-{nid}", "NOTICE_ISSUE", {
            "notice_id": nid, "route_id": self.ROUTE, "start_m": a, "end_m": b})

    def segs(self):
        return [(s["start_m"], s["end_m"], s["state"])
                for s in route_status(self.center.store, self.ROUTE)["segments"]]

    def state_of(self, point):
        for s in route_status(self.center.store, self.ROUTE)["segments"]:
            if s["start_m"] <= point < s["end_m"]:
                return s["state"]
        raise AssertionError(point)

    def close(self):
        self.center.close()
        self._tmp.cleanup()


def _covered(segs, a, b, state):
    cur = a
    for s, e, st in segs:
        if e <= cur or s >= b:
            continue
        if s > cur or st != state:
            return False
        cur = min(e, b)
        if cur >= b:
            return True
    return cur >= b


class ReopenCoreTests(unittest.TestCase):
    def setUp(self):
        self.env = ReopenEnv()

    def tearDown(self):
        try:
            self.env.center.close()
        except Exception:
            pass
        self.env._tmp.cleanup()

    # -- 区间与封闭 ------------------------------------------------------
    def test_01_overlapping_closures_both_must_be_satisfied(self):
        env = self.env
        env.closure("CL-A", 1000, 4000)
        env.closure("CL-B", 3000, 6000)
        env.maint("M-A", "CL-A", 1000, 4000)
        env.maint("M-B", "CL-B", 3000, 6000)
        # 只给 CL-A 提供证明：重叠段仍缺 CL-B
        env.inspect("I-A", [("M-A", 1)], 1000, 4000)
        segs = env.segs()
        self.assertEqual(env.state_of(1500), "PENDING_ISSUE")
        self.assertEqual(env.state_of(3500), "MISSING_EVIDENCE")
        self.assertEqual(env.state_of(4500), "MISSING_EVIDENCE")
        status = route_status(env.center.store, env.ROUTE)
        unmet = next(s for s in status["segments"] if s["start_m"] <= 3500 < s["end_m"])
        self.assertEqual([u["closure_id"] for u in unmet["unmet_closures"]],
                         ["CL-B"])
        # 再补 CL-B 后整段具备条件
        env.inspect("I-B", [("M-B", 1)], 3000, 6000)
        self.assertTrue(_covered(env.segs(), 1000, 6000, "PENDING_ISSUE"))

    def test_02_half_open_interval_boundaries_and_unclosed_passable(self):
        env = self.env
        env.closure("CL-A", 1000, 2000)
        env.maint("M-A", "CL-A", 1000, 2000)
        env.inspect("I-A", [("M-A", 1)], 1000, 2000)
        env.ok("N-1", "NOTICE_ISSUE", {
            "notice_id": "N-1", "route_id": env.ROUTE, "start_m": 1000, "end_m": 2000})
        self.assertEqual(env.state_of(999), "UNCLOSED")
        self.assertEqual(env.state_of(1000), "OPEN")
        self.assertEqual(env.state_of(1999), "OPEN")
        self.assertEqual(env.state_of(2000), "UNCLOSED")
        # 非空半开区间与越界校验
        err = env.rej("BAD-1", "CLOSURE_SUBMIT", {
            "closure_id": "CL-Z", "route_id": env.ROUTE, "start_m": 500, "end_m": 500})
        self.assertEqual(err["type"], "ReopenRangeError")
        err = env.rej("BAD-2", "CLOSURE_SUBMIT", {
            "closure_id": "CL-Z", "route_id": env.ROUTE, "start_m": 0, "end_m": 12001})
        self.assertEqual(err["type"], "ReopenRangeError")

    # -- 维修版本与复核 --------------------------------------------------
    def test_03_correction_creates_version_and_old_evidence_not_reused(self):
        env = self.env
        env.closure("CL-A", 1000, 3000)
        env.maint("M-A", "CL-A", 1000, 3000)
        env.inspect("I-1", [("M-A", 1)], 1000, 3000)
        self.assertTrue(_covered(env.segs(), 1000, 3000, "PENDING_ISSUE"))
        # 桩号完全相同地更正为新版本：旧复核指向 v1，不能算给 v2
        env.correct("M-A", "CL-A", 1000, 3000, "CORR-1")
        self.assertTrue(_covered(env.segs(), 1000, 3000, "MISSING_EVIDENCE"))
        versions = env.center.store.query(
            "SELECT version,revoked FROM maint_versions WHERE maintenance_id='M-A' "
            "ORDER BY version")
        self.assertEqual([v["version"] for v in versions], [1, 2])
        # 明确引用 v2 后才具备条件
        env.inspect("I-2", [("M-A", 2)], 1000, 3000)
        self.assertTrue(_covered(env.segs(), 1000, 3000, "PENDING_ISSUE"))

    def test_04_inspection_requires_received_report_and_departed_plan(self):
        env = self.env
        env.closure("CL-A", 1000, 2000)
        env.maint("M-A", "CL-A", 1000, 2000)
        err = env.rej("I-X", "INSPECTION_RECORD", {
            "inspection_id": "INS-X", "route_id": env.ROUTE,
            "report_id": "REPORT-NOT-YET", "start_m": 1000, "end_m": 2000,
            "refs": [{"maintenance_id": "M-A", "maintenance_version": 1}]})
        self.assertEqual(err["type"], "ReopenNotFound")
        # 引用已撤销的维修版本被拒
        env.ok("REVOKE-M-A", "MAINT_REVOKE", {"maintenance_id": "M-A", "version": 1})
        err = env.rej("I-Y", "INSPECTION_RECORD", {
            "inspection_id": "INS-Y", "route_id": env.ROUTE,
            "report_id": "REPORT-1", "start_m": 1000, "end_m": 2000,
            "refs": [{"maintenance_id": "M-A", "maintenance_version": 1}]})
        self.assertEqual(err["type"], "ReopenStateError")

    def test_04b_revoking_latest_version_does_not_revive_old_version(self):
        env = self.env
        env.closure("CL-A", 0, 2000)
        env.maint("M-A", "CL-A", 0, 2000)
        env.correct("M-A", "CL-A", 0, 2000, "CORR-1")
        env.inspect("I-1", [("M-A", 2)], 0, 2000)
        self.assertTrue(_covered(env.segs(), 0, 2000, "PENDING_ISSUE"))
        # 撤销 v2 后，v1 虽未撤销但不是当前版本——不得复活
        env.ok("RV-2", "MAINT_REVOKE", {"maintenance_id": "M-A", "version": 2})
        self.assertTrue(_covered(env.segs(), 0, 2000, "MISSING_EVIDENCE"))
        # 再更正出 v3 并复核 v3 才重新具备条件
        env.correct("M-A", "CL-A", 0, 2000, "CORR-2")
        env.inspect("I-3", [("M-A", 3)], 0, 2000)
        self.assertTrue(_covered(env.segs(), 0, 2000, "PENDING_ISSUE"))

    def test_05_void_inspection_and_independent_duplicate_coverage(self):
        env = self.env
        env.closure("CL-A", 1000, 2000)
        env.maint("M-A", "CL-A", 1000, 2000)
        env.inspect("I-a", [("M-A", 1)], 1000, 2000)
        env.inspect("I-b", [("M-A", 1)], 1000, 2000)
        env.ok("V-1", "INSPECTION_VOID", {"inspection_id": "I-a"})
        self.assertTrue(_covered(env.segs(), 1000, 2000, "PENDING_ISSUE"))
        env.ok("V-2", "INSPECTION_VOID", {"inspection_id": "I-b"})
        self.assertTrue(_covered(env.segs(), 1000, 2000, "MISSING_EVIDENCE"))

    # -- 签发 ------------------------------------------------------------
    def test_06_issue_blocked_returns_ranges_and_unmet_closures(self):
        env = self.env
        env.closure("CL-A", 1000, 3000)
        env.closure("CL-B", 2000, 4000)
        env.maint("M-A", "CL-A", 1000, 3000)
        env.maint("M-B", "CL-B", 2000, 4000)
        env.inspect("I-A", [("M-A", 1)], 1000, 3000)
        err = env.rej("N-BAD", "NOTICE_ISSUE", {
            "notice_id": "N-BAD", "route_id": env.ROUTE,
            "start_m": 1000, "end_m": 4000})
        self.assertEqual(err["type"], "NoticeBlocked")
        self.assertEqual(err["blocked"][0]["start"], 2000)
        self.assertEqual(err["blocked"][0]["end"], 4000)
        self.assertEqual([u["closure_id"] for u in err["unmet"]], ["CL-B"])
        # 整份拒绝：区间内没有任何部分被开放
        self.assertFalse(_covered(env.segs(), 1000, 4000, "OPEN"))

    def test_07_issue_changes_passability_and_freezes_evidence(self):
        env = self.env
        env.closure("CL-A", 1000, 3000)
        env.maint("M-A", "CL-A", 1000, 3000)
        env.inspect("I-1", [("M-A", 1)], 1000, 3000)
        self.assertTrue(_covered(env.segs(), 1000, 3000, "PENDING_ISSUE"))
        env.issue("N-1", 1000, 3000)
        self.assertTrue(_covered(env.segs(), 1000, 3000, "OPEN"))
        notice = get_notice(env.center.store, "N-1")
        self.assertEqual(notice["evidence"]["maintenance_versions"][0]["version"], 1)
        self.assertEqual({r["report_id"] for r in notice["evidence"]["field_reports"]},
                         {"REPORT-1"})
        # 之后更正：公告的快照仍是 v1
        env.correct("M-A", "CL-A", 1500, 3000, "CORR-1")
        frozen = get_notice(env.center.store, "N-1")
        self.assertEqual(frozen["evidence"]["maintenance_versions"][0]["version"], 1)
        self.assertEqual(frozen["evidence"], notice["evidence"])

    # -- 部分封回 --------------------------------------------------------
    def test_08_correction_seals_only_part_of_open_route(self):
        env = self.env
        env.closure("CL-A", 0, 4000)
        env.closure("CL-B", 3000, 8000)
        env.maint("M-A", "CL-A", 0, 4000)
        env.maint("M-B1", "CL-B", 3000, 8000)
        env.maint("M-B2", "CL-B", 6000, 8000)
        env.inspect("I-1", [("M-A", 1), ("M-B1", 1), ("M-B2", 1)], 0, 8000)
        env.issue("N-1", 0, 8000)
        self.assertTrue(_covered(env.segs(), 0, 8000, "OPEN"))
        # 缩窄 M-B1 到 [3000,6000)：只有 M-B1 证明的 [3000,6000) 失去证据，
        # M-B2 覆盖的 [6000,8000) 与 CL-A 的 [0,3000) 保持开放
        env.correct("M-B1", "CL-B", 3000, 6000, "CORR-B1")
        segs = env.segs()
        self.assertTrue(_covered(segs, 0, 3000, "OPEN"))
        self.assertTrue(_covered(segs, 3000, 6000, "MISSING_EVIDENCE"))
        self.assertTrue(_covered(segs, 6000, 8000, "OPEN"))
        notice = get_notice(env.center.store, "N-1")
        self.assertEqual(notice["currently_open"], [[0, 3000], [6000, 8000]])
        self.assertEqual(notice["broken"], [{"start_m": 3000, "end_m": 6000}])
        # 补证后仍不自动开放，必须重新签发
        env.inspect("I-2", [("M-B1", 2)], 3000, 6000)
        self.assertTrue(_covered(env.segs(), 3000, 6000, "PENDING_ISSUE"))
        self.assertEqual(get_notice(env.center.store, "N-1")["currently_open"],
                         [[0, 3000], [6000, 8000]])
        env.issue("N-2", 3000, 6000)
        self.assertTrue(_covered(env.segs(), 0, 8000, "OPEN"))

    def test_09_new_closure_seals_open_position_immediately(self):
        env = self.env
        env.closure("CL-A", 0, 2000)
        env.maint("M-A", "CL-A", 0, 2000)
        env.inspect("I-1", [("M-A", 1)], 0, 2000)
        env.issue("N-1", 0, 2000)
        self.assertTrue(_covered(env.segs(), 0, 2000, "OPEN"))
        env.closure("CL-NEW", 500, 700)
        segs = env.segs()
        self.assertEqual(env.state_of(600), "MISSING_EVIDENCE")
        self.assertTrue(_covered(segs, 0, 500, "OPEN"))
        self.assertTrue(_covered(segs, 700, 2000, "OPEN"))
        # 重新签发覆盖 [0,2000) 时必须在受阻明细中点名新封闭单
        err = env.rej("N-2", "NOTICE_ISSUE", {
            "notice_id": "N-2", "route_id": env.ROUTE, "start_m": 0, "end_m": 2000})
        self.assertEqual(err["type"], "NoticeBlocked")
        self.assertIn("CL-NEW", [u["closure_id"] for u in err["unmet"]])

    # -- 批次 ------------------------------------------------------------
    def test_10_batch_atomic_and_can_reference_new_version(self):
        env = self.env
        env.closure("CL-A", 0, 2000)
        env.maint("M-A", "CL-A", 0, 2000)
        # 批次：更正产生缺口 + 同一批复核新版本；整批生效后不得误封
        batch = env.ok("B-1", "BATCH", {"actions": [
            {"kind": "MAINT_CORRECT", "payload": {
                "maintenance_id": "M-A", "closure_id": "CL-A",
                "start_m": 500, "end_m": 2000}},
            {"kind": "INSPECTION_RECORD", "payload": {
                "inspection_id": "I-BATCH", "route_id": env.ROUTE,
                "report_id": "REPORT-1", "start_m": 0, "end_m": 2000,
                "refs": [{"maintenance_id": "M-A", "maintenance_version": 2}]}},
            {"kind": "NOTICE_ISSUE", "payload": {
                "notice_id": "N-BATCH", "route_id": env.ROUTE,
                "start_m": 500, "end_m": 2000}},
        ]})
        self.assertEqual(batch["status"], "APPLIED")
        self.assertTrue(_covered(env.segs(), 500, 2000, "OPEN"))
        self.assertTrue(_covered(env.segs(), 0, 500, "MISSING_EVIDENCE"))
        # 失败批次整体回滚
        err = env.rej("B-2", "BATCH", {"actions": [
            {"kind": "MAINT_RECORD", "payload": {
                "maintenance_id": "M-GHOST", "closure_id": "CL-A",
                "start_m": 0, "end_m": 1000}},
            {"kind": "INSPECTION_RECORD", "payload": {
                "inspection_id": "I-GHOST", "route_id": env.ROUTE,
                "report_id": "REPORT-1", "start_m": 0, "end_m": 1000,
                "refs": [{"maintenance_id": "M-GHOST", "maintenance_version": 99}]}},
        ]})
        self.assertEqual(err["type"], "ReopenNotFound")
        self.assertIsNone(env.center.store.query_one(
            "SELECT 1 FROM maint_versions WHERE maintenance_id='M-GHOST'"))
        self.assertIsNone(env.center.store.query_one(
            "SELECT 1 FROM inspections WHERE inspection_id='I-GHOST'"))

    def test_10b_batch_notice_is_evaluated_on_final_batch_state(self):
        env = self.env
        env.closure("CL-A", 0, 2000)
        env.maint("M-A", "CL-A", 0, 2000)
        env.inspect("I-1", [("M-A", 1)], 0, 2000)
        # 签发请求写在更正/复核之前，但整批按生效后的最终状态评估
        batch = env.ok("B-ORDER", "BATCH", {"actions": [
            {"kind": "NOTICE_ISSUE", "payload": {
                "notice_id": "N-ORDER", "route_id": env.ROUTE,
                "start_m": 0, "end_m": 2000}},
            {"kind": "MAINT_CORRECT", "payload": {
                "maintenance_id": "M-A", "closure_id": "CL-A",
                "start_m": 0, "end_m": 2000}},
            {"kind": "INSPECTION_RECORD", "payload": {
                "inspection_id": "I-ORDER", "route_id": env.ROUTE,
                "report_id": "REPORT-1", "start_m": 0, "end_m": 2000,
                "refs": [{"maintenance_id": "M-A", "maintenance_version": 2}]}},
        ]})
        self.assertEqual(batch["status"], "APPLIED")
        self.assertTrue(_covered(env.segs(), 0, 2000, "OPEN"))
        notice = get_notice(env.center.store, "N-ORDER")
        self.assertEqual(notice["broken"], [])
        self.assertEqual(
            [x["version"] for x in notice["evidence"]["maintenance_versions"]], [2])

    def test_11_batch_internal_gap_does_not_seal(self):
        env = self.env
        env.closure("CL-A", 0, 2000)
        env.maint("M-A", "CL-A", 0, 2000)
        env.inspect("I-1", [("M-A", 1)], 0, 2000)
        env.issue("N-1", 0, 2000)
        # 同一批次：先更正产生缺口，再补新版本证据 → 最终状态完整，不应封回
        env.ok("B-3", "BATCH", {"actions": [
            {"kind": "MAINT_CORRECT", "payload": {
                "maintenance_id": "M-A", "closure_id": "CL-A",
                "start_m": 0, "end_m": 2000}},
            {"kind": "INSPECTION_RECORD", "payload": {
                "inspection_id": "I-2", "route_id": env.ROUTE,
                "report_id": "REPORT-1", "start_m": 0, "end_m": 2000,
                "refs": [{"maintenance_id": "M-A", "maintenance_version": 2}]}},
        ]})
        self.assertTrue(_covered(env.segs(), 0, 2000, "OPEN"))
        self.assertEqual(get_notice(env.center.store, "N-1")["broken"], [])

    # -- 幂等/重启/重建 ---------------------------------------------------
    def test_12_idempotent_resend_and_conflict(self):
        env = self.env
        env.closure("CL-A", 0, 2000)
        env.maint("M-A", "CL-A", 0, 2000)
        env.inspect("I-1", [("M-A", 1)], 0, 2000)
        first = env.issue("N-1", 0, 2000)
        second = env.issue("N-1", 0, 2000)
        self.assertEqual(first, second)
        self.assertEqual(env.center.store.query_one(
            "SELECT COUNT(*) c FROM reopen_notices WHERE notice_id='N-1'")["c"], 1)
        # 不同操作号签同一公告号：编号唯一，返回明确的拒绝
        dup = env.rej("N-1-different", "NOTICE_ISSUE", {
            "notice_id": "N-1", "route_id": env.ROUTE, "start_m": 0, "end_m": 2000})
        self.assertEqual(dup["type"], "ReopenConflict")
        # 同一操作号改内容被拒
        first_req = {"request_id": "N-N-1", "kind": "NOTICE_ISSUE",
                     "payload": {"notice_id": "N-1", "route_id": env.ROUTE,
                                 "start_m": 0, "end_m": 2000}}
        with self.assertRaises(OpIdConflict):
            env.center.reopen_request({
                **first_req,
                "payload": {"notice_id": "N-1", "route_id": env.ROUTE,
                            "start_m": 0, "end_m": 3000}})
        # 被拒绝的请求也按操作号原样重送
        env.closure("CL-GAP", 5000, 6000)
        bad1 = env.rej("BAD-N", "NOTICE_ISSUE", {
            "notice_id": "N-X", "route_id": env.ROUTE, "start_m": 0, "end_m": 12000})
        bad2 = env.rej("BAD-N", "NOTICE_ISSUE", {
            "notice_id": "N-X", "route_id": env.ROUTE, "start_m": 0, "end_m": 12000})
        self.assertEqual(bad1, bad2)
        self.assertEqual(bad1["type"], "NoticeBlocked")

    def test_13_restart_reads_old_notice_and_continues(self):
        env = self.env
        env.closure("CL-A", 2000, 4000)
        env.maint("M-A", "CL-A", 2000, 4000)
        env.inspect("I-1", [("M-A", 1)], 2000, 4000)
        env.issue("N-1", 2000, 4000)
        env.correct("M-A", "CL-A", 2500, 4000, "CORR-1")
        snapshot = get_notice(env.center.store, "N-1")
        env.center.close()
        revived = CenterNode(env.root / "nodes" / "center")
        try:
            self.assertEqual(get_notice(revived.store, "N-1"), snapshot)
            revived_segs = [(s["start_m"], s["end_m"], s["state"])
                            for s in route_status(revived.store, env.ROUTE)["segments"]]
            # v2 缩窄到 [2500,4000)：[2000,2500) 不再有任何维修，[2500,4000) 缺证
            self.assertTrue(_covered(revived_segs, 2000, 4000, "MISSING_EVIDENCE"))
            # 重启后可继续办理：补引 v2 的复核，再重新签发
            revived.reopen_request({
                "request_id": "I-2", "kind": "INSPECTION_RECORD",
                "payload": {"inspection_id": "I-2", "route_id": env.ROUTE,
                            "report_id": "REPORT-1", "start_m": 2500, "end_m": 4000,
                            "refs": [{"maintenance_id": "M-A",
                                      "maintenance_version": 2}]}})
            result = revived.reopen_request({
                "request_id": "N-2", "kind": "NOTICE_ISSUE",
                "payload": {"notice_id": "N-2", "route_id": env.ROUTE,
                            "start_m": 2500, "end_m": 4000}})
            self.assertEqual(result["status"], "APPLIED")
        finally:
            revived.close()

    def test_14_rebuild_from_journal_matches_reopen_state(self):
        env = self.env
        env.closure("CL-A", 1000, 3000)
        env.maint("M-A", "CL-A", 1000, 3000)
        env.inspect("I-1", [("M-A", 1)], 1000, 3000)
        env.issue("N-1", 1000, 3000)
        env.correct("M-A", "CL-A", 2000, 3000, "CORR-1")
        env.center.close()
        from patrol_quota.replay import rebuild_node
        from patrol_quota.journal import Journal
        from patrol_quota import crypto
        src = env.root / "nodes" / "center"
        key = crypto.key_from_hex((src / "keys" / "self.key").read_text())
        rebuilt_store = rebuild_node(src, env.root / "rebuild" / "center")
        rebuilt_store.close()
        rebuilt = NodeStore(env.root / "rebuild" / "center" / "state.db")
        try:
            live = NodeStore(env.root / "nodes" / "center" / "state.db")
            try:
                self.assertEqual(
                    route_status(rebuilt, env.ROUTE)["segments"],
                    route_status(live, env.ROUTE)["segments"])
                self.assertEqual(get_notice(rebuilt, "N-1"),
                                 get_notice(live, "N-1"))
            finally:
                live.close()
        finally:
            rebuilt.close()

    # -- CLI -------------------------------------------------------------
    def test_15_cli_route_and_notice(self):
        env = self.env
        env.closure("CL-A", 1000, 3000)
        env.maint("M-A", "CL-A", 1000, 3000)
        env.inspect("I-1", [("M-A", 1)], 1000, 3000)
        env.issue("N-1", 1000, 3000)
        env.center.close()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = query_main(["route", env.ROUTE, "--root", str(env.root)])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("已开放", out)
        self.assertIn("[  1000,  3000)", out)
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = query_main(["notice", "N-1", "--root", str(env.root)])
        self.assertEqual(rc2, 0)
        out2 = buf2.getvalue()
        self.assertIn("M-A v1", out2)
        self.assertIn("REPORT-1", out2)


class ReopenConcurrencyTests(unittest.TestCase):
    """并发签发/证据变更：读写都应是某个完整处理顺序的结果。"""

    def setUp(self):
        self.env = ReopenEnv()

    def tearDown(self):
        try:
            self.env.center.close()
        except Exception:
            pass
        self.env._tmp.cleanup()

    def test_16_concurrent_issues_produce_whole_notices_only(self):
        env = self.env
        env.closure("CL-A", 0, 4000)
        env.closure("CL-B", 4000, 8000)
        env.maint("M-A", "CL-A", 0, 4000)
        env.maint("M-B", "CL-B", 4000, 8000)
        env.inspect("I-1", [("M-A", 1), ("M-B", 1)], 0, 8000)
        violations = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    status = route_status(env.center.store, env.ROUTE)
                except Exception as exc:  # noqa: BLE001
                    violations.append(f"reader error: {exc}")
                    return
                segs = [(s["start_m"], s["end_m"]) for s in status["segments"]]
                if segs[0][0] != 0 or segs[-1][1] != 12000:
                    violations.append(f"not a partition: {segs}")
                    return
                for (a, b), (c, d) in zip(segs, segs[1:]):
                    if b != c:
                        violations.append(f"gap/overlap: {segs}")
                        return
                for notice_id, in env.center.store.query(
                        "SELECT notice_id FROM reopen_notices"):
                    notice = get_notice(env.center.store, notice_id)
                    if not notice["evidence"]["closures"]:
                        violations.append(f"half notice: {notice_id}")
                        return

        reader_thread = threading.Thread(target=reader, daemon=True)
        reader_thread.start()
        try:
            def issue(i):
                return env.center.reopen_request({
                    "request_id": f"CONC-{i}", "kind": "NOTICE_ISSUE",
                    "payload": {"notice_id": f"NC-{i}", "route_id": env.ROUTE,
                                "start_m": 0, "end_m": 8000}})

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = [f.result() for f in
                           [pool.submit(issue, i) for i in range(8)]]
        finally:
            stop.set()
            reader_thread.join(timeout=5)
        self.assertEqual(violations, [])
        self.assertTrue(all(r["status"] == "APPLIED" for r in results), results)
        self.assertEqual(env.center.store.query_one(
            "SELECT COUNT(*) c FROM reopen_notices")["c"], 8)
        self.assertTrue(_covered(env.segs(), 0, 8000, "OPEN"))
        # 每个公告都有完整证据
        for row in env.center.store.query("SELECT notice_id FROM reopen_notices"):
            notice = get_notice(env.center.store, row["notice_id"])
            proofs = [p for c in notice["evidence"]["closures"] for p in c["proofs"]]
            self.assertEqual(len(proofs), 2)

    def test_17_concurrent_evidence_change_is_serialized(self):
        env = self.env
        env.closure("CL-A", 0, 2000)
        env.maint("M-A", "CL-A", 0, 2000)
        env.inspect("I-1", [("M-A", 1)], 0, 2000)
        env.issue("N-1", 0, 2000)
        # 并发作废/更正：最终状态必须等于某个串行顺序的结果，且公告封回
        # 只可能记录一次、不会因并发重复插入
        def void(i):
            return env.req(f"V-CONC-{i}", "INSPECTION_VOID", {"inspection_id": "I-1"})

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = [f.result() for f in [pool.submit(void, i) for i in range(6)]]
        statuses = sorted(r["status"] for r in results)
        self.assertEqual(statuses, ["APPLIED"] + ["REJECTED"] * 5)
        self.assertTrue(_covered(env.segs(), 0, 2000, "MISSING_EVIDENCE"))
        self.assertEqual(get_notice(env.center.store, "N-1")["currently_open"], [])
        self.assertEqual(env.center.store.query_one(
            "SELECT COUNT(*) c FROM notice_breaks WHERE notice_id='N-1'")["c"], 1)


class ReopenIntegratedScenarioTests(unittest.TestCase):
    """在原巡护剧本之上跑复通剧本，确认两套流程互不干扰。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="reopen-integrated-")
        cls.root = Path(cls._tmp.name) / "demo"
        cls.rep = Reporter(echo=False)
        cls.base = run_full_scenario(cls.root, cls.rep)
        cls.base_checks = len(cls.rep.checks)
        cls.reopen = run_reopen_scenario(cls.root, cls.rep)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_18_no_check_failures(self):
        failed = [c.name for c in self.rep.checks if not c.ok]
        self.assertEqual(failed, [])
        self.assertGreater(len(self.rep.checks) - self.base_checks, 15)

    def test_19_quota_accounting_unchanged(self):
        store = NodeStore(self.root / "nodes" / "center" / "state.db")
        try:
            from patrol_quota.ledger import balance_sheet
            from patrol_quota.config import DAY
            snap = balance_sheet(store, DAY)
            self.assertEqual(snap["cap"], 10)
            self.assertEqual(snap["held_active"], 8)
        finally:
            store.close()

    def test_20_reopen_rebuild_after_scenario(self):
        report = verify_and_rebuild(self.root)
        self.assertTrue(report.all_ok, "\n".join(report.lines))
        rebuilt = NodeStore(self.root / "rebuild" / "center" / "state.db")
        live = NodeStore(self.root / "nodes" / "center" / "state.db")
        try:
            self.assertEqual(route_status(rebuilt, "RT-SOUTH-01")["segments"],
                             route_status(live, "RT-SOUTH-01")["segments"])
            self.assertEqual(get_notice(rebuilt, "N-1"), get_notice(live, "N-1"))
        finally:
            rebuilt.close()
            live.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
