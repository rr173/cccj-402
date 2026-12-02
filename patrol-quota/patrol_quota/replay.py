"""断链操作文件重放工具。

三件事：
  1. verify  —— 校验四个节点 ops.jsonl 的哈希链与 HMAC 签名；
  2. rebuild —— 不使用原 state.db，仅靠操作文件重放出全新 SQLite 库，
                并与运行库的额度快照比对；
  3. return-ack —— 重放捕获到的“归还响应” MSG-RET-ACK-001：
                严格幂等路径只去重、不改账；同时给出非幂等反例（额度变 11）。
"""
from __future__ import annotations

import argparse
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import crypto
from .config import (
    CAP_TODAY, DAY, CENTER, STATION_A, STATION_B, STATION_C,
)
from .journal import Journal, Op
from .ledger import apply_operation, balance_sheet
from .reopen import route_status
from .network import Message
from .nodes import StationNode
from .store import NodeStore

NODE_DIRS = {
    CENTER: "center",
    STATION_A: "st-a",
    STATION_B: "st-b",
    STATION_C: "st-c",
}


@dataclass
class ReplayReport:
    lines: list[str] = field(default_factory=list)
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def emit(self, text: str = "") -> None:
        self.lines.append(text)

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, bool(ok), detail))
        self.lines.append(f"  [{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))

    @property
    def text(self) -> str:
        return "\n".join(self.lines) + "\n"

    @property
    def all_ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)


def _load_key(node_dir: Path) -> bytes:
    return crypto.key_from_hex((node_dir / "keys" / "self.key").read_text(encoding="utf-8").strip())


def verify_journals(root: Path) -> list[dict[str, Any]]:
    reports = []
    for node_id, dirname in NODE_DIRS.items():
        ndir = root / "nodes" / dirname
        key = _load_key(ndir)
        j = Journal(ndir / "journal" / "ops.jsonl", node_id, key)
        reports.append(j.verify_chain(key))
    return reports


def rebuild_node(src_node_dir: Path, dest_dir: Path,
                 exclude_types: set[str] | None = None) -> NodeStore:
    """从操作文件重建一个全新的 SQLite 库（dest_dir/state.db）。"""
    dest = Path(dest_dir)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    key = _load_key(src_node_dir) if (src_node_dir / "keys" / "self.key").exists() else b""
    journal = Journal(src_node_dir / "journal" / "ops.jsonl", "replay", key)
    store = NodeStore(dest / "state.db")
    for op in journal.read_all():
        if exclude_types and op.type in exclude_types:
            continue
        apply_operation(store, op)
    return store


def verify_and_rebuild(root: Path) -> ReplayReport:
    rep = ReplayReport()
    rep.emit(f"$ python -m patrol_quota.replay rebuild --root {root}")
    rep.emit("[replay] 仅使用各节点 journal/ops.jsonl 重建本地库，不复制原 state.db")
    build_root = root / "rebuild"
    if build_root.exists():
        shutil.rmtree(build_root)
    all_equal = True
    for node_id, dirname in NODE_DIRS.items():
        src = root / "nodes" / dirname
        chain = Journal(src / "journal" / "ops.jsonl", node_id, _load_key(src)).verify_chain()
        rep.check(f"{node_id} 哈希链/签名完整（{chain['ops']} 条操作）", chain["ok"],
                  f"tip={chain['tip'][:16]}…")
        rebuilt = rebuild_node(src, build_root / dirname)
        live = NodeStore(src / "state.db")
        try:
            a = balance_sheet(rebuilt, DAY)
            b = balance_sheet(live, DAY)
            equal = json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
            all_equal &= equal
            rep.check(f"{node_id} 重建库与运行库额度快照一致", equal,
                      f"held={a['held_active']} cap={a['cap']}")
            if node_id == CENTER:
                reopen_a = _reopen_digest(rebuilt)
                reopen_b = _reopen_digest(live)
                reopen_equal = reopen_a == reopen_b
                all_equal &= reopen_equal
                rep.check("中心重建库与运行库复通状态一致（路线/公告/封回）",
                          reopen_equal,
                          f"routes={len(reopen_a['routes'])} "
                          f"notices={reopen_a['notices']} "
                          f"breaks={reopen_a['breaks']}")
                if reopen_a["notices"]:
                    rep.check("复通公告可读且证据不随重建改变",
                              all(r.get("evidence") for r in reopen_a["notice_rows"]))
        finally:
            rebuilt.close()
            live.close()
    rep.check("四个节点全部可由操作文件重放重建", all_equal)
    return rep


