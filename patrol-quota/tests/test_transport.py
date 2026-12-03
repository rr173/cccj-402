"""接力运输、交接凭据、断链回执与道路失效不变量测试。"""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path

from patrol_quota.network import Clock, NetworkSim
from patrol_quota.nodes import CenterNode
from patrol_quota.report import Reporter
from patrol_quota.transport import (
    CRED_ARRIVED,
    CRED_ISSUED,
    CRED_UNSHIPPED,
    LEG_ARRIVED,
    LEG_CREDENTIALED,
    LEG_INVALIDATED,
    LEG_RESERVED,
    LEG_UNSHIPPED,
    OBJECT_DELIVERED,
    OBJECT_PENDING,
    TransportError,
    TransportStation,
    TransportValidation,
    render_board,
)
from patrol_quota.transport_cli import main as transport_cli_main
from patrol_quota.transport_scenario import run_transport_scenario


class TransportEnv:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="transport-test-")
        self.root = Path(self.tmp.name) / "run"
        self.center = CenterNode(self.root / "nodes" / "center")
        self.svc = self.center.transport
        self.svc.advance_to(0)

    def route(self, route_id="R1", start=0, end=10000, name="测试路线"):
        return self.svc.register_route(request_id=f"R-{route_id}", route_id=route_id,
                                      name=name, start_m=start, end_m=end)

    def shift(self, shift_id, origin="ST-A", destination="ST-B", depart=100,
              arrive=200, capacity=2, route_id="R1", start=0, end=10000):
        return self.svc.register_shift(
            request_id=f"S-{shift_id}", shift_id=shift_id, origin_station=origin,
            destination_station=destination, depart_min=depart, arrive_min=arrive,
            capacity=capacity, route_id=route_id, start_m=start, end_m=end)

    def obj(self, object_id="O1", origin="ST-A", destination="ST-C", available=0,
            deadline=500, priority=1, **kwargs):
        return self.svc.register_object(
            request_id=f"O-{object_id}", object_id=object_id,
            origin_station=origin, destination_station=destination,
            available_min=available, deadline_min=deadline, priority=priority, **kwargs)

    def schedule(self, request_id="SCHED", object_ids=None):
        return self.svc.schedule(request_id=request_id, object_ids=object_ids)

    def leg(self, object_id, shift_id):
        return self.center.store.query_one(
            "SELECT * FROM tr_legs WHERE object_id=? AND shift_id=? "
            "ORDER BY leg_no DESC LIMIT 1", (object_id, shift_id))

    def credential(self, credential_id="C1", object_id="O1", **kwargs):
        return self.svc.issue_credential(credential_id=credential_id, object_id=object_id,
                                        request_id=f"REQ-{credential_id}", **kwargs)

    def restart_center(self):
        self.center.close()
        self.center = CenterNode(self.root / "nodes" / "center")
        self.svc = self.center.transport
        return self.svc

    def close(self):
        try:
            self.center.close()
        except Exception:
            pass
        self.tmp.cleanup()


