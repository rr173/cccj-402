"""演示过程的文本报告器：同时输出到终端与 evidence/transcript.txt。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


class Reporter:
    def __init__(self, tee_path: Path | str | None = None, echo: bool = True):
        self.lines: list[str] = []
        self.checks: list[Check] = []
        self.echo = echo
        self._fh: TextIO | None = None
        if tee_path is not None:
            p = Path(tee_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._fh = p.open("w", encoding="utf-8")

    def emit(self, text: str = "") -> None:
        if self.echo:
            print(text)
        self.lines.append(text)
        if self._fh is not None:
            self._fh.write(text + "\n")
            self._fh.flush()

    def step(self, index: int, title: str) -> None:
        self.emit()
        self.emit(f"━━━ 步骤 {index} · {title} ━━━")

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(Check(name, bool(ok), detail))
        tag = "[OK]  " if ok else "[FAIL]"
        self.emit(f"  {tag} {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            from .config import ScenarioError
            raise ScenarioError(f"验收项失败：{name} {detail}")
        return True

    def summary(self) -> None:
        passed = sum(1 for c in self.checks if c.ok)
        self.emit()
        self.emit("=" * 72)
        self.emit(f"验收结论：{passed}/{len(self.checks)} 项通过")
        for c in self.checks:
            self.emit(f"  {'[OK] ' if c.ok else '[XX] '} {c.name}")
        self.emit("=" * 72)

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> "Reporter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
