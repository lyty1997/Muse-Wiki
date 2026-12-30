# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""隔离的画布解释器只回传固定阶段、单调时刻和页序，不导入宿主依赖。"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path


class Phase(StrEnum):
    DECODE = "decode"
    TRANSFORM = "transform"
    PNG_WRITE = "png_write"
    CACHE = "layout_check"
    WEIGHTS = "weights"
    PP_LOAD = "pp_load"
    GUARD_LOAD = "guard_load"
    PNG_READ = "png_read"
    PP = "pp"
    GUARD = "guard"
    HIT = "layout_hit"
    CROP = "crop"
    CANDIDATE = "candidate"


class Recorder:
    """仅对宿主已创建的普通任务计时文件追加，观测失败不影响原操作。"""

    def __init__(self, target: Path | None) -> None:
        self._target = target
        self._current: tuple[Phase, int, int] | None = None

    def _emit(self, event: list[object]) -> None:
        if self._target is None:
            return
        try:
            flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self._target, flags)
            try:
                data = (json.dumps(event, separators=(",", ":")) + "\n").encode()
                if os.write(fd, data) != len(data):
                    self._target = None
            finally:
                os.close(fd)
        except OSError:
            # 缺失的完成事件由接收端标为未知，不能伪造调用成功或重置超时。
            self._target = None

    def order(self, pages: list[int]) -> None:
        self._emit(["order", pages])

    def executor(self, phase: Phase, model: object) -> None:
        """读取已初始化的 PaddleX 执行器，不能从命令、权重或候选卡推断调用。"""
        if self._target is None:
            return
        member = "paddlex_pipeline" if phase == Phase.PP else "paddlex_predictor"
        try:
            device = getattr(model, member).device
        except Exception:  # noqa: BLE001 — 能力缺失时继续执行，只标记设备未知
            device = None
        mask = os.environ.get("CUDA_VISIBLE_DEVICES", "")
        physical = None
        if (device == "gpu:0" and mask.isascii() and mask.isdecimal()
                and len(mask) <= 5):
            physical = int(mask)
        elif device != "cpu":
            device = "unknown"
        self._emit(["executor", phase, device, physical])

    def begin(self, phase: Phase, page: int = 0) -> None:
        if self._target is None:
            return
        start = time.monotonic_ns()
        self._current = (phase, page, start)
        self._emit([phase, page, start, None, "running"])

    def end(self, status: str = "ok") -> None:
        if self._current is not None:
            self._emit([*self._current, time.monotonic_ns(), status])
            self._current = None

    @contextmanager
    def span(self, phase: Phase, page: int = 0) -> Iterator[None]:
        self.begin(phase, page)
        try:
            yield
        except BaseException:
            self.end("failed")
            raise
        else:
            self.end()
