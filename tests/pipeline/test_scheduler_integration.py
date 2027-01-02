# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""经实际任务入口和读取端检验照片交接、混合精修、恢复和任务隔离。"""

from __future__ import annotations

import asyncio
import io
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import cv2
import numpy as np
import pytest

from docrestore.llm.local import LocalLLMRefiner
from docrestore.pipeline.leases import Capacity, Ticket, Use
from docrestore.pipeline.objectives import Preferences
from docrestore.pipeline.render import pptx_slides
from docrestore.pipeline.resources import Stage
from docrestore.pipeline.task_manager import Task, TaskStatus
from tests.pipeline.test_canvas_reuse import _photo
from tests.scheduling.controlled import Controlled
from tests.scheduling.observed import Observed, Review
from tests.scheduling.protocol import Delivery, Work, matrix
from tests.scheduling.reader import Read, Reader, reading
from tests.support.pdf_fixtures import make_pdf
from tests.support.pptx_fixtures import make_pptx


@asynccontextmanager
async def _service(
    folder: Path, patch: pytest.MonkeyPatch, *, handoff: int = 0,
) -> AsyncIterator[tuple[Controlled, Reader]]:
    run = Controlled(folder, patch, handoff=handoff)
    try:
        async with reading(run.service, run.pipe, run.scheduler) as reader:
            try:
                yield run, reader
            finally:
                run.release.set()
    finally:
        await run.close()


def _values(body: str) -> list[int]:
    return [int(x) for x in re.findall(r"reading (\d+) mL\.", body)]


async def _download(reader: Reader, task: Task) -> dict[str, bytes]:
    archive = await reader.api.get(f"/tasks/{task.task_id}/download?complete=true")
    archive.raise_for_status()
    with ZipFile(io.BytesIO(archive.content)) as doc:
        assert len(doc.namelist()) == len(set(doc.namelist()))
        return {name: doc.read(name) for name in doc.namelist()}


async def _inspect(
    run: Controlled, reader: Reader, work: Work, done: Read,
) -> Delivery:
    item, = done.result
    levels = run.inputs[work.name]
    assert done.task.task_id == item.task_id
    assert done.task.trace.tickets["audit"] == 1
    # 行内强调改变原始字面串，独立核验必须保留两条逐页待核记录。
    if work.refine:
        warning, = item.warnings
        assert warning.code == "ppvl_review_required"
        assert warning.params == {"count": work.pages * 2, "groups": work.pages * 2}
    else:
        assert not item.warnings
    assert item.page_names == [f"p{i:02d}.png" for i in range(1, work.pages + 1)]
    assert _values(item.markdown) == levels
    doc = await _download(reader, done.task)
    folder = Path(done.task.output_dir)
    assert doc["document.md"] == (folder / "document.md").read_bytes()
    assert _values(doc["document.md"].decode()) == levels
    assert not {name for name in doc if name.startswith((".llm", ".ppvl", "debug"))}
    # 区分最终格式修正与静默保留未精修的来源。两端的原始页标按各自合同保留。
    for body in (item.markdown, doc["document.md"].decode()):
        assert body.count("**Measured**") == (work.pages if work.refine else 0)
    assert "<!-- page:" not in doc["document.md"].decode()
    assert not run.errors
    assert not run.scheduler.leases.active
    assert not run.scheduler.leases.queued
    assert run.steps.count((work.name, "audit")) == 1
    observed = Observed(folder, done)
    # 真实设备绑定单独核实，受控执行永远不提供实卡放行证据。
    review = Review(quality=True, authorized=True, released=True,
                    binding=False, refinement=True)
    delivered = observed.delivery(work, done.accepted, review)
    assert run.hits[work.name]["segment"] == delivered.segment_hits
    assert run.hits[work.name]["final"] == delivered.final_hits
    for calls in (run.photo.pp, run.photo.guard, run.photo.vl):
        assert [x for x in calls if x in levels] == [levels[i - 1] for i in work.cold]
    return delivered


async def _finish(reader: Reader, start: tuple[Task, float]) -> Read:
    task, at = start
    try:
        return await reader.read(task, at, 1)
    except ValueError:
        pytest.fail(f"未交付当轮结果 {task.status.value} {task.error}")


def _mixed_sources(run: Controlled) -> None:
    for i, job in enumerate(matrix()["M1"].tasks, 1):
        run.source(job.name, list(range(i * 40, i * 40 + job.pages)))


async def _prefill_d(run: Controlled, reader: Reader) -> None:
    done = await _finish(reader, await run.submit(reader, "D"))
    await _inspect(run, reader, Work("D", 2, 0, (1, 2), refine=True), done)
    assert [x[:2] for x in run.requests] == [("D", "segment"), ("D", "final")]
    run.reset()


