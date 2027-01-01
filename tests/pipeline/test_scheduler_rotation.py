# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""同卡交替的调度反例，使用真实资源队列和受控模型进程。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock

import pytest

from docrestore.ocr import engine_manager
from docrestore.pipeline import flow, llama_swap
from docrestore.pipeline.config import OCRConfig, PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.resources import Stage
from tests.pipeline.test_scheduler_baseline import TwoBooks
from tests.support.llm_slot import bind_unit


class _Card:
    def __init__(self, patch: pytest.MonkeyPatch, pipe: Pipeline,
                 lock: asyncio.Lock) -> None:
        self.cfg = OCRConfig(model="paddle-ocr/ppocr-v4", gpu_id="1",
                             paddle_pipeline="basic", enable_content_crop=False)
        self.manager = engine_manager.EngineManager(self.cfg, lock)
        pipe.set_engine_manager(self.manager)
        pipe.llama_swap = self.swap = llama_swap.LlamaSwap(self.manager, "same-card")
        self.pipe = pipe
        self.workers: list[Mock] = []
        self.events: list[str] = []
        self.busy = False
        self.ocr = AsyncMock()
        self.reocr: AsyncMock | None = None

        def create(name: str, cfg: OCRConfig, *a: object, **kw: object) -> Mock:
            assert lock.locked()
            assert not self.busy
            self.events.append("load-" + str(cfg.gpu_id))
            engine = Mock(
                initialize=AsyncMock(), shutdown=AsyncMock(), is_ready=True,
                ocr=self.ocr,
                reocr_page=self.reocr or AsyncMock(return_value=cfg.gpu_id),
                card=cfg.gpu_id,
            )
            self.workers.append(engine)
            return engine

        async def control(action: str, *args: object) -> None:
            assert not self.busy
            self.events.append(action)
            if action == "start":
                assert self.manager.engine is None
            await asyncio.sleep(0)

        patch.setattr(engine_manager, "create_engine", create)
        patch.setattr(engine_manager, "_lookup_gpu_name", lambda *a, **kw: "stub")
        patch.setattr(llama_swap, "_control", control)
        patch.setattr(llama_swap, "_ready", AsyncMock())
        bind_unit(patch)

    async def close(self) -> None:
        await self.manager.shutdown()
        for worker in self.workers:
            worker.shutdown.assert_awaited_once()
        assert not self.manager.leases.active
        assert not self.manager.leases.queued
        assert not self.manager.gpu_lock.locked()


@pytest.mark.parametrize("preheat", [False, True])
async def test_waiting_book_survives_rotation(
    monkeypatch: pytest.MonkeyPatch, *, preheat: bool,
) -> None:
    pipe = Pipeline(PipelineConfig())
    rig = _Card(monkeypatch, pipe, asyncio.Lock())
    original = await pipe._resolve_ocr_engine(rig.cfg, lambda *a, **kw: None)

    async def next_page() -> None:
        async with pipe._locked_ocr_engine(original, rig.manager.gpu_lock) as engine:
            assert rig.manager.gpu_lock.locked()
            assert engine is rig.manager.engine
            assert getattr(engine, "card", "") == "1"

    async with rig.swap.inference():
        rig.busy = True
        tasks = [asyncio.create_task(next_page())]
        if preheat:
            tasks.append(asyncio.create_task(rig.swap.warmup(
                rig.cfg.model_copy(update={"gpu_id": "2"}),
            )))
        await asyncio.wait_for(rig.manager.leases.wait_queued(), 1)
        await asyncio.sleep(0)
        assert rig.events == ["load-1", "start"]
        assert all(not task.done() for task in tasks)
        rig.busy = False
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert rig.events == ["load-1", "start", "stop", "load-1"] + (
            ["load-2"] if preheat else []
        )
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)
        await rig.close()


async def test_shutdown_is_not_a_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = Pipeline(PipelineConfig())
    rig = _Card(monkeypatch, pipe, asyncio.Lock())
    original = await pipe._resolve_ocr_engine(rig.cfg, lambda *a, **kw: None)
    await rig.close()
    with pytest.raises(RuntimeError, match="已释放"):
        async with pipe._locked_ocr_engine(original, None):
            pytest.fail("已关闭的引擎被重新启动")
    assert rig.events == ["load-1"]