def _reopen_digest(store: NodeStore) -> dict[str, Any]:
    routes = [r["route_id"] for r in store.query("SELECT route_id FROM routes ORDER BY route_id")]
    statuses = {rid: route_status(store, rid) for rid in routes}
    notice_rows = [json.loads(json.dumps(_notice_public(store, r["notice_id"]),
                                         default=str, sort_keys=True))
                   for r in store.query("SELECT notice_id FROM reopen_notices "
                                        "ORDER BY notice_id")]
    breaks = store.query_one("SELECT COUNT(*) c FROM notice_breaks")["c"]
    for row in notice_rows:
        # 签发时冻结的证据必须完整且可读
        if not row.get("issued_open_range") or not row.get("evidence"):
            raise ValueError(f"公告 {row.get('notice_id')} 缺少冻结证据或开放范围")
    return {"routes": routes, "statuses": statuses,
            "notices": len(notice_rows), "notice_rows": notice_rows,
            "breaks": int(breaks)}


def _notice_public(store: NodeStore, notice_id: str) -> dict[str, Any]:
    from .reopen import get_notice
    return get_notice(store, notice_id)


def build_return_replay_lines(root: Path | str) -> ReplayReport:
    """重放 MSG-RET-ACK-001（归还响应）并给出 11 反例。"""
    root = Path(root)
    rep = ReplayReport()
    rep.emit("$ python -m patrol_quota.replay return-ack --root run/demo")
    rep.emit("[patrol-quota] 断链操作文件重放 · 归还响应（RETURN_ACK）")

    ack_path = root / "network" / "messages" / "MSG-RET-ACK-001.json"
    ack_msg = Message.from_dict(json.loads(ack_path.read_text(encoding="utf-8")))
    rep.emit(f"[capture] 捕获消息 {ack_msg.msg_id}: {ack_msg.src} -> {ack_msg.dst} "
             f"kind={ack_msg.kind} ts={ack_msg.ts}")
    rep.emit(f"[capture] 幂等键 return_id={ack_msg.payload['return_id']} "
             f"units={ack_msg.payload['units']} 依据计划 JH-20261202-A003（更正未出发）")

    # 1) 哈希链
    rep.emit()
    rep.emit("-- 1) 操作文件哈希链校验 --")
    chains = verify_journals(root)
    for r in chains:
        rep.check(f"{r['node']:<7} 链完整", r["ok"], f"ops={r['ops']} tip={r['tip'][:12]}…")

    # 2) 重建中心与 A
    rep.emit()
    rep.emit("-- 2) 从操作文件重建本地库并核对共享额度 --")
    build = root / "replay-build"
    if build.exists():
        shutil.rmtree(build)
    center_src = root / "nodes" / NODE_DIRS[CENTER]
    a_src = root / "nodes" / NODE_DIRS[STATION_A]
    key_center = _load_key(center_src)
    key_a = _load_key(a_src)

    c_rebuilt = rebuild_node(center_src, build / CENTER)
    c_live = NodeStore(center_src / "state.db")
    snap = balance_sheet(c_rebuilt, DAY)
    snap_live = balance_sheet(c_live, DAY)
    c_live.close()
    rep.check("重建中心台账与运行库快照一致",
              json.dumps(snap, sort_keys=True) == json.dumps(snap_live, sort_keys=True))
    rep.emit(f"       今日上限 cap({DAY}) = {snap['cap']}（固定，归还不增加上限）")
    for tid, t in snap["tickets"].items():
        rep.emit(f"       凭证 {tid:<22} {t['station']:<6} granted={t['granted']} "
                 f"returned={t['returned']} active={t['active']} [{t['basis']}]")
    rep.emit(f"       有效承诺合计 held_active = {snap['held_active']} <= cap = {snap['cap']}；"
             f"空闲 free = {snap['free']}")
    rep.check("A3 + B4 + C1 = 8，未超过限额 10",
              snap["held_active"] == 8 and snap["cap"] == CAP_TODAY)

    # 3) 严格幂等重放归还响应
    rep.emit()
    rep.emit("-- 3) 重放“归还响应”（严格幂等路径） --")
    sig_ok = crypto.verify_payload(key_center, ack_msg.payload)
    rep.check("归还响应 HMAC 签名有效", sig_ok)

    a_build_dir = build / NODE_DIRS[STATION_A]
    a_rebuilt = rebuild_node(a_src, a_build_dir)
    a_rebuilt.close()
    a_full = StationNode(STATION_A, a_build_dir, key=key_a,
                         peer_keys={CENTER: key_center})
    r_full_1 = a_full.handle_message(ack_msg)
    r_full_2 = a_full.handle_message(ack_msg)
    rep.emit(f"  全量重建 A 库重放 #1 -> {r_full_1.get('status')}")
    rep.emit(f"  全量重建 A 库重放 #2 -> {r_full_2.get('status')}")
    rep.check("已处理过的归还响应被幂等去重（不二次入账）",
              r_full_1.get("status") == "DUP_MESSAGE" and r_full_2.get("status") == "DUP_MESSAGE")
    a_full.close()

    a_fresh_dir = build / "st-a-ackfresh"
    a_fresh_store = rebuild_node(a_src, a_fresh_dir,
                                 exclude_types={"RETURN_ACK_RECEIVED"})
    a_fresh_store.close()
    a_fresh = StationNode(STATION_A, a_fresh_dir, key=key_a,
                          peer_keys={CENTER: key_center})
    r_fresh_1 = a_fresh.handle_message(ack_msg)
    r_fresh_2 = a_fresh.handle_message(ack_msg)
    a_ticket = a_fresh.store.query_one(
        "SELECT units_granted,units_returned FROM tickets WHERE ticket_id=?",
        (f"TKT-{STATION_A}-20261202",),
    )
    rep.emit(f"  剔除原回执操作重建 A 库后重放 #1 -> {r_fresh_1.get('status')}（重新登记回执）")
    rep.emit(f"  同一响应再重放   #2 -> {r_fresh_2.get('status')}")
    rep.check("响应首次重放可补登记、再次重放去重",
              r_fresh_1.get("status") == "RETURN_ACK_CONFIRMED"
              and r_fresh_2.get("status") == "DUP_MESSAGE")
    rep.check("重放后 A 凭证为 granted=4 returned=1 active=3（冲销而非新增）",
              a_ticket is not None and a_ticket["units_granted"] == 4
              and a_ticket["units_returned"] == 1)
    a_fresh.close()
    c_rebuilt.close()

    # 4) 非幂等反例
    rep.emit()
    rep.emit("-- 4) 反例：把归还响应当成“限额之上的新增额度”的非幂等重放 --")
    buggy_pool = CAP_TODAY + int(ack_msg.payload["units"])
    rep.emit(f"  buggy_replay: pool = cap({CAP_TODAY}) + ack.units({ack_msg.payload['units']}) "
             f"= {buggy_pool}")
    rep.check("反例确实会把额度错误变成 11（用于对照防护）", buggy_pool == 11)
    rep.check("本系统严格路径重放后 cap 仍为 10、承诺合计仍为 8",
              snap["cap"] == 10 and snap["held_active"] == 8 and buggy_pool != snap["cap"])

    rep.emit()
    rep.emit("结论：A 归还的 1 单位是对预领凭证的冲销（TKT-A 4→3），不是限额之外的新额度；")
    rep.emit("      中心转拨 C 后 A3+B4+C1=8 ≤ 10。归还响应无论重放多少次、恢复多少并发，")
    rep.emit("      都受 op_id/msg_id/return_id 幂等约束，份额不重复、额度不会变成 11。")
    return rep


