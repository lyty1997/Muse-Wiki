# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""缺口的页归属与复识窗口。只提前读来源，逐条补文仍由调用方负责。"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from docrestore.models import Gap, PageOCR
from docrestore.ocr.base import OCRInputMismatch
from docrestore.pipeline import flow, photo_timing
from docrestore.processing.cleaner import OCRCleaner
from docrestore.supervisor.base import ProcessTerminationError
from docrestore.utils.async_lifecycle import finish_before_cancel


class RepeatReviewRequired(RuntimeError):
    """来源或上下文存在未经确认的长重复。"""


def check_context(gap: Gap) -> None:
    if any(OCRCleaner().has_suspected_degenerate_run(text) for text in (
        gap.context_before, gap.context_after,
    )):
        raise RepeatReviewRequired("缺口上下文存在未经确认的长重复")


@dataclass(frozen=True, slots=True, repr=False)
class Source:
    name: str
    path: Path
    digest: str | None
    estimate: int

    @classmethod
    def capture(cls, name: str, page: PageOCR | Path) -> Source:
        if isinstance(page, Path):
            return cls(name, page, None, 0)
        return cls(name, page.ocr_input_path or page.image_path,
                   page.ocr_input_sha256, sys.getsizeof(page.raw_text))

    def check_registration(self, page: PageOCR | Path) -> None:
        active = self.capture(self.name, page)
        if (self.path, self.digest) != (active.path, active.digest):
            raise OCRInputMismatch("缺口复识的来源登记已改变")

    def verify_file(self) -> None:
        if self.digest is not None:
            try:
                with self.path.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
            except OSError as exc:
                raise OCRInputMismatch("缺口复识的输入已不可读") from exc
            if actual != self.digest:
                raise OCRInputMismatch("缺口复识的输入已改变")


@dataclass(frozen=True, slots=True, repr=False)
class Pair:
    """有序一对，末页只有本页。空元组表示无法唯一登记。"""

    name: str
    pages: tuple[Source, ...]

    @property
    def following(self) -> str | None:
        return self.pages[1].name if len(self.pages) == 2 else None

    async def verify(self, pages: Mapping[str, PageOCR | Path]) -> None:
        for source in self.pages:
            source.check_registration(pages[source.name])
        await self.recheck()

    async def recheck(self) -> None:
        def check() -> None:
            for source in self.pages:
                source.verify_file()

        if any(p.digest is not None for p in self.pages):
            await finish_before_cancel(asyncio.to_thread(check))


def register(
    names: list[str], order: list[str], pages: Mapping[str, PageOCR | Path],
) -> list[Pair]:
    """按登记顺序判断相邻，缺失、重名或越界都不能借别页补位。"""
    counts = Counter(order)
    sources = {
        name: Source.capture(name, pages[name])
        for name in order if counts[name] == 1 and name in pages
    }
    known: dict[str, Pair] = {}
    for index, name in enumerate(order):
        pair = order[index:index + 2]
        if all(key in sources for key in pair):
            known[name] = Pair(name, tuple(sources[k] for k in pair))
    return [known.get(name, Pair(name, ())) for name in names]


class Window:
    """任务内共用原有缓存。复识不并发，不持设备等待模型，不把预取错误记到前一项。"""

    def __init__(self, pairs: list[Pair], gaps: list[Gap]) -> None:
        self.cache: dict[str, str] = {}
        self._pairs = pairs
        self._gaps = gaps
        self._last = {p.name: i for i, pair in enumerate(pairs) for p in pair.pages}
        self._until = 0
        self._failure: tuple[int, type[Exception]] | None = None

    def _eligible(self, index: int, seen: dict[str, Source]) -> bool:
        pair = self._pairs[index]
        if not pair.pages or any(not p.digest for p in pair.pages):
            return False
        seen.update((p.name, p) for p in pair.pages)
        limits = flow.current()
        if len(seen) > limits.gap_pages:
            return False
        reserved = sum(map(sys.getsizeof, self.cache.values()))
        reserved += sum(p.estimate for k, p in seen.items() if k not in self.cache)
        return reserved <= limits.text_bytes

    async def prepare(
        self, index: int, read: Callable[[Source], Awaitable[str]],
    ) -> None:
        """至多四个缺口、四个不同页。超出内存估计或无绑定时保留按需读取。"""
        if self._failure is not None and self._failure[0] == index:
            _, failure = self._failure
            self._failure = None
            raise failure("该缺口的来源复识失败")
        limit = flow.current().gap_pages
        if limit == 1 or index < self._until:
            return
        seen: dict[str, Source] = {}
        for i in range(index, min(len(self._pairs), index + limit)):
            if not self._eligible(i, seen):
                break
            self._until = i + 1
            try:
                check_context(self._gaps[i])
                for source in self._pairs[i].pages:
                    # 复用的上一页也可能有未确认长重复，须先核对再取下一页。
                    await read(source)
            except ProcessTerminationError:
                raise
            except Exception as exc:
                if i == index:
                    raise
                # 不持有异常对象或 traceback。下一次需要同一页时按原合同重试。
                reason = (type(exc) if isinstance(
                    exc, (OCRInputMismatch, RepeatReviewRequired),
                ) else RuntimeError)
                self._failure = i, reason
                break
        photo_timing.point("gap_window", count=max(0, self._until - index),
                           cached=len(self.cache))

    def release(self, index: int) -> None:
        """该来源最后一次被引用后立即放下复识文本。"""
        for page in self._pairs[index].pages:
            if self._last[page.name] == index:
                self.cache.pop(page.name, None)