async def test_reocr_uses_its_own_book_not_last_rotated_book(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = Pipeline(PipelineConfig())
    rig = _Card(monkeypatch, pipe, asyncio.Lock())
    original = await pipe._resolve_ocr_engine(rig.cfg, lambda *a, **kw: None)
    await rig.manager.ensure(rig.cfg.model_copy(update={"gpu_id": "2"}))
    async with rig.swap.inference():
        assert not rig.manager.engine
    try:
        result = await pipe._reocr_cached(
            "p", {"p": Path("p.jpg")}, {}, None, ocr_binding=original,
        )
        assert result == "1"
        assert rig.events == ["load-1", "load-2", "start", "stop", "load-1"]
    finally:
        await rig.close()


async def test_three_waiting_bindings_keep_their_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = Pipeline(PipelineConfig())
    rig = _Card(monkeypatch, pipe, asyncio.Lock())
    bindings = [
        await pipe._resolve_ocr_engine(
            rig.cfg.model_copy(update={"gpu_id": name}), lambda *a, **kw: None,
        ) for name in ("1", "2", "3")
    ]
    done: list[int] = []

    async def read(index: int) -> None:
        async with pipe._locked_ocr_engine(bindings[index], None) as engine:
            assert getattr(engine, "card", "") == str(index + 1)
            assert rig.manager.leases.active[0].use.stage == Stage.PRIMARY
            done.append(index)

    async with rig.manager.gpu_lock:
        tasks = [asyncio.create_task(read(i)) for i in range(3)]
        await asyncio.wait_for(rig.manager.leases.wait_queued(), 1)
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert done == [0, 1, 2]
        assert rig.events == [f"load-{n}" for n in (1, 2, 3, 1, 2, 3)]
    finally:
        await rig.close()


@pytest.mark.parametrize("strategy", ["book", "batch"])
async def test_tree_with_unit_reuses_without_fake_invocations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strategy: Literal["book", "batch"],
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider="local", lines=(20, 20))
    rig = _Card(monkeypatch, books.pipe, books.scheduler.gpu_lock)
    rig.ocr.side_effect = books.ocr
    books.pipe.config.ocr = rig.cfg
    books.cfg = rig.swap.config().model_copy(update={
        "enable_prediction": True, "enable_final_refine": False,
        "enable_refine": True, "enable_cache": True, "enable_gap_fill": False,
    })
    try:
        with flow.executing(flow.Window(rotation=strategy, pages=1)):
            first = await books.baseline(monkeypatch)
            assert first.counts["requestA"] == first.counts["requestB"] == 2
            assert rig.events.count("start") >= 1
            before = len(rig.events)
            replay = await books.baseline(monkeypatch)
            assert replay.counts["hitA"] == replay.counts["hitB"] == 2
            assert not replay.counts["requestA"] + replay.counts["requestB"]
            assert rig.events[before:] == ["stop", "load-1"]
            before = len(rig.events)
            books.changed = True
            edit = await books.baseline(monkeypatch)
            assert edit.counts["requestA"] == 1
            assert edit.counts["requestB"] == 0
            assert edit.counts["hitA"] == 1
            assert edit.counts["hitB"] == 2
            assert rig.events[before:].count("start") == 1
    finally:
        await rig.close()


async def test_reused_adapter_identity_is_not_a_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = Pipeline(PipelineConfig())
    rig = _Card(monkeypatch, pipe, asyncio.Lock())
    engine = Mock(initialize=AsyncMock(), shutdown=AsyncMock(), is_ready=True)
    cards: list[str | None] = []

    def rebind(name: str, cfg: OCRConfig, *a: object, **kw: object) -> Mock:
        cards.append(cfg.gpu_id)
        engine.card = cfg.gpu_id
        return engine

    monkeypatch.setattr(engine_manager, "create_engine", rebind)
    first = await pipe._resolve_ocr_engine(rig.cfg, lambda *a, **kw: None)
    await rig.manager.ensure(rig.cfg.model_copy(update={"gpu_id": "2"}))
    assert rig.manager.engine is first.engine
    try:
        for _ in range(2):
            async with pipe._locked_ocr_engine(first, None) as active:
                assert getattr(active, "card", "") == "1"
    finally:
        await rig.manager.shutdown()
    assert cards == ["1", "2", "1"]
    assert engine.shutdown.await_count == 3


async def test_only_this_page_can_reuse_its_live_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docrestore.pipeline.leases import Use

    rig = _Card(monkeypatch, Pipeline(PipelineConfig()), asyncio.Lock())
    pool = rig.manager.leases

    async def take() -> None:
        async with pool.preheat(page):
            pytest.fail("另一任务取得了本页的交接许可")

    async with pool.hold(Use(Stage.PRIMARY)) as page:
        with pytest.raises(RuntimeError, match="独占许可"):
            await asyncio.create_task(take())
    with pytest.raises(RuntimeError, match="独占许可"):
        await take()
    async with pool.hold(Use(Stage.PRIMARY, cards=(0,))) as page:
        with pytest.raises(RuntimeError, match="独占许可"):
            await take()
    await rig.close()
