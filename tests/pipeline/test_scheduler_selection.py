# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""按已知代价穷举小集合，再查真实分册与前置的执行结果。"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from docrestore.ocr.engine_manager import EngineManager
from docrestore.pipeline import canvas_ocr, dispatch, flow, selection
from docrestore.pipeline.calibration import Calibration
from docrestore.pipeline.cost_timing import Cost, Load
from docrestore.pipeline.leases import Capacity, LeasePool, Use
from docrestore.pipeline.objectives import Preferences, Schedule
from docrestore.pipeline.resources import Owner, Plan, Stage, Step
from docrestore.pipeline.scheduler import PipelineScheduler
from docrestore.pipeline.selection import Decision, Inventory, Menu, Route
from docrestore.pipeline.task_manager import TaskManager, TaskStatus
from tests.pipeline.test_canvas_reuse import _Calls
from tests.pipeline.test_scheduler_baseline import TwoBooks
from tests.pipeline.test_scheduler_calibration import _MACHINE
from tests.pipeline.test_scheduler_feasibility import _CPU, _GPU, _hardware, _step
from tests.pipeline.test_task_manager import _make_storage


def _goal(**values: object) -> Schedule:
    return Schedule.capture(Preferences.model_validate(values), "auto", None).resolve(1)


def _pool() -> LeasePool:
    return LeasePool(Capacity(16, 8192, 2, 3))


def _photo(*, cpu: bool = False, pages: int = 5) -> Inventory:
    def fixed(size: int | None, host: bool = False) -> Route:
        placement = _CPU if host else _GPU
        primary = replace(_GPU, model="paddle-ocr/ppocr-v4")
        layout = _step(Stage.LAYOUT, placement)
        layout = replace(layout, request=replace(layout.request, pixels=pages * 8000))
        guard = replace(layout, request=replace(layout.request, stage=Stage.GUARD))
        stages = (
            _step(Stage.PREPARE, _CPU), layout, guard,
            _step(Stage.PRIMARY, primary), _step(Stage.AUDIT, _CPU),
        )
        return Route(Plan("private-directory", tuple((s,) for s in stages), size))

    safe = fixed(None)
    required = tuple(group[0].request for group in safe.plan.groups)
    load = Load(
        pages=pages, books=1, pixels=pages * 8000, source_bytes=1870,
        transforms=(pages,), resident="ocr", mode="photo",
    )
    return Inventory(
        _hardware(), _MACHINE, load, required, safe,
        (fixed(1, cpu), fixed(4)), (pages,),
    )


def _evidence(
    menu: Menu, matrix: tuple[tuple[int, int], ...], *, now: int = 101,
    target: Calibration | None = None,
) -> Calibration:
    """把手算的首份和整组毫秒换为合成读数，不复用被测的排名或回读算法。"""
    ledger = target or Calibration()
    rows = zip(matrix, menu.profiles[:len(matrix)], strict=True)
    for ordinal, ((first, last), profile) in enumerate(rows):
        first *= 1000
        last *= 1000
        cost = Cost(
            first_us=first, total_us=last, cpu_peak_mib=2048,
            gpu_peak_mib=3200, pages=profile.load.pages, books=profile.load.books,
            phases={"publish": last}, calls={}, overlap_us=0,
            unknown_us=0, wait_only_us=0,
        )
        for sample in range(3):
            ledger.record(
                profile, event=f"{now:024x}{ordinal:04x}{sample:04x}",
                at=now, outcome="ok", cost=cost, origin="passive",
            )
    return ledger


def _compare(
    goal: Schedule, inv: Inventory, ledger: Calibration, *, at: int = 101,
) -> Decision:
    menu = selection.eligible(goal, inv, _pool(), 101)
    return selection.choose(goal, inv, menu, ledger.freeze(menu.profiles, at))


def _winner(decision: Decision) -> int:
    assert decision.winner
    return decision.winner.actions.handoff or 0


