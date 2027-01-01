# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""开发服务单卡轮换。只管理用户预装的固定单元，不执行请求中的命令。"""

from __future__ import annotations

import asyncio
import os
import re
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from typing import TYPE_CHECKING, Literal

import httpx
from pydantic import BaseModel

from docrestore.llm import request_budget
from docrestore.pipeline import fixed_unit, photo_timing
from docrestore.pipeline.config import LLMConfig, OCRConfig
from docrestore.pipeline.leases import Capacity, LeasePool, Use
from docrestore.pipeline.resources import Stage
from docrestore.supervisor.base import ProcessTerminationError
from docrestore.utils.async_lifecycle import finish_before_cancel

if TYPE_CHECKING:
    from docrestore.ocr.engine_manager import EngineManager

BASE = "http://127.0.0.1:18081/v1"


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


async def _control(
    action: Literal["start", "stop"], expected: fixed_unit.Instance | None = None,
) -> None:
    await finish_before_cancel(
        asyncio.to_thread(fixed_unit.control, action, expected),
        propagate=(ProcessTerminationError,),
    )


async def _runtime() -> fixed_unit.Instance:
    return await asyncio.to_thread(fixed_unit.running)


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
        self._active: asyncio.Task[object] | None = None
        self._unit: fixed_unit.Instance | None = None
        self._profile: tuple[int, int] | None = None
        self._leases = manager.leases
        if not isinstance(self._leases, LeasePool):
            self._leases = LeasePool(Capacity.local(1))
        self._leases.bind_unit(self._drain)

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

    async def _stop(self) -> None:
        """在已经取得计算许可和模型锁后交还。确认前不能清空身份。"""
        with photo_timing.span("llm_stop"):
            if self._unit is None:
                await _control("stop")
            else:
                await _control("stop", self._unit)
        old = self._leases.resident(Stage.REFINE)
        if old is not None:
            self._leases.departed(old)
        self._loaded = False
        self._unit = None
        self._profile = None

    async def _drain(self) -> None:
        """计算许可由调度器持有。不能反向等分册所有者或设备锁。"""
        if self._loaded:
            async with photo_timing.lock(self._inference, "model"):
                await finish_before_cancel(
                    self._stop(), propagate=(ProcessTerminationError,),
                )

    async def _check_owner(self) -> None:
        owner = self._unit
        try:
            if owner is not None and await _runtime() == owner:
                return
        except Exception as exc:
            raise ProcessTerminationError(owner.pid if owner else 0) from exc
        raise ProcessTerminationError(owner.pid if owner else 0)

    @asynccontextmanager
    async def document(self, *, whole_book: bool = True) -> AsyncIterator[None]:
        """仅保守同卡方案预留整册。其他方案在实际占用时由阶段租约完成交接。"""
        async with (
            photo_timing.lock(self._owner, "owner") if whole_book else nullcontext()
        ):
            try:
                self.manager.raise_if_termination_failed()
            except ProcessTerminationError as exc:
                # 尚未把本册路径交给引擎。服务不可用，旧写者只属于上一册。
                raise RuntimeError(
                    f"上次 OCR 进程终止未确认，服务不可用（{exc.code}）",
                ) from exc
            if whole_book and self._loaded:
                # 后端首次接管在 single_backend 中完成。轮换只交还实际驻留的代次，
                # 排到时也可能已由另一项识别完成交接。
                async with self._leases.hold(Use(Stage.PREHEAT)):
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
        async with (
            self._leases.hold(Use(Stage.REFINE, calls=1)),
            photo_timing.lock(self._inference, "model"),
        ):
            self.manager.check_inference_allowed()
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
                        self._unit = await _runtime()
                except ProcessTerminationError:
                    raise
                except BaseException:
                    await finish_before_cancel(
                        self._stop(), propagate=(ProcessTerminationError,),
                    )
                    raise
                self._loaded = True
                self._leases.observe(Stage.REFINE, self._unit)
            else:
                await self._check_owner()
            self._active = asyncio.current_task()
            try:
                yield
            except ProcessTerminationError as exc:
                self._leases.fail(exc)
                raise
            finally:
                self._active = None
                await finish_before_cancel(
                    self._check_owner(), propagate=(ProcessTerminationError,),
                )

    async def count_request(self, payload: dict[str, object]) -> request_budget.Count:
        """仅在已核身的专用单元持有当前调用时使用同源模板和词表。"""
        if not self._loaded or self._active is not asyncio.current_task():
            raise request_budget.BudgetError()
        await self._check_owner()
        async with httpx.AsyncClient(
            base_url=BASE.removesuffix("/v1"), trust_env=False,
            follow_redirects=False, timeout=10,
        ) as client:
            counted = await request_budget.fixed_slot(client, self.model, payload)
        await self._check_owner()
        profile = counted.slots, counted.slot
        if self._profile is not None and profile != self._profile:
            raise request_budget.BudgetError()
        self._profile = profile
        return counted

    async def restore_ocr(self) -> None:
        async with self._leases.hold(Use(Stage.REOCR)):
            self.manager.raise_if_termination_failed()
            if self.manager.engine is not None:
                return
            if self._restore is None:
                raise RuntimeError("缺少本册的 OCR 引擎配置")
            target = self._restore
        # ensure 会重新申请切换许可，不能拿着旧许可等自己。
        with photo_timing.span("ocr_restore"):
            await self.manager.ensure(target)
