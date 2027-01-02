# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""事件循环内的阶段准入和代次。计算许可与进程驻留是两份不同的事实。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from itertools import count
from typing import Protocol

from docrestore.pipeline import photo_timing
from docrestore.pipeline.resources import LANGUAGE, Binding, Owner, Stage, Step
from docrestore.supervisor.base import ProcessTerminationError


@dataclass(frozen=True, slots=True)
class Use:
    """空元组只用主机，未知卡保守占有整个加速器域。容量为本次在途增量。"""

    stage: Stage
    cards: tuple[int, ...] | None = None
    threads: int = 0
    ram_mib: int = 0
    io: int = 0
    calls: int = 0
    binding: Binding | None = None

    @classmethod
    def planned(cls, step: Step) -> Use:
        """选优、已绑定执行器和现有阶段入口使用同一组额度。"""
        r, peak = step.request, step.peak
        if not peak or not step.binding or not r.authorized:
            raise ValueError("缺少授权、执行身份或峰值证明")
        local = r.owner != Owner.REMOTE
        return cls(
            r.stage, r.target.devices, (r.target.threads or 0) if local else 0,
            peak.ram_mib if local else 0, int(r.stage in (Stage.PREPARE, Stage.AUDIT)),
            r.concurrent if r.stage in LANGUAGE else 0, step.binding,
        )

    @classmethod
    def canvas(cls, stage: Stage, *, accelerated: bool = False) -> Use:
        """对旧入口按一页读写窗口记账，不能把预算当成实测峰值参与选优。"""
        return cls(stage, None if accelerated else (), threads=1,
                   io=1, ram_mib=128 if stage == Stage.PREPARE else 2048)

    def overlaps(self, other: Use) -> bool:
        if (self.binding and other.binding
                and self.binding.executor == other.binding.executor):
            if self.binding != other.binding or self.binding.owner in (
                Owner.PROCESS, Owner.UNIT,
            ):
                return True
        if self.cards == () or other.cards == ():
            return False
        return (self.cards is None or other.cards is None
                or not set(self.cards).isdisjoint(other.cards))


@dataclass(frozen=True, eq=False, slots=True)
class Ticket:
    number: int
    use: Use
    owner: asyncio.Task[object] | None = field(repr=False)


@dataclass(frozen=True, eq=False, slots=True)
class Resident:
    number: int
    stage: Stage
    identity: object = field(repr=False)


class _Admission(Protocol):
    def reserve(self, use: Use) -> Use: ...

    async def check(self, pool: LeasePool, ticket: Ticket, admitted: bool) -> None: ...


_guard: ContextVar[_Admission | None] = ContextVar("lease_guard", default=None)


@dataclass(frozen=True, eq=False, slots=True)
class _PhotoTurn:
    """一次整册前置或一次短册交接的身份，限本调度器使用。"""

    pool: LeasePool
    stage: Stage


_turn: ContextVar[_PhotoTurn | None] = ContextVar("photo_turn", default=None)
_book: ContextVar[_PhotoTurn | None] = ContextVar("photo_book", default=None)
_HANDOFF_SECONDS = 0.5


@contextmanager
def photo_book(pool: LeasePool | None) -> Iterator[None]:
    """一册一份身份，前置和随后创建的主识别协程共享，分册之间不共享。"""
    turn = _PhotoTurn(pool, Stage.PRIMARY) if pool is not None else None
    token = _book.set(turn)
    try:
        yield
    finally:
        _book.reset(token)
        if turn is not None:
            turn.pool.end_handoff(turn)


@contextmanager
def photo_turn(pool: LeasePool | None, stage: Stage) -> Iterator[None]:
    turn = _book.get()
    if turn is None or turn.pool is not pool or turn.stage != stage:
        turn = _PhotoTurn(pool, stage) if pool is not None else None
    token = _turn.set(turn)
    try:
        yield
    finally:
        _turn.reset(token)


@contextmanager
def checking(guard: _Admission) -> Iterator[None]:
    """计划不能替代实际许可。只在本次任务及其子协程取得许可后复查。"""
    token = _guard.set(guard)
    try:
        yield
    finally:
        _guard.reset(token)