def _check_requests(run: Controlled, work: Work) -> None:
    calls = [(k, body) for n, k, body in run.requests if n == work.name]
    expected: list[str] = []
    if work.refine and work.cold:
        expected = ["segment", "final"]
        if run.retry and work.name == "C":
            expected.insert(0, "segment")
            assert calls[0] == calls[1]
        if run.gaps and work.name == "A":
            expected[1:1] = ["gap"] * 3
            assert [body for k, body in calls if k == "gap"] == [
                f"Supplement {level} mg." for level in run.inputs["A"][:3]
            ]
    assert [k for k, _ in calls] == expected
    for kind, body in calls:
        if kind != "gap":
            assert _values(body) == run.inputs[work.name]


async def _group(
    run: Controlled, reader: Reader, name: str,
) -> dict[str, Read]:
    jobs = matrix()[name].tasks
    run.reset()
    origin = time.monotonic()

    async def execute(job: Work) -> tuple[str, Read]:
        if job.offset_ms:
            due = origin + job.offset_ms / 1000
            await asyncio.sleep(max(0, due - time.monotonic()))
        return job.name, await _finish(reader, await run.submit(reader, job.name))

    order = sorted(jobs, key=lambda work: work.offset_ms)
    receivers = await asyncio.wait_for(
        asyncio.gather(*(execute(job) for job in order)), 60,
    )
    assert [k for k, phase in run.events if phase == "post"] == [j.name for j in order]
    done = dict(receivers)
    assert len({v.task.task_id for v in done.values()}) == len(jobs)
    for job in jobs:
        await _inspect(run, reader, job, done[job.name])
        _check_requests(run, job)
    return done


async def test_shared_api_cold_warm_reordered_and_one_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _service(tmp_path, monkeypatch) as (run, reader):
        _mixed_sources(run)
        await _prefill_d(run, reader)
        first = await _group(run, reader, "M1")
        assert ("A", "start") in run.events
        assert sorted(run.photo.vl) == sum((run.inputs[k] for k in "ABC"), [])
        for name in ("M2", "M3", "M4"):
            next_round = await _group(run, reader, name)
            assert not run.photo.pp
            assert not run.photo.guard
            assert not run.photo.vl
            assert not run.requests
            assert not any(op == "start" for _, op in run.events)
            for key in first:
                old_body = first[key].result[0].markdown
                assert next_round[key].result[0].markdown == old_body

        run.inputs["A"][10] = 201
        _photo(run.root / "A" / "p11.png", 201)
        changed = await _group(run, reader, "M5")
        assert run.photo.pp == run.photo.guard == run.photo.vl == [201]
        assert changed["A"].result[0].markdown != first["A"].result[0].markdown
        for key in "BCD":
            assert changed[key].result[0].markdown == first[key].result[0].markdown
        old = await reader.api.get(f"/tasks/{first['A'].task.task_id}/result")
        assert old.status_code in (404, 409)


async def _no_delivery(reader: Reader, task: Task) -> None:
    for suffix in ("result", "results", "download?complete=true"):
        response = await reader.api.get(f"/tasks/{task.task_id}/{suffix}")
        assert response.status_code in (404, 409)


@pytest.mark.parametrize("reverse", [False, True])
async def test_unverified_slot_does_not_borrow_peer_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reverse: bool,
) -> None:
    """同一调度器中，本地端点无计数能力时仅保留自己的来源，另一任务仍按预算精修。"""
    async with _service(tmp_path, monkeypatch) as (run, reader):
        monkeypatch.setattr(LocalLLMRefiner, "_counter", lambda _: None)
        run.source("C", [38, 39])
        run.source("D", [41, 42])
        order = "DC" if reverse else "CD"
        starts = {key: await run.submit(reader, key) for key in order}
        yes, no = await asyncio.wait_for(asyncio.gather(
            _finish(reader, starts["C"]), _finish(reader, starts["D"]),
        ), 20)
        visible = Work("C", 2, 0, (1, 2), refine=True)
        await _inspect(run, reader, visible, yes)
        _check_requests(run, visible)
        item, = no.result
        assert "llm_context_unknown" in {w.code for w in item.warnings}
        assert _values(item.markdown) == run.inputs["D"]
        archived = (await _download(reader, no.task))["document.md"].decode()
        assert _values(archived) == run.inputs["D"]
        assert "**Measured**" not in archived
        assert {key for key, _, _ in run.requests} == {"C"}
        assert not run.errors


