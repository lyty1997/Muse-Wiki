# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""通过实际处理入口和受控的慢阶段约束跨册重叠、资源与退出。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from docrestore.llm.cache import LLMCache
from docrestore.models import PageOCR
from docrestore.pipeline import flow
from docrestore.pipeline.rate_controller import RateController
from docrestore.supervisor.base import ProcessTerminationError
from tests.pipeline.test_scheduler_baseline import TwoBooks


@pytest.mark.parametrize("provider", ["cloud", "local"])
@pytest.mark.parametrize("armed", [False, True])
async def test_real_ocr_after_a_sends_before_a_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, *, armed: bool,
) -> None:
    """排除提前创建 B 或只等 A 整册结束两种假并行。"""
    books = TwoBooks(monkeypatch, tmp_path, provider=provider, armed=armed)
    run = books.pipe._process_leaf
    books.hold = True

    async def delay(index: int, folder: Path, *args: Any, **kw: Any) -> object:
        if folder.name == "B":
            await books.log.sending.wait()
        return await run(index, folder, *args, **kw)

    monkeypatch.setattr(books.pipe, "_process_leaf", delay)
    task = asyncio.create_task(books.run())
    try:
        await asyncio.sleep(0)
        await asyncio.wait_for(books.log.sending.wait(), 5)
        assert RateController.COLD_START_TIMEOUT_S == 60
        assert RateController.MIN_SAMPLES_FOR_REGRESSION == 3
        await asyncio.wait_for(books.log.other.wait(), 2)
        assert not books.log.finished.is_set()
        assert not books.log.counts["sampleA"]
        assert books.log.peak == 2
        books.log.resume.set()
        log = await asyncio.wait_for(task, 5)
        assert log.times["requestA"] < log.times["ocrB"] < log.times["doneA"]
        assert not log.counts["wait"]
        assert log.counts["sampleA"] == log.counts["sampleB"] == 1
        books.control.assert_not_awaited()
    finally:
        books.log.resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("match_preset", [False, True])
async def test_disabled_refine_does_not_wait_for_production_or_touch_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, match_preset: bool,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider="off", armed=True)
    if match_preset:
        swap = books.pipe.llama_swap
        assert swap is not None
        books.cfg = swap.config().model_copy(update={"enable_refine": False})
    process = books.pipe._stream_process
    produce = books.pipe._ocr_producer
    started = asyncio.Event()
    streaming: list[bool] = []

    async def hold(*args: Any, **kw: Any) -> None:
        await asyncio.wait_for(started.wait(), 2)
        await produce(*args, **kw)

    async def observe(*args: Any, **kw: Any) -> object:
        streaming.append(True)
        started.set()
        return await process(*args, **kw)

    monkeypatch.setattr(books.pipe, "_ocr_producer", hold)
    monkeypatch.setattr(books.pipe, "_stream_process", observe)
    log = await asyncio.wait_for(books.run(), 7)
    assert len(streaming) == 2
    assert log.peak == 2
    assert not log.counts["sampleA"]
    assert not log.counts["requestA"]
    books.control.assert_not_awaited()