@dataclass(frozen=True, slots=True)
class Capacity:
    threads: int
    ram_mib: int
    io: int
    calls: int

    @classmethod
    def local(cls, calls: int) -> Capacity:
        try:
            threads = len(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            threads = os.cpu_count() or 1
        # 仅限调度中的在途额度。不能用额度推断主机此刻确有这些资源。
        return cls(threads, 16 * 1024, 2, calls)

    def fits(self, uses: list[Use]) -> bool:
        for item in uses:
            binding = item.binding
            if binding and item.calls:
                used = sum(u.calls for u in uses if u.binding == binding)
                if used > (binding.actual.slots or 0):
                    return False
        return (sum(u.threads for u in uses) <= self.threads
                and sum(u.ram_mib for u in uses) <= self.ram_mib
                and sum(u.io for u in uses) <= self.io
                and sum(u.calls for u in uses) <= self.calls)


class LeasePool:
    """同步移交票据，等待者只持自己的排队位置。取消、超时不需要再抢锁。"""

    def __init__(self, capacity: Capacity) -> None:
        self.capacity = capacity
        self._ids = count(1)
        self._pending: list[Ticket] = []
        self._yield_to: dict[Ticket, _PhotoTurn | None] = {}
        self._handoff: tuple[_PhotoTurn, asyncio.TimerHandle] | None = None
        self._active: set[Ticket] = set()
        self._changed = asyncio.Event()
        self._blocked = asyncio.Event()
        self._resident: dict[Stage, Resident] = {}
        self._failed: int | None = None
        self._drain: Callable[[], Awaitable[None]] | None = None

    @property
    def active(self) -> tuple[Ticket, ...]:
        return tuple(sorted(self._active, key=lambda t: t.number))

    @property
    def queued(self) -> int:
        return len(self._pending)

    async def wait_queued(self) -> None:
        """只观察确有等待者的时刻，不抢占队列或设备。"""
        while not self.queued:
            self.check()
            await self._blocked.wait()

    @property
    def failed(self) -> bool:
        return self._failed is not None

    def bind_unit(self, drain: Callable[[], Awaitable[None]]) -> None:
        if self._drain is not None and self._drain != drain:
            raise RuntimeError("同一个调度器不能接管第二个专用单元")
        self._drain = drain

    def observe(self, stage: Stage, identity: object) -> Resident:
        self.check()
        if stage in self._resident:
            raise RuntimeError("旧模型尚未确认退出")
        resident = Resident(next(self._ids), stage, identity)
        self._resident[stage] = resident
        return resident

    def resident(self, stage: Stage) -> Resident | None:
        return self._resident.get(stage)

    def departed(self, previous: Resident) -> None:
        if self._resident.get(previous.stage) is not previous:
            raise RuntimeError("模型退出回执代次已失效")
        del self._resident[previous.stage]
        self._wake()

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def fail(self, exc: ProcessTerminationError) -> None:
        if self._failed is None:
            self._failed = exc.process_id
            if self._handoff is not None:
                self.end_handoff(self._handoff[0])
            self._blocked.set()
            self._wake()

    def check(self) -> None:
        if self._failed is not None:
            raise ProcessTerminationError(self._failed)

    def _shares_layout(
        self, item: Use, earlier: Ticket, using: list[Use],
    ) -> bool:
        """两张完全相同的互斥长册票只会交替占一份额度，短册核验不妨碍接续。"""
        turn = _book.get()
        return (
            item.stage == Stage.AUDIT and item.cards == () and item.binding is None
            and turn is not None and self._yield_to.get(earlier) is turn
            and earlier.use in using
        )

    def _ready(self, ticket: Ticket) -> bool:
        if self._handoff is not None and self._yield_to.get(ticket) is self._handoff[0]:
            return False
        item = ticket.use
        if any(item.overlaps(a.use) for a in self._active):
            return False
        using = [a.use for a in self._active]
        if not self.capacity.fits([*using, item]):
            return False
        # 只让独立资源越过等待者，不能让小申请持续抢走大申请需要的同一余额。
        for earlier in self._pending:
            if earlier is ticket:
                break
            other = earlier.use
            if item.overlaps(other):
                return False
            if ((item.calls and other.calls) or (item.io and other.io)
                    or (item.threads and other.threads)
                    or (item.ram_mib and other.ram_mib)):
                if (not self.capacity.fits([*using, item, other])
                        and not self._shares_layout(item, earlier, using)):
                    return False
        return True

    def release(self, ticket: Ticket) -> None:
        if ticket not in self._active:
            raise RuntimeError("已归还或非本次许可")
        self._active.remove(ticket)
        self._wake()

    def offer_handoff(self) -> None:
        """仅在短册画布完成且长册已排队时，限时保留本次让行，不保留资源。"""
        turn = _book.get()
        if (turn is None or turn.pool is not self
                or self._handoff is not None or self.failed):
            return
        if not self._pending or not all(
            t in self._yield_to and self._yield_to[t] is None for t in self._pending
        ):
            return
        for ticket in self._pending:
            self._yield_to[ticket] = turn
        timer = asyncio.get_running_loop().call_later(
            _HANDOFF_SECONDS, self.end_handoff, turn, context=Context(),
        )
        self._handoff = turn, timer
        photo_timing.point("primary_handoff", waiting=len(self._pending))

    def end_handoff(self, turn: _PhotoTurn, *, claimed: bool = False) -> None:
        if self._handoff is not None and self._handoff[0] is turn:
            self._handoff[1].cancel()
            self._handoff = None
            # 过期的让行不能继续使用。按时排到的主识别保留关联，供本册核验时核算容量。
            if not claimed:
                for ticket in self._pending:
                    if self._yield_to.get(ticket) is turn:
                        del self._yield_to[ticket]
            self._wake()

    def _check_handoff(self, turn: _PhotoTurn | None, use: Use) -> None:
        if self._handoff is None:
            return
        owner, timer = self._handoff
        # 到期回调可能还在就绪队列，入队时也要验证单调时钟。
        if (turn is not owner or use.stage != Stage.PRIMARY or use.binding is not None
                or asyncio.get_running_loop().time() >= timer.when()):
            self.end_handoff(owner)

    def _enqueue(self, ticket: Ticket) -> None:
        """每张长册票只让行一个就绪短册，缓存核对和上卡沿用同一个身份。"""
        turn, use = _turn.get(), ticket.use
        self._check_handoff(turn, use)
        position = len(self._pending)
        if (turn is not None and turn.pool is self
                and turn.stage == use.stage and use.binding is None):
            if use.stage == Stage.LAYOUT and use.cards is None:
                self._yield_to[ticket] = None
            elif use.stage == Stage.PRIMARY:
                for earlier in reversed(self._pending):
                    if (earlier not in self._yield_to
                            or self._yield_to[earlier] not in (None, turn)):
                        break
                    self._yield_to[earlier] = turn
                    position -= 1
                if position < len(self._pending):
                    photo_timing.point(
                        "primary_advance", crossed=len(self._pending) - position,
                        device=int(use.cards != ()),
                    )
        self._pending.insert(position, ticket)
        if self._handoff is not None and use.cards != ():
            self.end_handoff(self._handoff[0], claimed=True)

    async def _enter(self, ticket: Ticket, wait_s: float | None) -> None:
        self._enqueue(ticket)
        try:
            async with asyncio.timeout(wait_s):
                self.check()
                if not self._ready(ticket):
                    self._blocked.set()
                    use = ticket.use
                    report = photo_timing.waiting_for_resource(
                        device=use.cards != (),
                        main=use.stage in (Stage.PRIMARY, Stage.REOCR, Stage.AUDIT),
                    )
                    with report if use.stage not in LANGUAGE else nullcontext():
                        while not self._ready(ticket):
                            await self._changed.wait()
                            self.check()
                self._active.add(ticket)
        finally:
            self._pending.remove(ticket)
            self._yield_to.pop(ticket, None)
            if not self._pending:
                self._blocked.clear()
            self._wake()

    @asynccontextmanager
    async def hold(
        self, use: Use, *, wait_s: float | None = None,
    ) -> AsyncIterator[Ticket]:
        guard = _guard.get()
        if guard is not None:
            use = guard.reserve(use)
        if (min(use.threads, use.io, use.ram_mib, use.calls) < 0
                or not self.capacity.fits([use])):
            raise ValueError("阶段需求超出调度器可承诺量")
        ticket = Ticket(next(self._ids), use, asyncio.current_task())
        with photo_timing.span("lease_wait", stage=use.stage.value):
            await self._enter(ticket, wait_s)
        try:
            with photo_timing.span("lease_held", stage=use.stage.value):
                if (use.cards is None and use.stage not in LANGUAGE
                        and self._drain is not None):
                    if guard is not None:
                        await guard.check(self, ticket, False)
                        self.check()
                    await self._drain()
                if guard is not None:
                    await guard.check(self, ticket, True)
                self.check()
                yield ticket
                self.check()
        except ProcessTerminationError as exc:
            self.fail(exc)
            raise
        except BaseException:
            self.check()
            raise
        finally:
            self.release(ticket)

    @asynccontextmanager
    async def preheat(self, page: Ticket | None = None) -> AsyncIterator[None]:
        """页已排到独占时段时复用本任务的许可。预热本身始终另行排队。"""
        if page is None:
            async with self.hold(Use(Stage.PREHEAT)):
                yield
            return
        self.check()
        if (page not in self._active or page.owner is not asyncio.current_task()
                or page.use.cards is not None
                or page.use.stage not in (Stage.PRIMARY, Stage.REOCR)):
            raise RuntimeError("重取 OCR 引擎需要当前页的独占许可")
        yield


class DeviceLock(asyncio.Lock):
    """保留已有 gpu_lock 接口，同时让同一把锁的所有执行者共享唯一调度器。"""

    def __init__(self, leases: LeasePool) -> None:
        super().__init__()
        self.leases = leases


class RequestLimit(asyncio.Semaphore):
    """兼容既有调用方。专用单元在同一张票上申请计算和调用，避免分开占位。"""

    def __init__(self, leases: LeasePool) -> None:
        super().__init__(leases.capacity.calls)
        self.leases = leases
