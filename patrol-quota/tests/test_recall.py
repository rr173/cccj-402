"""电池批次召回 / 封包分装 / 核查单 / 追回清单不变量测试。"""
from __future__ import annotations

import io
import itertools
import json
import random
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path

from patrol_quota.nodes import CenterNode
from patrol_quota.recall import (
    CUSTODY_LENDABLE,
    CUSTODY_QUARANTINED,
    PKG_IN_STOCK,
    PKG_ON_LOAN,
    PKG_RETIRED,
    RecallConflict,
    RecallInfeasible,
    RecallNotFound,
    RecallOpConflict,
    RecallService,
    RecallStateError,
    RecallValidation,
    compute_affected_bounds,
    open_recall_service,
)
from patrol_quota.recall_cli import main as recall_cli_main
from patrol_quota.recall_scenario import run_recall_scenario
from patrol_quota.report import Reporter
from patrol_quota.store import NodeStore
from patrol_quota.transport import TransportStation


def brute_force_bounds(packages, repacks, audits, batch):
    """对小图暴力枚举全部整数解，给出每个现存封包的真实 (min, max)。

    用于对照最小费用流求解器：两者必须完全一致（含“无可行解”）。
    """
    fixed = {}
    for p in packages:
        if p["kind"] == "INTAKE":
            fixed[p["package_id"]] = p["units"] if p.get("batch") == batch else 0
    audit_map = {}
    for a in audits:
        pid = a["package_id"]
        if pid in audit_map and audit_map[pid] != a["units"]:
            return None
        audit_map[pid] = a["units"]
    for pid, v in audit_map.items():
        if pid in fixed and fixed[pid] != v:
            return None
    var_pkgs = [p for p in packages if p["kind"] == "REPACK"]
    domains = [range(int(p["units"]) + 1) for p in var_pkgs]
    existing = [p["package_id"] for p in packages
                if p["status"] in (PKG_IN_STOCK, PKG_ON_LOAN)]
    best = {pid: [None, None] for pid in existing}
    found = False
    for combo in itertools.product(*domains):
        assign = dict(fixed)
        for p, v in zip(var_pkgs, combo):
            assign[p["package_id"]] = v
        if any(assign[pid] != v for pid, v in audit_map.items()):
            continue
        if any(sum(assign[i] for i in r["inputs"])
               != sum(assign[o] for o in r["outputs"]) for r in repacks):
            continue
        found = True
        for pid in existing:
            v = assign[pid]
            lo, hi = best[pid]
            best[pid][0] = v if lo is None else min(lo, v)
            best[pid][1] = v if hi is None else max(hi, v)
    if not found:
        return None
    return {pid: (lo, hi) for pid, (lo, hi) in best.items()}


class RecallEnv:
    """站点库房测试环境：桩件送达查询 + 本地库。"""

    def __init__(self, station="ST-C"):
        self.tmp = tempfile.TemporaryDirectory(prefix="recall-test-")
        self.root = Path(self.tmp.name)
        self.station = station
        self.deliveries: dict[str, dict] = {}
        self.recall = self._open()

    def _open(self):
        return RecallService(NodeStore(self.root / "st-c.db"), self.station,
                             delivery_lookup=self.deliveries.get)

    def deliver(self, object_id, station=None, status="DELIVERED"):
        self.deliveries[object_id] = {
            "status": status,
            "destination_station": station or self.station}

    def intake(self, object_id, package_id, batch, units, request_id=None):
        self.deliver(object_id)
        return self.recall.register_intake(
            object_id=object_id, package_id=package_id, batch=batch, units=units,
            request_id=request_id or f"IN-{package_id}")

    def restart(self):
        self.recall.store.close()
        self.recall = self._open()

    def close(self):
        try:
            self.recall.store.close()
        except Exception:
            pass
        self.tmp.cleanup()