@pytest.mark.parametrize("rows", [20, 52, 160, 300])
@pytest.mark.parametrize("lead", ["A", "B"])
async def test_reverse_order_keeps_segment_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: int, lead: str,
) -> None:
    """两次改变第一册，跨过共享回归门槛，复核实际成稿和请求内容。"""
    books = TwoBooks(monkeypatch, tmp_path, lines=(rows, rows))
    enter = books.pipe._process_leaf

    async def gate(index: int, leaf: Path, *args: Any, **kwargs: Any) -> object:
        if leaf.name != lead:
            await finished.wait()
        try:
            return await enter(index, leaf, *args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(books.pipe, "_process_leaf", gate)
    expected: dict[str, int] = {}
    documents: dict[Path, bytes] = {}
    for iteration in range(4):
        finished = asyncio.Event()
        books.changed = iteration >= 2
        log = await books.baseline(monkeypatch)
        outputs = {path: path.read_bytes() for path in tmp_path.rglob("document.md")}
        assert len(outputs) == 2
        if iteration % 2:
            assert outputs == documents
        elif iteration:
            assert sum(documents[path] != text for path, text in outputs.items()) == 1
        documents = outputs
        for key in ("A", "B"):
            requests = log.counts[f"request{key}"]
            assert log.counts[f"sample{key}"] == requests
            if not iteration:
                assert requests >= (4 if rows >= 160 else 2)
                expected[key] = requests
            else:
                assert requests == int(iteration == 2 and key == "A")
                assert log.counts[f"hit{key}"] == expected[key] - requests
        lead = "A" if lead == "B" else "B"
    cuts = list(tmp_path.rglob("cut_*.json"))
    assert bool(cuts) == (rows >= 160)
    for path in cuts:
        hint = json.loads(path.read_text(encoding="utf-8"))
        assert set(hint) == {"chars"}
        assert 0 < hint["chars"] <= books.cfg.max_chars_per_segment


def test_cut_is_neither_trusted_nor_private(tmp_path: Path) -> None:
    def pin(cache: LLMCache, *, suggested: int = 1500, model: str = "probe") -> int:
        return cache.pin_target(model=model, api_base="base", anchor="never persist",
                                suggested=suggested, minimum=800, maximum=3000)

    for cache in (
        LLMCache(tmp_path / "private", private=True),
        LLMCache(tmp_path / "disabled", enabled=False),
        LLMCache(tmp_path / "review", defer_discards=True),
    ):
        assert pin(cache) == 1500
    assert not list(tmp_path.rglob("*.json"))
    cache = LLMCache(tmp_path / "ordinary")
    assert pin(cache) == 1500
    [hint] = tmp_path.rglob("cut_*.json")
    assert pin(cache, suggested=2000) == 1500
    assert pin(cache, suggested=2000, model="other") == 2000
    for bad in ("???", '{"chars":true}', '{"chars":3001}', '{"chars":1}'):
        hint.write_text(bad, encoding="utf-8")
        assert pin(cache, suggested=2500) == 2500
        assert json.loads(hint.read_bytes()) == {"chars": 2500}


async def test_page_queue_honours_bytes_and_close_without_slot() -> None:
    page = PageOCR(image_path=Path("p.jpg"), image_size=(8, 8),
                   raw_text="x" * 64, cleaned_text="合成正文" * 16)
    size = sys.getsizeof(page.raw_text) + sys.getsizeof(page.cleaned_text)
    with flow.executing(flow.Window(pages=3, text_bytes=size)):
        queue = flow.PageQueue()
    await queue.put(page)
    waiting = asyncio.create_task(queue.put(page))
    await asyncio.sleep(0)
    assert not waiting.done()
    assert await queue.get() is page
    await asyncio.wait_for(waiting, 1)
    await asyncio.wait_for(queue.put(None), 1)
    assert queue.peak_pages == 1
    assert queue.peak_bytes == size
    assert await queue.get() is page
    assert await queue.get() is None
    with flow.executing(flow.Window(pages=3, text_bytes=size - 1)):
        with pytest.raises(ValueError, match="交接内存"):
            await flow.PageQueue().put(page)


@pytest.mark.parametrize("cancel", [True, False])
async def test_full_queue_releases_shielded_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cancel: bool,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider="off", books="A", direct=True)
    full = asyncio.Event()
    release = asyncio.Event()
    publish = flow.PageQueue.put
    writers: set[asyncio.Task[Any]] = set()

    async def slow(*args: Any, **kw: Any) -> None:
        await release.wait()
        raise ValueError("合成消费失败")

    async def record(queue: flow.PageQueue, page: PageOCR | None) -> None:
        if page is not None and queue.qsize():
            writer = asyncio.current_task()
            assert writer is not None
            writers.add(writer)
            full.set()
        await publish(queue, page)

    monkeypatch.setattr(books.pipe, "_stream_process", slow)
    monkeypatch.setattr(flow.PageQueue, "put", record)
    with flow.executing(flow.Window(pages=1)):
        task = asyncio.create_task(books.run())
    try:
        await asyncio.wait_for(full.wait(), 3)
        assert not books.scheduler.gpu_lock.locked()
        if cancel:
            task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError if cancel else ValueError):
            await asyncio.wait_for(task, 3)
        assert all(writer.done() for writer in writers)
        assert not list(tmp_path.rglob("document.md"))
        assert not books.scheduler.gpu_lock.locked()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("case", ["ordinary", "cancel", "termination"])
