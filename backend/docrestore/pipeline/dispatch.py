# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""把一次任务的目标、当代执行回读和真正可操作的工作窗口绑定在一起。"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path

from docrestore.pipeline import flow, leases, resources, selection
from docrestore.pipeline.config import CanvasOCRConfig, LLMConfig, OCRConfig, PIIConfig
from docrestore.pipeline.leases import LeasePool, Ticket, Use
from docrestore.pipeline.objectives import Schedule
from docrestore.pipeline.resources import LANGUAGE, Stage
from docrestore.pipeline.scheduler import PipelineScheduler
from docrestore.pipeline.selection import Actions, Candidate, Decision, Inventory, Menu
from docrestore.supervisor.base import ProcessTerminationError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Work:
    schedule: Schedule
    sizes: tuple[int, ...]
    mode: resources.Mode
    stages: resources.Demand
    ocr: str = field(repr=False)
    llm: str = field(repr=False)
    rotation: bool


# 只在本机调度器注册。异步回读不能启动进程、推理或修改系统配置。
Inspector = Callable[[Work], Awaitable[Inventory]]
Persist = Callable[[Schedule], Awaitable[None]]


@dataclass
class Trace:
    """仅使用受控分类、阶段和统计。耗时与实际推理仍由 D 和交付回执证明。"""

    correlation: str = field(default_factory=lambda: secrets.token_hex(16))
    reason: str = "unresolved"
    attempts: int = 0
    estimate: dict[str, object] = field(default_factory=dict)
    tickets: Counter[str] = field(default_factory=Counter)
    exit: str = "pending"
    terminal: str = "pending"

    def observe(self, decision: Decision, inv: Inventory, menu: Menu) -> None:
        self.reason = decision.reason
        routes = (inv.safe, *inv.alternatives)
        self.estimate = {
            "work": selection.digest(inv),
            "evidence": decision.version,
            "plans": [{
                "index": routes.index(c.route), "key": c.key,
                "window": c.actions.window.model_dump(), "handoff": c.actions.handoff,
                "layout": c.actions.device.split(":")[0],
                "queue_us": c.route.queued_us, "reload_us": c.route.reload_us,
                "switches": c.route.switches,
            } for c in menu.candidates],
            "current": inv.current if inv.current in {
                s.key for s in decision.ranked
            } else None,
            "winner": decision.winner.key if decision.winner else None,
            "budget": [inv.max_switches, inv.max_wait_us, inv.max_age_ns],
            "rejected": decision.rejected,
            "pending": decision.pending,
            "scores": [asdict(s) for s in decision.ranked],
        }


def _verify(work: Work, inv: Inventory) -> None:
    stages = {r.stage for r in inv.required}
    if (inv.sizes != work.sizes or inv.load.mode != work.mode
            or stages != work.stages.required | work.stages.conditional):
        raise ValueError("调度器回读的交付或需求不匹配")
    for r in inv.required:
        if r.stage in (Stage.PRIMARY, Stage.REOCR) and work.ocr != r.target.model:
            raise ValueError("主识别模型回读不匹配")
        if r.stage in LANGUAGE and (
            r.target.model != work.llm
            or (r.owner == resources.Owner.UNIT) != work.rotation
        ):
            raise ValueError("精修模型或持有者回读不匹配")


def _same_binding(a: Candidate, b: Candidate) -> bool:
    # 成本键排除了代次。排队后回读必须还原物理设备、代次、执行器与工作量。
    def bindings(candidate: Candidate) -> tuple[object, ...]:
        return tuple(frozenset(
            (s.request, s.binding, s.peak.ram_mib if s.peak else None)
            for s in group
        ) for group in candidate.route.plan.groups)

    return a.key == b.key and a.actions == b.actions and bindings(a) == bindings(b)


class Run:
    """任务之间不共享决策、读数和运行状态。"""

    def __init__(
        self, schedule: Schedule, persist: Persist,
        scheduler: PipelineScheduler | None, trace: Trace,
    ) -> None:
        self.schedule, self.persist = schedule, persist
        self.scheduler, self.trace = scheduler, trace
        self.inspector = scheduler.inspector if scheduler else None
        self.work: Work | None = None
        self.chosen: Candidate | None = None
        self.wait_us = 0
        self.actions = Actions.fixed(schedule)
        self.stack = ExitStack()
        self.stopped = False
        self.auto_photos = False

    async def register(self, units: int) -> None:
        resolved = self.schedule.resolve(units)
        if resolved is not self.schedule:
            await self.persist(resolved)
            self.schedule = resolved

    async def read(self) -> Inventory:
        assert self.work
        assert self.inspector
        inv = await self.inspector(self.work)
        _verify(self.work, inv)
        return inv

    async def matches(self, choice: Candidate, ticket: Ticket | None) -> bool:
        assert self.scheduler
        observed = await self.read()
        menu = selection.eligible(
            self.schedule, observed, self.scheduler.leases, time.monotonic_ns(),
            skip=ticket,
        )
        return any(
            _same_binding(choice, item)
            and self.wait_us + item.route.queued_us <= observed.max_wait_us
            for item in menu.candidates
        )

    async def select(self) -> Candidate:
        assert self.scheduler
        pool = self.scheduler.leases
        for attempt in (1, 2):
            self.trace.attempts = attempt
            inv = await self.read()
            menu = selection.eligible(self.schedule, inv, pool, time.monotonic_ns())
            now = int(time.time())
            evidence = self.scheduler.calibration.freeze(menu.profiles, now)
            decision = selection.choose(self.schedule, inv, menu, evidence)
            self.trace.observe(decision, inv, menu)
            if decision.winner is None:
                if attempt == 1 and decision.reason == "no_feasible_route":
                    continue
                raise RuntimeError("缺少符合任务约束的可执行方案")
            self.wait_us = next((
                s.wait_tail - decision.winner.route.queued_us for s in decision.ranked
                if s.key == decision.winner.key
            ), 0)
            if await self.matches(decision.winner, None):
                return decision.winner
        self.trace.reason = "changed"
        raise RuntimeError("设备、代次或资源余量已变化，请重新确认")

    def reserve(self, use: Use) -> Use:
        if self.stopped:
            raise RuntimeError("当前执行计划已经失效")
        if self.chosen is None:
            return use
        try:
            return self.chosen.reserve(use)
        except RuntimeError:
            self.stopped = True
            raise

    async def check(self, pool: LeasePool, ticket: Ticket, admitted: bool) -> None:
        if self.stopped:
            raise RuntimeError("当前执行计划已经失效")
        if self.chosen is not None:
            try:
                if (self.scheduler is None or self.scheduler.leases is not pool
                        or not await self.matches(self.chosen, ticket)
                        or self.stopped):
                    raise RuntimeError("排队后执行身份或资源余量已变化")
            except BaseException:
                self.stopped = True
                raise
        if admitted:
            self.trace.tickets[ticket.use.stage.value] += 1

    def apply(self) -> None:
        self.stack.enter_context(flow.executing(self.actions.window))
        self.stack.enter_context(leases.checking(self))


