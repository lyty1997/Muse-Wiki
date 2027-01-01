# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""本轮照片任务的进度及计时。阶段只能发布固定值，不能干预业务决策。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from docrestore.models import TaskProgress
from docrestore.pipeline.profiler import MemoryProfiler, current_profiler

logger = logging.getLogger(__name__)
Progress = Callable[[TaskProgress], None]
Metric = str | int | float | None
_MESSAGES = {
    "waitCanvas": "等待画布",
    "waitGpu": "等待设备",
    "snapshot": "核对来源快照",
    "prepare": "CPU 生成候选图",
    "load": "加载前置模型",
    "pp": "PP 版面和文字识别",
    "guard": "图表保护识别",
    "verify": "核对前置缓存",
    "crop": "CPU 裁剪正文",
    "handoff": "前置交接",
    "primary": "主识别调用中",
    "cached": "主识别已复用",
    "audit": "核验画布、主识别与成稿",
    "allCached": "全部复用，正在核验",
    "unknown": "设备未核实",
}
_REASONS = {
    "memory_low", "memory_unknown", "profile_cpu", "explicit_cpu", "unmanaged_cpu",
    "gpu_missing", "gpu_hidden", "explicit_gpu", "auto_gpu",
}


@dataclass
class Run:
    code: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    devices: dict[str, str] = field(default_factory=dict)
    processes: dict[object, int] = field(default_factory=dict)

    def device(self, value: str) -> str:
        """只在本轮内使用可比别名。物理标识、命令和掩码均不得进观测输出。"""
        if value == "cpu":
            return "CPU"
        if value.startswith("gpu:") and value[4:].isascii() and value[4:].isdigit():
            return self.devices.setdefault(value, f"GPU-{len(self.devices) + 1}")
        return "?"


@dataclass
class Book:
    run: Run
    number: int
    publish: Progress | None
    started: int = field(default_factory=time.monotonic_ns)
    total: int = 0
    prepared: int = 0
    published: int = 0
    selected: str = "?"
    reason: str = "unknown"
    inferred: set[int] = field(default_factory=set)
    protected: set[int] = field(default_factory=set)
    reused: set[int] = field(default_factory=set)
    main_hits: set[int] = field(default_factory=set)
    main_calls: set[int] = field(default_factory=set)
    attempts: Counter[int] = field(default_factory=Counter)
    extra_crops: Counter[int] = field(default_factory=Counter)
    active_device: str = "?"
    layout_device: str = "?"
    main_selected: str = "?"
    missing: bool = False
    layout_complete: bool = False
    invalid: set[int] = field(default_factory=set)
    display: tuple[str, bool] | None = None
    started_pages: dict[str, set[int]] = field(default_factory=dict)
    confirmed: set[int] = field(default_factory=set)

    def census(
        self, layer: str, done: set[int], hits: set[int], outcome: str,
    ) -> None:
        """撤销只计入曾进入该层且未完成的页，缺测不能算成未执行。"""
        started = self.started_pages.get(layer, set())
        pending = started - done - hits
        absent = self.total - len(started | done | hits)
        trusted = not self.missing and not hits & started and absent >= 0
        if outcome == "returned" and (absent or pending):
            trusted = False
        point(
            "census", layer=layer, pages=self.total, confirmed=len(done),
            hits=len(hits), failed=len(pending) if outcome == "failed" else 0,
            cancelled=len(pending) if outcome == "cancelled" else 0,
            not_started=absent if trusted else None,
            unknown=(0 if trusted else absent) + (
                len(pending) if outcome == "returned" else 0
            ),
        )

    def finish(self, result: str) -> None:
        """只有可核对的层给出数量。异常收尾时显式保留剩余和未知。"""
        completed = self.main_hits | self.main_calls
        self.census("pp", self.inferred, self.reused, result)
        self.census("guard", self.protected, self.reused, result)
        self.census("primary", self.confirmed, self.main_hits, result)
        point(
            "balance", outcome=result, pages=self.total,
            pp=len(self.inferred) if self.layout_complete else None,
            guard=len(self.protected) if self.layout_complete else None,
            layout_hits=len(self.reused) if self.layout_complete else None,
            primary_hits=len(self.main_hits),
            invalidated=len(self.invalid - self.main_hits),
            retried=sum(n > 1 for n in self.attempts.values()),
            recrops=sum(self.extra_crops.values()),
            replies=len(self.main_calls), unconfirmed=self.total - len(completed),
            complete=int(result == "returned" and not self.missing
                         and self.layout_complete and self.total == len(completed)
                         and self.confirmed == self.main_calls
                         and not self.main_calls & self.main_hits),
        )

    def selection(self, device: str, reason: str) -> None:
        self.selected = self.run.device(device)
        self.reason = reason if reason in _REASONS else "unknown"
        point("selection", selected=self.selected, reason=self.reason)

    def status(self, action: str, *, main: bool = False) -> None:
        if self.publish is None or self.total < 1:
            return
        self.display = (action, main)
        seconds = (time.monotonic_ns() - self.started) // 1_000_000_000
        actual = self.active_device if main else self.layout_device
        current = self.published if main else self.prepared
        hits = len(self.main_hits if main else self.reused)
        selected = self.main_selected if main else self.selected
        reason = "unknown" if main else self.reason
        text = _MESSAGES[action]
        if reason == "memory_low":
            text = "显存不足，前置使用 CPU · " + text
        params = {
            "current": str(current), "total": str(self.total), "seconds": str(seconds),
            "hits": str(hits), "selected": selected, "actual": actual, "reason": reason,
        }
        fallback = (
            f"{text} {current}/{self.total} · {seconds} 秒 · 复用 {hits}"
            f" · 选定 {selected} · 实际 {'未调用' if actual == 'none' else actual}"
        )
        try:
            self.publish(TaskProgress(
                stage="ocr" if main else "preprocess", current=current,
                total=self.total, percent=round(100 * current / self.total, 1),
                message=fallback, message_key="photo." + action,
                message_params=params,
            ))
        except Exception:  # noqa: BLE001 — 独立的额外观察者不得中断识别
            self.publish = None
            self.missing = True
            logger.warning("照片补充进度不可用，本轮停止推送观测")


