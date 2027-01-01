# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""真实引擎管理器在 CPU 替身之间切换，检验等待期间的模型归属。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from docrestore.models import Gap, RefinedResult
from docrestore.ocr import engine_manager
from docrestore.pipeline.config import OCRConfig, PIIConfig, PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from tests.pipeline.test_pii_early_window import _make_page, _review_pipeline


class _SharedLock(asyncio.Lock):
    def __init__(self) -> None:
        super().__init__()
        self.first = asyncio.Event()
        self.second = asyncio.Event()

    async def __aenter__(self) -> None:
        if self.locked():
            (self.second if self.first.is_set() else self.first).set()
        await super().__aenter__()


@pytest.mark.parametrize("operation", ["single", "batch", "gap", "degraded", "cancel"])
async def test_switch_while_waiting_for_gpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    """按 A → 预热 B → A 复现退役实例被用来推理的错误。"""
    lock = _SharedLock()
    config = OCRConfig(
        model="paddle-ocr/ppocr-v4", paddle_pipeline="basic", gpu_id="2",
    )
    manager = engine_manager.EngineManager(config, lock)
    pipeline = Pipeline(PipelineConfig(ocr=config))
    pipeline.set_engine_manager(manager)
    cards: list[str | None] = []
    workers: list[Mock] = []

    def create(
        name: str, cfg: OCRConfig, *args: object, **kwargs: object,
    ) -> Mock:
        assert lock.locked()
        cards.append(cfg.gpu_id)
        engine = Mock(
            initialize=AsyncMock(), shutdown=AsyncMock(), is_ready=True,
            ocr=AsyncMock(return_value="A"),
            ocr_batch=AsyncMock(return_value=["A", "B"]),
            reocr_page=AsyncMock(return_value="A"),
        )
        workers.append(engine)
        if len(cards) == 3 and operation == "degraded":
            monkeypatch.setattr(manager, "_degraded_reason", "synthetic")
        return engine

    monkeypatch.setattr(engine_manager, "create_engine", create)
    monkeypatch.setattr(engine_manager, "_lookup_gpu_name", lambda *a, **kw: "mock")
    binding = await pipeline._resolve_ocr_engine(config, lambda *a, **kw: None)
    image = tmp_path / "a.jpg"

    async def infer() -> object:
        if operation == "gap":
            return await pipeline._reocr_cached(
                "a", {"a": image}, {}, lock, ocr_binding=binding,
            )
        batch = operation == "batch"
        return await pipeline._run_ocr_pages(
            binding, [image, tmp_path / "b.jpg"] if batch else [image],
            tmp_path, lock, use_batch=batch,
        )

    async with lock:
        switch = asyncio.create_task(
            manager.ensure(config.model_copy(update={"gpu_id": "1"})),
        )
        await asyncio.wait_for(lock.first.wait(), 5)
        pending = asyncio.create_task(infer())
        # 切换已取得执行许可并排在设备锁上，识别只能先排在许可队列中。
        await asyncio.wait_for(manager.leases.wait_queued(), 5)
        assert manager.leases.queued == 1
        assert not lock.second.is_set()
        assert not pending.done()
        if operation == "cancel":
            pending.cancel()
    await switch
    if operation == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert cards == ["2", "1"]
    else:
        if operation == "degraded":
            with pytest.raises(RuntimeError, match="降级"):
                await pending
        else:
            expected = {"batch": ["A", "B"], "single": ["A"], "gap": "A"}
            assert await pending == expected[operation]
        assert cards == ["2", "1", "2"]
    assert not lock.locked()
    assert not manager.leases.queued
    assert not manager.leases.active
    await manager.shutdown()
    for engine in workers:
        engine.shutdown.assert_awaited_once()
        if engine is workers[-1] and operation not in ("cancel", "degraded"):
            continue
        engine.ocr.assert_not_awaited()
        engine.ocr_batch.assert_not_awaited()
        engine.reocr_page.assert_not_awaited()


@pytest.mark.usefixtures("stub_canvas_stages")
async def test_gap_keeps_document_selection_across_interleaved_warmup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 首识后另一配置 B 预热完成，A 补缺仍须使用首识所属的模型。"""
    out = tmp_path / "out"
    page = _make_page(out, "sample", "首段。尾段。")
    pipeline, llm, _, _ = _review_pipeline([page], monkeypatch)
    monkeypatch.setattr("docrestore.pipeline.canvas_ocr.verify_canvas_inputs", Mock())
    llm.enable_gap_fill = True
    cfg = OCRConfig(paddle_pipeline="basic", gpu_id="2", enable_content_crop=False)
    manager = engine_manager.EngineManager(cfg, asyncio.Lock())
    pipeline.set_engine_manager(manager)
    used: list[str | None] = []

    def create(name: str, config: OCRConfig, *args: object, **kwargs: object) -> Mock:
        async def reocr(*args: object, **kwargs: object) -> str:
            used.append(config.gpu_id)
            return "首段。缺段。尾段。" if config.gpu_id == "2" else "另一配置"

        return Mock(
            is_ready=True, initialize=AsyncMock(), shutdown=AsyncMock(),
            ocr=AsyncMock(return_value=page), reocr_page=reocr,
        )

    async def refine(text: str, context: object) -> RefinedResult:
        await manager.ensure(cfg.model_copy(update={"gpu_id": "1"}))
        return RefinedResult(text, [Gap("sample.jpg", "首段。", "尾段。")])

    refiner = Mock(refine=refine, fill_gap=AsyncMock(return_value="缺段。"))
    monkeypatch.setattr(pipeline, "_get_refiner", lambda *a, **kw: refiner)
    monkeypatch.setattr(engine_manager, "create_engine", create)
    monkeypatch.setattr(engine_manager, "_lookup_gpu_name", lambda *a, **kw: "mock")
    try:
        result = await pipeline.process_many(
            tmp_path, out, llm=llm, pii=PIIConfig(enable=False), ocr=cfg,
            gpu_lock=manager.gpu_lock,
        )
        assert used == ["2"]
        assert refiner.fill_gap.await_args.args[1] == "首段。缺段。尾段。"
        assert "缺段。" in result.output_path.read_text()
        assert "另一配置" not in result.output_path.read_text()
    finally:
        await manager.shutdown()