@pytest.mark.parametrize("order", list(permutations((0, 1, 2))))
def test_exact_oracle_not_most_free_or_always_whole(order: tuple[int, ...]) -> None:
    inv = _photo()
    menu = selection.eligible(_goal(), inv, _pool(), 101)
    assert len(menu.candidates) == 3
    pairs = ((1000, 2050), (936, 2080), (966, 2000))
    table = tuple(pairs[i] for i in order)
    ledger = _evidence(menu, table)
    # 两个目标可同时满足首份和吞吐约束。逐列独立穷举并故意翻转提交顺序。
    for col, setting in enumerate(("interactive", "batch")):
        best = min(range(3), key=lambda i: table[i][col])
        for opt in (inv.alternatives, inv.alternatives[::-1]):
            result = _compare(_goal(objective=setting), replace(inv, alternatives=opt),
                              ledger)
            assert result.reason == "measured"
            assert _winner(result) == [0, 1, 4][best]
    assert len({min(range(3), key=lambda i: table[i][c]) for c in (0, 1)}) == 2


def test_same_machine_changes_cache_cost_queue_and_workload() -> None:
    base = _photo(cpu=True)
    goal = _goal()
    ledger = _evidence(selection.eligible(goal, base, _pool(), 101), (
        (1000, 2100), (990, 2070), (920, 2000),
    ))
    assert _winner(_compare(goal, base, ledger)) == 4
    warm = replace(base, load=base.load.model_copy(update={
        "layout_hits": 5, "main_hits": 5,
    }))
    empty = _compare(goal, warm, ledger)
    assert _winner(empty) == 0
    assert empty.reason == "uncalibrated"
    _evidence(selection.eligible(goal, warm, _pool(), 101), (
        (62, 62), (60, 60), (65, 65),
    ), target=ledger, now=102)
    assert _winner(_compare(goal, warm, ledger, at=102)) == 1
    many = _photo(pages=11)
    assert _compare(goal, many, ledger).reason == "uncalibrated"
    a, b = base.alternatives
    burden = replace(base, alternatives=(a, replace(
        b, queued_us=200_000, reload_us=120_000,
    )))
    assert _winner(_compare(goal, burden, ledger, at=102)) != 4
    assert _winner(_compare(goal, base, ledger, at=102)) == 4
    expired = _compare(goal, base, ledger, at=102 + 30 * 86400)
    assert expired.reason == "uncalibrated"
    assert {state for _, state in expired.pending} == {"expired"}


def test_partial_coverage_tie_and_manual_precedence() -> None:
    inv = _photo()
    goal = _goal()
    menu = selection.eligible(goal, inv, _pool(), 101)
    sample = _evidence(menu, ((1000, 2000), (940, 2040)))
    observed = _compare(goal, inv, sample)
    assert observed.reason == "measured_subset"
    assert _winner(observed) == 1
    assert len(observed.pending) == 1
    manual = _compare(_goal(handoff_pages=4), inv, sample)
    assert _winner(manual) == 4
    assert manual.reason == "only_feasible"
    pinned = replace(inv, current=menu.profiles[0].key)
    tie = _evidence(menu, ((1000, 2000), (985, 2030), (990, 2040)))
    assert _winner(_compare(goal, pinned, tie)) == 0
    changed = replace(pinned, current=menu.profiles[2].key)
    assert _winner(_compare(goal, changed, tie)) == 4
    # 提升足够大，不能再沿用原计划。
    assert _winner(_compare(goal, pinned, sample)) == 1
    a, b = inv.alternatives
    busy = replace(inv, alternatives=(replace(a, switches=3), b))
    restricted = _compare(goal, busy, sample)
    assert (1, "transition_budget") in restricted.rejected
    assert _winner(restricted) == 0