_run: ContextVar[Run | None] = ContextVar("dispatch", default=None)


@contextmanager
def session(
    schedule: Schedule, persist: Persist, scheduler: PipelineScheduler | None,
    trace: Trace,
) -> Iterator[None]:
    run = Run(schedule, persist, scheduler, trace)
    token = _run.set(run)
    try:
        with run.stack:
            yield
            if run.stopped:
                raise RuntimeError("已停止准入，不能确认执行结果")
        trace.exit = "returned"
    except BaseException as exc:
        if isinstance(exc, ProcessTerminationError):
            trace.exit = "termination_unconfirmed"
        elif isinstance(exc, asyncio.CancelledError):
            trace.exit = "cancelled"
        else:
            trace.exit = "failed"
        raise
    finally:
        _run.reset(token)
        logger.info("任务调度 %s", json.dumps({
            "version": run.schedule.version, "objective": run.schedule.objective,
            "source": run.schedule.source,
            "units": run.schedule.units,
            "eligibility": "verified" if run.chosen else "fixed_only",
            "manual": run.schedule.preferences.model_dump(),
            "window": run.actions.window.model_dump(), "handoff": run.actions.handoff,
            "device": run.actions.device.split(":")[0], **vars(trace),
        }, sort_keys=True))


async def native(units: int) -> None:
    run = _run.get()
    if run is not None and units:
        await run.register(units)
        run.trace.reason = "no_inference"


async def ready(
    leaves: list[Path], mode: resources.Mode, ocr: OCRConfig, llm: LLMConfig,
    pii: PIIConfig, *, rotation: bool, failed: int, count: Callable[[Path], int],
) -> None:
    """输入归属由已有的树入口确定，不在登记任务时同步重扫目录。"""
    run = _run.get()
    if run is None:
        return
    await run.register(len(leaves) + failed)
    if run.scheduler is not None:
        run.scheduler.leases.check()
    prefs = run.schedule.preferences
    run.auto_photos = (
        run.inspector is None and not pii.enable and not failed and mode == "photo"
        and run.schedule.device == "auto" and not run.schedule.legacy
        and prefs.handoff_pages is None and prefs.rotation is None and not rotation
        and prefs.leaves is None and prefs.gap_pages is None
    )
    if run.inspector is None or pii.enable or failed:
        # 无绑定的旧入口仍由原有画布设备锁、引擎持有者和发送闸口逐次验证。
        run.trace.reason = (
            "private" if pii.enable else "partial_input" if failed else "no_binding"
        )
    else:
        from docrestore.pipeline.render import is_pdf_rendered_dir

        sizes = await asyncio.to_thread(
            lambda: tuple(sorted(map(count, leaves), reverse=True)),
        )
        if mode == "photo":
            pdf = await asyncio.to_thread(lambda: set(map(is_pdf_rendered_dir, leaves)))
            if len(pdf) != 1:
                run.trace.reason = "mixed_input"
                run.apply()
                return
            if True in pdf:
                mode = "pdf"
        run.work = Work(run.schedule, sizes, mode, resources.demand(
            mode, llm, pii, supports_reocr=ocr.model.lower().startswith("deepseek"),
        ), ocr.model, llm.model, rotation)
        run.chosen = await run.select()
        run.actions = run.chosen.actions
    run.apply()


def _photo_pool() -> LeasePool | None:
    run = _run.get()
    return (run.scheduler.leases if run is not None and run.auto_photos
            and run.scheduler is not None and run.chosen is None else None)


@contextmanager
def photo_book(*, eligible: bool) -> Iterator[None]:
    with leases.photo_book(_photo_pool() if eligible else None):
        yield


@contextmanager
def photo_queue(stage: Stage, *, eligible: bool) -> Iterator[None]:
    """实际交接条件与任务约束均满足时才参与让行，不改绑定计划和成本证据。"""
    with leases.photo_turn(_photo_pool() if eligible else None, stage):
        yield


def canvas(config: CanvasOCRConfig) -> CanvasOCRConfig:
    run = _run.get()
    if run is None:
        return config
    return config.model_copy(update={
        "device": run.actions.device, "handoff_pages": run.actions.handoff,
    })
