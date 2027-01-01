# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""单次固定编排。段长采样不控制资源准入，设备租约不覆盖等待页队列的时间。"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import deque
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from docrestore.llm.cache import LLMCache
from docrestore.models import PageOCR
from docrestore.pipeline import photo_timing
from docrestore.pipeline.config import LLMConfig
from docrestore.pipeline.rate_controller import RateController
from docrestore.supervisor.base import ProcessTerminationError
from docrestore.utils.async_lifecycle import finish_before_cancel


class Window(BaseModel):
    """服务端已经核准的执行窗口，不能由请求切换端点或模型。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    rotation: Literal["book", "batch"] = "book"
    leaves: int = Field(default=4, ge=1, le=4)
    pages: int = Field(default=4, ge=1, le=4)
    gap_pages: int = Field(default=1, ge=1, le=4)
    text_bytes: int = Field(default=16 << 20, ge=1, le=16 << 20)


_DEFAULT = Window()
_current: ContextVar[Window | None] = ContextVar("schedule_window", default=None)


def current() -> Window:
    return _current.get() or _DEFAULT


@contextmanager
def executing(window: Window) -> Iterator[None]:
    preset = _current.set(window)
    try:
        yield
    finally:
        _current.reset(preset)


class LeafWindow:
    """按登记顺序准入，取消或终止未确认时在移交名额之前封口。"""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(current().leaves)
        self._stopped = False

    @asynccontextmanager
    async def enter(self) -> AsyncIterator[None]:
        async with self._slots:
            if self._stopped:
                raise RuntimeError("已有分册取消或终止未确认，停止新分册")
            try:
                yield
            except (asyncio.CancelledError, ProcessTerminationError):
                self._stopped = True
                raise


async def shared_target(
    cache: LLMCache, controller: RateController, config: LLMConfig,
    index: int, text: str, offset: int,
) -> int:
    """冷启动按本册序号，后续只让共享估计决定尚未记录的切点。"""
    if index < len(controller.COLD_START_SEQUENCE):
        return controller.COLD_START_SEQUENCE[index]
    limit = config.max_chars_per_segment
    target = min(limit, controller.target_segment_chars())
    if len(text) <= offset:
        return target
    anchor = json.dumps([
        "cuts-v1", limit, config.segment_overlap_lines, index, offset,
        text[max(0, offset - 128):offset],
    ])
    return await finish_before_cancel(asyncio.to_thread(
        cache.pin_target, model=config.model, api_base=config.api_base,
        anchor=anchor, suggested=target, minimum=min(limit, controller.MIN_CHARS),
        maximum=min(limit, controller.MAX_CHARS),
    ))


class PageQueue(asyncio.Queue[PageOCR | None]):
    """每册单生产者与单消费者。容量只算待处理正文，不含整册审计必须保留的证据。"""

    def __init__(self, deferred: list[PageOCR] | None = None) -> None:
        # 自行等待两个额度。底层队列必须能在满载时立即传递退出标记。
        super().__init__()
        self.window = current()
        self.producer: asyncio.Task[None] | None = None
        self._available = asyncio.Event()
        self._aborted = False
        self._charges: deque[int] = deque()
        self._bytes = 0
        self._deferred = deferred
        self._position = 0
        self.peak_pages = 0
        self.peak_bytes = 0

    def abandon(self) -> None:
        """消费者已失败。被取消保护的发布也须能退回，否则无法等待写者完成。"""
        self._aborted = True
        self._available.set()

    def _fits(self, size: int) -> bool:
        return (len(self._charges) < self.window.pages
                and self._bytes + size <= self.window.text_bytes)

    async def put(self, item: PageOCR | None) -> None:
        if item is None:
            self.put_nowait(None)
            return
        if self._deferred is not None:
            # 保守整册路径直接使用原有全册页引用，不再排一份待处理页。
            if not self._deferred or self._deferred[-1] is not item:
                raise ValueError("整册页与生产者的交接次序不一致")
            return
        size = sys.getsizeof(item.raw_text)
        if item.cleaned_text is not None and item.cleaned_text is not item.raw_text:
            size += sys.getsizeof(item.cleaned_text)
        if size > self.window.text_bytes:
            raise ValueError("单页正文超出流式交接内存上限")
        if not self._fits(size):
            with photo_timing.span("backpressure"):
                while not self._aborted and not self._fits(size):
                    self._available.clear()
                    await self._available.wait()
        if self._aborted:
            return
        self._charges.append(size)
        self._bytes += size
        self.peak_pages = max(self.peak_pages, len(self._charges))
        self.peak_bytes = max(self.peak_bytes, self._bytes)
        self.put_nowait(item)

    async def get(self) -> PageOCR | None:
        if self._deferred is not None and self._position < len(self._deferred):
            page = self._deferred[self._position]
            self._position += 1
            return page
        result = await super().get()
        if result is None:
            if self.producer is not None:
                # 所有入口都在退出信号后确认整册成功，避免尾页失败留下截断成稿。
                await asyncio.shield(self.producer)
            photo_timing.point(
                "page_window", peak=self.peak_pages, text_bytes=self.peak_bytes,
                deferred=int(self._deferred is not None),
            )
        elif self._charges:
            self._bytes -= self._charges.popleft()
            self._available.set()
        return result