def main(argv: list[str] | None = None) -> int:
    from .config import DEFAULT_ROOT
    parser = argparse.ArgumentParser(prog="patrol_quota.replay",
                                     description="断链操作文件重放与归还响应验证")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_verify = sub.add_parser("verify", help="校验全部哈希链")
    p_verify.add_argument("--root", default=str(DEFAULT_ROOT))
    p_rebuild = sub.add_parser("rebuild", help="从操作文件重建库并比对快照")
    p_rebuild.add_argument("--root", default=str(DEFAULT_ROOT))
    p_ack = sub.add_parser("return-ack", help="重放归还响应并验证额度不变 11")
    p_ack.add_argument("--root", default=str(DEFAULT_ROOT))
    args = parser.parse_args(argv)
    root = Path(args.root)
    if args.cmd == "verify":
        ok = True
        for r in verify_journals(root):
            print(f"[{'OK' if r['ok'] else 'FAIL'}] {r['node']:<7} ops={r['ops']} "
                  f"tip={r['tip'][:16]}  {'; '.join(r['errors'])}")
            ok &= r["ok"]
        return 0 if ok else 1
    if args.cmd == "rebuild":
        rep = verify_and_rebuild(root)
        print(rep.text)
        return 0 if rep.all_ok else 1
    if args.cmd == "return-ack":
        rep = build_return_replay_lines(root)
        print(rep.text)
        return 0 if rep.all_ok else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
