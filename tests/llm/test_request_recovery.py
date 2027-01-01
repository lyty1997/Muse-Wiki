# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""不同文档使用同一端点的迟到、退避与恢复。只在请求出口替换传输。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from unittest.mock import AsyncMock

import pytest

from docrestore.llm import circuit_breaker
from docrestore.llm.base import BaseLLMRefiner
from docrestore.llm.circuit_breaker import (
    CircuitState, LLMCircuitBreaker, LLMCircuitOpenError, get_breaker,
)
from docrestore.llm.cloud import CloudLLMRefiner
from docrestore.llm.local import LocalLLMRefiner
from docrestore.pipeline.config import LLMConfig

pytestmark = pytest.mark.usefixtures("explicit_unredacted_egress", "synthetic_llm_slot")


@dataclass
class _Endpoint:
    breaker: LLMCircuitBreaker
    send: AsyncMock
    client: BaseLLMRefiner
    now: float = 0

    async def call(self, label: str) -> str:
        messages = [{"role": "user", "content": label}]
        result: str = await self.client._call_llm(self.client._build_kwargs(messages))
        return result

    async def trip(self) -> None:
        for i in range(3):
            with pytest.raises(ConnectionResetError):
                await self.call(f"fail{i}")
        assert self.breaker.state == CircuitState.OPEN
        self.now = self.breaker.open_until + 1


@pytest.fixture(params=["cloud", "local"])
async def endpoint(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> _Endpoint:
    monkeypatch.setattr(circuit_breaker, "_breakers", {})
    cfg = LLMConfig(provider=request.param, model="openai/fixture",
                    api_base="https://example.invalid/v1")
    cls = CloudLLMRefiner if request.param == "cloud" else LocalLLMRefiner
    breaker = await get_breaker(cfg.model, cfg.api_base)
    stub = AsyncMock()
    monkeypatch.setattr("litellm.acompletion", stub)
    ep = _Endpoint(breaker, stub, cls(cfg))
    monkeypatch.setattr(breaker, "_clock", lambda: ep.now)
    return ep


@pytest.mark.parametrize("late", ["success", "failure", "cancel"])
async def test_late_result_cannot_settle_new_probe(
    endpoint: _Endpoint, late: str,
) -> None:
    entered, resume, probing, finish = (asyncio.Event() for _ in range(4))

    async def send(messages: list[dict[str, str]], **kwargs: object) -> str:
        label = messages[0]["content"]
        if label == "old":
            entered.set()
            await resume.wait()
            if late == "failure":
                raise ConnectionResetError
        if label.startswith("fail"):
            raise ConnectionResetError
        if label == "probe":
            probing.set()
            await finish.wait()
        return label

    ep = endpoint
    ep.send.side_effect = send
    old = asyncio.create_task(ep.call("old"))
    calls = [old]
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            await ep.trip()
            probe = asyncio.create_task(ep.call("probe"))
            calls.append(probe)
            await probing.wait()
            if late == "cancel":
                old.cancel()
            resume.set()
            if late == "success":
                assert await old == "old"
            else:
                expected = (ConnectionResetError if late == "failure"
                            else asyncio.CancelledError)
                with pytest.raises(expected):
                    await old
            state = ep.breaker.state
            assert state is CircuitState.HALF_OPEN
            with pytest.raises(LLMCircuitOpenError):
                await ep.call("extra")
            assert ep.send.await_count == 5
            finish.set()
            assert await probe == "probe"
            assert ep.breaker.state is CircuitState.CLOSED
    finally:
        resume.set()
        finish.set()
        await asyncio.gather(*calls, return_exceptions=True)


@pytest.mark.parametrize("where", ["wait", "request", "prepare"])
async def test_abort_allows_only_one_retry_and_counts_actual_failure_once(
    endpoint: _Endpoint, where: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ep = endpoint
    ep.send.side_effect = ConnectionResetError()
    await ep.trip()
    entered = asyncio.Event()

    async def pending(**kwargs: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    ep.send.side_effect = pending
    if where == "prepare":
        slot = asyncio.Semaphore()
        acquire = AsyncMock(side_effect=RuntimeError("slot"))
        monkeypatch.setattr(slot, "acquire", acquire)
        monkeypatch.setattr(ep.client, "_semaphore", slot)
        with pytest.raises(RuntimeError, match="slot"):
            await ep.call("first")
    else:
        if where == "wait":
            slot = asyncio.Semaphore(0)
            monkeypatch.setattr(slot, "acquire", pending)
            monkeypatch.setattr(ep.client, "_semaphore", slot)
        job = asyncio.create_task(ep.call("first"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        assert job.cancelled()
    assert ep.send.await_count == (4 if where == "request" else 3)
    monkeypatch.setattr(ep.client, "_semaphore", None)
    ep.send.side_effect = ConnectionResetError()
    with pytest.raises(ConnectionResetError):
        await ep.call("retry")
    assert ep.breaker.open_until == ep.now + 120
    with pytest.raises(LLMCircuitOpenError):
        await ep.call("cooling")
    ep.now = ep.breaker.open_until + 1
    ep.send.side_effect = None
    ep.send.return_value = "recovered"
    assert await ep.call("recover") == ep.send.return_value
    assert ep.breaker.state is CircuitState.CLOSED


async def test_queued_request_must_not_bypass_probe(
    endpoint: _Endpoint, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧请求尚在排队时发生熔断，不能在另一份文档探测期间偷偷发出。"""
    ep = endpoint
    waiting, permit, probing, finish = (asyncio.Event() for _ in range(4))

    async def wait_slot() -> bool:
        waiting.set()
        await permit.wait()
        return True

    async def send(messages: list[dict[str, str]], **kwargs: object) -> str:
        label = messages[0]["content"]
        if label.startswith("fail"):
            raise ConnectionResetError
        if label == "probe":
            probing.set()
            await finish.wait()
        return label

    slot = asyncio.Semaphore()
    monkeypatch.setattr(slot, "acquire", wait_slot)
    monkeypatch.setattr(ep.client, "_semaphore", slot)
    ep.send.side_effect = send
    queued = asyncio.create_task(ep.call("queued"))
    jobs = [queued]
    try:
        async with asyncio.timeout(10):
            await waiting.wait()
            monkeypatch.setattr(ep.client, "_semaphore", None)
            await ep.trip()
            probe = asyncio.create_task(ep.call("probe"))
            jobs.append(probe)
            await probing.wait()
            permit.set()
            with pytest.raises(LLMCircuitOpenError):
                await queued
            assert ep.send.await_count == 4
            finish.set()
            assert await probe == "probe"
            assert ep.breaker.state is CircuitState.CLOSED
    finally:
        permit.set()
        finish.set()
        await asyncio.gather(*jobs, return_exceptions=True)