class RecallIntakeTests(unittest.TestCase):
    def setUp(self):
        self.env = RecallEnv()

    def tearDown(self):
        self.env.close()

    def test_01_intake_requires_center_confirmed_delivery(self):
        env = self.env
        env.deliver("OB-1", status="SCHEDULED")  # 在途，未送达
        with self.assertRaises(RecallStateError):
            env.recall.register_intake(object_id="OB-1", package_id="P1",
                                       batch="B", units=3)
        env.deliver("OB-2", station="ST-D")  # 送达别的站
        with self.assertRaises(RecallStateError):
            env.recall.register_intake(object_id="OB-2", package_id="P2",
                                       batch="B", units=3)
        with self.assertRaises(RecallNotFound):
            env.recall.register_intake(object_id="OB-NOPE", package_id="P3",
                                       batch="B", units=3)
        # 未接入送达查询的库房不能办理入库
        bare = RecallService(NodeStore(env.root / "bare.db"), "ST-C")
        try:
            with self.assertRaises(RecallStateError):
                bare.register_intake(object_id="OB-1", package_id="P4",
                                     batch="B", units=3)
        finally:
            bare.store.close()

    def test_02_intake_validates_identity_and_units(self):
        env = self.env
        env.intake("OB-1", "P1", "LOT-A", 5)
        env.deliver("OB-2")
        env.deliver("OB-3")
        with self.assertRaises(RecallConflict):  # 同一物件只能入库一次
            env.recall.register_intake(object_id="OB-1", package_id="P2",
                                       batch="LOT-A", units=5)
        with self.assertRaises(RecallConflict):  # 封包编号不得复用
            env.recall.register_intake(object_id="OB-2", package_id="P1",
                                       batch="LOT-A", units=5)
        for bad in (0, -1, 2.5, True, "3"):
            with self.assertRaises(RecallValidation):
                env.recall.register_intake(object_id="OB-3", package_id="P3",
                                           batch="LOT-A", units=bad)
        with self.assertRaises(RecallValidation):  # 空批次
            env.recall.register_intake(object_id="OB-3", package_id="P3",
                                       batch="", units=3)

    def test_03_intake_idempotent_replay_and_op_conflict(self):
        env = self.env
        env.deliver("OB-1")
        first = env.recall.register_intake(
            object_id="OB-1", package_id="P1", batch="LOT-A", units=5,
            request_id="OP-1")
        again = env.recall.register_intake(
            object_id="OB-1", package_id="P1", batch="LOT-A", units=5,
            request_id="OP-1")
        self.assertEqual(first, again)
        self.assertEqual(len(env.recall.packages()), 1)
        with self.assertRaises(RecallOpConflict):
            env.recall.register_intake(object_id="OB-1", package_id="P1",
                                       batch="LOT-A", units=6,
                                       request_id="OP-1")