def test_aliases_do_not_turn_one_effective_strategy_into_a_comparison() -> None:
    inv = _photo(pages=2)
    alias = replace(inv.safe, window=flow.Window(rotation="batch", gap_pages=4))
    other = replace(inv.safe, plan=replace(inv.safe.plan, name="elsewhere", batch=4))
    inv = replace(inv, alternatives=(alias, other))
    decision = _compare(_goal(), inv, Calibration())
    assert decision.reason == "only_feasible"
    assert len(decision.rejected) == 2
    assert {why for _, why in decision.rejected} == {"same_execution"}


def test_untrusted_speed_foreign_holder_and_insufficient_proof() -> None:
    inv = _photo()
    goal = _goal()
    fast, slow = inv.alternatives
    ledger = _evidence(selection.eligible(goal, inv, _pool(), 101), (
        (1000, 2000), (920, 2000), (970, 2000),
    ))
    first, *rest = fast.plan.groups
    bad = replace(first[0], request=replace(first[0].request, authorized=False))
    unauthorized = replace(fast, plan=replace(fast.plan, groups=((bad,), *rest)))
    choice = _compare(goal, replace(inv, alternatives=(unauthorized, slow)), ledger)
    assert _winner(choice) == 4
    assert choice.rejected == ((1, "not_authorized"),)
    for free in (None, 3200):
        unavailable = replace(inv, hardware=_hardware(free))
        result = _compare(goal, unavailable, ledger)
        assert result.winner is None
    stale = _compare(goal, replace(inv, max_age_ns=0), ledger)
    assert stale.winner is None
    with pytest.raises(ValueError, match="工作量"):
        _compare(goal, replace(inv, sizes=(1,)), ledger)


def _pdf(model: str, *, llm: bool = False) -> Inventory:
    primary = _step(Stage.PRIMARY, replace(_GPU, model=model))
    stages: tuple[tuple[Step, ...], ...] = ((primary,),)
    if llm:
        stages += ((_step(Stage.REFINE, _GPU, owner=Owner.UNIT),),)
    plan = Plan("task", stages)
    serial = Route(plan, flow.Window(leaves=1))
    concurrent = Route(plan, flow.Window(leaves=2))
    load = Load(pages=4, books=2, pixels=0, source_bytes=0, transforms=(),
                resident="cold", mode="pdf")
    return Inventory(
        _hardware(), _MACHINE, load, tuple(s.request for g in stages for s in g),
        serial, (concurrent,), (2, 2),
    )


def test_live_context_and_application_lease_before_comparison() -> None:
    inv = _pdf("recognizer", llm=True)
    goal = _goal()
    assert _compare(goal, inv, Calibration()).winner is None
    for limit, n in ((8192 - 32, 2), (8192 - 31, 0)):
        checked = replace(inv, reservations=((Stage.REFINE, limit),))
        eligible = selection.eligible(goal, checked, _pool(), 101)
        assert len(eligible.candidates) == n
    pool = _pool()
    pool.capacity = Capacity(16, 8192, 1, 0)
    inv = replace(inv, reservations=((Stage.REFINE, 300),))
    menu = selection.eligible(goal, inv, pool, 101)
    assert not menu.candidates
    assert {reason for _, reason in menu.rejected} == {"lease_capacity"}


def _station(
    scheduler: PipelineScheduler, inv: Inventory, table: tuple[tuple[int, int], ...],
) -> None:
    menu = selection.eligible(_goal(), inv, scheduler.leases, 101)
    assert len(menu.candidates) == len(table)
    now = int(time.time())
    _evidence(menu, table, target=scheduler.calibration, now=now)

    async def read(work: dispatch.Work) -> Inventory:
        assert work.sizes == inv.sizes
        return replace(inv, hardware=replace(
            inv.hardware, measured_ns=time.monotonic_ns(),
        ))

    scheduler.inspector = read


