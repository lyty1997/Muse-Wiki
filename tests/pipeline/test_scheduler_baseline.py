# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""以独立事件核对真实分册、缓存、发送和校准。模型与外部服务均为合成替身。"""

from __future__ import annotations

import asyncio
import sys
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from docrestore.llm.cache import LLMCache, SegmentUse
from docrestore.models import PageOCR, RefinedResult
from docrestore.pipeline import llama_swap
from docrestore.pipeline.config import LLMConfig, PIIConfig, PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.rate_controller import RateController
from docrestore.pipeline.scheduler import PipelineScheduler


@dataclass
class Events:
    times: dict[str, float] = field(default_factory=dict)
    counts: Counter[str] = field(default_factory=Counter)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    sending: asyncio.Event = field(default_factory=asyncio.Event)
    resume: asyncio.Event = field(default_factory=asyncio.Event)
    other: asyncio.Event = field(default_factory=asyncio.Event)
    active: int = 0
    peak: int = 0

    def mark(self, label: str) -> None:
        self.times.setdefault(label, asyncio.get_running_loop().time())
        self.counts[label] += 1


class TwoBooks:
    """只替换识别和传输，在 GPU 锁中记录实际进入，在发送前检查消息。"""

    def __init__(
        self, patch: pytest.MonkeyPatch, home: Path, *,
        lines: tuple[int, int] = (4, 4), provider: str = "cloud",
        armed: bool = False, books: str = "AB", direct: bool = False,
    ) -> None:
        self.home = home
        self.source = home / "in"
        self.lines = {"A": lines[0], "B": lines[1]}
        self.changed = self.fail = self.hold = False
        self.scheduler = PipelineScheduler()
        self.cfg = LLMConfig(
            provider="local" if provider == "local" else "cloud", model="probe",
            enable_cache=True, enable_prediction=True, enable_refine=provider != "off",
            enable_gap_fill=False, enable_final_refine=False,
        )
        self.pipe = Pipeline(PipelineConfig(llm=self.cfg, pii=PIIConfig(enable=False)))
        self.pipe.set_llm_semaphore(self.scheduler.llm_semaphore)
        self.pipe.set_ocr_engine(MagicMock(ocr=self.ocr))
        self.book = ContextVar[str]("scheduler_leaf", default="A")
        self.log = Events()
        self.control = AsyncMock()
        from tests.support.llm_slot import bind_slot, bind_unit

        bind_slot(patch)
        if armed:
            bind_unit(patch)
            patch.setattr(llama_swap, "_control", self.control)
            patch.setattr(llama_swap, "_ready", AsyncMock())
            self.pipe.llama_swap = llama_swap.LlamaSwap(MagicMock(), "same-card")
        patch.setenv("DOCRESTORE_LLM_TIMING_LOG", "")
        patch.setitem(sys.modules, "litellm", SimpleNamespace(acompletion=self.send))
        for key in books:
            folder = self.source if direct else self.source / key
            folder.mkdir(parents=True)
            (folder / ".render_done.json").touch()
            for i in range(2):
                with Image.new("RGB", (8, 8), "white") as page:
                    page.save(folder / f"p{i}.jpg")
        self.observe(patch)

    def observe(self, patch: pytest.MonkeyPatch) -> None:
        leaf = self.pipe._process_leaf
        wait = RateController.wait_cold_start
        record = RateController.record_llm
        get = LLMCache.get_segment
        execute = self.pipe._stream_pipeline

        async def stream(*args: object, **kw: object) -> object:
            self.log.active += 1
            self.log.peak = max(self.log.peak, self.log.active)
            try:
                return await execute(*args, **kw)  # type: ignore[arg-type]
            finally:
                self.log.active -= 1

        # 透传私有入口的不透明参数，观察者不重建分册参数或缓存键。
        async def track(
            index: int, folder: Path, *args: object, **kw: object,
        ) -> object:
            token = self.book.set(folder.name)
            self.log.mark("create" + folder.name)
            try:
                return await leaf(index, folder, *args, **kw)  # type: ignore[arg-type]
            finally:
                self.book.reset(token)
                self.log.mark("done" + folder.name)
                if folder.name == "A":
                    self.log.finished.set()

        async def observed(controller: RateController) -> None:
            self.log.mark("wait")
            await wait(controller)
            self.log.mark("ready")
            if controller.snapshot()["cold_start_failed"]:
                self.log.mark("timeout")

        def sample(
            controller: RateController, chars: int, duration: float,
            *, target: int | None = None,
        ) -> None:
            record(controller, chars, duration, target=target)
            assert chars > 0
            assert duration > 0
            self.log.mark("sample" + self.book.get())

        def read(
            cache: LLMCache, *, model: str, api_base: str, text: str,
            slide: bool = False, use: SegmentUse | None = None,
        ) -> RefinedResult | None:
            hit = get(cache, model=model, api_base=api_base, text=text,
                      slide=slide, use=use)
            if hit is not None:
                self.log.mark("hit" + self.book.get())
            return hit

        patch.setattr(self.pipe, "_process_leaf", track)
        patch.setattr(self.pipe, "_stream_pipeline", stream)
        patch.setattr(RateController, "wait_cold_start", observed)
        patch.setattr(RateController, "record_llm", sample)
        patch.setattr(LLMCache, "get_segment", read)

    async def ocr(self, path: Path, output: Path) -> PageOCR:
        key = self.book.get()
        assert self.scheduler.gpu_lock.locked()
        self.log.mark("ocr" + key)
        if key == "B":
            self.log.other.set()
        if self.fail and key == "A":
            raise ValueError("合成首册失败")
        j = int(path.stem[1:])
        text = "\n".join(
            f"{key} record {i} on page {j} {i**2} -- regular synthetic input."
            for i in range(self.lines[key])
        )
        if self.changed and key == "A" and j == 1:
            text += "\nsynthetic edit"
        return PageOCR(
            image_path=path, image_size=(8, 8), raw_text=text, cleaned_text=text,
        )

    async def send(self, **kw: object) -> SimpleNamespace:
        key = self.book.get()
        prediction = kw["prediction"]
        assert isinstance(prediction, dict)
        text = prediction["content"]
        assert isinstance(text, str)
        assert f"{key} record" in text
        messages = kw["messages"]
        assert isinstance(messages, list)
        assert any(text in message["content"] for message in messages)
        self.log.mark("request" + key)
        if self.hold and key == "A":
            self.log.sending.set()
            await self.log.resume.wait()
        message = SimpleNamespace(content=text)
        choice = SimpleNamespace(message=message, finish_reason="stop")
        return SimpleNamespace(choices=[choice])

    async def run(self) -> Events:
        self.log = Events()
        results = await self.pipe.process_tree(
            self.source, self.home / "out", llm=self.cfg,
            gpu_lock=self.scheduler.gpu_lock,
        )
        assert sum(bool(book.error) for book in results) == int(self.fail)
        assert len(results) == len(self.lines) - int(not (self.source / "B").is_dir())
        assert self.log.active == 0
        for book in results:
            if not book.error:
                assert book.output_path.is_file()
                assert book.markdown
                label = book.doc_dir or "A"
                assert label + " record" in book.markdown
        assert not self.scheduler.gpu_lock.locked()
        return self.log

    async def baseline(self, patch: pytest.MonkeyPatch) -> Events:
        """旧版观察模式。只在 A 结束后跳时，不能改变 60 秒或三个有效样本。"""
        assert RateController.COLD_START_TIMEOUT_S == 60
        assert RateController.MIN_SAMPLES_FOR_REGRESSION == 3
        loop = asyncio.get_running_loop()
        clock = loop.time
        offset = 0.0
        with patch.context() as local:
            local.setattr(loop, "time", lambda: clock() + offset)
            task = asyncio.create_task(self.run())
            try:
                await asyncio.sleep(0)
                await asyncio.wait_for(self.log.finished.wait(), 8)
                log = self.log
                if "wait" in log.times and "ready" not in log.times:
                    offset = log.times["wait"] + 59 - clock()
                    for _ in range(3):
                        await asyncio.sleep(0)
                    assert "createB" not in log.times
                    assert not task.done()
                    log.mark("pending")
                    offset += 1.05
                return await asyncio.wait_for(task, 8)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(("lines", "samples"), [
    ((4, 4), 1), ((20, 20), 2), ((52, 52), 3), ((4, 52), 1), ((52, 4), 3),
])
async def test_samples_and_real_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    lines: tuple[int, int], samples: int,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, lines=lines)
    log = await books.baseline(monkeypatch)
    assert log.counts["ocrA"] == log.counts["ocrB"] == 2
    assert log.counts["sampleA"] == log.counts["requestA"] == samples
    assert log.counts["pending"] == log.counts["timeout"] == int(samples < 3)
    if samples < 3:
        assert log.times["ocrB"] - log.times["wait"] >= 60