async def test_three_slots_promote_longest_and_stop_on_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, books="ABCDE", provider="off")
    books.lines.update(dict.fromkeys("CDE", 4))
    extra = books.source / "D" / "p2.jpg"
    extra.write_bytes(extra.with_name("p0.jpg").read_bytes())
    leaf = books.pipe._process_leaf
    admitted: list[str] = []
    active: set[str] = set()
    full, release = asyncio.Event(), asyncio.Event()

    async def gate(index: int, path: Path, *a: Any, **kw: Any) -> object:
        active.add(path.name)
        admitted.append(path.name)
        assert len(active) <= 3
        if len(active) == 3:
            full.set()
        try:
            if path.name == "D":
                await release.wait()
                if case == "termination":
                    raise ProcessTerminationError(56)
                raise ValueError("本册普通失败")
            await release.wait()
            return await leaf(index, path, *a, **kw)
        finally:
            active.remove(path.name)

    monkeypatch.setattr(books.pipe, "_process_leaf", gate)
    with flow.executing(flow.Window(leaves=3)):
        task = asyncio.create_task(books.pipe.process_tree(
            books.source, tmp_path / "out", llm=books.cfg,
            gpu_lock=books.scheduler.gpu_lock,
        ))
    try:
        await asyncio.wait_for(full.wait(), 3)
        assert admitted == list("DAB")
        if case == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            release.set()
            result = await asyncio.wait_for(task, 6)
            assert [r.doc_dir for r in result] == list("DABCE")
            failed = [r.doc_dir for r in result if r.error]
            assert failed == (["D"] if case == "ordinary" else ["D", "C", "E"])
        assert admitted == list("DABCE" if case == "ordinary" else "DAB")
        assert not active
        assert not books.scheduler.gpu_lock.locked()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("warm", [True, False])
async def test_real_observer_timeout_is_independent_of_both_books(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, warm: bool,
) -> None:
    """虚拟时钟只驱动旁观者。两册须在第一次跳时之前完成、释放所有资源。"""
    books = TwoBooks(monkeypatch, tmp_path)
    if warm:
        await books.baseline(monkeypatch)
    leaf = books.pipe._process_leaf
    observed: list[asyncio.Task[None]] = []
    controllers: list[RateController] = []

    async def watch(index: int, path: Path, *a: Any, **kw: Any) -> object:
        controller = kw["controller"]
        if not controllers:
            observed.append(asyncio.create_task(controller.wait_cold_start()))
        controllers.append(controller)
        return await leaf(index, path, *a, **kw)

    monkeypatch.setattr(books.pipe, "_process_leaf", watch)
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0.0
    try:
        with monkeypatch.context() as local:
            local.setattr(loop, "time", lambda: clock() + offset)
            log = await asyncio.wait_for(books.run(), 6)
            assert controllers[0] is controllers[1]
            assert log.counts["wait"] == 1
            assert log.counts["ocrA"] == log.counts["ocrB"] == 2
            assert log.counts["sampleA"] == log.counts["sampleB"] == int(not warm)
            offset = log.times["wait"] + 59 - clock()
            for _ in range(3):
                await asyncio.sleep(0)
            assert not observed[0].done()
            offset += 1.05
            await asyncio.wait_for(observed[0], 2)
            assert log.counts["timeout"] == 1
    finally:
        for observer in observed:
            observer.cancel()
        await asyncio.gather(*observed, return_exceptions=True)


@pytest.mark.parametrize("armed", [False, True])
async def test_failed_tail_cannot_close_an_ordinary_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, armed: bool,
) -> None:
    """有首张无末页时，不能把队列的结束标记当成精修尾段或交付的许可。"""
    books = TwoBooks(
        monkeypatch, tmp_path, books="A", direct=True, armed=armed, provider="local",
    )

    async def read(path: Path, output: Path) -> PageOCR:
        if path.name == "p1.jpg":
            raise ValueError("合成末页损坏")
        return await books.ocr(path, output)

    monkeypatch.setattr(books.pipe._ocr_engine, "ocr", read)
    with pytest.raises(ValueError, match="合成末页损坏"):
        await asyncio.wait_for(books.run(), 4)
    assert books.log.counts["ocrA"] == 1
    assert books.log.counts["requestA"] == 0
    assert not list(tmp_path.rglob("document.md"))
    assert not books.scheduler.gpu_lock.locked()
    books.control.assert_not_awaited()