@pytest.mark.parametrize("case", [
    "auto", "explicit", "manual", "legacy", "private", "partial", "rotation",
    "fixed_device", "other_mode", "bound", "gap", "fixed_rotation",
])
async def test_only_unbound_automatic_whole_photos_may_offer_a_turn(case: str) -> None:
    """受控成本绑定、隐私任务和手动约束不能被队列优化重排。"""
    from docrestore.pipeline.config import LLMConfig, OCRConfig, PIIConfig

    scheduler = PipelineScheduler()
    pool = scheduler.leases
    pool.capacity = _pool().capacity
    preferences = Preferences(
        handoff_pages=0 if case == "explicit" else None,
        leaves=1 if case == "manual" else None,
        gap_pages=1 if case == "gap" else None,
        rotation="batch" if case == "fixed_rotation" else None,
    )
    goal = Schedule.capture(
        preferences, "gpu:0" if case == "fixed_device" else "auto", None,
        legacy=case == "legacy",
    )
    if case == "bound":
        _station(scheduler, _photo(), ((900, 1900), (960, 1980), (970, 1990)))
    trace = dispatch.Trace()

    async def canvas() -> None:
        with dispatch.session(goal, AsyncMock(), scheduler, trace):
            await dispatch.ready(
                [Path("not-read")], "code" if case == "other_mode" else "photo",
                OCRConfig(), LLMConfig(enable_refine=False),
                PIIConfig(enable=case == "private"), rotation=case == "rotation",
                failed=int(case == "partial"), count=lambda _: 5,
            )
            with dispatch.photo_queue(Stage.LAYOUT, eligible=True):
                async with pool.hold(Use.canvas(Stage.LAYOUT, accelerated=True)):
                    pass

    async with asyncio.timeout(5):
        async with pool.hold(Use(Stage.PRIMARY)):
            task = asyncio.create_task(canvas())
            try:
                await pool.wait_queued()
                assert bool(pool._yield_to) == (case == "auto")
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    assert not pool.queued
    assert not pool._yield_to
    assert trace.reason == ("measured" if case == "bound" else
                            "private" if case == "private" else
                            "partial_input" if case == "partial" else "no_binding")


@pytest.mark.parametrize(("goal", "peak"), [
    ("interactive", 1), ("batch", 2), ("auto", 2),
])
async def test_selected_concurrency_is_observed_in_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, goal: str, peak: int,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider="off")
    config = books.pipe.config
    scheduler = books.scheduler
    scheduler.leases.capacity = _pool().capacity
    _station(scheduler, _pdf(config.ocr.model), ((930, 2050), (1000, 1975)))
    manager = TaskManager(books.pipe, scheduler, storage=_make_storage(tmp_path))
    request = Preferences.model_validate({"objective": goal})
    task = manager.create_task(str(books.source), schedule=request)
    await manager.run_task(task.task_id)
    assert task.status == TaskStatus.COMPLETED, task.error
    assert task.trace.reason == "measured"
    assert len(task.results) == 2
    assert books.log.peak == peak
    assert task.schedule.source == ("units" if goal == "auto" else "server")
    assert task.schedule.units == 2
    assert task.trace.tickets["primary"] == 4
    assert not scheduler.leases.active
    assert flow.current() == flow.Window()