class RecallRepackTests(unittest.TestCase):
    def setUp(self):
        self.env = RecallEnv()
        self.env.intake("OB-1", "P1", "LOT-A", 5)
        self.env.intake("OB-2", "P2", "LOT-B", 5)

    def tearDown(self):
        self.env.close()

    def test_04_repack_validation(self):
        env = self.env
        with self.assertRaises(RecallValidation):  # 不守恒
            env.recall.repack(repack_id="R1", inputs=["P1"],
                              outputs=[{"package_id": "P3", "units": 4}])
        with self.assertRaises(RecallValidation):  # 无投入
            env.recall.repack(repack_id="R1", inputs=[],
                              outputs=[{"package_id": "P3", "units": 1}])
        with self.assertRaises(RecallValidation):  # 无产出
            env.recall.repack(repack_id="R1", inputs=["P1"], outputs=[])
        with self.assertRaises(RecallValidation):  # 产出件数非正整数
            env.recall.repack(repack_id="R1", inputs=["P1"],
                              outputs=[{"package_id": "P3", "units": 0}])
        with self.assertRaises(RecallConflict):  # 产出复用旧编号
            env.recall.repack(repack_id="R1", inputs=["P1"],
                              outputs=[{"package_id": "P2", "units": 5}])
        with self.assertRaises(RecallNotFound):  # 投入不存在
            env.recall.repack(repack_id="R1", inputs=["P-NOPE"],
                              outputs=[{"package_id": "P3", "units": 1}])

    def test_05_repack_retires_inputs_and_keeps_trace(self):
        env = self.env
        result = env.recall.repack(
            repack_id="R1", inputs=["P1", "P2"],
            outputs=[{"package_id": "P3", "units": 4},
                     {"package_id": "P4", "units": 6}])
        self.assertEqual(result["total_units"], 10)
        detail = env.recall.package_detail("P1")
        self.assertEqual(detail["status"], PKG_RETIRED)
        self.assertEqual(detail["source_object_id"], "OB-1")
        self.assertEqual(detail["consumer_repack"]["repack_id"], "R1")
        self.assertEqual(detail["consumer_repack"]["outputs"], ["P3", "P4"])
        self.assertEqual(env.recall.package_detail("P3")["creator_repack"]["inputs"],
                         ["P1", "P2"])
        # 已拆分的旧编号不能再分装
        with self.assertRaises(RecallStateError):
            env.recall.repack(repack_id="R2", inputs=["P1"],
                              outputs=[{"package_id": "P5", "units": 5}])

    def test_06_repack_rejects_on_loan_inputs(self):
        env = self.env
        env.recall.loan(loan_id="L1", package_id="P1", borrower="张三")
        with self.assertRaises(RecallStateError):
            env.recall.repack(repack_id="R1", inputs=["P1", "P2"],
                              outputs=[{"package_id": "P3", "units": 10}])

    def test_07_loan_return_flow_and_no_double_stock(self):
        env = self.env
        env.recall.loan(loan_id="L1", package_id="P1", borrower="张三",
                        request_id="OP-L1")
        self.assertEqual(env.recall.package_detail("P1")["status"], PKG_ON_LOAN)
        with self.assertRaises(RecallStateError):  # 已借出不能重复领用
            env.recall.loan(loan_id="L2", package_id="P1", borrower="李四")
        with self.assertRaises(RecallNotFound):  # 归还不存在的领用单
            env.recall.return_loan(loan_id="L-NOPE")
        ret = env.recall.return_loan(loan_id="L1", request_id="OP-R1")
        self.assertEqual(ret["custody"], CUSTODY_LENDABLE)
        self.assertEqual(env.recall.package_detail("P1")["status"], PKG_IN_STOCK)
        # 同号重送 -> 原结果；换号重还 -> 拒绝；库存始终只有一份
        again = env.recall.return_loan(loan_id="L1", request_id="OP-R1")
        self.assertEqual(again, ret)
        with self.assertRaises(RecallStateError):
            env.recall.return_loan(loan_id="L1", request_id="OP-R2")
        self.assertEqual(len([p for p in env.recall.packages()
                              if p["package_id"] == "P1"
                              and p["status"] == PKG_IN_STOCK]), 1)
        # 领用/归还保持同一封包编号与内容
        self.assertEqual(env.recall.package_detail("P1")["units"], 5)