@pytest.mark.parametrize(("rows", "hits", "calls"), [(4, 2, 0), (20, 2, 1)])
async def test_cached_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: int, hits: int, calls: int,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, lines=(rows, rows))
    await books.baseline(monkeypatch)
    books.changed = rows == 20
    log = await books.baseline(monkeypatch)
    assert log.counts["hitA"] + log.counts["hitB"] == hits
    assert log.counts["requestA"] == log.counts["sampleA"] == calls
    assert log.counts["requestB"] == log.counts["sampleB"] == 0
    assert log.counts["timeout"] == 1


@pytest.mark.parametrize("case", ["fail", "local", "single", "off", "root"])
async def test_leaf_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    books = TwoBooks(
        monkeypatch, tmp_path, books="A" if case in ("single", "root") else "AB",
        direct=case == "root", provider=case,
    )
    books.fail = case == "fail"
    if case == "root":
        log = await asyncio.wait_for(books.run(), 6)
        assert not log.counts["createA"]
    else:
        log = await books.baseline(monkeypatch)
    assert log.counts["timeout"] == int(case not in ("off", "root"))
    assert log.counts["ocrB"] == (0 if case in ("single", "root") else 2)
    assert log.counts["sampleA"] == int(case not in ("fail", "off"))


@pytest.mark.parametrize("armed", [False, True])
async def test_cancel_real_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, armed: bool,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, armed=armed)
    books.hold = True
    task = asyncio.create_task(books.run())
    try:
        await asyncio.sleep(0)
        await asyncio.wait_for(books.log.sending.wait(), 6)
        assert not books.scheduler.gpu_lock.locked()
        if not armed:
            assert not books.log.counts["ocrB"]
        assert books.log.peak == 1
        assert bool(books.log.counts["wait"]) != armed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert not books.scheduler.gpu_lock.locked()
    if books.pipe.llama_swap:
        assert not books.pipe.llama_swap._owner.locked()
        assert not books.pipe.llama_swap._inference.locked()


@pytest.mark.parametrize("provider", ["cloud", "local", "off"])
async def test_service_capability_and_document_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    books = TwoBooks(monkeypatch, tmp_path, provider=provider, armed=True)
    log = await asyncio.wait_for(books.run(), 6)
    assert books.control.await_count == 2
    assert log.counts["wait"] == 0
    assert log.counts["ocrA"] == log.counts["ocrB"] == 2
    assert log.counts["sampleA"] == int(provider != "off")
    # 即使 B 比 A 先拿到独占，实际分册也不重叠。
    assert log.counts["createA"] == log.counts["createB"] == 1
    assert log.peak == 1