@pytest.mark.parametrize("prefer_cpu", [True, False])
async def test_selected_device_reaches_worker_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefer_cpu: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "paddle", SimpleNamespace(device=SimpleNamespace(
        is_compiled_with_cuda=lambda: True,
        cuda=SimpleNamespace(device_count=lambda: 1),
    )))
    caplog.set_level("INFO", logger=dispatch.__name__)
    book = _Calls(tmp_path, monkeypatch)
    scheduler = PipelineScheduler()
    scheduler.leases.capacity = _pool().capacity
    engine = EngineManager(book.config.ocr, scheduler.gpu_lock)
    monkeypatch.setattr(engine, "_engine", book.engine)
    monkeypatch.setattr(engine, "ensure", AsyncMock(return_value=book.engine))
    monkeypatch.setattr(
        canvas_ocr, "canvas_device", lambda *a: ("gpu:0", "explicit_gpu"),
    )
    book.pipeline.set_engine_manager(engine)
    table = ((1045, 1045), (1000, 1000))
    _station(scheduler, _photo(cpu=True, pages=2), table if prefer_cpu else table[::-1])
    manager = TaskManager(book.pipeline, scheduler, storage=_make_storage(tmp_path))
    task = manager.create_task(str(book.source))
    await manager.run_task(task.task_id)
    assert task.status == TaskStatus.COMPLETED, task.error
    assert task.trace.reason == "measured"
    assert task.schedule.objective == "interactive"
    assert task.schedule.source == "units"
    assert book.pp == book.guard == book.vl == [71, 86]
    assert book.loads == (["cpu"] * 4 if prefer_cpu else ["gpu:0"] * 2)
    assert task.trace.tickets["audit"] == 1
    assert not scheduler.leases.active
    assert book.config.canvas_ocr.device == "auto"
    assert book.config.canvas_ocr.handoff_pages is None
    for record in caplog.records:
        if record.name == dispatch.__name__:
            message = record.getMessage()
            assert "private-directory" not in message
            assert "0000:01:" not in message
            assert str(tmp_path) not in message
            assert task.task_id not in message
            logged = json.loads(message.split(" ", 1)[1])
            assert logged["correlation"]
            choices = logged["estimate"]["plans"]
            assert {p["index"] for p in choices} == {0, 1}
            assert {p["layout"] for p in choices} == {"gpu", "cpu"}
            selected = logged["estimate"]["winner"]
            favoured = next(p for p in choices if p["key"] == selected)
            assert favoured["handoff"] == (1 if prefer_cpu else None)
            break
    else:
        pytest.fail("缺少脱敏执行回执")


@pytest.mark.parametrize("change", ["once", "ongoing", "queued", "alias", "model"])
async def test_recheck_bounded_before_commit_and_after_wait(  # noqa: C901
    change: str,
) -> None:
    scheduler = PipelineScheduler()
    pool = scheduler.leases
    pool.capacity = _pool().capacity
    inv = _pdf("recognizer")
    calls = 0

    async def read(_: dispatch.Work) -> Inventory:
        nonlocal calls
        calls += 1
        fresh = replace(inv.hardware, measured_ns=time.monotonic_ns())
        if change == "model":
            return replace(inv, required=(replace(
                inv.required[0], target=_GPU,
            ),), hardware=fresh)
        if (change == "queued" and calls >= 3) or change == "ongoing":
            fresh = replace(fresh, ram_mib=1)
        if change == "once" and calls == 2:
            fresh = replace(fresh, epoch=2)
        if change == "alias":
            return replace(inv, safe=replace(inv.safe, plan=replace(
                inv.safe.plan, name=f"alias-{calls}",
            )), hardware=fresh)
        return replace(inv, hardware=fresh)

    scheduler.inspector = read
    trace = dispatch.Trace()
    entered = False
    released = asyncio.Event()
    blocked = asyncio.Event()

    async def other() -> None:
        async with pool.hold(Use(Stage.PRIMARY)):
            blocked.set()
            await pool.wait_queued()
        released.set()

    async def execute() -> None:
        nonlocal entered
        from docrestore.pipeline.config import LLMConfig, OCRConfig, PIIConfig

        async def remember(_: Schedule) -> None:
            pytest.fail("既有目标不应再次写入")

        with dispatch.session(_goal(), remember, scheduler, trace):
            await dispatch.ready(
                [Path("not-read")] * 2, "pdf", OCRConfig(model="recognizer"),
                LLMConfig(enable_refine=False), PIIConfig(), rotation=False,
                failed=0, count=lambda path: 2,
            )
            async with pool.hold(Use(Stage.PRIMARY)):
                entered = True

    if change == "queued":
        task = asyncio.create_task(other())
        try:
            await asyncio.wait_for(blocked.wait(), 1)
            with pytest.raises(RuntimeError, match="已变化"):
                await asyncio.wait_for(execute(), 2)
            assert released.is_set()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    elif change in ("once", "alias"):
        await execute()
        assert trace.attempts == (2 if change == "once" else 1)
    else:
        with pytest.raises((ValueError, RuntimeError)):
            await execute()
        assert calls <= 2
    assert entered == (change in ("once", "alias"))
    assert not pool.active
    assert not pool.queued
    assert flow.current() == flow.Window()