async def test_shared_api_cancel_prewarm_retry_and_adjacent_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _service(tmp_path, monkeypatch, handoff=4) as (run, reader):
        _mixed_sources(run)
        run.gaps = True
        run.retry = True
        await _prefill_d(run, reader)
        run.block = ("A", "infer")
        starts = {"A": await run.submit(reader, "A")}
        await asyncio.wait_for(run.waiting.wait(), 10)
        assert run.manager.gpu_lock.locked()
        task, _ = await run.submit(reader, "B")
        await asyncio.wait_for(run.scheduler.leases.wait_queued(), 5)
        before = run.manager.engine
        cancelled = await asyncio.wait_for(
            reader.api.post(f"/tasks/{task.task_id}/cancel"), 5,
        )
        assert cancelled.status_code == 200
        assert task.status == TaskStatus.FAILED
        assert task.error == "用户取消"
        assert task.trace.terminal == "cancelled"
        await _no_delivery(reader, task)
        assert not run.scheduler.leases.queued
        # 异配预热一定需要排队，不能因本轮进程已匹配就绕过交接测试。
        warmup = asyncio.create_task(run.swap.warmup(
            run.pipe.config.ocr.model_copy(update={"paddle_pipeline": "basic"}),
        ))
        try:
            await asyncio.wait_for(run.scheduler.leases.wait_queued(), 5)
            assert not warmup.done()
            assert run.manager.engine is before
            for name in "CD":
                starts[name] = await run.submit(reader, name)
        finally:
            run.release.set()
            await asyncio.wait_for(warmup, 10)
        jobs = [job for job in matrix()["M6"].tasks if not job.cancelled]
        receipts = await asyncio.wait_for(
            asyncio.gather(*(_finish(reader, starts[j.name]) for j in jobs)), 60,
        )
        for work, done in zip(jobs, receipts, strict=True):
            await _inspect(run, reader, work, done)
            _check_requests(run, work)
        assert run.recovered == 1
        assert run.reocr == run.inputs["A"][:4]
        assert re.findall(r"Supplement (\d+) mg\.", receipts[0].result[0].markdown) == [
            str(i) for i in run.inputs["A"][:3]
        ]
        for calls in (run.photo.pp, run.photo.guard, run.photo.vl):
            assert sorted(calls) == run.inputs["A"] + run.inputs["C"]
        assert not any(
            n == "B" and op in {"infer", "vl", "audit"} for n, op in run.events
        )
        await _no_delivery(reader, task)


def _photos(run: Controlled, name: str, size: int, *, large: bool = False) -> None:
    start = {"book": 61, "short": 112, "A": 134}[name]
    run.source(name, list(range(start, start + size)))
    if large:
        for i, level in enumerate(run.inputs[name], 1):
            page = np.full((160, 200, 3), level, dtype=np.uint8)
            assert cv2.imwrite(str(run.root / name / f"p{i:02d}.png"), page)
    run.crops[name] = {"p02.png": {"x0": 9, "y0": 5, "x1": 90, "y1": 70}}


async def _geometry(reader: Reader, done: Read, levels: list[int]) -> None:
    prefix = f"/tasks/{done.task.task_id}"
    layout = await reader.api.get(prefix + "/layout")
    layout.raise_for_status()
    pages = layout.json()["pages"]
    for i, (page, level) in enumerate(zip(pages, levels, strict=True), 1):
        assert page["filename"] == f"p{i:02d}.png"
        assert page["blocks"][0]["bbox"] == [1, 1, 20, 16]
        assert _values(page["blocks"][0]["text"]) == [level]
    assert pages[1]["image_size"] == [81, 65]
    response = await reader.api.get(
        prefix + "/processed-image", params={"name": "p02.png"},
    )
    response.raise_for_status()
    raw = np.frombuffer(response.content, dtype=np.uint8)
    pixels = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    assert pixels is not None
    assert pixels.shape == (65, 81, 3)
    assert np.all(pixels == levels[1])


