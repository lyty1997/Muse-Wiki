# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""核对隔离画布进程的计时回执，页序只取本轮在内存中建立的映射。"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, RootModel

from docrestore.canvas.activity import Phase
from docrestore.pipeline import photo_timing as timing


class _Event(RootModel[
    tuple[Literal["order"], list[int]]
    | tuple[Literal["executor"], Literal["pp", "guard"],
            Literal["gpu:0", "cpu", "unknown"], int | None]
    | tuple[Phase, int, int, int | None, Literal["running", "failed", "ok"]]
]):
    model_config = ConfigDict(strict=True)


_WORKER = {Phase.PNG_READ, Phase.PP, Phase.GUARD, Phase.HIT}
_DISPLAY = {
    Phase.DECODE: "prepare", Phase.TRANSFORM: "prepare", Phase.PNG_WRITE: "prepare",
    Phase.WEIGHTS: "verify", Phase.CACHE: "verify", Phase.PNG_READ: "verify",
    Phase.PP_LOAD: "load", Phase.GUARD_LOAD: "load", Phase.PP: "pp",
    Phase.GUARD: "guard", Phase.HIT: "verify", Phase.CANDIDATE: "crop",
    Phase.CROP: "crop",
}


@dataclass
class Reader:
    path: Path
    book: timing.Book
    source: list[int]
    started: int = field(default_factory=time.monotonic_ns)
    worker: list[int] = field(default_factory=list)
    offset: int = 0
    opened: tuple[Phase, int, int] | None = None
    broken: bool = False
    devices: dict[Phase, str] = field(default_factory=dict)
    last: int = 0

    def _device(self, phase: Phase, device: str, physical: int | None) -> None:
        if self.opened or phase in self.devices or not self.worker:
            raise ValueError("画布设备回读次序错误")
        name = "?"
        if device == "cpu" and physical is None:
            name = "CPU"
        if device == "gpu:0" and physical is not None and 0 <= physical <= 65535:
            name = self.book.run.device(f"gpu:{physical}")
        self.devices[phase] = name

    def _rows(self) -> list[_Event]:
        # 进程只顺序追加。未写完的一行留到下次，损坏或异常膨胀只使诊断失效。
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            data = stream.read(1_048_577)
        if len(data) > 1_048_576:
            raise ValueError("计时样本超过上限")
        complete = data[:data.rfind(b"\n") + 1]
        self.offset += len(complete)
        return [_Event.model_validate_json(row) for row in complete.splitlines()]

    def _order(self, order: list[int]) -> None:
        if (self.worker or self.opened
                or sorted(order) != list(range(1, len(self.source) + 1))):
            raise ValueError("画布页序无法核实")
        self.worker = [self.source[i - 1] for i in order]

    def _accept(self, event: _Event, now: int) -> None:
        data = event.root
        if len(data) == 2:
            self._order(data[1])
            return
        if len(data) == 4:
            self._device(Phase(data[1]), data[2], data[3])
            return
        phase, index, start, stop, result = data
        order = self.worker if phase in _WORKER else self.source
        if (not max(self.started, self.last) <= start <= now
                or not 0 <= index <= len(order)
                or (phase in _WORKER and index == 0)):
            raise ValueError("画布时间或序号越界")
        page = order[index - 1] if index else 0
        key = (phase, page, start)
        if result == "running":
            if self.opened or stop is not None:
                raise ValueError("阶段开始重复")
            self.opened = key
            if phase in (Phase.PP, Phase.GUARD):
                self.book.started_pages.setdefault(phase.value, set()).add(page)
                self.book.layout_device = self.devices.get(phase, "?")
            return
        if self.opened != key or stop is None or not start <= stop <= now:
            raise ValueError("阶段终态不匹配")
        self.opened = None
        self.last = stop
        if result == "ok":
            self._completed(phase, page)
        executor = self.devices.get(phase)
        timing.record(
            phase.value, start, stop, result, page=page, attempt=1,
            selected=self.book.selected, reason=self.book.reason,
            executor=executor, worker=self.book.number,
            logical=0 if executor and executor.startswith("GPU") else None,
        )

    def _completed(self, phase: Phase, page: int) -> None:
        pages = {
            Phase.PP: self.book.inferred,
            Phase.GUARD: self.book.protected,
            Phase.HIT: self.book.reused,
        }.get(phase)
        if pages is not None:
            if page in pages:
                raise ValueError("画布完成序号重复")
            pages.add(page)

    async def poll(self, *, final: bool) -> None:
        if self.broken:
            return
        try:
            rows = await asyncio.to_thread(self._rows)
            now = time.monotonic_ns()
            for row in rows:
                self._accept(row, now)
            if final:
                self._check_totals()
            elif self.opened:
                self.book.status(_DISPLAY[self.opened[0]])
        except Exception:  # noqa: BLE001 — 观测失败只能影响观测，仍传播取消
            self.unavailable()

    def _check_totals(self) -> None:
        done = self.book.inferred | self.book.reused
        total = self.book.total or len(self.source)
        if (self.opened or not self.worker or self.offset != self.path.stat().st_size
                or self.book.inferred != self.book.protected
                or self.book.inferred & self.book.reused
                or not set(self.source) <= done
                or done != set(range(1, max(self.source) + 1)) or len(done) > total):
            raise ValueError("前置计时缺失")
        if len(done) < total:
            return
        self.book.layout_complete = True
        if len(self.book.reused) == total:
            self.book.layout_device = "none"
        timing.point("layout_done", pages=total, pp=len(self.book.inferred),
                     guard=len(self.book.protected), hits=len(self.book.reused))

    def unavailable(self) -> None:
        self.broken = self.book.missing = True
        self.book.layout_device = "?"
        timing.point("layout_unknown", completed=self.book.prepared)
        self.book.status("unknown")


def check_cache(statuses: list[object]) -> None:
    """用独立清单与调用核对复用，不信任历史缺字段，也不改变业务清单的兼容解析。"""
    book = timing.current()
    if book is None:
        return
    hits = {i for i, code in enumerate(statuses, 1) if code == "hit"}
    allowed = (
        "cold", "invalid_manifest", "scope_changed", "page_changed", "hit",
        "invalid_evidence", "runtime_changed",
    )
    if (not book.layout_complete or hits != book.reused
            or any(code not in allowed for code in statuses)):
        book.missing = True
        book.layout_complete = False
        book.layout_device = "?"
        timing.point("manifest_unknown")
        return
    for i, reason in enumerate(statuses, 1):
        if isinstance(reason, str):
            timing.point("layout_cache", page=i, reason=reason)


@contextmanager
def observe(
    command: list[str], path: Path, images: list[Path],
    *, offset: int = 0,
) -> Iterator[Reader | None]:
    book = timing.current()
    if book is None:
        yield None
        return
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    except OSError:
        book.missing = True
        timing.point("layout_unknown")
        yield None
        return
    order = sorted(range(len(images)), key=lambda i: images[i].name)
    reader = Reader(path, book, [offset + i + 1 for i in order])
    command.extend(("--activity-file", str(path)))
    try:
        yield reader
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            book.missing = True
            timing.point("cleanup_unknown")
