# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""同一执行器的两个实际画布目录和另一个只需要 GPU 的调用者。"""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from docrestore.ocr.engine_manager import EngineManager, gpu_operation
from docrestore.pipeline import canvas_ocr
from docrestore.pipeline.leases import Capacity
from tests.pipeline.test_canvas_reuse import _Calls


def _managed(
    book: _Calls, patch: pytest.MonkeyPatch, *, gpu: bool,
) -> EngineManager:
    """只替代设备和神经网络，保留执行许可、进程入口、缓存与真实成稿核对。"""
    manager = EngineManager(book.config.ocr, asyncio.Lock())
    manager.leases.capacity = Capacity(4, 16384, 2, 1)
    patch.setattr(manager, "_engine", book.engine)
    patch.setattr(manager, "ensure", AsyncMock(return_value=book.engine))
    book.pipeline.set_engine_manager(manager)
    if gpu:
        device = SimpleNamespace(
            is_compiled_with_cuda=lambda: True,
            cuda=SimpleNamespace(device_count=lambda: 1),
        )
        patch.setitem(sys.modules, "paddle", SimpleNamespace(device=device))
        patch.setattr(canvas_ocr, "canvas_device", lambda *a: ("gpu:0", "explicit_gpu"))
    book.config.canvas_ocr.device = "gpu:0" if gpu else "cpu"
    return manager


class _Pause:
    """挂起真实前置入口，允许并行观察另一册的准备和推理。"""

    def __init__(self, manager: EngineManager, book: _Calls, mode: str) -> None:
        self.manager = manager
        self.book = book
        self.held = mode in ("gpu", "cancel")
        self.wanted = "verify" if mode == "warm" else "infer"
        self.parked, self.resume = asyncio.Event(), asyncio.Event()
        self.other, self.prepared = asyncio.Event(), asyncio.Event()
        self.original = canvas_ocr._command
        self.serial = asyncio.Lock()

    async def command(self, args: list[str], *a: Any, **kw: Any) -> None:
        if Path(args[1]).name == "preprocess.py":
            stage = args[args.index("--step") + 1] if "--step" in args else "infer"
            first = self.book.output in Path(args[2]).parents
            if stage == self.wanted:
                if first and not self.parked.is_set():
                    assert self.manager.gpu_lock.locked() == self.held
                    self.parked.set()
                    await self.resume.wait()
                if not first:
                    self.other.set()
            if stage == "prepare" and not first:
                self.prepared.set()
        # 夹具把两个 CLI 放到同进程，保护 sys.argv；挂起点在此前。
        async with self.serial:
            await self.original(args, *a, **kw)


@pytest.mark.parametrize(("mode", "pages"), [
    ("cpu", None), ("gpu", None), ("cancel", None), ("cpu", 1),
    ("gpu", 1), ("cancel", 1), ("warm", 1),
])
async def test_other_book_and_probe_follow_real_device_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, pages: int | None,
) -> None:
    book = _Calls(tmp_path, monkeypatch)
    book.config.canvas_ocr.handoff_pages = pages
    manager = _managed(book, monkeypatch, gpu=mode != "cpu")
    source = shutil.copytree(book.source, tmp_path / "other")
    second = tmp_path / "out2"
    if mode == "warm":
        for src, dst in ((book.source, book.output), (source, second)):
            await book.pipeline.process_many(src, dst, gpu_lock=manager.gpu_lock)
        book.pp.clear()
        book.guard.clear()
        book.vl.clear()
    pause = _Pause(manager, book, mode)
    device = asyncio.Event()

    async def probe() -> None:
        async with gpu_operation(manager, manager.gpu_lock):
            device.set()

    monkeypatch.setattr(canvas_ocr, "_command", pause.command)
    run = book.pipeline.process_many
    first = asyncio.create_task(run(
        book.source, book.output, gpu_lock=manager.gpu_lock,
    ))
    tasks: list[asyncio.Task[Any]] = [first]
    try:
        await asyncio.wait_for(pause.parked.wait(), 5)
        assert not book.pipeline._canvas_lock.locked()
        tasks += [
            asyncio.create_task(run(source, second, gpu_lock=manager.gpu_lock)),
            asyncio.create_task(probe()),
        ]
        if pages:
            await asyncio.wait_for(pause.prepared.wait(), 5)
        if pause.held:
            await asyncio.wait_for(manager.leases.wait_queued(), 3)
            assert not pause.other.is_set()
            assert not device.is_set()
        else:
            ready = asyncio.gather(pause.other.wait(), device.wait())
            await asyncio.wait_for(ready, 5)
        assert not first.done()
        if mode == "cancel":
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first, 4)
            assert not book.marker.exists()
        else:
            pause.resume.set()
            assert (await asyncio.wait_for(first, 8)).output_path.is_file()
        result, _ = await asyncio.wait_for(asyncio.gather(*tasks[1:]), 8)
        assert result.output_path.is_file()
        assert second in result.output_path.parents
        assert pause.other.is_set()
        assert device.is_set()
        if mode == "warm":
            assert book.pp == book.guard == book.vl == []
    finally:
        pause.resume.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert not manager.gpu_lock.locked()
    assert not manager.leases.active
    assert not manager.leases.queued