class TransportCoreTests(unittest.TestCase):
    def setUp(self):
        self.env = TransportEnv()

    def tearDown(self):
        self.env.close()

    def test_01_registration_validates_domain_rules(self):
        env = self.env
        env.route()
        with self.assertRaises(TransportValidation):
            env.shift("BAD-TIME", depart=200, arrive=200)
        with self.assertRaises(TransportValidation):
            env.shift("BAD-STATION", origin="A", destination="A")
        with self.assertRaises(TransportValidation):
            env.shift("BAD-CAP", capacity=0)
        from patrol_quota.transport import TransportNotFound
        with self.assertRaises(TransportNotFound):
            env.shift("UNKNOWN-ROUTE", route_id="NOPE")
        with self.assertRaises(TransportValidation):
            env.obj("BAD-DEADLINE", available=300, deadline=200)

    def test_02_fastest_relay_and_same_minute_connection(self):
        env = self.env
        env.route()
        env.shift("S1", "ST-A", "ST-B", 100, 200, 2)
        env.shift("S2", "ST-B", "ST-C", 200, 300, 2)  # 到达同一分钟可接
        env.shift("A1", "ST-A", "ST-B", 110, 210, 2)
        env.shift("A2", "ST-B", "ST-C", 210, 320, 2)
        env.obj("O1", available=0, deadline=400, priority=1)
        result = env.schedule()
        self.assertEqual(result["included"], ["O1"])
        self.assertEqual(result["plans"]["O1"]["shift_ids"], ["S1", "S2"])
        self.assertEqual(result["plans"]["O1"]["final_arrive_min"], 300)
        board = env.svc.board()
        s1 = next(s for s in board["shifts"] if s["shift_id"] == "S1")
        self.assertEqual((s1["used_seats"], s1["free_seats"]), (1, 1))

    def test_03_current_clock_excludes_earlier_departure_but_allows_equal_minute(self):
        env = self.env
        env.route()
        env.shift("PAST", "ST-A", "ST-C", 90, 120, 2)
        env.shift("NOW", "ST-A", "ST-C", 100, 130, 2)
        env.obj("O1", available=0, deadline=200)
        env.svc.advance_to(100)
        result = env.schedule()
        self.assertEqual(result["plans"]["O1"]["shift_ids"], ["NOW"])
        env.svc.advance_to(101)
        # 新排程时 NOW 已早于当前分钟，PAST/NOW 都不可选
        result2 = env.schedule(request_id="SCHED-2")
        self.assertEqual(result2["included"], [])
        self.assertEqual(result2["skipped"][0]["reason"], "NO_FEASIBLE_ON_TIME_RELAY")

    def test_04_tie_break_final_arrival_then_shift_id_sequence(self):
        env = self.env
        env.route()
        # 注册顺序 B 在前，但同到达分钟时编号序列 A 更小
        env.shift("SH-B", "ST-A", "ST-C", 100, 200, 2)
        env.shift("SH-A", "ST-A", "ST-C", 100, 200, 2)
        env.obj("O1", deadline=300)
        result = env.schedule()
        self.assertEqual(result["plans"]["O1"]["shift_ids"], ["SH-A"])

    def test_05_priority_order_and_capacity_allocation(self):
        env = self.env
        env.route()
        env.shift("FAST", "ST-A", "ST-C", 100, 200, 1)
        env.shift("SLOW", "ST-A", "ST-C", 110, 260, 2)
        env.obj("HIGH", priority=10, deadline=400)
        env.obj("LOW", priority=5, deadline=400)
        result = env.schedule()
        self.assertEqual(result["included"], ["HIGH", "LOW"])
        self.assertEqual(result["plans"]["HIGH"]["shift_ids"], ["FAST"])
        self.assertEqual(result["plans"]["LOW"]["shift_ids"], ["SLOW"])
        board = env.svc.board()
        fast = next(s for s in board["shifts"] if s["shift_id"] == "FAST")
        slow = next(s for s in board["shifts"] if s["shift_id"] == "SLOW")
        self.assertEqual(fast["used_seats"], 1)
        self.assertEqual(slow["used_seats"], 1)

    def test_06_joint_replan_can_move_previous_unissued_object_to_fit_later(self):
        env = self.env
        env.route()
        # 公共末段 S2 容量 1；H 走主链时占用 S2，L 若用另一首段也必须接 S2。
        # 联合排程把 H 调到稍慢但不共享 S2 的直接班次 H-ALT，使 L 走主链。
        env.shift("H-FIRST", "ST-A", "ST-B", 100, 200, 1)
        env.shift("SHARED-LAST", "ST-B", "ST-C", 200, 300, 1)
        env.shift("H-DIRECT", "ST-A", "ST-C", 105, 280, 1)
        env.obj("H", priority=10, deadline=400)
        env.obj("L", priority=5, deadline=400)
        result = env.schedule()
        self.assertEqual(result["included"], ["H", "L"])
        self.assertEqual(result["plans"]["H"]["shift_ids"], ["H-DIRECT"])
        self.assertEqual(result["plans"]["L"]["shift_ids"], ["H-FIRST", "SHARED-LAST"])
        self.assertEqual(env.leg("H", "H-DIRECT")["status"], LEG_RESERVED)
        self.assertEqual(env.leg("L", "H-FIRST")["status"], LEG_RESERVED)
        self.assertEqual(env.leg("L", "SHARED-LAST")["status"], LEG_RESERVED)

    def test_07_credential_requires_current_next_conditions_and_is_idempotent(self):
        env = self.env
        env.route()
        env.shift("S1", "ST-A", "ST-B", 100, 200, 2)
        env.shift("S2", "ST-B", "ST-C", 200, 300, 2)
        env.obj("O1", available=0, deadline=400)
        env.schedule()
        env.svc.advance_to(90)
        s2_leg = env.center.store.query_one(
            "SELECT leg_id FROM tr_legs WHERE object_id='O1' AND shift_id='S2'")["leg_id"]
        with self.assertRaises(TransportError):
            env.svc.issue_credential(
                credential_id="C-LATER", object_id="O1", leg_id=s2_leg,
                request_id="REQ-LATER")
        # 早于可交运? object ready=0, but current before departure okay; issue allowed at 90.
        cred = env.credential("C1")
        self.assertEqual(cred["shift_id"], "S1")
        self.assertEqual(env.leg("O1", "S1")["status"], LEG_CREDENTIALED)
        # 同一凭据号重放返回原凭据，不重复改状态
        cred2 = env.credential("C1")
        self.assertEqual(cred2["credential_id"], "C1")
        self.assertEqual(center_count(env.center, "tr_credentials"), 1)
        # 未结清时不能签第二张
        with self.assertRaises(TransportError):
            env.svc.issue_credential(credential_id="C2", object_id="O1",
                                     request_id="REQ-C2")
        # 时钟过出发后不能给尚未签发的新腿签发（此处 S1 已签发，仍可查询）
        env.svc.advance_to(101)
        self.assertEqual(len(env.svc.outstanding_credentials()), 1)

    def test_08_credential_rejects_past_departure_and_closed_road(self):
        # 预留超过出发分钟仍未签发：时钟清扫后没有可签腿。
        env = self.env
        env.route()
        env.shift("S1", "ST-A", "ST-C", depart=100, arrive=200, capacity=2)
        env.obj("O1", origin="ST-A", destination="ST-C", deadline=400)
        env.schedule()
        env.svc.advance_to(101)
        with self.assertRaises(TransportError):
            env.credential("C1")

        # 道路封闭且区间不全段可通行：即使时间未过也拒绝签发。
        env2 = TransportEnv()
        try:
            env2.route()
            env2.shift("S1", "ST-A", "ST-C", depart=100, arrive=200)
            env2.obj("O1", origin="ST-A", destination="ST-C", deadline=400)
            env2.schedule()
            env2.svc.advance_to(90)
            env2.svc.register_road_block(
                block_id="B1", route_id="R1", start_m=0, end_m=10000, reason="封闭")
            with self.assertRaises(TransportError):
                env2.credential("C1")
        finally:
            env2.close()

    def test_09_arrival_receipt_advances_handover_and_retains_seat(self):
        env = self.env
        env.route()
        env.shift("S1", "ST-A", "ST-C", 100, 200, 1)
        env.obj("O1", origin="ST-A", destination="ST-C", deadline=300)
        env.schedule()
        env.svc.advance_to(90)
        cred = env.credential("C1")
        env.svc.advance_to(200)
        receipt = {"receipt_id": "R1", "credential_id": "C1", "station_id": "ST-A",
                   "kind": "ARRIVED", "recorded_min": 200}
        result = env.svc.accept_receipt(receipt)
        self.assertEqual(result["status"], "APPLIED")
        self.assertEqual(result["object_status"], OBJECT_DELIVERED)
        self.assertEqual(env.leg("O1", "S1")["status"], LEG_ARRIVED)
        board = env.svc.board()
        self.assertEqual(board["objects"][0]["status"], OBJECT_DELIVERED)
        shift = next(s for s in board["shifts"] if s["shift_id"] == "S1")
        self.assertEqual(shift["used_seats"], 1)  # 已用车位永久保留
        dup = env.svc.accept_receipt(receipt)
        self.assertEqual(dup["status"], "DUPLICATE_RECEIPT")
        self.assertEqual(center_count(env.center, "tr_receipts"), 1)
        self.assertEqual(env.center.store.query_one(
            "SELECT status FROM tr_credentials WHERE credential_id='C1'")["status"],
            CRED_ARRIVED)

    def test_10_station_records_final_receipt_offline_and_validates_arrival_time(self):
        env = self.env
        env.route()
        env.shift("S1", "ST-A", "ST-B", 100, 200, 2)
        env.shift("S2", "ST-B", "ST-C", 200, 300, 2)
        env.obj("O1", deadline=400)
        env.schedule()
        env.svc.advance_to(90)
        cred = env.credential("C1")
        station = TransportStation("ST-A", env.root / "nodes" / "st-a" / "transport",
                                  center_key=env.center.key)
        try:
            received = station.receive_credential(
                env.svc.credential_message(cred).payload)
            self.assertEqual(received["status"], "CREDENTIAL_RECEIVED")
            self.assertEqual(station.receive_credential(
                env.svc.credential_message(cred).payload)["status"],
                "CREDENTIAL_DUPLICATE")
            with self.assertRaises(TransportValidation):
                station.record_receipt("C1", "ARRIVED", at_min=199)
            receipt = station.record_receipt("C1", "ARRIVED", at_min=200,
                                             receipt_id="R-ST-1")
            self.assertEqual(receipt["kind"], "ARRIVED")
            # 站点一旦有最终回执，重复登记返回原回执
            again = station.record_receipt("C1", "ARRIVED", at_min=200,
                                           receipt_id="R-ST-2")
            self.assertTrue(again["duplicate_delivery"])
            self.assertEqual(station.store.query_one(
                "SELECT COUNT(*) c FROM ts_receipts")["c"], 1)
        finally:
            station.close()

    def test_11_unshipped_receipt_releases_seat_and_allows_replan(self):
        env = self.env
        env.route()
        env.shift("P1", "ST-A", "ST-B", 100, 200, 1)
        env.shift("P2", "ST-B", "ST-C", 200, 300, 1)
        env.shift("A1", "ST-A", "ST-B", 220, 300, 2)
        env.shift("A2", "ST-B", "ST-C", 300, 380, 2)
        env.obj("O1", deadline=500)
        env.schedule(request_id="S1")
        env.svc.advance_to(90)
        cred = env.credential("C1")
        env.svc.advance_to(105)
        result = env.svc.accept_receipt({
            "receipt_id": "R-U1", "credential_id": "C1", "station_id": "ST-A",
            "kind": "UNSHIPPED", "recorded_min": 105})
        self.assertEqual(result["status"], "APPLIED")
        self.assertEqual(env.leg("O1", "P1")["status"], LEG_UNSHIPPED)
        self.assertEqual(env.leg("O1", "P2")["status"], LEG_INVALIDATED)
        self.assertEqual(next(s for s in env.svc.board()["shifts"]
                              if s["shift_id"] == "P1")["used_seats"], 0)
        obj_row = env.center.store.query_one(
            "SELECT status,current_station FROM tr_objects WHERE object_id='O1'")
        self.assertEqual((obj_row["status"], obj_row["current_station"]),
                         (OBJECT_PENDING, "ST-A"))
        replan = env.schedule(request_id="S2")
        self.assertEqual(replan["plans"]["O1"]["shift_ids"], ["A1", "A2"])
        # 旧凭据重送不再次释放
        dup = env.svc.accept_receipt({
            "receipt_id": "R-U1", "credential_id": "C1", "station_id": "ST-A",
            "kind": "UNSHIPPED", "recorded_min": 105})
        self.assertEqual(dup["status"], "DUPLICATE_RECEIPT")
        self.assertEqual(next(s for s in env.svc.board()["shifts"]
                              if s["shift_id"] == "P1")["used_seats"], 0)

    def test_12_road_change_invalidates_unissued_relay_but_keeps_issued_credential(self):
        env = self.env
        # 用既有复通台账制造真实道路状态变更
        env.center.reopen_request({"request_id": "R-ROUTE", "kind": "ROUTE_REGISTER",
                                   "payload": {"route_id": "R1", "name": "测试线",
                                               "start_m": 0, "end_m": 10000}})
        env.route()  # 运输路线同 ID 也登记
        env.shift("P1", "ST-A", "ST-B", 100, 200, 2, start=0, end=5000)
        env.shift("P2", "ST-B", "ST-C", 200, 300, 2, start=4000, end=9000)
        env.obj("O1", deadline=500)
        env.schedule()
        env.svc.advance_to(90)
        env.credential("C1")
        closure = env.center.reopen_request({
            "request_id": "R-CL", "kind": "CLOSURE_SUBMIT",
            "payload": {"closure_id": "CL1", "route_id": "R1",
                        "start_m": 2000, "end_m": 6000, "reason": "塌方"}})
        self.assertEqual(closure["status"], "APPLIED", closure)
        change = env.svc.note_road_change("R1", reason="CL1", request_id="R-CHANGE")
        self.assertEqual(set(change["affected_shift_ids"]), {"P1", "P2"})
        self.assertEqual(env.leg("O1", "P1")["status"], LEG_CREDENTIALED)
        self.assertEqual(env.leg("O1", "P2")["status"], LEG_INVALIDATED)
        self.assertEqual(len(env.svc.outstanding_credentials()), 1)
        # 即使封路，已签发凭据仍可回报实际抵达；不能被系统自动当作抵达
        env.svc.advance_to(200)
        acc = env.svc.accept_receipt({
            "receipt_id": "R-A1", "credential_id": "C1", "station_id": "ST-A",
            "kind": "ARRIVED", "recorded_min": 200})
        self.assertEqual(acc["status"], "APPLIED")
        self.assertEqual(acc["handover_station"], "ST-B")
        self.assertEqual(env.center.store.query_one(
            "SELECT status FROM tr_objects WHERE object_id='O1'")["status"],
            OBJECT_PENDING)  # P2 已失效，需要重新排程

    def test_13_expired_reserved_shift_invalidates_entire_unissued_plan(self):
        env = self.env
        env.route()
        env.shift("P1", depart=100, arrive=200)
        env.shift("P2", "ST-B", "ST-C", 200, 300)
        env.obj("O1", deadline=500)
        env.schedule()
        env.svc.advance_to(101)  # 超过 P1 出发分钟且未签发
        self.assertEqual(env.leg("O1", "P1")["status"], LEG_INVALIDATED)
        self.assertEqual(env.leg("O1", "P2")["status"], LEG_INVALIDATED)
        self.assertEqual(next(s for s in env.svc.board()["shifts"]
                              if s["shift_id"] == "P1")["used_seats"], 0)

    def test_14_restart_preserves_plans_and_outstanding_credential(self):
        env = self.env
        env.route()
        env.shift("P1", depart=100, arrive=200)
        env.shift("P2", "ST-B", "ST-C", 200, 300)
        env.obj("O1", deadline=500)
        env.schedule()
        env.svc.advance_to(90)
        env.credential("C1")
        svc2 = env.restart_center()
        board = svc2.board()
        self.assertEqual(len(board["outstanding_credentials"]), 1)
        self.assertEqual(board["outstanding_credentials"][0]["credential_id"], "C1")
        legs = [l for o in board["objects"] if o["object_id"] == "O1" for l in o["legs"]]
        self.assertIn("P1", [l["shift_id"] for l in legs])
        result = svc2.accept_receipt({
            "receipt_id": "R-RESTART", "credential_id": "C1", "station_id": "ST-A",
            "kind": "UNSHIPPED", "recorded_min": 95})
        self.assertEqual(result["status"], "APPLIED")
        self.assertEqual(env.center.store.query_one(
            "SELECT status FROM tr_credentials WHERE credential_id='C1'")["status"],
            CRED_UNSHIPPED)

    def test_15_concurrent_credential_issue_and_receipt_apply_once(self):
        env = self.env
        env.route()
        env.shift("S1", "ST-A", "ST-C", 100, 200, 5)
        env.obj("O1", deadline=400)
        env.schedule()
        env.svc.advance_to(90)
        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = [
                pool.submit(env.svc.issue_credential,
                            credential_id="C-CONC", object_id="O1",
                            request_id=f"REQ-CONC-{i}")
                for i in range(12)
            ]
            creds = [f.result() for f in futures]
        self.assertEqual(len({c["credential_id"] for c in creds}), 1)
        self.assertEqual(center_count(env.center, "tr_credentials"), 1)
        receipt = {"receipt_id": "R-CONC", "credential_id": "C-CONC",
                   "station_id": "ST-A", "kind": "ARRIVED", "recorded_min": 200}
        env.svc.advance_to(200)
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: env.svc.accept_receipt(receipt), range(12)))
        applied = [r for r in results if r.get("status") == "APPLIED"]
        duplicates = [r for r in results if r.get("status") == "DUPLICATE_RECEIPT"]
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(duplicates), 11)
        self.assertEqual(center_count(env.center, "tr_receipts"), 1)
        self.assertEqual(env.leg("O1", "S1")["status"], LEG_ARRIVED)

    def test_16_network_sim_blocks_receipt_then_redelivers_idempotently(self):
        env = self.env
        env.route()
        env.shift("S1", "ST-A", "ST-B", 100, 200, 2)
        env.shift("S2", "ST-B", "ST-C", 200, 300, 2)
        env.obj("O1", deadline=400)
        env.schedule()
        env.svc.advance_to(90)
        cred = env.credential("C-NET")
        net = NetworkSim(env.root / "transport-net", Clock(13, 0))
        station = TransportStation("ST-A", env.root / "nodes" / "st-a" / "transport-net",
                                  center_key=env.center.key)
        net.register("ST-A", station.handle_message)
        net.register("CENTER", lambda msg: env.svc.accept_receipt(msg.payload["receipt"]))
        try:
            net.set_link("ST-A", True)
            cred_msg = env.svc.credential_message(cred)
            self.assertEqual(net.send(cred_msg)["status"], "CREDENTIAL_RECEIVED")
            net.set_link("ST-A", False)
            receipt = station.record_receipt("C-NET", "UNSHIPPED", at_min=105,
                                              receipt_id="R-NET")
            msg = station.receipt_message(receipt)
            self.assertIsNone(net.send(msg))
            self.assertEqual(len(env.svc.outstanding_credentials()), 1)
            net.set_link("ST-A", True)
            first = net.deliver(msg)
            second = net.deliver(msg, duplicate=True)
            self.assertEqual(first["status"], "APPLIED")
            self.assertEqual(second["status"], "DUPLICATE_RECEIPT")
            self.assertEqual(center_count(env.center, "tr_receipts"), 1)
        finally:
            net.close()
            station.close()

    def test_17_cli_board_and_json(self):
        env = self.env
        env.route()
        env.shift("S1", depart=100, arrive=200)
        env.obj("O1", deadline=300)
        env.schedule()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = transport_cli_main(["board", "--root", str(env.root)])
        self.assertEqual(rc, 0)
        self.assertIn("接力运输调度看板", buf.getvalue())
        self.assertIn("S1", buf.getvalue())
        buf_json = io.StringIO()
        with redirect_stdout(buf_json):
            rc = transport_cli_main(["state", "--root", str(env.root), "--json"])
        self.assertEqual(rc, 0)
        state = json.loads(buf_json.getvalue())
        self.assertEqual(state["objects"][0]["object_id"], "O1")

    def test_18_rerunnable_scenario_has_all_checks_and_persisted_artifacts(self):
        tmp = tempfile.TemporaryDirectory(prefix="transport-scenario-test-")
        root = Path(tmp.name) / "demo"
        rep = Reporter(echo=False)
        try:
            result = run_transport_scenario(root, rep, fresh=True)
            self.assertEqual(len(rep.checks), 36)
            self.assertTrue(all(c.ok for c in rep.checks))
            self.assertTrue((root / "reports" / "transport_board.txt").exists())
            state = json.loads((root / "reports" / "transport_state.json").read_text(
                encoding="utf-8"))
            self.assertEqual(state["outstanding_credentials"], [])
            self.assertEqual(
                next(o for o in state["objects"] if o["object_id"] == "BAT-001")[
                    "status"], OBJECT_DELIVERED)
        finally:
            tmp.cleanup()


def center_count(center: CenterNode, table: str) -> int:
    return int(center.store.query_one(f"SELECT COUNT(*) AS c FROM {table}")["c"])


if __name__ == "__main__":
    unittest.main()