class RecallBoundsTests(unittest.TestCase):
    """上下限求解：手算样例 + 与暴力枚举对照。"""

    def setUp(self):
        self.env = RecallEnv()

    def tearDown(self):
        self.env.close()

    def _chain(self):
        """PK-1(R,10)+PK-2(OK,6) -> PK-4(8)+PK-5(8)；PK-4+PK-3(R,4) -> PK-6(10)+PK-7(2)。"""
        env = self.env
        env.intake("OB-1", "PK-1", "LOT-R", 10)
        env.intake("OB-2", "PK-2", "LOT-OK", 6)
        env.intake("OB-3", "PK-3", "LOT-R", 4)
        env.recall.repack(repack_id="RP-1", inputs=["PK-1", "PK-2"],
                          outputs=[{"package_id": "PK-4", "units": 8},
                                   {"package_id": "PK-5", "units": 8}])
        env.recall.repack(repack_id="RP-2", inputs=["PK-4", "PK-3"],
                          outputs=[{"package_id": "PK-6", "units": 10},
                                   {"package_id": "PK-7", "units": 2}])

    def test_08_recall_enable_gives_integer_extremes(self):
        env = self.env
        self._chain()
        result = env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        self.assertEqual({k: tuple(v) for k, v in result["bounds"].items()},
                         {"PK-5": (2, 8), "PK-6": (4, 10), "PK-7": (0, 2)})
        with self.assertRaises(RecallConflict):  # 同一库房只办一个批次
            env.recall.enable_recall(recall_id="RC-2", batch="LOT-X")
        with self.assertRaises(RecallConflict):  # 同批次重复启用也拒绝
            env.recall.enable_recall(recall_id="RC-3", batch="LOT-R")

    def test_09_quarantine_blocks_loan_but_allows_controlled_repack(self):
        env = self.env
        self._chain()
        env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        with self.assertRaises(RecallStateError):
            env.recall.loan(loan_id="L1", package_id="PK-6", borrower="张三")
        # 隔离包允许在库内受控分装
        env.recall.repack(repack_id="RP-3", inputs=["PK-6"],
                          outputs=[{"package_id": "PK-8", "units": 6},
                                   {"package_id": "PK-9", "units": 4}])
        status = env.recall.recall_status()
        self.assertEqual(status["quarantined"],
                         ["PK-5", "PK-7", "PK-8", "PK-9"])

    def test_10_pursuit_list_and_return_outcomes(self):
        env = self.env
        self._chain()
        env.recall.loan(loan_id="L1", package_id="PK-5", borrower="张三")
        env.recall.loan(loan_id="L2", package_id="PK-7", borrower="李四")
        env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        status = env.recall.recall_status()
        self.assertEqual(
            [(p["package_id"], p["loan_id"], p["borrower"])
             for p in status["pursuit_list"]],
            [("PK-5", "L1", "张三"), ("PK-7", "L2", "李四")])
        # 归还可疑包 -> 在库隔离；排除嫌疑后归还 -> 可领用
        ret = env.recall.return_loan(loan_id="L1")
        self.assertEqual(ret["custody"], CUSTODY_QUARANTINED)
        env.recall.submit_audit(audit_id="A1", package_id="PK-7", units=0)
        self.assertEqual(env.recall.recall_status()["pursuit_list"], [])
        ret2 = env.recall.return_loan(loan_id="L2")
        self.assertEqual(ret2["custody"], CUSTODY_LENDABLE)

    def test_11_audit_on_retired_package_moves_bounds(self):
        env = self.env
        self._chain()
        env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        result = env.recall.submit_audit(audit_id="A1", package_id="PK-4", units=2)
        self.assertEqual({k: tuple(v) for k, v in result["bounds"].items()},
                         {"PK-5": (8, 8), "PK-6": (4, 6), "PK-7": (0, 2)})

    def test_12_infeasible_audit_rejected_atomically(self):
        env = self.env
        self._chain()
        env.recall.loan(loan_id="L1", package_id="PK-5", borrower="张三")
        env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        env.recall.submit_audit(audit_id="A1", package_id="PK-4", units=2)
        before = (len(env.recall.audits()), len(env.recall.loans()),
                  env.recall.recall_status()["quarantined"],
                  len(env.recall.events()))
        # PK-5 已被锁定为 8 件，任何其他值都不可能成立
        with self.assertRaises(RecallInfeasible):
            env.recall.submit_audit(audit_id="A2", package_id="PK-5", units=3)
        after = (len(env.recall.audits()), len(env.recall.loans()),
                 env.recall.recall_status()["quarantined"],
                 len(env.recall.events()))
        self.assertEqual(before, after)

    def test_13_audit_clears_quarantine_and_pursuit(self):
        env = self.env
        # 两条独立分装链：PC 在库、PH 借出在外，都可能被证据排除嫌疑
        env.intake("OB-1", "PA", "LOT-R", 2)
        env.intake("OB-2", "PB", "LOT-S", 3)
        env.recall.repack(repack_id="RP-1", inputs=["PA", "PB"],
                          outputs=[{"package_id": "PC", "units": 2},
                                   {"package_id": "PD", "units": 3}])
        env.intake("OB-3", "PE", "LOT-R", 1)
        env.intake("OB-4", "PF", "LOT-S", 1)
        env.recall.repack(repack_id="RP-2", inputs=["PE", "PF"],
                          outputs=[{"package_id": "PG", "units": 1},
                                   {"package_id": "PH", "units": 1}])
        env.recall.loan(loan_id="L1", package_id="PH", borrower="李四")
        env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        status = env.recall.recall_status()
        self.assertEqual(status["quarantined"], ["PC", "PD", "PG"])
        self.assertEqual([p["package_id"] for p in status["pursuit_list"]],
                         ["PH"])
        env.recall.submit_audit(audit_id="A1", package_id="PC", units=0)
        status = env.recall.recall_status()
        self.assertEqual(status["quarantined"], ["PD", "PG"])  # PC 在库解除隔离
        env.recall.submit_audit(audit_id="A2", package_id="PH", units=0)
        self.assertEqual(env.recall.recall_status()["pursuit_list"], [])  # 移出追回清单
        # 解除隔离后即可领用
        env.recall.loan(loan_id="L2", package_id="PC", borrower="王五")

    def test_14_audit_validation(self):
        env = self.env
        self._chain()
        with self.assertRaises(RecallStateError):  # 未启用召回
            env.recall.submit_audit(audit_id="A0", package_id="PK-5", units=0)
        env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        with self.assertRaises(RecallNotFound):
            env.recall.submit_audit(audit_id="A1", package_id="PK-NOPE", units=0)
        with self.assertRaises(RecallValidation):  # 超过封包总件数
            env.recall.submit_audit(audit_id="A2", package_id="PK-5", units=99)
        with self.assertRaises(RecallValidation):  # 负数
            env.recall.submit_audit(audit_id="A3", package_id="PK-5", units=-1)
        env.recall.submit_audit(audit_id="A4", package_id="PK-5", units=8)
        with self.assertRaises(RecallConflict):  # 核查单编号不得复用
            env.recall.submit_audit(audit_id="A4", package_id="PK-5", units=8)

    def test_15_infeasible_beyond_subtree_capacity(self):
        env = self.env
        env.intake("OB-1", "PA", "LOT-R", 2)
        env.intake("OB-2", "PB", "LOT-S", 5)
        env.recall.repack(repack_id="RP", inputs=["PA", "PB"],
                          outputs=[{"package_id": "PC", "units": 3},
                                   {"package_id": "PD", "units": 4}])
        env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        # 全系统只有 2 件涉事电池，PC 不可能确含 3 件
        with self.assertRaises(RecallInfeasible):
            env.recall.submit_audit(audit_id="A1", package_id="PC", units=3)
        # 同一封包两张不同件数的核查单也不可能同时成立
        env.recall.submit_audit(audit_id="A2", package_id="PC", units=1)
        with self.assertRaises(RecallInfeasible):
            env.recall.submit_audit(audit_id="A3", package_id="PC", units=2)

    def test_16_solver_matches_bruteforce_on_random_graphs(self):
        rng = random.Random(20261203)
        for seed in range(30):
            r = random.Random(rng.random())
            packages, repacks, audits = [], [], []
            n_intake = r.randint(2, 3)
            existing = []
            for i in range(n_intake):
                batch = r.choice(["B1", "B2"])
                p = {"package_id": f"I{i}", "kind": "INTAKE", "batch": batch,
                     "units": r.randint(1, 2), "status": PKG_IN_STOCK,
                     "repack_id": None}
                packages.append(p)
                existing.append(p)
            out_no = 0
            for rno in range(r.randint(1, 2)):
                inputs = r.sample(existing, r.randint(1, min(2, len(existing))))
                total = sum(p["units"] for p in inputs)
                n_out = r.randint(1, 2)
                cuts = sorted(r.sample(range(1, total), min(n_out - 1, total - 1))) \
                    if total > 1 else []
                parts = [b - a for a, b in zip([0] + cuts, cuts + [total])]
                outputs = []
                for units in parts:
                    if units == 0:
                        continue
                    p = {"package_id": f"O{out_no}", "kind": "REPACK",
                         "batch": None, "units": units, "status": PKG_IN_STOCK,
                         "repack_id": f"R{rno}"}
                    out_no += 1
                    packages.append(p)
                    outputs.append(p)
                if not outputs:
                    continue
                for p in inputs:
                    p["status"] = PKG_RETIRED
                    existing.remove(p)
                existing.extend(outputs)
                repacks.append({"repack_id": f"R{rno}",
                                "inputs": [p["package_id"] for p in inputs],
                                "outputs": [p["package_id"] for p in outputs]})
            # 随机核查单（允许与事实矛盾：对照两边都应判不可行）
            for ano in range(r.randint(0, 2)):
                p = r.choice(packages)
                audits.append({"package_id": p["package_id"],
                               "units": r.randint(0, p["units"] + 1)})
            expected = brute_force_bounds(packages, repacks, audits, "B1")
            got = compute_affected_bounds(packages, repacks, audits, "B1")
            self.assertEqual(got, expected,
                             f"seed={seed} packages={packages} repacks={repacks} "
                             f"audits={audits}")


