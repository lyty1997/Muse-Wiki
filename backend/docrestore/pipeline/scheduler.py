# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

# Copyright 2026 @lyty1997
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""全局调度器：GPU 串行 + LLM API 限流

跨任务共享，确保：
- 同一时刻仅一个 OCR 任务占用 GPU（gpu_lock）
- 所有 pipeline 共享的 LLM API 并发受控（llm_semaphore）
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from typing import TypeVar

from docrestore.pipeline import resources
from docrestore.pipeline.calibration import Calibration
from docrestore.pipeline.leases import (
    Capacity, DeviceLock, LeasePool, RequestLimit, Ticket, Use,
)
from docrestore.pipeline.resources import (
    LANGUAGE, Binding, Owner, Plan, Snapshot, Stage, Step, Verdict,
)
from docrestore.supervisor.base import ProcessTerminationError
from docrestore.utils.async_lifecycle import finish_before_cancel

_T = TypeVar("_T")


@dataclass(frozen=True)
class Lifecycle:
    """仅由既有持有者提供。卸载须限定本次代次，部分启动失败同样要能确认排空。"""

    start: Callable[[Binding], Awaitable[None]]
    stop: Callable[[Binding], Awaitable[bool]]


@dataclass(frozen=True)
class Executor:
    """采样只报告外部承诺。read 必须回读实际进程，外部执行器没有启停接口。"""

    sample: Callable[[], Awaitable[Snapshot]]
    read: Callable[[], Awaitable[Binding]]
    lifecycle: Lifecycle | None = None


def _use(step: Step, executor: Executor) -> Use:
    request = step.request
    proof, peak = step.binding, step.peak
    if not request.authorized or proof is None or not peak:
        raise ValueError("缺少授权、执行身份或峰值证明")
    local = request.owner != Owner.REMOTE
    managed = request.owner in (Owner.PROCESS, Owner.UNIT)
    if (managed != (executor.lifecycle is not None)
            or request.owner != proof.owner or request.target.devices is None):
        raise ValueError("执行器能力或设备边界不符")
    return Use(
        request.stage, request.target.devices,
        (request.target.threads or 0) if local else 0,
        peak.ram_mib if local else 0,
        int(request.stage in {Stage.PREPARE, Stage.AUDIT}),
        request.concurrent if request.stage in LANGUAGE else 0, proof,
    )


class PipelineScheduler:
    """全局调度器单例（由 app.py lifespan 创建并注入）。"""

    def __init__(self, max_concurrent_llm_requests: int = 3) -> None:
        self.leases = LeasePool(Capacity.local(max_concurrent_llm_requests))
        self._gpu_lock = DeviceLock(self.leases)
        self._llm_semaphore = RequestLimit(self.leases)
        self.calibration = Calibration()
        self._owned: dict[int, Binding] = {}
        self._latest: dict[int, Binding] = {}

    @property
    def owned(self) -> tuple[Binding, ...]:
        """包括启动中和未确认退出的执行器。"""
        return tuple(self._owned.values())

    def _admit(
        self, hardware: Snapshot, step: Step, ticket: Ticket, max_age_ns: int,
    ) -> None:
        others = [t.use for t in self.leases.active if t is not ticket]
        threads = sum(u.threads for u in others)
        ram = sum(u.ram_mib for u in others)
        actual = replace(
            hardware,
            committed_threads=hardware.committed_threads + threads,
            committed_ram_mib=hardware.committed_ram_mib + ram,
        )
        decision = resources.assess(
            actual, Plan("execute", ((step,),)),
            now_ns=time.monotonic_ns(), max_age_ns=max_age_ns,
        )
        if decision.verdict != Verdict.READY:
            raise RuntimeError(f"本次资源复核未通过（{decision.reason}）")
        if ticket.use.cards and any(self.leases.resident(s) is not None
                                    for s in (Stage.PRIMARY, Stage.REFINE)):
            raise RuntimeError("旧入口的常驻模型尚未交还设备")

    def _claim(self, proof: Binding, lifecycle: Lifecycle | None) -> None:
        previous = self._latest.get(proof.executor)
        if previous is not None and (
            proof.epoch < previous.epoch or proof.generation < previous.generation
            or (proof.generation == previous.generation
                and (lifecycle is not None or previous != proof))
        ):
            raise RuntimeError("执行器代次已失效")
        self._latest[proof.executor] = proof
        if lifecycle is not None:
            self._owned[proof.executor] = proof

    async def _release(self, proof: Binding, lifecycle: Lifecycle) -> None:
        if self._owned.get(proof.executor) is not proof:
            raise ProcessTerminationError(proof.executor)
        try:
            confirmed = await lifecycle.stop(proof)
        except ProcessTerminationError:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            raise ProcessTerminationError(proof.executor) from exc
        if confirmed is not True:
            raise ProcessTerminationError(proof.executor)
        del self._owned[proof.executor]

    async def _verify(self, proof: Binding, driver: Executor, reason: str) -> None:
        try:
            actual = await driver.read()
        except Exception:
            self._latest[proof.executor] = replace(proof, ready=False)
            raise
        if actual != proof or self._latest.get(proof.executor) != proof:
            self._latest[proof.executor] = replace(proof, ready=False)
            raise RuntimeError(reason)

    async def execute(
        self, step: Step, driver: Executor, work: Callable[[], Awaitable[_T]], *,
        max_age_ns: int, wait_s: float,
    ) -> _T:
        """按 H 复核一个可独立交还的阶段。所有者负责操作超时和真实进程回读。"""
        use = _use(step, driver)
        proof = step.binding
        assert proof is not None
        lifecycle = driver.lifecycle
        async with self.leases.hold(use, wait_s=wait_s) as ticket:
            self._admit(await driver.sample(), step, ticket, max_age_ns)
            self.leases.check()
            self._claim(proof, lifecycle)
            try:
                if lifecycle is not None:
                    await finish_before_cancel(
                        lifecycle.start(proof), propagate=(ProcessTerminationError,),
                    )
                await self._verify(proof, driver, "执行参数或所有者未生效")
                self.leases.check()
                value = await finish_before_cancel(
                    work(), propagate=(ProcessTerminationError,),
                )
                await self._verify(proof, driver, "执行期间配置、代次或所有者发生变化")
                return value
            except ProcessTerminationError as exc:
                # 外层退租本身仍可能被取消。先锁存未确认的内层写者。
                self.leases.fail(exc)
                raise
            finally:
                if lifecycle is not None:
                    await finish_before_cancel(
                        self._release(proof, lifecycle),
                        propagate=(ProcessTerminationError,),
                    )

    @property
    def gpu_lock(self) -> asyncio.Lock:
        """跨任务 OCR 串行锁。"""
        return self._gpu_lock

    @property
    def llm_semaphore(self) -> asyncio.Semaphore:
        """LLM API 全局并发限流信号量（所有 pipeline 共享）。"""
        return self._llm_semaphore

    @staticmethod
    def feasible(
        hardware: resources.Snapshot, candidates: Iterable[resources.Plan], *,
        required: Sequence[resources.Request], max_age_ns: int,
    ) -> resources.Options:
        """只核对已授权、能实际执行和回读的计划；决定次序和装卸另有所有者。"""
        return resources.options(
            hardware, candidates, required=required, now_ns=time.monotonic_ns(),
            max_age_ns=max_age_ns,
        )
