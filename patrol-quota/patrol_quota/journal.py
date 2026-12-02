"""每个节点各自的 append-only 操作文件（JSONL + SHA-256 哈希链）。

操作文件是“断链期间发生了什么”的权威记录，SQLite 库只是可重建的物化视图。
每行一条操作信封：
  {seq, op_id, node, type, ts, payload, prev_hash, hash, sig}
其中 hash = sha256(prev_hash + canonical(seq/op_id/node/type/ts/payload))，
sig = HMAC-SHA256(本节点密钥, hash)。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import crypto

GENESIS_HASH = "0" * 64


@dataclass
class Op:
    seq: int
    op_id: str
    node: str
    type: str
    ts: str
    payload: dict[str, Any]
    prev_hash: str
    hash: str
    sig: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "op_id": self.op_id,
            "node": self.node,
            "type": self.type,
            "ts": self.ts,
            "payload": self.payload,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
            "sig": self.sig,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Op":
        return cls(
            seq=int(d["seq"]),
            op_id=d["op_id"],
            node=d["node"],
            type=d["type"],
            ts=d["ts"],
            payload=d.get("payload", {}),
            prev_hash=d["prev_hash"],
            hash=d["hash"],
            sig=d["sig"],
        )


def op_preimage(op: "Op") -> str:
    return crypto.canonical(
        {
            "seq": op.seq,
            "op_id": op.op_id,
            "node": op.node,
            "type": op.type,
            "ts": op.ts,
            "payload": op.payload,
        }
    )


class Journal:
    def __init__(self, path: Path, node_id: str, key: bytes):
        self.path = Path(path)
        self.node_id = node_id
        self.key = key
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()

    def _lines(self) -> list[str]:
        text = self.path.read_text(encoding="utf-8")
        return [ln for ln in text.splitlines() if ln.strip()]

    def read_all(self) -> list[Op]:
        return [Op.from_dict(json.loads(ln)) for ln in self._lines()]

    def tip(self) -> str:
        ops = self.read_all()
        return ops[-1].hash if ops else GENESIS_HASH

    def __len__(self) -> int:
        return len(self._lines())

    def append(
        self,
        op_type: str,
        payload: dict[str, Any],
        ts: str,
        op_id: str | None = None,
    ) -> Op:
        ops = self.read_all()
        seq = len(ops) + 1
        prev_hash = ops[-1].hash if ops else GENESIS_HASH
        op_id = op_id or f"OP-{self.node_id}-{seq:05d}"
        # 先构造不含 hash/sig 的信封计算哈希
        provisional = Op(
            seq=seq,
            op_id=op_id,
            node=self.node_id,
            type=op_type,
            ts=ts,
            payload=payload,
            prev_hash=prev_hash,
            hash="",
            sig="",
        )
        digest = crypto.sha256_hex(prev_hash + op_preimage(provisional))
        sig = crypto.sign(self.key, digest)
        op = Op(
            seq=seq,
            op_id=op_id,
            node=self.node_id,
            type=op_type,
            ts=ts,
            payload=payload,
            prev_hash=prev_hash,
            hash=digest,
            sig=sig,
        )
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(op.to_dict(), ensure_ascii=False) + "\n")
        return op

    def verify_chain(self, verify_key: bytes | None = None) -> dict[str, Any]:
        """校验哈希链与签名。verify_key 缺省用本节点密钥。"""
        key = verify_key or self.key
        ops = self.read_all()
        prev = GENESIS_HASH
        errors: list[str] = []
        for op in ops:
            if op.prev_hash != prev:
                errors.append(f"seq={op.seq} prev_hash 断链")
            expect = crypto.sha256_hex(op.prev_hash + op_preimage(op))
            if expect != op.hash:
                errors.append(f"seq={op.seq} hash 不匹配（内容被篡改）")
            if not crypto.verify(key, op.hash, op.sig):
                errors.append(f"seq={op.seq} 签名校验失败")
            prev = op.hash
        return {
            "path": str(self.path),
            "node": self.node_id,
            "ops": len(ops),
            "tip": prev,
            "ok": not errors,
            "errors": errors,
        }