_run: ContextVar[Run | None] = ContextVar("photo_run", default=None)
_book: ContextVar[Book | None] = ContextVar("photo_book", default=None)
_ordinal: ContextVar[int] = ContextVar("photo_ordinal", default=1)
_batch: ContextVar[int] = ContextVar("photo_batch", default=1)
_pages: ContextVar[dict[Path, int] | None] = ContextVar("photo_pages", default=None)
_disabled = ContextVar("private_photo_timing", default=False)
_recrop = ContextVar("photo_recrop", default=False)


def current() -> Book | None:
    return _book.get()


@contextmanager
def task(*, private: bool) -> Iterator[None]:
    token = _run.set(None if private else Run())
    disabled = _disabled.set(private)
    active = _book.set(None)
    try:
        yield
    finally:
        _book.reset(active)
        _disabled.reset(disabled)
        _run.reset(token)


@contextmanager
def tree() -> Iterator[None]:
    """命令行只在显式性能分析时启用，一棵目录树共用同一个运行编号。"""
    if (_run.get() is None and not _disabled.get()
            and isinstance(current_profiler(), MemoryProfiler)):
        with task(private=False):
            yield
    else:
        yield


@contextmanager
def ordinal(index: int) -> Iterator[None]:
    token = _ordinal.set(index)
    try:
        yield
    finally:
        _ordinal.reset(token)


@contextmanager
def book(enabled: bool, publish: Progress | None) -> Iterator[None]:
    run = _run.get()
    active = enabled and not _disabled.get() and (
        run is not None or isinstance(current_profiler(), MemoryProfiler)
    )
    item = Book(run or Run(), _ordinal.get(), publish) if active else None
    token = _book.set(item)
    try:
        with span("book"):
            yield
    except BaseException as exc:
        if item:
            cancelled = isinstance(exc, asyncio.CancelledError)
            item.finish("cancelled" if cancelled else "failed")
        raise
    else:
        if item:
            item.finish("returned")
    finally:
        _book.reset(token)


