"""显式网络模拟：星形拓扑（所有站点只与 CENTER 通信）。

不使用真实 socket、不共享任何文件给站点代码；模拟器只通过内存回调投递消息，
并把每一个链路事件 / 消息写入捕获文件（操作文件的一部分），供重放审计。

能力：
  * set_link(node, up)     —— 显式断链/恢复（A、B 可同时离线分区）
  * send(msg, delay=...)   —— 立即投递或进入延迟队列
  * pump() / advance(m)    —— 推进模拟时钟并投递到期消息（模拟延迟现场回报）
  * deliver(msg)           —— 重复投递同一消息（并发恢复/重放），由接收方幂等去重
  * capture.jsonl          —— 全量事件捕获；messages/<msg_id>.json 保存消息信封
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import CENTER


@dataclass
class Message:
    msg_id: str
    kind: str
    src: str
    dst: str
    ts: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "msg_id": self.msg_id,
            "kind": self.kind,
            "src": self.src,
            "dst": self.dst,
            "ts": self.ts,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Message":
        return cls(
            msg_id=d["msg_id"], kind=d["kind"], src=d["src"], dst=d["dst"],
            ts=d["ts"], payload=d.get("payload", {}),
        )


class Clock:
    """模拟时钟：分钟偏移，从 07:00 起。"""

    def __init__(self, start_hour: int = 7, start_minute: int = 0):
        self.t = start_hour * 60 + start_minute

    def advance(self, minutes: int) -> "Clock":
        self.t += int(minutes)
        return self

    @property
    def hm(self) -> str:
        return f"{self.t // 60:02d}:{self.t % 60:02d}"

    def iso(self, day: str = "2026-12-02") -> str:
        return f"{day}T{self.hm}:00+08:00"


Handler = Callable[[Message], Any]


class NetworkSim:
    def __init__(self, root: Path, clock: Clock | None = None):
        self.root = Path(root)
        self.cap_dir = self.root / "network"
        self.msg_dir = self.cap_dir / "messages"
        self.msg_dir.mkdir(parents=True, exist_ok=True)
        self.capture_path = self.cap_dir / "capture.jsonl"
        self.capture_fh = self.capture_path.open("w", encoding="utf-8")
        self.clock = clock or Clock()
        # 星形链路：links[站点] 表示该站点到 CENTER 的链路
        self.links: dict[str, bool] = {}
        self.handlers: dict[str, Handler] = {}
        self.pending: list[tuple[int, int, Message]] = []
        self._ev_seq = 0
        self._write_lock = threading.Lock()
        self.deliver_count = 0

    # -- 捕获 -----------------------------------------------------------
    def _record(self, event: str, **data: Any) -> None:
        self._ev_seq += 1
        rec = {"ev_seq": self._ev_seq, "t_min": self.clock.t, "clock": self.clock.hm,
               "event": event, **data}
        line = json.dumps(rec, ensure_ascii=False, sort_keys=True)
        with self._write_lock:
            self.capture_fh.write(line + "\n")
            self.capture_fh.flush()

    def close(self) -> None:
        with self._write_lock:
            self.capture_fh.close()

    def register(self, node_id: str, handler: Handler) -> None:
        self.handlers[node_id] = handler

    def set_link(self, node_id: str, up: bool, reason: str = "") -> None:
        self.links[node_id] = bool(up)
        self._record("LINK_UP" if up else "LINK_DOWN", node=node_id, reason=reason,
                     links=dict(self.links))

    def link_up(self, src: str, dst: str) -> bool:
        other = dst if src == CENTER else src
        return bool(self.links.get(other, False))

    # -- 消息 -----------------------------------------------------------
    def _save_message_file(self, msg: Message) -> None:
        path = self.msg_dir / f"{msg.msg_id}.json"
        path.write_text(json.dumps(msg.to_dict(), ensure_ascii=False, indent=2, sort_keys=True),
                        encoding="utf-8")

    def send(self, msg: Message, delay_minutes: int = 0) -> Any:
        """发送消息。链路不通则记录分区丢弃（由站点 outbox/重连后重发）。"""
        self._save_message_file(msg)
        self._record("MSG_SEND", msg=msg.to_dict(), delay_minutes=delay_minutes)
        if not self.link_up(msg.src, msg.dst):
            self._record("MSG_BLOCKED_PARTITION", msg_id=msg.msg_id,
                         src=msg.src, dst=msg.dst)
            return None
        if delay_minutes and delay_minutes > 0:
            self.pending.append((self.clock.t + int(delay_minutes), self._ev_seq + 1, msg))
            self._record("MSG_DELAY_QUEUED", msg_id=msg.msg_id,
                         deliver_at_min=self.clock.t + int(delay_minutes),
                         deliver_at=self._hm(self.clock.t + int(delay_minutes)))
            return None
        return self.deliver(msg)

    @staticmethod
    def _hm(t_min: int) -> str:
        return f"{t_min // 60:02d}:{t_min % 60:02d}"

    def deliver(self, msg: Message, *, duplicate: bool = False) -> Any:
        """立即把消息投递给目标节点的处理器（重复投递用于恢复/重放）。"""
        self.deliver_count += 1
        self._record("MSG_REDELIVER" if duplicate else "MSG_DELIVER",
                     msg_id=msg.msg_id, dst=msg.dst, kind=msg.kind,
                     duplicate=duplicate, deliver_no=self.deliver_count)
        handler = self.handlers.get(msg.dst)
        if handler is None:
            self._record("MSG_NO_HANDLER", msg_id=msg.msg_id, dst=msg.dst)
            return None
        try:
            result = handler(msg)
            self._record("MSG_HANDLED", msg_id=msg.msg_id, dst=msg.dst,
                        result=_summarize_result(result))
            return result
        except Exception as exc:  # noqa: BLE001 - 捕获并写入捕获文件后继续抛
            self._record("MSG_HANDLER_ERROR", msg_id=msg.msg_id, dst=msg.dst,
                         error=f"{type(exc).__name__}: {exc}")
            raise

    def redeliver(self, msg: Message) -> Any:
        self._save_message_file(msg)
        return self.deliver(msg, duplicate=True)

    def pump(self) -> list[Any]:
        """投递所有到期的延迟消息，返回各处理器结果。"""
        due = [item for item in self.pending if item[0] <= self.clock.t]
        self.pending = [item for item in self.pending if item[0] > self.clock.t]
        due.sort(key=lambda x: (x[0], x[1]))
        results: list[Any] = []
        for _t, _seq, msg in due:
            self._record("MSG_DELAY_DELIVER", msg_id=msg.msg_id)
            results.append(self.deliver(msg))
        return results

    def advance(self, minutes: int, pump: bool = True) -> int:
        self.clock.advance(minutes)
        self._record("CLOCK_ADVANCE", minutes=minutes, clock=self.clock.hm)
        return self.pump() if pump else 0


def _summarize_result(result: Any) -> Any:
    if result is None:
        return None
    if isinstance(result, Message):
        return {"reply_msg_id": result.msg_id, "kind": result.kind}
    if isinstance(result, dict):
        return {k: result[k] for k in list(result)[:6] if k in
                ("status", "result", "applied", "duplicate", "batch_id", "return_id",
                 "msg_id", "reason")}
    return str(result)[:120]