class RecallPersistenceTests(unittest.TestCase):
    def test_17_restart_keeps_state_and_idempotency(self):
        env = RecallEnv()
        try:
            env.intake("OB-1", "P1", "LOT-R", 4, request_id="OP-1")
            env.recall.loan(loan_id="L1", package_id="P1", borrower="张三",
                            request_id="OP-L1")
            env.recall.enable_recall(recall_id="RC", batch="LOT-R",
                                     request_id="OP-RC")
            env.restart()
            status = env.recall.recall_status()
            self.assertEqual([p["package_id"] for p in status["pursuit_list"]],
                             ["P1"])
            replay = env.recall.register_intake(
                object_id="OB-1", package_id="P1", batch="LOT-R", units=4,
                request_id="OP-1")
            self.assertEqual(replay["package_id"], "P1")
            self.assertEqual(len(env.recall.packages()), 1)
            with self.assertRaises(RecallOpConflict):
                env.recall.register_intake(object_id="OB-1", package_id="P1",
                                           batch="LOT-R", units=5,
                                           request_id="OP-1")
        finally:
            env.close()


class RecallConcurrencyTests(unittest.TestCase):
    """召回、核查与实物流转同时办理：结果等价于某个完整的先后顺序。"""

    def setUp(self):
        self.env = RecallEnv()

    def tearDown(self):
        self.env.close()

    def test_18_concurrent_loans_on_same_package_exactly_one(self):
        env = self.env
        env.intake("OB-1", "P1", "LOT-A", 5)

        def attempt(i):
            try:
                env.recall.loan(loan_id=f"L{i}", package_id="P1",
                                borrower=f"人{i}", request_id=f"OP-L{i}")
                return "OK"
            except RecallStateError:
                return "BUSY"

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(8)))
        self.assertEqual(results.count("OK"), 1)
        self.assertEqual(len(env.recall.loans()), 1)
        self.assertEqual(env.recall.package_detail("P1")["status"], PKG_ON_LOAN)

    def test_19_concurrent_returns_and_repacks_serialize(self):
        env = self.env
        env.intake("OB-1", "P1", "LOT-A", 5)
        env.recall.loan(loan_id="L1", package_id="P1", borrower="张三")

        def do_return(i):
            try:
                env.recall.return_loan(loan_id="L1", request_id=f"OP-R{i}")
                return "OK"
            except RecallStateError:
                return "SETTLED"

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(do_return, range(8)))
        self.assertEqual(results.count("OK"), 1)
        self.assertEqual(env.recall.package_detail("P1")["status"], PKG_IN_STOCK)
        self.assertEqual(len([l for l in env.recall.loans()
                              if l["status"] == "RETURNED"]), 1)

        def do_repack(i):
            try:
                env.recall.repack(repack_id=f"RP{i}", inputs=["P1"],
                                  outputs=[{"package_id": f"Q{i}", "units": 5}],
                                  request_id=f"OP-RP{i}")
                return "OK"
            except RecallStateError:
                return "RETIRED"

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(do_repack, range(8)))
        self.assertEqual(results.count("OK"), 1)
        # 守恒：现存封包合计仍是 5 件
        self.assertEqual(sum(p["units"] for p in env.recall.stock()), 5)

    def test_20_concurrent_conflicting_audits_exactly_one(self):
        env = self.env
        env.intake("OB-1", "P1", "LOT-R", 4)
        env.recall.enable_recall(recall_id="RC", batch="LOT-R")
        barrier = threading.Barrier(10)

        def audit(i):
            barrier.wait()
            try:
                env.recall.submit_audit(audit_id=f"A{i}", package_id="P1",
                                        units=i % 3, request_id=f"OP-A{i}")
                return "OK"
            except (RecallInfeasible, RecallConflict):
                return "REJECTED"

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(audit, range(10)))
        # 原包批次确定含 4 件：只有报告 4 件的核查单能成立，且编号唯一
        adopted = env.recall.audits()
        self.assertLessEqual(len(adopted), 1)
        if adopted:
            self.assertEqual(adopted[0]["units"], 4)
            self.assertEqual(results.count("OK"), 1)
        else:
            self.assertEqual(results.count("OK"), 0)

    def test_21_concurrent_same_request_id(self):
        env = self.env
        env.deliver("OB-1")
        payload = dict(object_id="OB-1", package_id="P1", batch="LOT-A",
                       units=5, request_id="OP-SAME")

        def send(i):
            env.recall.register_intake(**payload)
            return i

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(send, range(8)))
        self.assertEqual(len(env.recall.packages()), 1)

        def send_conflict(i):
            try:
                env.recall.register_intake(
                    object_id="OB-1", package_id="P1", batch="LOT-A",
                    units=6, request_id="OP-SAME")
                return "OK"
            except RecallOpConflict:
                return "CONFLICT"

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(send_conflict, range(8)))
        self.assertEqual(results, ["CONFLICT"] * 8)
        self.assertEqual(len(env.recall.packages()), 1)