@pytest.mark.parametrize("handoff", [None, 0])
async def test_short_book_can_finish_while_the_next_large_canvas_is_still_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff: int | None,
) -> None:
    """两册长画布一跑一等，短册已完成前置。显式整册仍按原队列执行。"""
    async with _service(tmp_path, monkeypatch) as (run, reader):
        run.pipe.config.scheduling = Preferences(
            objective="batch", handoff_pages=handoff,
        )
        run.pipe.config.ocr.ocr_batch_size = 2
        run.source("short", [40, 41])
        run.source("long", list(range(65, 87)))
        run.source("next", list(range(101, 115)))
        block, ready = asyncio.Event(), asyncio.Event()
        run.block = "long", "infer"
        original = run.pipe._run_ocr_pages

        async def pause(*args: Any, **kwargs: Any) -> Any:
            if run.job.get() == "short":
                ready.set()
                await block.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(run.pipe, "_run_ocr_pages", pause)
        pool = run.scheduler.leases
        pool.capacity = Capacity(4, 8192, 2, 1)
        pending = asyncio.Event()
        can_enter = pool._ready

        def check(ticket: Ticket) -> bool:
            allowed = can_enter(ticket)
            if (not allowed and ticket.use.stage == Stage.PRIMARY
                    and run.job.get() == "short"):
                pending.set()
            return allowed

        monkeypatch.setattr(pool, "_ready", check)
        async with asyncio.timeout(30):
            try:
                short = await run.submit(reader, "short")
                await ready.wait()
                first = await run.submit(reader, "long")
                await run.waiting.wait()
                last = await run.submit(reader, "next")
                await pool.wait_queued()
                block.set()
                # 两张票都已登记，原始调度在这里阻塞的是 CPU 缓存核对。
                await pending.wait()
                assert pool.queued == 2
            finally:
                block.set()
                run.release.set()
            deliveries = await asyncio.gather(*(
                _finish(reader, job) for job in (short, first, last)
            ))
        for name, done in zip(("short", "long", "next"), deliveries, strict=True):
            n = len(run.inputs[name])
            await _inspect(run, reader, Work(name, n, 0, tuple(range(1, n + 1))), done)
            assert done.task.trace.reason == "no_binding"
        assert not run.requests
        assert run.events.index(("long", "infer")) < run.events.index(("short", "vl"))
        ahead = run.events.index(("short", "vl")) < run.events.index(("next", "infer"))
        assert ahead == (handoff is None)


async def _contended_inputs(
    run: Controlled, reader: Reader, state: str, order: tuple[str, str],
) -> None:
    run.source("short", [40, 41])
    run.source("long", list(range(60, 66)))
    run.source("next", list(range(90, 94)))
    if state == "cold":
        # 正式冷态从主引擎就绪算起。服务尚未启动时须先按原顺序通过预热许可。
        await run.manager.ensure()
    elif state != "boot":
        for key in ("short", *order):
            await _finish(reader, await run.submit(reader, key))
        run.reset()
    if state == "edit":
        run.inputs["short"][0] = 200
        _photo(run.root / "short" / "p01.png", 200)


@pytest.mark.parametrize(("state", "handoff", "order"), [
    ("edit", None, ("long", "next")),
    ("warm", None, ("next", "long")),
    ("cold", None, ("long", "next")),
    ("boot", None, ("next", "long")),
    ("edit", 0, ("next", "long")),
])
async def test_contended_short_photo_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
    handoff: int | None, order: tuple[str, str],
) -> None:
    """短册先完成画布时，第二册不能在缓存核对前拿走唯一一次让行。"""
    async with _service(tmp_path, monkeypatch) as (run, reader):
        run.pipe.config.scheduling = Preferences(handoff_pages=handoff)
        run.pipe.config.ocr.ocr_batch_size = 2
        await _contended_inputs(run, reader, state, order)

        pool = run.scheduler.leases
        enter = pool._enter
        ready = {k: asyncio.Event() for k in order}
        submit = {k: asyncio.Event() for k in order}
        queued = {k: asyncio.Event() for k in order}

        async def observe(ticket: Ticket, wait_s: float | None) -> None:
            use, name = ticket.use, run.job.get()
            if use.stage == Stage.LAYOUT and use.cards is None and name in queued:
                ready[name].set()
                await submit[name].wait()
                queued[name].set()
            await enter(ticket, wait_s)
            if use.stage == Stage.PRIMARY and use.cards is None:
                run.mark("granted")
            if use.stage == Stage.PREHEAT:
                run.mark("preheated")

        monkeypatch.setattr(pool, "_enter", observe)
        run.block = "short", "infer"
        async with asyncio.timeout(30):
            jobs = {"short": await run.submit(reader, "short")}
            try:
                await run.waiting.wait()
                # 先让两册分别完成快照。若第一张长册票已入队，第二册可能还在等读写额度。
                for key in order:
                    jobs[key] = await run.submit(reader, key)
                    await ready[key].wait()
                for key in order:
                    submit[key].set()
                    await queued[key].wait()
                assert pool.queued == 2
            finally:
                for gate in submit.values():
                    gate.set()
                run.release.set()
            results = await asyncio.gather(*(
                _finish(reader, job) for job in jobs.values()
            ))
        for key, done in zip(jobs, results, strict=True):
            n = len(run.inputs[key])
            cold = tuple(range(1, n + 1)) if state in ("cold", "boot") else (
                (1,) if key == "short" and state == "edit" else ()
            )
            await _inspect(run, reader, Work(key, n, 0, cold), done)
            assert done.task.trace.reason == "no_binding"
        assert not run.requests
        first = run.events.index((order[0], "infer"))
        assert first < run.events.index((order[1], "infer"))
        advanced = run.events.index(("short", "granted")) < first
        assert advanced == (handoff is None and state != "boot")
        if state == "boot":
            assert first < run.events.index(("short", "preheated"))


