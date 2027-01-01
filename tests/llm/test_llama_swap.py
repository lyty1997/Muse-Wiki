# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""单卡轮换只使用合成配置和受控进程替身。"""

import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from docrestore.api.errors import ApiBusinessError
from docrestore.api.routes import _swap_llm_config
from docrestore.api.schemas import LLMConfigRequest
from docrestore.llm.credentials import refill_api_key_from_env
from docrestore.llm.local import LocalLLMRefiner
from docrestore.ocr.engine_manager import EngineManager
from docrestore.pipeline import llama_swap
from docrestore.pipeline.config import PipelineConfig
from docrestore.pipeline.llama_swap import LlamaSwap
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.task_manager import TaskManager
from docrestore.supervisor.base import ProcessTerminationError


async def test_ready_rejects_other_model(monkeypatch: pytest.MonkeyPatch) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == llama_swap.BASE + "/models"
        return httpx.Response(200, json={"data": [{"id": "demo"}]})

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **opts: factory(transport=httpx.MockTransport(reply), **opts),
    )
    await llama_swap._ready("demo")
    with pytest.raises(RuntimeError, match="模型身份不匹配"):
        await llama_swap._ready("other")


@pytest.fixture
def setup_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Pipeline, LlamaSwap, AsyncMock]:
    control = AsyncMock()
    from tests.support.llm_slot import bind_unit

    bind_unit(monkeypatch)
    monkeypatch.setattr(llama_swap, "_control", control)
    monkeypatch.setattr(llama_swap, "_ready", AsyncMock())
    pipeline = Pipeline(PipelineConfig())
    manager = EngineManager(pipeline.config.ocr, asyncio.Lock())
    pipeline.set_engine_manager(manager)
    swap = LlamaSwap(manager, "local-test")
    pipeline.llama_swap = swap
    return pipeline, swap, control


def test_bound_snapshot(
    setup_swap: tuple[Pipeline, LlamaSwap, AsyncMock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, swap, _ = setup_swap
    manager = TaskManager(pipeline)
    req = LLMConfigRequest(llama_swap=True, model=swap.model, provider="local")
    monkeypatch.setenv("DOCRESTORE_LLM_API_KEY", "fixture")
    config = _swap_llm_config(req, manager)
    assert not refill_api_key_from_env(config).api_key
    ref = pipeline._get_refiner(config)
    assert isinstance(ref, LocalLLMRefiner)
    kwargs = ref._build_kwargs([])
    assert kwargs["base_url"] == llama_swap.BASE
    assert kwargs["api_key"] == "not-required"
    assert kwargs["model"] == "openai/" + swap.model
    for bad in ({"provider": "cloud"}, {"model": "wrong"},
                {"api_base": "https://example.invalid/v1"}, {"api_key": "fixture"}):
        with pytest.raises(ApiBusinessError):
            _swap_llm_config(req.model_copy(update=bad), manager)
    req.enable_refine = False
    assert pipeline._get_refiner(_swap_llm_config(req, manager)) is None
    pipeline.llama_swap = None
    with pytest.raises(ApiBusinessError):
        _swap_llm_config(req, manager)
    with pytest.raises(RuntimeError, match="不可用"):
        pipeline._get_refiner(config)


async def test_cycle(
    setup_swap: tuple[Pipeline, LlamaSwap, AsyncMock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, swap, control = setup_swap
    engine = MagicMock()
    engine.shutdown = AsyncMock()
    manager = swap.manager
    manager._engine = engine
    ensure = AsyncMock()
    monkeypatch.setattr(manager, "ensure", ensure)
    ref = pipeline._create_refiner(swap.config())
    async with swap.document():
        async with ref._rate_limit():
            engine.shutdown.assert_awaited_once()
            assert manager.engine is None
            assert swap.can_reocr
        async with ref._rate_limit():
            assert control.await_count == 2
        await swap.restore_ocr()
        ensure.assert_awaited_once_with(pipeline.config.ocr)
    assert [c.args[0] for c in control.await_args_list] == ["stop", "start", "stop"]


async def test_unconfirmed_worker_blocks_inference(
    setup_swap: tuple[Pipeline, LlamaSwap, AsyncMock],
) -> None:
    _, swap, control = setup_swap
    engine = MagicMock()
    engine.shutdown = AsyncMock(side_effect=RuntimeError("worker"))
    swap.manager._engine = engine
    for _ in range(2):
        with pytest.raises(ProcessTerminationError):
            async with swap.inference():
                pytest.fail("未确认释放时不得推理")
    control.assert_not_awaited()
    assert swap.manager.engine is engine


@pytest.mark.parametrize("aggregate", [False, True])
async def test_release_failure_survives_cancellation_and_parallel_fallback(
    setup_swap: tuple[Pipeline, LlamaSwap, AsyncMock], *, aggregate: bool,
) -> None:
    """验证请求和分册两个边界，避免只在成稿前检查而漏掉已被取消的分册。"""
    _, swap, control = setup_swap
    entered, release = asyncio.Event(), asyncio.Event()

    async def shutdown() -> None:
        entered.set()
        await release.wait()
        raise ProcessTerminationError(42)

    swap.manager._engine = MagicMock(shutdown=shutdown)

    async def send() -> None:
        async with swap.inference():
            pytest.fail("未确认释放")

    async def attempt() -> None:
        if aggregate:
            async with swap.document():
                await asyncio.gather(send(), send(), return_exceptions=True)
        else:
            await send()

    task = asyncio.create_task(attempt())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(ProcessTerminationError) as caught:
            await task
        assert caught.value.process_id == 42
        assert [c.args[0] for c in control.await_args_list] == (
            ["stop"] if aggregate else []
        )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_cancel_then_warmup(
    setup_swap: tuple[Pipeline, LlamaSwap, AsyncMock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, swap, control = setup_swap
    pending = asyncio.Event()
    ready = asyncio.Event()
    ensure = AsyncMock()
    monkeypatch.setattr(swap.manager, "ensure", ensure)

    async def pause(model: str) -> None:
        pending.set()
        await ready.wait()

    monkeypatch.setattr(llama_swap, "_ready", pause)

    async def document() -> None:
        async with swap.document(), swap.inference():
            pytest.fail("取消后不能发请求")

    task = asyncio.create_task(document())
    await asyncio.wait_for(pending.wait(), 3)
    warmup = asyncio.create_task(swap.warmup())
    await asyncio.sleep(0)
    ensure.assert_not_awaited()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(warmup, 3)
    ensure.assert_awaited_once()
    assert [c.args[0] for c in control.await_args_list] == [
        "stop", "start", "stop", "stop",
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux 用户级服务")
async def test_single_backend(
    setup_swap: tuple[Pipeline, LlamaSwap, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, swap, control = setup_swap
    # 测试不抢占实际开发进程的互斥地址。
    monkeypatch.setattr(
        llama_swap, "_owner_address", lambda: f"\0test-swap-{os.getpid()}",
    )
    async with llama_swap.single_backend(swap.model):
        with pytest.raises(OSError, match="Address already in use"):
            async with llama_swap.single_backend(swap.model):
                pytest.fail("重复实例")
    control.assert_awaited_once_with("stop")