class RecallIntegrationTests(unittest.TestCase):
    """与真实运输台账集成：只有中心确认送达本站的物件能入库。"""

    def test_22_intake_after_real_transport_delivery(self):
        tmp = tempfile.TemporaryDirectory(prefix="recall-transport-")
        root = Path(tmp.name)
        try:
            center = CenterNode(root / "nodes" / "center")
            svc = center.transport
            svc.advance_to(0)
            svc.register_route(request_id="R", route_id="RT", name="线",
                               start_m=0, end_m=5000)
            svc.register_shift(request_id="S1", shift_id="S1",
                               origin_station="ST-A", destination_station="ST-C",
                               depart_min=100, arrive_min=200, capacity=2,
                               route_id="RT", start_m=0, end_m=5000)
            svc.register_shift(request_id="S2", shift_id="S2",
                               origin_station="ST-A", destination_station="ST-D",
                               depart_min=100, arrive_min=200, capacity=2,
                               route_id="RT", start_m=0, end_m=5000)
            svc.register_object(request_id="O1", object_id="OB1",
                                origin_station="ST-A", destination_station="ST-C",
                                available_min=0, deadline_min=500, priority=1)
            svc.register_object(request_id="O2", object_id="OB2",
                                origin_station="ST-A", destination_station="ST-D",
                                available_min=0, deadline_min=500, priority=1)
            svc.schedule(request_id="SCHED")
            station = TransportStation("ST-A", root / "st-a",
                                       center_key=center.key)
            for obj, cid in (("OB1", "C1"), ("OB2", "C2")):
                cred = svc.issue_credential(credential_id=cid, object_id=obj,
                                            request_id=f"CR-{obj}")
                station.receive_credential(svc.credential_message(cred).payload)
            svc.advance_to(200)
            for obj, cid in (("OB1", "C1"), ("OB2", "C2")):
                receipt = station.record_receipt(cid, "ARRIVED", at_min=200,
                                                 receipt_id=f"RCP-{obj}")
                svc.accept_receipt(receipt)

            def lookup(object_id):
                row = center.store.query_one(
                    "SELECT status,destination_station FROM tr_objects "
                    "WHERE object_id=?", (object_id,))
                return dict(row) if row else None

            recall = RecallService(NodeStore(root / "recall.db"), "ST-C",
                                   delivery_lookup=lookup)
            ok = recall.register_intake(object_id="OB1", package_id="P1",
                                        batch="LOT-R", units=4)
            self.assertEqual(ok["status"], "APPLIED")
            with self.assertRaises(RecallStateError):  # 送达站不是本库房
                recall.register_intake(object_id="OB2", package_id="P2",
                                       batch="LOT-R", units=4)
            station.close()
            recall.store.close()
            center.close()
        finally:
            tmp.cleanup()

    def test_23_cli_renders_board_state_and_package(self):
        tmp = tempfile.TemporaryDirectory(prefix="recall-cli-")
        root = Path(tmp.name)
        deliveries = {"OB-1": {"status": "DELIVERED",
                               "destination_station": "ST-C"}}
        svc = open_recall_service(root, "ST-C",
                                  delivery_lookup=deliveries.get)
        svc.register_intake(object_id="OB-1", package_id="P1", batch="LOT-R",
                            units=4, request_id="OP-1")
        svc.enable_recall(recall_id="RC", batch="LOT-R", request_id="OP-RC")
        svc.store.close()
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(recall_cli_main(
                ["board", "--root", str(root)]), 0)
            self.assertEqual(recall_cli_main(
                ["state", "--root", str(root)]), 0)
            self.assertEqual(recall_cli_main(
                ["package", "P1", "--root", str(root)]), 0)
            self.assertEqual(recall_cli_main(
                ["events", "--root", str(root)]), 0)
        out = buf.getvalue()
        self.assertIn("P1", out)
        self.assertIn("LOT-R", out)
        tmp.cleanup()

    def test_24_scenario_end_to_end(self):
        tmp = tempfile.TemporaryDirectory(prefix="recall-scenario-")
        root = Path(tmp.name) / "run"
        rep = Reporter(echo=False)
        result = run_recall_scenario(root, rep, fresh=True)
        self.assertTrue(rep.checks, "剧本应产生验收项")
        failed = [c.name for c in rep.checks if not c.ok]
        self.assertEqual(failed, [])
        self.assertTrue((root / "reports" / "recall_board.txt").exists())
        self.assertTrue((root / "reports" / "recall_state.json").exists())
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
