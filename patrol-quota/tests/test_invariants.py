"""端到端不变量测试：在临时目录中跑完整剧本，独立核验所有关键承诺。

运行：
  cd /workspace/patrol-quota
  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from patrol_quota.config import (
    CAP_NEXT_TIGHTENED, CAP_TODAY, DAY, DAY_NEXT, RETURN_A_001,
    STATION_A, STATION_B, STATION_C, TICKET_A, TICKET_B, TICKET_C, TRANSFER_AC,
)
from patrol_quota.ledger import balance_sheet, plan_detail
from patrol_quota.query import main as query_main
from patrol_quota.replay import build_return_replay_lines, verify_and_rebuild, verify_journals
from patrol_quota.report import Reporter
from patrol_quota.scenario import run_full_scenario
from patrol_quota.store import NodeStore


class FullScenarioTests(unittest.TestCase):
    root: Path
    rep: Reporter

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="patrol-quota-test-")
        cls.root = Path(cls._tmp.name) / "demo"
        cls.rep = Reporter(echo=False)
        cls.result = run_full_scenario(cls.root, cls.rep)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def center(self) -> NodeStore:
        return NodeStore(self.root / "nodes" / "center" / "state.db")

    def test_01_all_scenario_checks_passed(self) -> None:
        self.assertGreaterEqual(len(self.rep.checks), 30)
        failed = [c for c in self.rep.checks if not c.ok]
        self.assertEqual(failed, [], f"失败验收项: {[c.name for c in failed]}")

    def test_02_two_independent_local_databases(self) -> None:
        a_db = self.root / "nodes" / "st-a" / "state.db"
        b_db = self.root / "nodes" / "st-b" / "state.db"
        c_db = self.root / "nodes" / "st-c" / "state.db"
        center_db = self.root / "nodes" / "center" / "state.db"
        for p in (a_db, b_db, c_db, center_db):
            self.assertTrue(p.exists(), p)
        self.assertNotEqual(a_db.resolve(), b_db.resolve())
        # 不同文件（不同 inode），且 A/B 目录下没有任何指向对方目录的共享文件
        self.assertNotEqual(a_db.stat().st_ino, b_db.stat().st_ino)
        for sub in ("journal/ops.jsonl", "keys/self.key", "paper"):
            self.assertTrue((self.root / "nodes" / "st-a" / sub).exists()
                           if sub != "paper" else (self.root / "nodes" / "st-a" / sub).is_dir())
            self.assertTrue((self.root / "nodes" / "st-b" / sub).exists()
                           if sub != "paper" else (self.root / "nodes" / "st-b" / sub).is_dir())
        # 目录树互不重叠（按路径组件判断，避免临时目录名恰好含 "st-a" 子串）
        self.assertNotIn(self.root / "nodes" / "st-a", b_db.parents)
        self.assertNotIn(self.root / "nodes" / "st-b", a_db.parents)

    def test_03_quota_never_exceeds_cap_at_any_snapshot(self) -> None:
        for snap in self.result.snapshots:
            if snap.get("cap") is not None:
                self.assertLessEqual(
                    snap["held_active"], snap["cap"],
                    f"步骤 {snap['step']} 超限: {snap['held_active']}>{snap['cap']}")
                for tid, t in snap["tickets"].items():
                    self.assertGreaterEqual(t["active"], 0, f"{tid} 负占用")
        final = balance_sheet(self.center(), DAY)
        self.assertEqual(final["cap"], CAP_TODAY)
        self.assertEqual(final["held_active"], 8)
        self.assertEqual(final["free"], 2)

    def test_04_a_and_b_each_committed_four_offline(self) -> None:
        store = self.center()
        ta = store.query_one("SELECT * FROM tickets WHERE ticket_id=?", (TICKET_A,))
        tb = store.query_one("SELECT * FROM tickets WHERE ticket_id=?", (TICKET_B,))
        self.assertEqual(ta["units_granted"], 4)
        self.assertEqual(tb["units_granted"], 4)
        # 预领操作均为中心在连通时签发
        self.assertEqual(ta["basis"], "PRECLAIM")
        self.assertEqual(tb["basis"], "PRECLAIM")
        # A 站本地库也持有 4 单位凭证
        a_store = NodeStore(self.root / "nodes" / "st-a" / "state.db")
        try:
            la = a_store.query_one("SELECT units_granted,units_returned FROM tickets WHERE ticket_id=?",
                                   (TICKET_A,))
            self.assertEqual((la["units_granted"], la["units_returned"]), (4, 1))
        finally:
            a_store.close()

    def test_05_return_one_and_transfer_to_c_chain(self) -> None:
        store = self.center()
        ret = store.query_one("SELECT * FROM returns WHERE return_id=?", (RETURN_A_001,))
        self.assertIsNotNone(ret)
        self.assertEqual(ret["units"], 1)
        self.assertEqual(ret["status"], "APPLIED")
        self.assertEqual(ret["plan_id"], "JH-20261202-A003")
        tc = store.query_one("SELECT * FROM tickets WHERE ticket_id=?", (TICKET_C,))
        self.assertEqual(tc["units_granted"], 1)
        self.assertEqual(tc["basis"], "TRANSFER")
        self.assertEqual(tc["source_return_id"], RETURN_A_001)
        self.assertEqual(tc["transfer_id"], TRANSFER_AC)
        snap = balance_sheet(store, DAY)
        self.assertEqual(snap["tickets"][TICKET_A]["active"], 3)
        self.assertEqual(snap["tickets"][TICKET_B]["active"], 4)
        self.assertEqual(snap["tickets"][TICKET_C]["active"], 1)
        self.assertEqual(snap["tickets"][TICKET_C]["source_return_id"], RETURN_A_001)
        self.assertEqual(snap["held_active"], 8)
        # 关键反 11：cap 始终 10，归还只是冲销已有预领
        self.assertEqual(snap["cap"], 10)

    def test_06_return_response_replay_is_idempotent_and_not_eleven(self) -> None:
        rep = build_return_replay_lines(self.root)
        self.assertTrue(rep.all_ok, msg="\n".join(rep.lines))
        text = rep.text
        self.assertIn("MSG-RET-ACK-001", text)
        self.assertIn("DUP_MESSAGE", text)
        self.assertIn("pool = cap(10) + ack.units(1) = 11", text)  # 反例被显式记录
        self.assertIn("held_active = 8 <= cap = 10", text)
        # 捕获的响应文件本身存在且签名结构完整
        ack = json.loads((self.root / "network" / "messages" / "MSG-RET-ACK-001.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(ack["kind"], "RETURN_ACK")
        self.assertIn("sig", ack["payload"])

    def test_07_b_original_credential_departure_still_valid(self) -> None:
        center = self.center()
        bplan = center.query_one("SELECT status,actual_units,ticket_id FROM plans WHERE plan_id=?",
                                 ("JH-20261202-B001",))
        self.assertEqual(bplan["status"], "DEPARTED")
        self.assertEqual(bplan["actual_units"], 4)
        self.assertEqual(bplan["ticket_id"], TICKET_B)
        b_store = NodeStore(self.root / "nodes" / "st-b" / "state.db")
        try:
            blocal = b_store.query_one("SELECT status,actual_units FROM plans WHERE plan_id=?",
                                       ("JH-20261202-B001",))
            self.assertEqual(blocal["status"], "DEPARTED")
            self.assertEqual(blocal["actual_units"], 4)
            tb = b_store.query_one("SELECT units_returned FROM tickets WHERE ticket_id=?",
                                   (TICKET_B,))
            self.assertEqual(tb["units_returned"], 0)  # B 的份额从未被归还/转拨
        finally:
            b_store.close()

    def test_08_concurrent_recovery_creates_no_extra_share(self) -> None:
        store = self.center()
        batches = store.query("SELECT batch_id FROM ingested_batches")
        batch_ids = [r["batch_id"] for r in batches]
        self.assertIn("BATCH-B-01", batch_ids)
        self.assertEqual(batch_ids.count("BATCH-B-01"), 1)
        n_plans = store.query_one("SELECT COUNT(*) c FROM plans WHERE plan_id=?",
                                  ("JH-20261202-B001",))["c"]
        n_dep = store.query_one(
            "SELECT COUNT(*) c FROM plan_events WHERE plan_id=? AND kind='DEPARTURE_REGISTERED'",
            ("JH-20261202-B001",))["c"]
        self.assertEqual(n_plans, 1)
        self.assertEqual(n_dep, 1)
        # 中心日志中 B 批次包装操作只有一条
        center_journal = (self.root / "nodes" / "center" / "journal" / "ops.jsonl").read_text(
            encoding="utf-8")
        self.assertEqual(center_journal.count('"op_id": "OP-BATCH-BATCH-B-01"'), 1)
        snap = balance_sheet(store, DAY)
        self.assertEqual(snap["held_active"], 8)

    def test_09_late_field_report_preserved_after_restarts(self) -> None:
        store = self.center()
        a1 = store.query_one("SELECT status,report_id,report_event_ts,report_summary FROM plans "
                             "WHERE plan_id=?", ("JH-20261202-A001",))
        self.assertEqual(a1["status"], "REPORTED")
        self.assertEqual(a1["report_id"], "FR-A001-01")
        self.assertEqual(a1["report_event_ts"], "09:32")  # 现场时间早于入库时间
        self.assertIn("落石", a1["report_summary"])
        report_file = self.root / "nodes" / "st-a" / "paper" / "JH-20261202-A001.report.txt"
        self.assertTrue(report_file.exists())
        capture = (self.root / "network" / "capture.jsonl").read_text(encoding="utf-8")
        self.assertIn("MSG_DELAY_QUEUED", capture)
        self.assertIn("MSG_DELAY_DELIVER", capture)
        self.assertIn("MSG-SYNC-BATCH-A-02", capture)

    def test_10_journal_chains_and_rebuild_equivalence(self) -> None:
        reports = verify_journals(self.root)
        self.assertTrue(all(r["ok"] for r in reports),
                        msg=json.dumps([r["errors"] for r in reports], ensure_ascii=False))
        rep = verify_and_rebuild(self.root)
        self.assertTrue(rep.all_ok, msg="\n".join(rep.lines))

    def test_11_next_day_cap_tightening_day_isolation(self) -> None:
        store = self.center()
        today = store.query_one("SELECT cap FROM caps WHERE day=?", (DAY,))
        nxt = store.query_one("SELECT cap FROM caps WHERE day=?", (DAY_NEXT,))
        self.assertEqual(today["cap"], CAP_TODAY)
        self.assertEqual(nxt["cap"], CAP_NEXT_TIGHTENED)
        next_snap = balance_sheet(store, DAY_NEXT)
        self.assertEqual(next_snap["held_active"], 0)
        next_plans = store.query("SELECT COUNT(*) c FROM plans WHERE day=?", (DAY_NEXT,))[0]["c"]
        self.assertEqual(next_plans, 0)
        # 尝试跨日改挂在领域层被拒
        from patrol_quota.config import DayBoundaryError
        from patrol_quota.nodes import CenterNode
        center = CenterNode(self.root / "nodes" / "center")
        try:
            with self.assertRaises(DayBoundaryError):
                center.reject_day_reassignment("JH-20261202-A001", DAY_NEXT)
        finally:
            center.close()

    def test_12_plan_detail_chain_by_plan_number(self) -> None:
        store = self.center()
        detail = plan_detail(store, "JH-20261202-A003")
        self.assertIsNotNone(detail)
        kinds = [e["kind"] for e in detail["events"]]
        self.assertIn("BRIEF_ISSUED", kinds)
        self.assertIn("BRIEF_CORRECTED", kinds)
        self.assertEqual(detail["return"]["return_id"], RETURN_A_001)
        self.assertEqual(detail["transfer_ticket"]["ticket_id"], TICKET_C)

    def test_13_paper_briefs_written_per_station(self) -> None:
        a_paper = self.root / "nodes" / "st-a" / "paper"
        b_paper = self.root / "nodes" / "st-b" / "paper"
        c_paper = self.root / "nodes" / "st-c" / "paper"
        self.assertTrue((a_paper / "JH-20261202-A001.brief.txt").exists())
        self.assertIn("出发登记", (a_paper / "JH-20261202-A001.brief.txt").read_text("utf-8"))
        self.assertTrue((a_paper / "JH-20261202-A003.correction.txt").exists())
        b_text = (b_paper / "JH-20261202-B001.brief.txt").read_text("utf-8")
        self.assertIn("JH-20261202-B001", b_text)
        self.assertIn("240 分钟", b_text)
        self.assertTrue((c_paper / "JH-20261202-C001.report.txt").exists())

    def test_14_network_capture_records_partition_timeline(self) -> None:
        events = [json.loads(line) for line in
                  (self.root / "network" / "capture.jsonl").read_text(encoding="utf-8").splitlines()]
        downs = [(e["node"], e["clock"]) for e in events if e["event"] == "LINK_DOWN"]
        ups = [(e["node"], e["clock"]) for e in events if e["event"] == "LINK_UP"]
        self.assertIn((STATION_A, "07:15"), downs)
        self.assertIn((STATION_B, "07:15"), downs)
        self.assertIn((STATION_A, "09:40"), ups)
        self.assertIn((STATION_B, "10:45"), ups)
        # 关键消息信封均落盘
        for mid in ("MSG-RET-REQ-001", "MSG-RET-ACK-001", "MSG-TKT-ST-A", "MSG-TKT-ST-B",
                    "MSG-TKT-ST-C", "MSG-SYNC-BATCH-B-01"):
            self.assertTrue((self.root / "network" / "messages" / f"{mid}.json").exists(), mid)

    def test_15_query_cli_plan_and_commitments(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = query_main(["plan", "JH-20261202-A003", "--root", str(self.root)])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("RET-A-001", out)
        self.assertIn("TKT-ST-C-20261202", out)
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = query_main(["commitments", "--day", DAY, "--csv", "--root", str(self.root)])
        self.assertEqual(rc2, 0)
        self.assertIn("JH-20261202-B001", buf2.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
