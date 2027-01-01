# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""预算内的合成校准次序。没有后台任务，不能靠计划授予执行权限。"""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from docrestore.pipeline.calibration import (
    CALIBRATION_GROUP, Calibration, Frozen, Outcome, Profile, Result,
)
from docrestore.pipeline.cost_timing import Delivery
from docrestore.pipeline.profiler import MemoryProfiler

State = Literal[
    "authorization", "idle", "measuring", "ready", "stale", "failed", "budget",
]


@dataclass(frozen=True)
class Trial:
    profile: Profile
    switches: int
    max_seconds: int


@dataclass(frozen=True, eq=False)
class Attempt:
    trial: Trial
    deadline: float


class Windows:
    """每位最多三次，每窗最多三种和两次切换。未覆盖的候选优先交替。"""

    def __init__(
        self, candidates: Iterable[Trial], *, cursor: str | None = None,
    ) -> None:
        self._pending: dict[str, Trial] = {}
        for item in candidates:
            if (not 0 < item.max_seconds <= 600 or not 0 <= item.switches <= 2
                    or item.profile.load.pages != 5):
                raise ValueError("不符合合成窗口的输入或开销上限")
            key = item.profile.key
            if self._pending.setdefault(key, item) != item:
                raise ValueError("同一候选的实例或预算不一致")
        self.cursor = cursor
        self._round = 0
        self._attempt: Attempt | None = None
        self._end = 0.0
        self._time = 0.0
        self._switches = 0
        self._tries: Counter[str] = Counter()
        self._failed: set[str] = set()
        self._coverage: Counter[str] = Counter()
        self.spent_s = 0.0
        self._start = 0.0

    def _clock(self, now: float) -> None:
        if not math.isfinite(now) or now < self._time:
            raise ValueError("校准时钟失效")
        self._time = now

    def verify(self, profiles: tuple[Profile, ...]) -> None:
        """整组验证先于取位。未授权的计划不能消耗预算或给原有证据记一次失败。"""
        allowed = {p.key: p for p in profiles}
        if len(allowed) != len(profiles) or any(
            allowed.get(key) != trial.profile for key, trial in self._pending.items()
        ):
            raise ValueError("本窗口没有登记所需执行方案")

    def open(self, now: float, *, authorized: bool, idle: bool) -> bool:
        """只在既有许可和独立空闲窗口均可用时开启新一轮。"""
        self._clock(now)
        if (not authorized or not idle or self._round >= 3 or self.spent_s >= 1800
                or now < self._end or self._attempt):
            return False
        self._round += 1
        self._end = now + min(600, 1800 - self.spent_s)
        self._switches = 0
        self._tries.clear()
        self._failed.clear()
        return True

    def _fits(self, trial: Trial) -> bool:
        key = trial.profile.key
        return (self._time + trial.max_seconds <= self._end
                and self._switches + trial.switches <= 2
                and self._tries[key] < 3
                and (key in self._tries or len(self._tries) < 3))

    def state(self, profile: Profile, evidence: Frozen, *, authorized: bool) -> State:
        key = profile.key
        if self._attempt and self._attempt.trial.profile == profile:
            return "measuring"
        result = evidence.lookup(profile)
        if result.status == "ready":
            return "ready"
        if not authorized:
            return "authorization"
        if key in self._failed or result.status == "failed":
            return "failed"
        if result.status == "expired":
            return "stale"
        if self._round >= 3 and not self._fits(self._pending[key]):
            return "budget"
        return "idle"

    def take(
        self, evidence: Frozen, now: float, *, authorized: bool, idle: bool,
    ) -> Attempt | None:
        self._clock(now)
        if self._attempt:
            raise RuntimeError("上一次测量尚未退出")
        if not authorized or not idle:
            self._end = now
            return None
        order = list(self._pending)
        if self.cursor and self.cursor in order:
            index = order.index(self.cursor)
            order = order[index:] + order[:index]

        def priority(key: str) -> tuple[int, int, int]:
            record: Result = evidence.lookup(self._pending[key].profile)
            return (int(record.samples > 0), self._coverage[key], record.samples)

        for key in sorted(order, key=priority):
            trial = self._pending[key]
            if (key in self._failed or not self._fits(trial)
                    or evidence.lookup(trial.profile).status == "ready"):
                continue
            self._switches += trial.switches
            self._tries[key] += 1
            self._coverage[key] += 1
            self.cursor = order[(order.index(key) + 1) % len(order)]
            self._start = now
            self._attempt = Attempt(trial, now + trial.max_seconds)
            return self._attempt
        return None

    def finish(self, attempt: Attempt, outcome: Outcome, now: float) -> None:
        self._clock(now)
        if attempt is not self._attempt:
            raise ValueError("测量回执不属于本次分配")
        self._attempt = None
        self.spent_s += now - self._start
        if now > attempt.deadline:
            self._end = now
            self._round = 3
            raise TimeoutError("校准超时，停止本组后续尝试")
        if outcome in ("interrupted", "cancelled"):
            self._end = now
        elif outcome != "ok":
            self._failed.add(attempt.trial.profile.key)


