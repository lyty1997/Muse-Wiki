# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""开发服务单卡轮换。只管理用户预装的固定单元，不执行请求中的命令。"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Literal

import httpx
from pydantic import BaseModel

from docrestore.llm import request_budget
from docrestore.pipeline import photo_timing
from docrestore.pipeline.config import LLMConfig, OCRConfig
from docrestore.supervisor.base import ProcessTerminationError
from docrestore.utils.async_lifecycle import finish_before_cancel

if TYPE_CHECKING:
    from docrestore.ocr.engine_manager import EngineManager

BASE = "http://127.0.0.1:18081/v1"
_UNIT = "muse-wiki-llama.service"


class _Model(BaseModel):
    id: str


class _Catalog(BaseModel):
    data: list[_Model]


def _owner_address() -> str:
    return f"\0muse-wiki-llama-{os.getuid()}"


@asynccontextmanager
async def single_backend(alias: str) -> AsyncIterator[None]:
    """Linux 抽象套接字只作互斥，进程退出自动释放，抢锁失败不触碰现有服务。"""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", alias):
        raise ValueError("无效的 llama.cpp 别名")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as owner:
        owner.bind(_owner_address())
        # 上次精修留下的模型必须先卸载，再探测 OCR 启动可用显存。
        await _control("stop")
        yield


async def _control(action: Literal["start", "stop"]) -> None:
    await finish_before_cancel(asyncio.to_thread(
        subprocess.run, ["/usr/bin/systemctl", "--user", action, _UNIT],
        timeout=60, check=True, stdin=subprocess.DEVNULL,
    ))


async def _ready(model: str) -> None:
    async with asyncio.timeout(90), httpx.AsyncClient(trust_env=False) as client:
        while True:
            try:
                reply = await client.get(BASE + "/models")
            except httpx.ConnectError:
                await asyncio.sleep(0.25)
                continue
            if reply.status_code == 503:
                await asyncio.sleep(0.25)
                continue
            reply.raise_for_status()
            catalog = _Catalog.model_validate_json(reply.content)
            if [m.id for m in catalog.data] != [model]:
                raise RuntimeError("本机 llama.cpp 模型身份不匹配")
            return


class LlamaSwap:
    """预热和分册独占时段，段内请求串行。切回识别时恢复本册的实际引擎。"""

    def __init__(self, manager: EngineManager, model: str) -> None:
        self.manager = manager
        self.model = model
        self._owner = asyncio.Lock()
        self._inference = asyncio.Lock()
        self._restore: OCRConfig | None = None
        self._loaded = False
        self.can_reocr = False

    def config(self) -> LLMConfig:
        return LLMConfig(
            provider="local", model="openai/" + self.model, api_base=BASE,
            llama_swap=True,
            max_chars_per_segment=3000, max_retries=0,
            timeout=180, timeout_per_1k_chars_s=35, timeout_max_s=1200,
        )

    def matches(self, config: LLMConfig) -> bool:
        return (config.llama_swap and config.provider == "local"
                and config.api_base == BASE
                and config.model == "openai/" + self.model)

    @asynccontextmanager
    async def document(self) -> AsyncIterator[None]:
        async with photo_timing.lock(self._owner, "owner"):
            async with photo_timing.lock(self._inference, "model"):
                try:
                    self.manager.raise_if_termination_failed()
                except ProcessTerminationError as exc:
                    # 尚未把本册路径交给引擎。服务不可用，旧写者只属于上一册。
                    raise RuntimeError(
                        f"上次 OCR 进程终止未确认，服务不可用（{exc.code}）",
                    ) from exc
                with photo_timing.span("llm_stop"):
                    await _control("stop")
                self._loaded = False
                self._restore = None
                self.can_reocr = False
            try:
                yield
            finally:
                # 并行精修会聚合异常，外层也可能已被取消。交还分册前核实物理终态。
                self.manager.raise_if_termination_failed()

    async def warmup(self, config: OCRConfig | None = None) -> None:
        async with self.document():
            await self.manager.ensure(config)

    @asynccontextmanager
    async def inference(self) -> AsyncIterator[None]:
        async with photo_timing.lock(self._inference, "model"):
            if not self._loaded:
                if self.manager.engine is not None:
                    self._restore = self.manager.current_config
                    self.can_reocr = hasattr(self.manager.engine, "reocr_page")
                with photo_timing.span("ocr_unload"):
                    await finish_before_cancel(
                        self.manager.release_for_inference(),
                        propagate=(ProcessTerminationError,),
                    )
                try:
                    with photo_timing.span("llm_load"):
                        await _control("start")
                        await _ready(self.model)
                except BaseException:
                    await _control("stop")
                    raise
                self._loaded = True
            yield

    async def count_request(self, payload: dict[str, object]) -> request_budget.Count:
        """仅在已核身的专用单元持有当前调用时使用同源模板和词表。"""
        if not self._loaded or not self._inference.locked():
            raise request_budget.BudgetError()
        async with httpx.AsyncClient(
            base_url=BASE.removesuffix("/v1"), trust_env=False,
            follow_redirects=False, timeout=10,
        ) as client:
            return await request_budget.fixed_slot(client, self.model, payload)

    async def restore_ocr(self) -> None:
        async with photo_timing.lock(self._inference, "model"):
            self.manager.raise_if_termination_failed()
            if self.manager.engine is not None:
                return
            if self._restore is None:
                raise RuntimeError("缺少本册的 OCR 引擎配置")
            with photo_timing.span("llm_stop"):
                await _control("stop")
            self._loaded = False
            with photo_timing.span("ocr_restore"):
                await self.manager.ensure(self._restore)