@contextmanager
def batch(index: int, pages: dict[Path, int]) -> Iterator[None]:
    a = _batch.set(index)
    b = _pages.set(pages)
    try:
        yield
    finally:
        _pages.reset(b)
        _batch.reset(a)


def page(path: Path) -> int:
    return (_pages.get() or {}).get(path, 0)


@contextmanager
def publishing(index: int, number: int) -> Iterator[None]:
    """同批的排队、推理和结果交接使用相同批号。"""
    with batch(index, {}), span("publish_page", page=number):
        yield
    item = current()
    if item:
        item.published = number


@contextmanager
def derived(source: Path, target: Path) -> Iterator[None]:
    """侧栏重裁沿用原页序，重裁和超时重试分别计数。"""
    token = _pages.set({target: page(source)})
    crop = _recrop.set(True)
    try:
        with span("recrop", page=page(target)):
            yield
    finally:
        _recrop.reset(crop)
        _pages.reset(token)


def record(
    name: str, start: int, stop: int, status: str = "ok", /, **fields: Metric,
) -> None:
    current_book = current()
    profiler = current_profiler()
    if current_book is None or not isinstance(profiler, MemoryProfiler):
        return
    try:
        profiler.record_interval(
            "photo." + name, start / 1e9, (stop - start) / 1e9,
            run=current_book.run.code, book=current_book.number, batch=_batch.get(),
            status=status, **fields,
        )
    except Exception:  # noqa: BLE001 — 仅隔离计时输出，不能掩盖原业务结果
        if not current_book.missing:
            logger.warning("本轮照片诊断不完整")
        current_book.missing = True


def point(name: str, **fields: Metric) -> None:
    now = time.monotonic_ns()
    record(name, now, now, **fields)


def configuration(pages: int, requested: str, effective: str, layout: str) -> None:
    item = current()
    if item is None:
        return
    options = {
        "auto", "manual", "cpu", "cpu_structure", "gpu_low", "gpu_balanced",
        "gpu_server",
    }
    item.total = pages
    point("configuration", pages=pages,
          requested=requested if requested in options else None,
          resolved=effective if effective in options else None,
          layout="auto" if layout == "auto" else item.run.device(layout))


@contextmanager
def _elapsed(name: str) -> Iterator[None]:
    """长时间无新页时刷新已有进度，不写页完成文件，也不创建后台任务。"""
    item = current()
    if (not item or item.publish is None or not item.display
            or name not in ("audit", "primary_request", "canvas_wait", "gpu_wait")):
        yield
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        yield
        return
    action, main = item.display
    timer: asyncio.TimerHandle

    def refresh() -> None:
        nonlocal timer
        if item.display == (action, main) and item.publish is not None:
            item.status(action, main=main)
            timer = loop.call_later(2, refresh)

    timer = loop.call_later(2, refresh)
    try:
        yield
    finally:
        timer.cancel()


@contextmanager
def waiting_for_resource(*, device: bool, main: bool) -> Iterator[None]:
    """等待阶段许可时沿用进度消息。单独保留租约计时，不重复计入裸锁等待。"""
    item = current()
    if item is None:
        yield
        return
    previous = item.display
    action = "waitGpu" if device else "waitCanvas"
    item.status(action, main=main)
    try:
        with _elapsed("gpu_wait" if device else "canvas_wait"):
            yield
    finally:
        if item.display == (action, main):
            item.display = previous


@contextmanager
def span(name: str, **fields: Metric) -> Iterator[None]:
    if current() is None:
        yield
        return
    start = time.monotonic_ns()
    try:
        with _elapsed(name):
            yield
    except BaseException as exc:
        status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        record(name, start, time.monotonic_ns(), status, **fields)
        raise
    else:
        record(name, start, time.monotonic_ns(), **fields)