async def _photo_round(
    run: Controlled, reader: Reader, handoff: int, cold: tuple[int, ...],
) -> tuple[Delivery, Read]:
    levels = run.inputs["book"]
    run.reset()
    done = await _finish(reader, await run.submit(reader, "book"))
    work = Work("book", len(levels), 0, cold)
    report = await _inspect(run, reader, work, done)
    await _geometry(reader, done, levels)
    width = handoff or len(levels)
    batches = [min(width, len(levels) - i) for i in range(0, len(levels), width)]
    assert report.batches == batches
    if len(batches) > 1 and cold == tuple(range(1, len(levels) + 1)):
        assert report.first_call is not None
        assert report.last_prepared is not None
        assert report.first_call < report.last_prepared
    if not cold:
        assert not run.photo.loads
        assert report.first_call is None
    return report, done


@pytest.mark.parametrize("handoff", [0, 1, 4])
async def test_small_q0_to_q6(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff: int,
) -> None:
    """Q0–Q6 只缩小输入，逐层用实调、报告和处理图反查，不能计入实机成绩。"""
    async with _service(tmp_path, monkeypatch, handoff=handoff) as (run, reader):
        for size, large in ((2, False), (5, False), (6, False), (6, True)):
            _photos(run, "book", size, large=large)
            keys = tuple(range(1, size + 1))
            # 同一来源位置从五页扩到六页，会让前五页具备复用资格。
            # 独立冷格采用全新输出，预填、改页才复用本格。
            key = f"book-{size}-{'large' if large else 'small'}"
            run.folders["book"] = key
            _, cold = await _photo_round(run, reader, handoff, keys)
            if size == 2 or large:
                _, warm = await _photo_round(run, reader, handoff, ())
                assert warm.result[0].markdown == cold.result[0].markdown
            if large:
                run.inputs["book"][3] = 198
                edited = np.full((160, 200, 3), 198, dtype=np.uint8)
                assert cv2.imwrite(str(run.root / "book" / "p04.png"), edited)
                _, changed = await _photo_round(run, reader, handoff, (4,))
                assert changed.result[0].markdown != cold.result[0].markdown
                assert not run.requests


@pytest.mark.parametrize(("free", "expected"), [
    (4095, "cpu"), (4096, "gpu"), (4097, "gpu"),
])
async def test_small_q7_admission_at_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: int, expected: str,
) -> None:
    async with _service(tmp_path, monkeypatch) as (run, reader):
        _photos(run, "book", 2)
        async with run.scheduler.leases.hold(Use(Stage.PRIMARY)):
            start = await run.submit(reader, "book")
            await asyncio.wait_for(run.scheduler.leases.wait_queued(), 5)
            run.card.memory_free_mb = free
        done = await _finish(reader, start)
        report = await _inspect(run, reader, Work("book", 2, 0, (1, 2)), done)
        assert report.selected == report.actual == expected
        device = "cpu" if expected == "cpu" else "gpu:0"
        assert run.photo.loads == [device, device]
        reason = "memory_low" if expected == "cpu" else "auto_gpu"
        assert run.selected == [("book", device, reason)]
        assert report.primary == "gpu"


@pytest.mark.parametrize("reverse", [False, True])
async def test_small_q8_different_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reverse: bool,
) -> None:
    async with _service(tmp_path, monkeypatch, handoff=4) as (run, reader):
        for key, size in (("book", 6), ("short", 2), ("A", 2)):
            _photos(run, key, size)
        run.block = ("A", "segment") if reverse else ("book", "vl")
        sequence = ["book", "short", "A"]
        if reverse:
            sequence.reverse()
        starts: list[tuple[Task, float]] = []
        try:
            for i, key in enumerate(sequence):
                if i and reverse:
                    # 在慢 CI 上也要让同卡精修持有许可，再验证后到者等待。
                    await asyncio.wait_for(run.waiting.wait(), 10)
                    await asyncio.sleep(max(0, starts[0][1] + i - time.monotonic()))
                starts.append(await run.submit(reader, key))
            await asyncio.wait_for(run.waiting.wait(), 10)
            await _no_delivery(reader, starts[0][0])
            if reverse:
                await asyncio.wait_for(run.scheduler.leases.wait_queued(), 5)
                assert run.loaded
                assert run.manager.engine is None
                assert run.photo.vl == run.inputs["A"]
                assert ("short", "vl") not in run.events
            else:
                assert run.active
                assert not run.loaded
        finally:
            run.release.set()
        done = await asyncio.wait_for(
            asyncio.gather(*(_finish(reader, start) for start in starts)), 30,
        )
        for key, receipt in zip(sequence, done, strict=True):
            size = len(run.inputs[key])
            work = Work(key, size, 0, tuple(range(1, size + 1)), refine=key == "A")
            await _inspect(run, reader, work, receipt)
            await _geometry(reader, receipt, run.inputs[key])
            _check_requests(run, work)
        # 有其他册已在等待时，段与终稿之间按票号让卡。
        starts_at = [i for i, event in enumerate(run.events) if event == ("A", "start")]
        assert len(starts_at) in (1, 2)
        if len(starts_at) == 2:
            between = run.events[starts_at[0]:starts_at[1]]
            assert ("A", "segment") in between
            stopped = next(i for i, (_, k) in enumerate(between) if k == "stop")
            assert between.index(("A", "segment")) < stopped
            assert any(n != "A" and k in {"infer", "vl"}
                       for n, k in between[stopped + 1:])
            assert ("A", "final") in run.events[starts_at[1]:]
        if reverse:
            assert len(starts_at) == 2