@dataclass(frozen=True)
class Observation:
    """观察者核实实际工作量、执行身份、逐层结果及本轮可读性之后交回。"""

    actual: Profile
    delivery: Delivery
    profiler: MemoryProfiler


def _close(
    window: Windows, attempt: Attempt, ledger: Calibration,
    outcome: Outcome, sample: Observation | None,
) -> Outcome:
    ended = time.monotonic()
    if ended > attempt.deadline:
        outcome = "interrupted"
    try:
        result = ledger.observe(
            attempt.trial.profile, event=secrets.token_hex(16), at=int(time.time()),
            outcome=outcome, origin="synthetic", source_group=CALIBRATION_GROUP,
            profiler=sample.profiler if sample else None,
            delivery=sample.delivery if sample else None,
        )
        outcome = result or "missing"
    finally:
        window.finish(attempt, outcome, ended)
    return outcome


async def _measure(
    attempt: Attempt, execute: Callable[[Attempt], Awaitable[Observation]],
    authorized: Callable[[], bool],
) -> Observation:
    remaining = attempt.deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("校准窗口已关闭")
    async with asyncio.timeout(remaining):
        readback = await execute(attempt)
    if readback.actual != attempt.trial.profile:
        raise ValueError("实测配置、设备或工作量与计划不符")
    if not authorized():
        raise RuntimeError("校准授权已失效")
    return readback


async def run_window(
    window: Windows, ledger: Calibration, profiles: tuple[Profile, ...], *,
    source_group: str, authorized: Callable[[], bool], idle: Callable[[], bool],
    execute: Callable[[Attempt], Awaitable[Observation]],
) -> tuple[tuple[str, Outcome], ...]:
    """由获准执行器显式调用，每次尝试前确认独占窗口。业务任务不得主动触发。"""
    if source_group != CALIBRATION_GROUP:
        raise ValueError("只允许独立的校准原组")
    if not authorized():
        return ()
    window.verify(profiles)
    if not window.open(
        time.monotonic(), authorized=True, idle=idle(),
    ):
        return ()
    results: list[tuple[str, Outcome]] = []
    while True:
        snapshot = ledger.freeze(profiles, int(time.time()))
        permitted = authorized()
        free = permitted and idle()
        attempt = window.take(
            snapshot, time.monotonic(), authorized=permitted, idle=free,
        )
        if attempt is None:
            return tuple(results)
        candidate = attempt.trial.profile
        try:
            readback = await _measure(attempt, execute, authorized)
        except BaseException as exc:
            # 记录开销不能覆盖运行失败，尤其不能吞掉未确认退出和取消。
            cancelled = isinstance(exc, asyncio.CancelledError)
            try:
                _close(window, attempt, ledger, "cancelled" if cancelled else "failed",
                       None)
            except Exception as error:
                logging.getLogger(__name__).error(
                    "校准失败记录未确认，停止本组（%s）", type(error).__name__,
                )
            raise
        outcome = _close(window, attempt, ledger, "ok", readback)
        results.append((candidate.key, outcome))
        if outcome != "ok":
            return tuple(results)
