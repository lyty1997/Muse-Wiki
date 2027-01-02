# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""在实际执行者处设屏障，记录归属、在途写者和失败后再申请的结果。"""

from __future__ import annotations

import asyncio
import subprocess
import time
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from docrestore.ocr.engine_manager import EngineManager, gpu_operation
from docrestore.pipeline import fixed_unit, leases, llama_swap, photo_timing
from docrestore.pipeline.config import OCRConfig
from docrestore.pipeline.leases import Capacity, LeasePool, Use, photo_turn
from docrestore.pipeline.resources import Binding, Owner, Snapshot, Stage, Step
from docrestore.pipeline.scheduler import Executor, Lifecycle, PipelineScheduler
from docrestore.supervisor.base import ProcessTerminationError
from tests.pipeline.test_scheduler_feasibility import _GPU, _hardware, _step
from tests.support.llm_slot import bind_unit


def _swap(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[EngineManager, llama_swap.LlamaSwap, AsyncMock]:
    manager = EngineManager(OCRConfig(gpu_id="0"), PipelineScheduler().gpu_lock)
    action = AsyncMock()
    bind_unit(monkeypatch)
    monkeypatch.setattr(llama_swap, "_control", action)
    monkeypatch.setattr(llama_swap, "_ready", AsyncMock())
    return manager, llama_swap.LlamaSwap(manager, "demo"), action


@pytest.mark.parametrize("reverse", [False, True])
async def test_drain_dedicated_operation_and_device_use(
    monkeypatch: pytest.MonkeyPatch, *, reverse: bool,
) -> None:
    manager, swap, actions = _swap(monkeypatch)
    starting = asyncio.Event()
    granted = asyncio.Event()
    left = asyncio.Event()
    events: list[str] = []

    async def run(*, inference: bool, first: bool) -> None:
        if not first:
            starting.set()
        context = swap.inference() if inference else gpu_operation(manager, None)
        async with context:
            events.append("enter")
            if first:
                granted.set()
                await left.wait()
            events.append("exit")

    a = asyncio.create_task(run(inference=reverse, first=True))
    await asyncio.wait_for(granted.wait(), 3)
    b = asyncio.create_task(run(inference=not reverse, first=False))
    try:
        await asyncio.wait_for(starting.wait(), 3)
        await asyncio.sleep(0)
        assert events == ["enter"]
    finally:
        left.set()
        await asyncio.wait_for(asyncio.gather(a, b), 3)
    assert events == ["enter", "exit", "enter", "exit"]
    calls = [call.args[0] for call in actions.await_args_list]
    assert calls == (["start", "stop"] if reverse else ["start"])


async def test_unit_stop_failure_is_terminal_not_recoverable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, swap, control = _swap(monkeypatch)
    async with swap.inference():
        pass
    control.side_effect = ProcessTerminationError(71)
    with pytest.raises(ProcessTerminationError):
        async with swap.document():
            pytest.fail("不能交还显卡")
    with pytest.raises(ProcessTerminationError):
        manager.check_inference_allowed()
    with pytest.raises(ProcessTerminationError):
        async with swap.inference():
            pytest.fail("不得沿用原模型")
    assert control.await_count == 2


class _Runner:
    """受控进程把应用、回读、工作及终止分开；事件用于设置真实等待顺序。"""

    def __init__(self, step: Step) -> None:
        assert step.binding is not None
        self.step = step
        self.expected = step.binding
        self.reading = self.expected
        self.available = _hardware()
        self.events: list[str] = []
        self.started = asyncio.Event()
        self.done = asyncio.Event()
        self.unloaded = True
        self.oom = False

    def driver(self) -> Executor:
        owned = self.expected.owner in (Owner.PROCESS, Owner.UNIT)
        return Executor(self.sample, self.read,
                        Lifecycle(self.start, self.stop) if owned else None)

    async def sample(self) -> Snapshot:
        self.events.append("sample")
        return replace(self.available, measured_ns=time.monotonic_ns())

    async def start(self, target: Binding) -> None:
        assert target == self.expected
        self.events.append("start")
        if self.oom:
            raise MemoryError

    async def stop(self, target: Binding) -> bool:
        assert target == self.expected
        self.events.append("stop")
        return self.unloaded

    async def read(self) -> Binding:
        self.events.append("read")
        return self.reading

    async def work(self) -> str:
        self.events.append("enter")
        self.started.set()
        await self.done.wait()
        self.events.append("written")
        return "written"

    async def run(self, scheduler: PipelineScheduler) -> str:
        return await scheduler.execute(
            self.step, self.driver(), self.work, max_age_ns=1_000_000_000, wait_s=2,
        )


def _scheduler() -> PipelineScheduler:
    scheduler = PipelineScheduler()
    # 独立于 CI 的 CPU 亲和设置，合成主机的数量与 _hardware 一致。
    scheduler.leases.capacity = Capacity(12, 8192, 2, 3)
    return scheduler


@pytest.mark.parametrize("other", ["same", "second", "png"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_compatibility_and_late_writer(
    other: str, *, reverse: bool,
) -> None:
    scheduler = _scheduler()
    first = _Runner(_step())
    if other == "png":
        cpu = _step(Stage.PREPARE, replace(_GPU, devices=(), offload=0))
        assert cpu.binding is not None
        second = _Runner(replace(cpu, binding=replace(cpu.binding, executor=12)))
    else:
        second = _Runner(_step(Stage.REFINE, replace(
            _GPU, devices=(0,) if other == "same" else (1,),
        ), owner=Owner.UNIT))
    if reverse:
        first, second = second, first
    a = asyncio.create_task(first.run(scheduler))
    await asyncio.wait_for(first.started.wait(), 2)
    b = asyncio.create_task(second.run(scheduler))
    try:
        if other == "same":
            await asyncio.sleep(0)
            assert not second.events
            assert scheduler.leases.queued == 1
        else:
            await asyncio.wait_for(second.started.wait(), 2)
            assert len(scheduler.owned) == len(scheduler.leases.active) == 2
        a.cancel()
        await asyncio.sleep(0)
        a.cancel()
        assert not a.done()
        if other == "same":
            assert not second.started.is_set()
        first.done.set()
        with pytest.raises(asyncio.CancelledError):
            await a
        assert first.events[-2:] == ["written", "stop"]
        await asyncio.wait_for(second.started.wait(), 2)
        second.done.set()
        assert await b == "written"
    finally:
        first.done.set()
        second.done.set()
        await asyncio.gather(a, b, return_exceptions=True)
    assert not scheduler.leases.active
    assert not scheduler.owned


@pytest.mark.parametrize("field", [
    "devices", "threads", "slots", "model", "precision", "offload", "context",
    "locations", "epoch", "executor", "generation", "mask", "logical", "owner",
])
async def test_ack_is_not_a_readback(field: str) -> None:
    runner = _Runner(_step(Stage.REFINE, owner=Owner.UNIT))
    scheduler = _scheduler()
    runner.done.set()
    proof = runner.expected
    variants = {
        "locations": replace(proof, locations=("00000000:03:00.0",)),
        "epoch": replace(proof, epoch=2),
        "executor": replace(proof, executor=16),
        "generation": replace(proof, generation=6),
        "mask": replace(proof, mask=(1, 0)),
        "logical": replace(proof, logical=(1,)),
        "owner": replace(proof, owner=Owner.EXTERNAL),
        "model": replace(proof, actual=replace(_GPU, model="other")),
        "precision": replace(proof, actual=replace(_GPU, precision="fp32")),
        "devices": replace(proof, actual=replace(_GPU, devices=(1,))),
        "threads": replace(proof, actual=replace(_GPU, threads=6)),
        "slots": replace(proof, actual=replace(_GPU, slots=1)),
        "context": replace(proof, actual=replace(_GPU, context=2048)),
        "offload": replace(proof, actual=replace(_GPU, offload=0)),
    }
    runner.reading = variants[field]
    with pytest.raises(RuntimeError, match="未生效"):
        await runner.run(scheduler)
    assert runner.events == ["sample", "start", "read", "stop"]
    assert not scheduler.owned
    with pytest.raises(RuntimeError, match="代次"):
        await runner.run(scheduler)
    assert runner.events.count("start") == 1


async def test_post_wait_headroom_oom_and_next_generation() -> None:
    runner = _Runner(_step())
    scheduler = _scheduler()
    async with scheduler.leases.hold(Use(Stage.REOCR, (0,))):
        pending = asyncio.create_task(runner.run(scheduler))
        await asyncio.sleep(0)
        assert not runner.events
        runner.available = _hardware(3180)
    with pytest.raises(RuntimeError, match="memory_low"):
        await pending
    runner.available = _hardware()
    runner.oom = True
    with pytest.raises(MemoryError):
        await runner.run(scheduler)
    assert runner.events == ["sample", "sample", "start", "stop"]
    next_run = _Runner(replace(
        runner.step, request=replace(runner.step.request, generation=8),
        binding=replace(runner.expected, generation=8),
    ))
    next_run.done.set()
    assert await next_run.run(scheduler) == "written"
    with pytest.raises(RuntimeError, match="代次"):
        await runner.run(scheduler)
    assert not scheduler.owned


async def test_failure_to_confirm_departure_beats_late_cancellation() -> None:
    scheduler = _scheduler()
    runner = _Runner(_step())
    runner.unloaded = False
    operation = asyncio.create_task(runner.run(scheduler))
    await asyncio.wait_for(runner.started.wait(), 2)
    operation.cancel()
    runner.done.set()
    with pytest.raises(ProcessTerminationError):
        await operation
    assert scheduler.owned == (runner.expected,)
    follower = _Runner(_step(Stage.REOCR))
    with pytest.raises(ProcessTerminationError):
        await follower.run(scheduler)
    assert not follower.events
    assert not scheduler.leases.active


async def test_external_only_observed_and_lost_owner_rejects_result() -> None:
    scheduler = _scheduler()
    runner = _Runner(_step(Stage.REFINE, owner=Owner.EXTERNAL))
    op = asyncio.create_task(runner.run(scheduler))
    await asyncio.wait_for(runner.started.wait(), 2)
    runner.reading = replace(runner.expected, executor=78)
    runner.done.set()
    with pytest.raises(RuntimeError, match="执行期间"):
        await op
    assert runner.events == ["sample", "read", "enter", "written", "read"]
    assert not scheduler.owned
    runner.reading = runner.expected
    with pytest.raises(RuntimeError, match="代次"):
        await runner.run(scheduler)
    assert runner.events.count("enter") == 1


async def test_cancel_waiters_deadline_and_late_return() -> None:
    pool = LeasePool(Capacity(2, 4096, 1, 1))
    io = Use.canvas(Stage.AUDIT)
    ready = asyncio.Event()

    async def queue() -> None:
        ready.set()
        async with pool.hold(io):
            pytest.fail("首位持有者尚未退出")

    async with pool.hold(io) as previous:
        task = asyncio.create_task(queue())
        await ready.wait()
        assert pool.queued == 1
        async with pool.hold(Use(Stage.PRIMARY, (0,))):
            assert len(pool.active) == 2
        with pytest.raises(TimeoutError):
            async with pool.hold(io, wait_s=0.001):
                pytest.fail("等待超时未生效")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pool.queued == 0
    async with pool.hold(io) as current:
        with pytest.raises(RuntimeError, match="归还"):
            pool.release(previous)
        assert list(pool.active) == [current]
    old = pool.observe(Stage.PRIMARY, object())
    pool.departed(old)
    new = pool.observe(Stage.PRIMARY, object())
    with pytest.raises(RuntimeError, match="代次"):
        pool.departed(old)
    assert pool.resident(Stage.PRIMARY) is new
    pool.departed(new)


@pytest.mark.parametrize("failure", ["device", "process", "generation", "unreadable"])
async def test_single_card_actual_identity_loss_overrides_cancellation(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    manager, swap, actions = _swap(monkeypatch)
    owner = bind_unit(monkeypatch)
    changed = {
        "device": replace(owner, locations=("00000000:03:00.0",)),
        "process": replace(owner, pid=99),
        "generation": replace(owner, generation="4" * 32),
        "unreadable": RuntimeError("丢失"),
    }
    async def cancel() -> None:
        async with swap.inference():
            monkeypatch.setattr(
                llama_swap, "_runtime", AsyncMock(side_effect=[changed[failure]]),
            )
            raise asyncio.CancelledError

    with pytest.raises(ProcessTerminationError) as error:
        await cancel()
    assert error.value.process_id == owner.pid
    with pytest.raises(ProcessTerminationError):
        async with gpu_operation(manager, None):
            pytest.fail("不允许在身份丢失后复用")
    assert manager.leases.resident(Stage.REFINE) is not None
    actions.assert_awaited_once_with("start")


@pytest.mark.parametrize("failure", ["generation", "tree", "listener", "inactive"])
def test_fixed_unit_exit_requires_entire_tree(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    pid = 99999999
    owner = fixed_unit.Instance(pid, "b" * 32, None)
    before = {
        "LoadState": "loaded", "MainPID": str(pid), "ActiveState": "active",
        "KillMode": "control-group", "ControlGroup": "/app.slice/" + fixed_unit.UNIT,
        "InvocationID": "a" * 32 if failure == "generation" else owner.generation,
    }
    after = {"ActiveState": "inactive", "MainPID": "0"}
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(fixed_unit, "_properties", Mock(side_effect=[before, after]))
    monkeypatch.setattr(fixed_unit, "_empty", lambda group: failure != "tree")
    monkeypatch.setattr(
        EngineManager, "_loopback_listener_inodes",
        lambda port: {"1"} if failure == "listener" else set(),
    )
    if failure == "inactive":
        fixed_unit.control("stop", owner)
    else:
        with pytest.raises(ProcessTerminationError):
            fixed_unit.control("stop", owner)
    assert run.call_count == (0 if failure == "generation" else 1)


async def test_dedicated_refusal_uses_client_and_real_capacity() -> None:
    scheduler = _scheduler()
    request = _step(Stage.REFINE, replace(_GPU, devices=(), slots=2, threads=1),
                    owner=Owner.EXTERNAL)
    a, b, c = (_Runner(request) for _ in range(3))
    first = asyncio.create_task(a.run(scheduler))
    second = asyncio.create_task(b.run(scheduler))
    await asyncio.wait_for(asyncio.gather(a.started.wait(), b.started.wait()), 2)
    third = asyncio.create_task(c.run(scheduler))
    try:
        await asyncio.sleep(0)
        assert scheduler.leases.queued == 1
        assert not c.events
        a.done.set()
        await asyncio.wait_for(c.started.wait(), 2)
        assert len(scheduler.leases.active) == 2
    finally:
        for runner in (a, b, c):
            runner.done.set()
        await asyncio.gather(first, second, third)
    assert not scheduler.leases.active
    assert request.peak is not None
    over = replace(
        request, request=replace(request.request, concurrent=3),
        peak=replace(request.peak, concurrent=3),
    )
    failed = _Runner(over)
    with pytest.raises(ValueError, match="可承诺量"):
        await failed.run(scheduler)
    assert not failed.events


@pytest.mark.parametrize("action", ["finish", "cancel", "timeout", "failed"])
async def test_layout_yields_to_one_batch_only_and_releases_its_ticket(
    action: str,
) -> None:
    pool = LeasePool(Capacity(4, 8192, 2, 1))
    events: list[str] = []
    layout = Use.canvas(Stage.LAYOUT, accelerated=True)

    async def large() -> None:
        with photo_turn(pool, Stage.LAYOUT):
            async with pool.hold(layout):
                events.append("large")

    async def short(name: str) -> None:
        with photo_turn(pool, Stage.PRIMARY):
            async with pool.hold(Use.canvas(Stage.PRIMARY)):
                events.append("probe-" + name)
            timeout = 0.01 if action == "timeout" and name == "one" else None
            async with pool.hold(Use(Stage.PRIMARY), wait_s=timeout):
                events.append(name)

    async with asyncio.timeout(5):
        async with pool.hold(layout):
            first = asyncio.create_task(large())
            await pool.wait_queued()
            one = asyncio.create_task(short("one"))
            await asyncio.sleep(0)
            assert events == ["probe-one"]
            assert pool.queued == 2
            if action == "cancel":
                one.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await one
            elif action == "timeout":
                with pytest.raises(TimeoutError):
                    await one
            two = asyncio.create_task(short("two"))
            await asyncio.sleep(0)
            assert events == ["probe-one"]
        if action == "failed":
            pool.fail(ProcessTerminationError(72))
            for job in (first, one, two):
                with pytest.raises(ProcessTerminationError):
                    await job
            assert events == ["probe-one"]
        else:
            await asyncio.gather(first, two)
            if action == "finish":
                await one
            front = ["one"] if action == "finish" else []
            assert events == ["probe-one", *front, "large", "probe-two", "two"]
    assert not pool.active
    assert not pool.queued
    assert not pool._yield_to


@pytest.mark.parametrize("stop", ["primary", "cancel", "deadline", "failed", "other"])
async def test_layout_handoff_has_one_owner_and_an_absolute_deadline(
    monkeypatch: pytest.MonkeyPatch, stop: str,
) -> None:
    pool = LeasePool(Capacity(4, 8192, 2, 1))
    layout = Use.canvas(Stage.LAYOUT, accelerated=True)
    events: list[str] = []
    yielded, finish = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(leases, "_HANDOFF_SECONDS", 0.02 if stop == "deadline" else 10)

    async def long() -> None:
        with photo_turn(pool, Stage.LAYOUT):
            if stop == "failed":
                with pytest.raises(ProcessTerminationError):
                    async with pool.hold(layout):
                        pytest.fail("终止未确认却发放了新许可")
                return
            async with pool.hold(layout):
                events.append("long")

    async def primary(name: str) -> None:
        with photo_turn(pool, Stage.PRIMARY):
            async with pool.hold(Use.canvas(Stage.PRIMARY)):
                events.append("probe-" + name)
            await asyncio.sleep(0)
            async with pool.hold(Use(Stage.PRIMARY)):
                events.append(name)

    async def short() -> None:
        with leases.photo_book(pool):
            async with pool.hold(layout):
                await pool.wait_queued()
                pool.offer_handoff()
            yielded.set()
            await finish.wait()
            await primary("short")

    async with asyncio.timeout(3):
        async with asyncio.TaskGroup() as group:
            one = group.create_task(short())
            await asyncio.sleep(0)
            other = group.create_task(long())
            await yielded.wait()
            if stop != "deadline":
                await asyncio.sleep(0)
                assert not pool.active
                assert pool.queued == 1
                assert not events
            if stop == "primary":
                finish.set()
            elif stop == "failed":
                pool.fail(ProcessTerminationError(55))
                assert pool._handoff is None
                one.cancel()
            else:
                if stop == "other":
                    with leases.photo_book(pool):
                        await primary("other")
                if stop == "cancel":
                    one.cancel()
                await other
                finish.set()
    assert not pool.active
    assert not pool.queued
    assert not pool._yield_to
    assert pool._handoff is None
    _check_handoff_order(stop, events, pool)


def _check_handoff_order(stop: str, events: list[str], pool: LeasePool) -> None:
    if stop == "primary":
        assert events == ["probe-short", "short", "long"]
    elif stop == "other":
        assert events.index("long") < events.index("other") < events.index("short")
    elif stop == "failed":
        assert not events
        assert pool.failed
    elif stop == "cancel":
        assert events == ["long"]
    elif stop == "deadline":
        assert events == ["long", "probe-short", "short"]


@pytest.mark.parametrize("case", ["same", "foreign", "one_io", "different"])
async def test_final_cpu_audit_respects_physical_layout_capacity(case: str) -> None:
    """两张同卡画布票不能并行。验真既要利用空闲预算，也不能妨碍第二张票获准。"""
    pool = LeasePool(Capacity(8, 8192, 1 if case == "one_io" else 2, 1))
    layout = Use.canvas(Stage.LAYOUT, accelerated=True)
    active, release, second = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requested, auditing, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def canvas(first: bool) -> None:
        request = layout if first or case != "different" else replace(layout, io=2)
        with photo_turn(pool, Stage.LAYOUT):
            async with pool.hold(request):
                if first:
                    active.set()
                    await release.wait()
                else:
                    second.set()

    async def audit() -> None:
        requested.set()
        async with pool.hold(Use.canvas(Stage.AUDIT)):
            auditing.set()
            await done.wait()

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        with leases.photo_book(pool):
            async with pool.hold(layout):
                group.create_task(canvas(True))
                await pool.wait_queued()
                group.create_task(canvas(False))
                await asyncio.sleep(0)
                assert pool.queued == 2
                pool.offer_handoff()
            with photo_turn(pool, Stage.PRIMARY):
                async with pool.hold(Use(Stage.PRIMARY)):
                    assert not active.is_set()
            await active.wait()
            if case == "foreign":
                with leases.photo_book(pool):
                    group.create_task(audit())
            else:
                group.create_task(audit())
            await requested.wait()
            assert auditing.is_set() == (case == "same")
            release.set()
            await second.wait()
            done.set()
    assert auditing.is_set()
    assert not pool.active
    assert not pool.queued
    assert not pool._yield_to


@pytest.mark.parametrize("expire", ["deadline", "unrelated"])
async def test_late_primary_cannot_reuse_an_expired_offer(
    monkeypatch: pytest.MonkeyPatch, expire: str,
) -> None:
    """释放时钟与协程唤醒同一轮发生，不能让过期的申请抢在长册前面。"""
    pool = LeasePool(Capacity(4, 8192, 2, 1))
    layout = Use.canvas(Stage.LAYOUT, accelerated=True)
    events: list[str] = []
    monkeypatch.setattr(leases, "_HANDOFF_SECONDS", 0 if expire == "deadline" else 10)

    async def long() -> None:
        with photo_turn(pool, Stage.LAYOUT):
            async with pool.hold(layout):
                events.append("long")

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        with leases.photo_book(pool):
            async with pool.hold(layout):
                group.create_task(long())
                await pool.wait_queued()
                pool.offer_handoff()
            if expire == "unrelated":
                async with pool.hold(Use.canvas(Stage.PREPARE)):
                    assert pool._handoff is None
            # 不让出事件循环，长册尚未收到唤醒通知，计时器回调也尚未执行。
            with photo_turn(pool, Stage.PRIMARY):
                async with pool.hold(Use(Stage.PRIMARY)):
                    events.append("short")
    assert events == ["long", "short"]
    assert not pool.queued
    assert not pool.active
    assert not pool._yield_to


@pytest.mark.parametrize("eligible", [True, False])
async def test_photo_handoff_does_not_delay_unrelated_work(*, eligible: bool) -> None:
    pool = LeasePool(Capacity(4, 8192, 2, 1))
    layout = Use.canvas(Stage.LAYOUT, accelerated=True)

    async def competitor(stage: Stage) -> None:
        with photo_turn(pool, stage):
            async with pool.hold(layout if stage == Stage.LAYOUT else Use(stage)):
                pass

    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        with leases.photo_book(pool if eligible else None):
            async with pool.hold(layout):
                pool.offer_handoff()
                assert pool._handoff is None
                group.create_task(competitor(Stage.LAYOUT))
                await pool.wait_queued()
                if eligible:
                    group.create_task(competitor(Stage.PREHEAT))
                    await asyncio.sleep(0)
                    assert pool.queued == 2
                pool.offer_handoff()
                assert pool._handoff is None
    assert not pool.queued
    assert not pool.active
    assert not pool._yield_to


@pytest.mark.parametrize("barrier", ["foreign", "preheat", "unmarked", "other_stage"])
async def test_last_batch_must_respect_other_reservations(barrier: str) -> None:
    pool = LeasePool(Capacity(4, 8192, 2, 1))
    events: list[str] = []

    async def enter(use: Use, name: str, *, mark: LeasePool | None = None) -> None:
        with photo_turn(mark, Stage.PRIMARY if name == "last" else Stage.LAYOUT):
            async with pool.hold(use):
                events.append(name)

    async with asyncio.timeout(5):
        async with pool.hold(Use(Stage.LAYOUT)):
            large = asyncio.create_task(enter(
                Use.canvas(Stage.LAYOUT, accelerated=True), "large",
                mark=pool if barrier != "unmarked" else None,
            ))
            await pool.wait_queued()
            tasks = [large]
            if barrier == "preheat":
                tasks.append(asyncio.create_task(enter(Use(Stage.PREHEAT), "other")))
            stage = Stage.REOCR if barrier == "other_stage" else Stage.PRIMARY
            tasks.append(asyncio.create_task(enter(
                Use(stage), "last",
                mark=_scheduler().leases if barrier == "foreign" else pool,
            )))
            await asyncio.sleep(0)
            assert not events
            assert pool.queued == len(tasks)
        await asyncio.gather(*tasks)
    middle = ["other"] if barrier == "preheat" else []
    assert events == ["large", *middle, "last"]
    assert not pool._yield_to


@pytest.mark.parametrize("private", [True, False])
async def test_status_at_scheduler_queue(*, private: bool) -> None:
    pool = _scheduler().leases
    report = Mock()
    with (
        photo_timing.task(private=private), photo_timing.book(True, report),
    ):
        photo_timing.configuration(5, "auto", "auto", "auto")
        async with pool.hold(Use(Stage.REFINE)):
            with pytest.raises(TimeoutError):
                async with pool.hold(Use(Stage.PRIMARY), wait_s=0.005):
                    pytest.fail("未等前一请求结束")
    if private:
        report.assert_not_called()
    else:
        progress = report.call_args.args[0]
        assert progress.stage == "ocr"
        assert progress.message_key == "photo.waitGpu"
        assert progress.current == 0
        assert progress.total == 5
    assert not pool.queued


async def test_injected_engine_with_shared_lock_cannot_bypass_dedicated_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, swap, actions = _swap(monkeypatch)
    async with swap.inference():
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01), gpu_operation(None, manager.gpu_lock):
                pytest.fail("只有共享锁的调用也应遵守专用单元的执行权")
    assert manager.leases.queued == 0
    async with gpu_operation(None, manager.gpu_lock):
        assert manager.gpu_lock.locked()
    assert [c.args[0] for c in actions.await_args_list] == ["start", "stop"]


async def test_unknown_writer_precedes_cancellation_during_release() -> None:
    runner = _Runner(_step())
    scheduler = _scheduler()
    stopping = asyncio.Event()
    finish = asyncio.Event()

    async def fail() -> None:
        raise ProcessTerminationError(65)

    async def drain(proof: Binding) -> bool:
        stopping.set()
        await finish.wait()
        return True

    driver = Executor(runner.sample, runner.read, Lifecycle(runner.start, drain))
    op = asyncio.create_task(scheduler.execute(
        runner.step, driver, fail, max_age_ns=1_000_000_000, wait_s=2,
    ))
    await asyncio.wait_for(stopping.wait(), 2)
    op.cancel()
    finish.set()
    with pytest.raises(ProcessTerminationError) as failure:
        await op
    assert failure.value.process_id == 65
    assert scheduler.leases.failed