@asynccontextmanager
async def lock(
    mutex: asyncio.Lock, kind: Literal["canvas", "gpu", "switch", "model", "owner"],
) -> AsyncIterator[None]:
    """从原异步上下文的进入与退出记录区间，保留自定义锁的唤醒与清理行为。"""
    item = current()
    if item is None:
        async with mutex:
            yield
        return
    wait_stage = kind + "_wait"
    waiting = mutex.locked() and kind in ("canvas", "gpu")
    if waiting:
        item.status("waitCanvas" if kind == "canvas" else "waitGpu",
                    main=bool(_pages.get()))
    wait = time.monotonic_ns()
    entered = False
    try:
        with _elapsed(wait_stage if waiting else ""):
            async with mutex:
                entered = True
                if waiting:
                    item.display = None
                record(wait_stage, wait, time.monotonic_ns())
                with span(kind + "_held"):
                    yield
    except BaseException as exc:
        if not entered:
            cancelled = isinstance(exc, asyncio.CancelledError)
            status = "cancelled" if cancelled else "failed"
            record(wait_stage, wait, time.monotonic_ns(), status)
        raise


class _Prediction(BaseModel):
    """只接收确定的本机 Paddle 客户端回读，服务端另由进程证据核实。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    start: int = Field(ge=0)
    stop: int = Field(ge=0)
    device: Literal["cpu", "gpu:0", "unknown"]
    ordinal: int | None = Field(ge=0, le=65535)


def primary_hit(path: Path) -> None:
    item = current()
    number = page(path)
    if item and number:
        item.main_hits.add(number)
        point("primary_hit", page=number)
        item.status("cached", main=True)


@contextmanager
def primary(
    path: Path, process: object | None, selected: str,
) -> Iterator[dict[str, object]]:
    item = current()
    receipt: dict[str, object] = {}
    if item is None:
        yield receipt
        return
    number = page(path)
    calls = item.extra_crops if _recrop.get() else item.attempts
    calls[number] += 1
    if number:
        item.started_pages.setdefault("primary", set()).add(number)
    item.main_selected = item.run.device(selected)
    generation = (
        item.run.processes.setdefault(process, len(item.run.processes) + 1)
        if process is not None else None
    )
    item.active_device = "?"
    item.status("primary", main=True)
    info = dict[str, Metric](
        page=number, attempt=calls[number], worker=generation,
        recrop=int(_recrop.get()),
        selected=item.main_selected,
    )
    start = time.monotonic_ns()
    with span("primary_request", **info):
        yield receipt
    if not receipt.get("ok"):
        point("primary_failed", **info)
        return
    if number:
        item.main_calls.add(number)
    try:
        evidence = _Prediction.model_validate(receipt.get("execution"))
    except ValidationError:
        item.missing = True
        point("primary_unknown", **info)
        return
    if not start <= evidence.start <= evidence.stop <= time.monotonic_ns():
        item.missing = True
        point("primary_unknown", **info)
        return
    logical = None
    if evidence.device == "cpu":
        item.active_device = "CPU"
    elif evidence.device == "gpu:0" and evidence.ordinal is not None:
        item.active_device = item.run.device(f"gpu:{evidence.ordinal}")
        logical = 0
    if number:
        item.confirmed.add(number)
    record("primary_predict", evidence.start, evidence.stop, **info,
           executor=item.active_device, logical=logical)


def audit_status() -> None:
    item = current()
    if item is None:
        return
    warm = (
        not item.missing and item.layout_complete
        and len(item.main_hits) == len(item.reused) == item.total
        and not item.attempts and not item.extra_crops
        and not item.inferred and not item.protected
    )
    if warm:
        item.active_device = "none"
    elif item.missing:
        item.active_device = "?"
    point("primary_done", pages=item.total, hits=len(item.main_hits),
          called=len(item.main_calls), attempts=sum(item.attempts.values()))
    item.status("allCached" if warm else "audit", main=True)


def status(action: str) -> None:
    item = current()
    if item is not None:
        item.status(action)