async def _partial(reader: Reader, key: str) -> None:
    prefix = f"/tasks/{key}"
    assert (await reader.api.get(prefix + "/result")).status_code in (404, 409)
    group = await reader.api.get(prefix + "/results")
    assert group.status_code == 200
    failed, readable = group.json()["results"]
    assert failed["doc_dir"] == "first"
    assert failed["error"]
    assert not failed["markdown"]
    assert not failed["page_names"]
    assert readable["doc_dir"] == "second"
    assert _values(readable["markdown"]) == [90, 91]
    assert readable["page_names"] == ["p01.png", "p02.png"]
    partial = await reader.api.get(prefix + "/download")
    assert partial.status_code == 200
    with ZipFile(io.BytesIO(partial.content)) as archive:
        assert _values(archive.read("second/document.md").decode()) == [90, 91]
        assert not [k for k in archive.namelist() if k.startswith("first/")]
    assert (await reader.api.get(prefix + "/download?complete=true")).status_code == 409


@pytest.mark.parametrize("reverse", [False, True])
async def test_native_slides_bypass_busy_pdf_then_switch_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reverse: bool,
) -> None:
    monkeypatch.setattr(pptx_slides, "_find_soffice", lambda: None)
    async with _service(tmp_path, monkeypatch) as (run, reader):
        for folder in ("pdf", "native"):
            (tmp_path / folder).mkdir()
        make_pdf(tmp_path / "pdf/sheet.pdf", ["1", "2"])
        make_pptx(tmp_path / "native/deck.pptx", ["one", "two"])
        run.source("slides", [85])
        run.source("editor", [93])
        run.block = ("pdf", "vl")
        start = await run.submit(reader, "pdf")
        try:
            await asyncio.wait_for(run.waiting.wait(), 10)
            assert run.manager.gpu_lock.locked()
            native = await asyncio.wait_for(
                _finish(reader, await run.submit(reader, "native")), 10,
            )
            assert run.active
            assert not any(n == "native" and k != "post" for n, k in run.events)
            deck, = native.result
            assert "正文 one" in deck.markdown
            assert "正文 two" in deck.markdown
            assert "pptx_slides_unavailable" in {w.code for w in deck.warnings}
            await _no_delivery(reader, start[0])
        finally:
            run.release.set()
        pdf = await _finish(reader, start)
        assert _values(pdf.result[0].markdown) == [255, 255]
        assert pdf.result[0].page_names == [
            "sheet_page_0001.png", "sheet_page_0002.png",
        ]

        order = ["editor", "slides"] if reverse else ["slides", "editor"]
        options = {"editor": {"code": {"enable": True, "secondary_column_ocr": False}},
                   "slides": {"ppt": {"enable": True, "rectify": False}}}
        for key in order:
            done = await _finish(reader, await run.submit(reader, key, **options[key]))
            archive = await _download(reader, done.task)
            if key == "slides":
                assert _values(done.result[0].markdown) == [85]
                assert _values(archive["document.md"].decode()) == [85]
            else:
                record, = json.loads(archive["files-index.json"])
                assert b"code();" in archive[f"files/{record['path']}"]
        assert [n for n, op in run.events if op == "vl"] == ["pdf", "pdf", "slides"]
        assert [n for n, op in run.events if op == "basic"] == ["editor"]
        assert not run.requests
        assert not run.steps