def test_single_feasible_measured_wait_limit_is_still_mandatory() -> None:
    goal = _goal()
    inv = replace(_photo(), alternatives=(), max_wait_us=30)
    menu = selection.eligible(goal, inv, _pool(), 101)
    item, = menu.profiles
    cost = Cost(
        first_us=50, total_us=75, cpu_peak_mib=1, gpu_peak_mib=1,
        pages=5, books=1, phases={"wait": 31}, calls={}, overlap_us=0,
        unknown_us=0, wait_only_us=31,
    )
    ledger = Calibration()
    for n in range(3):
        ledger.record(item, event=f"{n:032x}", origin="passive", at=101,
                      cost=cost, outcome="ok")
    decision = _compare(goal, inv, ledger)
    assert decision.winner is None
    assert decision.reason == "wait_budget"


def test_rearranging_groups_without_changing_actuators_is_not_a_new_route() -> None:
    inv = _photo()
    groups = inv.safe.plan.groups
    relabel = replace(inv.safe, plan=replace(inv.safe.plan, groups=groups[::-1]))
    inv = replace(inv, alternatives=(relabel,))
    decision = _compare(_goal(), inv, Calibration())
    assert decision.reason == "only_feasible"
    assert len(decision.pending) == 1


def test_no_implicit_approval_from_alternative_position() -> None:
    inv = _photo()
    # 服务端保守项失去资源，候选从未测量。不能随列表顺序启用其他设备或轮换。
    blocked = replace(inv.safe, queued_us=inv.max_wait_us + 1)
    for order in (inv.alternatives, inv.alternatives[::-1]):
        checked = replace(inv, safe=blocked, alternatives=order)
        assert _compare(_goal(), checked, Calibration()).winner is None


def test_failed_trial_and_switch_cost_cannot_mask_measured_queue_limit() -> None:
    inv = _photo()
    goal = _goal()
    menu = selection.eligible(goal, inv, _pool(), 101)
    ledger = _evidence(menu, ((1000, 2000), (920, 2000), (950, 2000)))
    ledger.record(menu.profiles[1], at=102, event="f" * 32, outcome="failed",
                  origin="passive", cost=None)
    assert _winner(_compare(goal, inv, ledger, at=102)) == 4
    a, b = inv.alternatives
    inv = replace(inv, alternatives=(a, replace(b, reload_us=200_000)))
    assert _winner(_compare(goal, inv, ledger, at=102)) == 0


@pytest.mark.parametrize("change", ["threads", "concurrent", "mask"])
def test_layout_cannot_claim_uncontrollable_working_settings(change: str) -> None:
    inv = _photo()
    settings = replace(_GPU, threads=8) if change == "threads" else _GPU
    step = _step(Stage.LAYOUT, settings)
    if change == "concurrent":
        assert step.peak
        step = replace(step, request=replace(step.request, concurrent=2),
                       peak=replace(step.peak, concurrent=2))
    if change == "mask":
        assert step.binding
        step = replace(step, binding=replace(
            step.binding, mask=(1, 0), logical=(1,),
        ))
    step = replace(step, request=replace(
        step.request, pixels=inv.required[1].pixels,
    ))
    first, second = inv.alternatives
    original = first.plan.groups
    plan = replace(first.plan, groups=(original[0], (step,), *original[2:]))
    inv = replace(inv, alternatives=(replace(first, plan=plan), second))
    menu = selection.eligible(_goal(), inv, _pool(), 101)
    assert (1, "no_actuator") in menu.rejected
    assert len(menu.candidates) == 2