@pytest.mark.parametrize("action", ["retry", "resume"])
async def test_partial_multi_directory_recovery_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    run = Controlled(tmp_path, monkeypatch, handoff=1)
    (tmp_path / "tree").mkdir()
    run.source("tree/first", [70, 71])
    run.source("tree/second", [90, 91])
    original = run.command

    async def failure(command: list[str], *a: Any, **kw: Any) -> None:
        if Path(command[1]).name == "audit.py" and Path(command[4]).name == "first":
            raise ValueError("故意在首册输出后使核验失败")
        await original(command, *a, **kw)

    try:
        async with reading(run.service, run.pipe, run.scheduler) as reader:
            run.command = failure
            task, at = await run.submit(reader, "tree")
            with pytest.raises(ValueError, match="未完整成功"):
                await reader.read(task, at, 2)
            assert task.status == TaskStatus.FAILED
            assert task.trace.terminal == "failed"
            assert len(task.results) == 2
            await _partial(reader, task.task_id)
            assert not run.scheduler.leases.active
        run.command = original
        run.reset()
        _photo(run.root / "tree" / "first" / "p01.png", 72)
        async with reading(run.service, run.pipe, run.scheduler) as current:
            await current.manager.load_persisted_tasks()
            await _partial(current, task.task_id)
            recovered, at = await current.recover(task, action)
            key = recovered.task_id
            assert task.task_id != key
            assert (recovered.output_dir == task.output_dir) == (action == "resume")
            result = await current.read(recovered, at, 2)
            assert [r.doc_dir for r in result.result] == ["first", "second"]
            assert [_values(r.markdown) for r in result.result] == [[72, 71], [90, 91]]
            assert recovered.trace.terminal == "completed"
            assert recovered.schedule == task.schedule
            first = await current.api.get(f"/tasks/{key}/result")
            assert _values(first.json()["markdown"]) == [72, 71]
            archive = await _download(current, recovered)
            assert _values(archive["first/document.md"].decode()) == [72, 71]
            assert _values(archive["second/document.md"].decode()) == [90, 91]
            if action == "resume":
                old = await current.api.get(f"/tasks/{task.task_id}/results")
                assert not any(r["markdown"] for r in old.json()["results"])
                assert 90 not in run.photo.vl
                assert 91 not in run.photo.vl
            else:
                await _partial(current, task.task_id)
                assert sorted(run.photo.vl) == [71, 72, 90, 91]
    finally:
        await run.close()


@pytest.mark.parametrize("held", ["C", "D"])
async def test_independent_send_does_not_block_another_readable_photo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str,
) -> None:
    async with _service(tmp_path, monkeypatch, handoff=1) as (run, reader):
        run.source(held, [190, 191])
        run.source("B", [70, 71])
        run.block = (held, "segment")
        first = await run.submit(reader, held)
        try:
            await asyncio.wait_for(run.waiting.wait(), 8)
            assert not run.manager.gpu_lock.locked()
            assert not run.loaded
            await _no_delivery(reader, first[0])
            next_job = await run.submit(reader, "B")
            done = await asyncio.wait_for(_finish(reader, next_job), 8)
            assert _values(done.result[0].markdown) == [70, 71]
            assert run.photo.vl == [190, 191, 70, 71]
            assert first[0].status == TaskStatus.PROCESSING
            assert ("B", "audit") in run.events
            assert (held, "final") not in run.events
        finally:
            run.release.set()
        complete = await _finish(reader, first)
        assert not [op for _, op in run.events if op in ("start", "stop")]
        for name, read in ((held, complete), ("B", done)):
            work = Work(name, 2, 0, (1, 2), refine=name == held)
            await _inspect(run, reader, work, read)
            _check_requests(run, work)


@pytest.mark.parametrize(
    "phase", ["prepare", "infer", "vl", "verify", "audit", "reread"],
)
async def test_no_early_delivery_cancel_and_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    async with _service(tmp_path, monkeypatch, handoff=4) as (run, reader):
        key = "A" if phase == "reread" else "book"
        _photos(run, key, 5)
        run.gaps = phase == "reread"
        folder = run.service / "outputs" / key
        marker = folder / ".ppvl_runs/.layout-ready.json"
        old = None
        if phase == "verify":
            old = await _finish(reader, await run.submit(reader, key))
            assert marker.is_file()
            run.reset()
        before = marker.read_bytes() if marker.is_file() else None
        run.block = (key, phase)
        if phase == "prepare":
            run.block_ordinal = 2
        start = await run.submit(reader, key)
        task = start[0]
        try:
            await asyncio.wait_for(run.waiting.wait(), 8)
            if phase == "prepare":
                await asyncio.wait_for(run.signals[key, "vl"].wait(), 6)
                assert run.photo.pp == run.inputs[key][:4]
            await _no_delivery(reader, task)
            if old:
                stale = await reader.api.get(f"/tasks/{old.task.task_id}/result")
                assert stale.status_code in (404, 409)
            assert (marker.read_bytes() if marker.is_file() else None) == before
            url = f"/tasks/{task.task_id}/cancel"
            cancel = asyncio.create_task(reader.api.post(url))
            for _ in range(100):
                if task.cancel_requested:
                    break
                await asyncio.sleep(0.01)
            assert task.cancel_requested
        finally:
            run.release.set()
        response = await asyncio.wait_for(cancel, 8)
        response.raise_for_status()
        assert task.trace.terminal == "cancelled"
        await _no_delivery(reader, task)
        assert not run.scheduler.leases.active
        assert not run.scheduler.leases.queued
        assert not run.manager.gpu_lock.locked()
        assert (marker.read_bytes() if marker.is_file() else None) == before
        assert not list(folder.rglob(".activity"))
        # 已提交的快照或缓存可以保留，但重跑不得把未核验的本轮作为新发布指针。
        run.block = None
        run.reset()
        run.inputs[key][-1] = 207
        _photo(run.root / key / "p05.png", 207)
        next_round = await _finish(reader, await run.submit(reader, key))
        assert _values(next_round.result[0].markdown) == run.inputs[key]
        assert run.photo.vl.count(207) == 1
        assert marker.is_file()
        assert marker.read_bytes() != before
        assert next_round.task.task_id != task.task_id
        await _no_delivery(reader, task)


async def test_reject_mutated_delivery_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _service(tmp_path, monkeypatch, handoff=4) as (run, reader):
        _photos(run, "book", 5)
        work = Work("book", 5, 0, (1, 2, 3, 4, 5))
        read = await _finish(reader, await run.submit(reader, "book"))
        folder = Path(read.task.output_dir)
        await _inspect(run, reader, work, read)
        check = Review(quality=True, authorized=True, released=True,
                       binding=False, refinement=True)
        for stage in ("guard", "pp", "primary_predict", "publish_page", "audit"):
            mutated = Observed(folder, read)
            mutated.by[stage].pop()
            with pytest.raises((AssertionError, ValueError)):
                mutated.delivery(work, read.accepted, check)
        mismatch = Observed(folder, read)
        mismatch.by["pp"][0].attrs["executor"] = "CPU"
        with pytest.raises(AssertionError):
            mismatch.delivery(work, read.accepted, check)
        wrong_batch = Observed(folder, read)
        wrong_batch.by["preprocess"][-1].attrs["first"] = 1
        with pytest.raises(AssertionError):
            wrong_batch.delivery(work, read.accepted, check)
        # 模拟最后一批在首个主识别前已经生产完成，只是较晚才被取走。
        delayed = Observed(folder, read)
        last = delayed.by["preprocess"][-1]
        last.start_ts = delayed.by["primary_predict"][0].start_ts
        last.duration_s = 0
        times = delayed.delivery(work, read.accepted, check)
        assert times.last_prepared == times.first_call
        early = Observed(folder, read)
        early.by["book_return"][0].start_ts = read.first + 1
        with pytest.raises(AssertionError):
            early.delivery(work, read.accepted, check)
        swapped = read.result[0].model_copy(update={"task_id": "another"})
        for wrong in (
            replace(read, result=(swapped,)), replace(read, terminal=read.first + 1),
        ):
            with pytest.raises(AssertionError):
                Observed(folder, wrong).delivery(work, read.accepted, check)
        pointer = folder / ".ppvl_runs/.layout-ready.json"
        content = json.loads(pointer.read_bytes())
        content["digest"] = "0" * 64
        pointer.write_text(json.dumps(content))
        with pytest.raises(AssertionError):
            Observed(folder, read).delivery(work, read.accepted, check)


@pytest.mark.parametrize("damage", ["previous", "layout", "candidate", "coordinates"])
async def test_warm_receipt_is_bound_to_this_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    """两个相邻暖轮的原文、指纹和命中计数相同，仍不能用旧指针代替当轮。"""
    async with _service(tmp_path, monkeypatch, handoff=1) as (run, reader):
        _photos(run, "book", 2)
        await _photo_round(run, reader, 1, (1, 2))
        _, warm = await _photo_round(run, reader, 1, ())
        folder = Path(warm.task.output_dir)
        pointer = folder / ".ppvl_runs/.layout-ready.json"
        old = pointer.read_bytes()
        _, fresh = await _photo_round(run, reader, 1, ())
        assert old != pointer.read_bytes()
        work = Work("book", 2, 0, ())
        proof = Observed(folder, fresh)
        review = Review(quality=True, authorized=True, released=True,
                        binding=False, refinement=True)
        assert proof.delivery(work, fresh.accepted, review).current
        active = pointer.parent / json.loads(pointer.read_bytes())["run"] / "preocr"
        if damage == "previous":
            pointer.write_bytes(old)
        elif damage == "layout":
            (active / ".layout_evidence/p01.json").write_bytes(b"{}")
        elif damage == "candidate":
            _photo(active / "p01.png", 233)
        else:
            path = folder / "p01_OCR/coordinates.json"
            changed = json.loads(path.read_bytes())
            changed["input_sha256"] = "0" * 64
            path.write_text(json.dumps(changed))
        with pytest.raises((AssertionError, ValueError)):
            proof.delivery(work, fresh.accepted, review)