@pytest.mark.parametrize("case", ["budget", "other_device", "admitted"])
async def test_bound_execution_reserves_host_and_rechecks_ticket(case: str) -> None:
    from docrestore.pipeline.config import LLMConfig, OCRConfig, PIIConfig

    scheduler = PipelineScheduler()
    pool = scheduler.leases
    pool.capacity = _pool().capacity
    inv = _pdf("recognizer")
    calls = 0

    async def read(_: dispatch.Work) -> Inventory:
        nonlocal calls
        calls += 1
        after = case == "budget" and calls >= 3
        return replace(inv, hardware=replace(
            inv.hardware, measured_ns=time.monotonic_ns(),
        ), max_wait_us=100 if after else 500)

    async def remember(_: Schedule) -> None:
        pytest.fail("既有目标不能重新登记")

    scheduler.inspector = read
    trace = dispatch.Trace()
    key = selection.eligible(_goal(), inv, pool, 101).profiles[0]
    cost = Cost(
        first_us=500, total_us=950, cpu_peak_mib=1, gpu_peak_mib=2,
        pages=4, books=2, phases={"wait": 120}, calls={}, overlap_us=0,
        unknown_us=0, wait_only_us=120,
    )
    for n in range(3):
        scheduler.calibration.record(
            key, event=f"{n:032x}", origin="passive", at=int(time.time()),
            cost=cost, outcome="ok",
        )

    async def execute() -> None:
        with dispatch.session(_goal(), remember, scheduler, trace):
            await dispatch.ready(
                [Path("unused")] * 2, "pdf", OCRConfig(model="recognizer"),
                LLMConfig(enable_refine=False), PIIConfig(), rotation=False,
                failed=0, count=lambda path: 2,
            )
            request = Use(Stage.PRIMARY, (1,)) if case == "other_device" else (
                Use(Stage.PRIMARY)
            )
            async with pool.hold(request) as ticket:
                assert case == "admitted"
                assert ticket.use.threads == 4
                assert ticket.use.ram_mib == 2048
                assert ticket.use.cards is None
                assert len(pool.active) == 1

    if case == "admitted":
        await execute()
    else:
        with pytest.raises(RuntimeError):
            await execute()
        assert not trace.tickets
    assert not pool.active
    assert not pool.queued


def test_endpoint_confirmed_on_local_card_keeps_physical_exclusion() -> None:
    inv = _pdf("recognizer")
    service = _step(Stage.REFINE, _GPU, owner=Owner.EXTERNAL)
    joint = replace(inv.safe.plan, groups=(*inv.safe.plan.groups, (service,)))
    inv = replace(inv, safe=replace(inv.safe, plan=joint), alternatives=(),
                  required=(*inv.required, service.request),
                  reservations=((Stage.REFINE, 200),))
    sole, = selection.eligible(_goal(), inv, _pool(), 101).candidates
    actual = sole.reserve(Use(Stage.REFINE, (), calls=1))
    assert actual.overlaps(Use(Stage.PRIMARY, (0,)))
    assert not actual.overlaps(Use(Stage.PRIMARY, (1,)))
    assert actual.binding == service.binding
    assert actual.threads == 4
    assert actual.calls == 1


def test_same_card_and_worker_but_larger_reservation_is_not_the_same_ticket() -> None:
    inv = _pdf("recognizer")
    goal = _goal()
    chosen = selection.eligible(goal, inv, _pool(), 101).candidates[0]
    original = inv.safe.plan.groups[0][0]
    assert original.peak is not None
    updated = replace(original, peak=replace(original.peak, ram_mib=4096))
    changed = replace(inv.safe.plan, groups=((updated,),))
    new = replace(inv, safe=replace(inv.safe, plan=changed))
    current = selection.eligible(goal, new, _pool(), 101).candidates[0]
    assert chosen.key == current.key
    assert not dispatch._same_binding(chosen, current)
