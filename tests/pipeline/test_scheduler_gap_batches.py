# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later


"""同一批来源在逐缺口和合并复识下，比较实际请求、页位和换卡行为。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from docrestore.llm.egress_gate import CloudEgressPolicy, egress_scope
from docrestore.models import Gap, MergedDocument, PageOCR
from docrestore.output.renderer import PageReferences
from docrestore.pipeline import flow
from docrestore.pipeline.config import PIIConfig, PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.quality_report import QualityReport
from docrestore.privacy.guard import PIIGuard
from docrestore.supervisor.base import ProcessTerminationError
from tests.pipeline.test_gap_fill import _make_doc_with_markers
from tests.pipeline.test_scheduler_rotation import _Card
from tests.support.llm_slot import bind_slot


def _pages(folder: Path, count: int = 4) -> list[PageOCR]:
    folder.mkdir(parents=True, exist_ok=True)
    pages = []
    for i in range(count):
        crop = folder / f"crop-{i}.png"
        raw = f"selected synthetic input {i}".encode()
        crop.write_bytes(raw)
        pages.append(PageOCR(
            folder / f"source-{i}.jpg", (8, 8), f"source {i}",
            ocr_input_path=crop, ocr_input_sha256=hashlib.sha256(raw).hexdigest(),
        ))
    return pages


class _Run:
    def __init__(self, folder: Path, patch: pytest.MonkeyPatch) -> None:
        self.pages = _pages(folder)
        self.names = [p.image_path.name for p in self.pages]
        self.source = _make_doc_with_markers(self.names)
        self.pipe = Pipeline(PipelineConfig(debug=False))
        self.card = _Card(patch, self.pipe, asyncio.Lock())
        self.config = self.card.swap.config()
        self.config.enable_gap_fill = True
        self.messages: list[list[dict[str, str]]] = []
        self.calls: list[int] = []
        self.quality = QualityReport()
        self.gaps: list[Gap] = []
        self.work: list[str] = []
        self.before_read = AsyncMock()
        self.before_send = AsyncMock()
        bind_slot(patch)
        self.card.reocr = AsyncMock(side_effect=self.read)
        patch.setitem(sys.modules, "litellm", SimpleNamespace(acompletion=self.send))
        patch.setenv("DOCRESTORE_LLM_TIMING_LOG", "")

    async def read(self, path: Path, *, expected_sha256: str) -> str:
        assert self.card.manager.gpu_lock.locked()
        page = int(path.stem.split("-")[1])
        assert path == self.pages[page].ocr_input_path
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha256
        self.calls.append(page)
        self.work.append(f"read-{page}")
        if isinstance(text := await self.before_read(page), str):
            return text
        return f"量值{page}为 12.5 mg。"

    async def send(self, **kw: Any) -> SimpleNamespace:
        assert not self.card.manager.gpu_lock.locked()
        assert self.card.manager.engine is None
        assert "prediction" not in kw
        messages = kw["messages"]
        self.messages.append(messages)
        current = int(re.findall(r"量值(\d+)为", messages[-1]["content"])[0])
        self.work.append(f"send-{current}")
        await self.before_send(current)
        choice = SimpleNamespace(message=SimpleNamespace(
            content=f"量值{current}为 12.5 mg。",
        ), finish_reason="stop")
        return SimpleNamespace(choices=[choice])

    async def run(
        self, order: tuple[int, ...], limit: int, *, allowance: int = 16 << 20,
        private: bool = False, blocked: bool = False,
    ) -> str:
        bound = await self.pipe._resolve_ocr_engine(
            self.card.cfg, lambda *a, **kw: None,
        )
        async with self.card.swap.inference():
            assert self.card.manager.engine is None
        self.card.events.clear()
        pii = PIIConfig(enable=private, ner_backend="none")
        references = PageReferences(private=private)
        if private:
            self.names = [references.register(p)[0] for p in self.pages]
            self.source = _make_doc_with_markers(self.names)
        policy = CloudEgressPolicy(
            guard=PIIGuard(pii, reference_ranges=references.request_ranges)
            if private else None, pii_enabled=private, document_mode=True,
            cache_review_pending=blocked,
        )
        self.gaps = [Gap(self.names[n], f"合成缺口{j}", "后文")
                     for j, n in enumerate(order)]
        with (
            flow.executing(flow.Window(gap_pages=limit, text_bytes=allowance)),
            egress_scope(policy),
        ):
            doc = await self.pipe._maybe_fill_gaps(
                MergedDocument(self.source, gaps=self.gaps), self.gaps,
                self.pages, self.pages[0].image_path.parent, self.config,
                self.card.manager.gpu_lock, lambda *a, **kw: None,
                pii_cfg=pii, quality=self.quality,
                ocr_binding=bound, references=references,
            )
        return doc.markdown


@pytest.mark.parametrize(("order", "before", "after"), [
    ((0, 1, 2), 3, 1), ((0, 2), 2, 1), ((0, 0), 1, 1),
    ((2, 1, 0), 3, 1), ((3, 2, 3), 2, 1),
])
async def test_switches_and_real_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[int, ...],
    before: int, after: int,
) -> None:
    original: tuple[str, list[list[dict[str, str]]]] | None = None
    for limit, turns in ((1, before), (4, after)):
        with monkeypatch.context() as patch:
            run = _Run(tmp_path / str(limit), patch)
            try:
                actual = await run.run(order, limit)
                assert [g.filled for g in run.gaps] == [True] * len(order)
                assert not run.quality.issues
                assert len(run.messages) == len(order)
                _check_order(run, actual, order)
                assert run.card.events == ["stop", "load-1", "start"] * turns
                if original is not None:
                    assert original == (actual, run.messages)
                original = actual, run.messages
            finally:
                await run.card.close()


def _check_order(run: _Run, actual: str, order: tuple[int, ...]) -> None:
    needed: list[int] = []
    for index, page in enumerate(order):
        content = run.messages[index][-1]["content"]
        assert f"合成缺口{index}" in content
        pair = list(range(page, min(4, page + 2)))
        assert [int(k) for k in re.findall(r"量值(\d+)为", content)] == pair
        for item in pair:
            assert run.names[item] in content
            if item not in needed:
                needed.append(item)
        assert run.gaps[index].filled_content == f"量值{page}为 12.5 mg。"
        section = actual.split(f"<!-- page: {run.names[page]} -->")[1]
        part = section.split("<!-- page:")[0]
        assert part.count(f"量值{page}为") == order.count(page)
    assert run.calls == needed


@pytest.mark.parametrize("moment", ["before_send", "after_send"])
async def test_changed_adjacent_source_is_not_a_valid_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str,
) -> None:
    run = _Run(tmp_path, monkeypatch)
    path = run.pages[1].ocr_input_path
    assert path is not None

    async def replace(page: int) -> None:
        if page == (2 if moment == "before_send" else 1):
            path.write_bytes(b"new version")

    if moment == "before_send":
        run.before_read.side_effect = replace
    else:
        run.before_send.side_effect = replace
    try:
        actual = await run.run((0, 1, 2), 4)
        assert not run.gaps[1].filled
        assert "量值1为" not in actual
        assert run.gaps[2].filled
        assert run.gaps[0].filled == (moment == "after_send")
        assert len(run.messages) == (1 if moment == "before_send" else 3)
        assert {q.code for q in run.quality.issues} == {"llm.gap_input_changed"}
    finally:
        await run.card.close()


@pytest.mark.parametrize(("limit", "bytes_", "switches"), [
    (4, 1, 3), (2, 1 << 20, 3), (3, 1 << 20, 2), (4, 1 << 20, 1),
])
async def test_under_pressure_defer_lookahead_not_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int,
    bytes_: int, switches: int,
) -> None:
    run = _Run(tmp_path, monkeypatch)
    try:
        order = (0, 1, 2)
        result = await run.run(order, limit, allowance=bytes_)
        _check_order(run, result, order)
        assert run.card.events.count("start") == switches
    finally:
        await run.card.close()


@pytest.mark.parametrize("limit", [1, 4])
async def test_transient_error_belongs_to_its_gap_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int,
) -> None:
    run = _Run(tmp_path, monkeypatch)

    async def fail_once(page: int) -> None:
        if page == 2 and run.calls.count(2) == 1:
            raise RuntimeError("合成临时故障")

    run.before_read.side_effect = fail_once
    try:
        result = await run.run((0, 1, 2), limit)
        assert [g.filled for g in run.gaps] == [True, False, True]
        assert run.calls == [0, 1, 2, 2, 3]
        assert "量值1为" not in result
        assert len(run.messages) == 2
        assert [(q.code, q.page) for q in run.quality.issues] == [
            ("llm.gap_failed", run.names[1]),
        ]
    finally:
        await run.card.close()


@pytest.mark.parametrize("blocked", [True, False])
async def test_cache_hit_still_requires_individual_privacy_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, blocked: bool,
) -> None:
    run = _Run(tmp_path, monkeypatch)

    async def private(page: int) -> str:
        return f"量值{page}为 12.5 mg。联系 test-{page}@example.org"

    run.before_read.side_effect = private
    try:
        result = await run.run((0, 1, 2), 4, private=True, blocked=blocked)
        assert run.calls == [0, 1, 2, 3]
        assert not list(tmp_path.rglob("*.json"))
        assert len(run.messages) == (0 if blocked else 3)
        if blocked:
            assert result == run.source
            assert run.card.events.count("start") == 0
            assert not any(g.filled for g in run.gaps)
        else:
            _check_order(run, result, (0, 1, 2))
            for msg in run.messages:
                assert "source-" not in str(msg)
                assert "example.org" not in str(msg)
            assert "example.org" not in result
    finally:
        await run.card.close()


async def test_repeated_page_does_not_trigger_unneeded_next_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _Run(tmp_path, monkeypatch)

    async def repeated(page: int) -> str | None:
        return "xy" * 200 if page == 1 else None

    run.before_read.side_effect = repeated
    try:
        result = await run.run((0, 1), 4)
        assert not run.messages
        assert result == run.source
        assert [q.code for q in run.quality.issues] == [
            "llm.repeat_review_skipped", "llm.repeat_review_skipped",
        ]
        assert run.calls == [0, 1]
    finally:
        await run.card.close()


@pytest.mark.parametrize("unconfirmed", [True, False])
async def test_abort_batch_never_sends_or_keeps_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, unconfirmed: bool,
) -> None:
    run = _Run(tmp_path, monkeypatch)
    busy = asyncio.Event()

    async def abort(page: int) -> None:
        if page == 2:
            busy.set()
            if unconfirmed:
                raise ProcessTerminationError(321)
            await asyncio.Event().wait()

    run.before_read.side_effect = abort
    task = asyncio.create_task(run.run((0, 1, 2), 4))
    try:
        await asyncio.wait_for(busy.wait(), 3)
        if not unconfirmed:
            task.cancel()
        with pytest.raises(
            ProcessTerminationError if unconfirmed else asyncio.CancelledError,
        ):
            await asyncio.wait_for(task, 3)
        assert run.calls == [0, 1, 2]
        assert not run.messages
        assert not any(g.filled for g in run.gaps)
        assert not run.card.manager.leases.active
        assert not run.card.manager.gpu_lock.locked()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if unconfirmed:
            with pytest.raises(ProcessTerminationError):
                await run.card.manager.ensure(run.card.cfg)
        else:
            await run.card.close()


async def test_source_changed_while_waiting_for_slot_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docrestore.llm.local import LocalLLMRefiner
    from docrestore.llm.request_budget import Count
    from tests.support.llm_slot import count_payload

    run = _Run(tmp_path, monkeypatch)
    path = run.pages[0].ocr_input_path
    assert path is not None

    async def count(request: dict[str, object]) -> Count:
        assert run.card.manager.engine is None
        path.write_bytes(b"changed while counting")
        return await count_payload(request)

    monkeypatch.setattr(LocalLLMRefiner, "_counter", lambda _: count)
    try:
        result = await run.run((0, 2), 4)
        assert [g.filled for g in run.gaps] == [False, True]
        assert "量值0为" not in result
        assert len(run.messages) == 1
        assert "量值2为" in run.messages[0][-1]["content"]
        assert [q.code for q in run.quality.issues] == ["llm.gap_input_changed"]
    finally:
        await run.card.close()


@pytest.mark.parametrize("limit", [1, 4])
async def test_page_changed_and_restored_cannot_replace_first_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int,
) -> None:
    """后页被其他写者重绑，在模型返回前又还原；不能相信临时的路径和摘要。"""
    run = _Run(tmp_path, monkeypatch)
    switched = run.pages[1]
    path = switched.ocr_input_path
    assert path is not None
    original = path.read_bytes()
    digest = switched.ocr_input_sha256

    async def intervene(page: int) -> None:
        if page == 0:
            other = b"temporary input"
            path.write_bytes(other)
            switched.ocr_input_sha256 = hashlib.sha256(other).hexdigest()
        if page == 1:
            path.write_bytes(original)
            switched.ocr_input_sha256 = digest

    run.before_read.side_effect = intervene
    try:
        result = await run.run((0, 2), limit)
        assert run.calls == [0, 2, 3]
        assert [g.filled for g in run.gaps] == [False, True]
        assert "量值0为" not in result
        assert len(run.messages) == 1
        assert [issue.code for issue in run.quality.issues] == ["llm.gap_input_changed"]
    finally:
        await run.card.close()


@pytest.mark.parametrize("damage", ["duplicate", "foreign"])
async def test_unregistered_adjacency_skips_only_affected_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    run = _Run(tmp_path, monkeypatch)
    if damage == "duplicate":
        run.pages[1].image_path = run.pages[0].image_path
    else:
        run.names[0] = "source-9.jpg"
    try:
        result = await run.run((0, 2), 4)
        assert run.calls == [2, 3]
        assert [g.filled for g in run.gaps] == [False, True]
        assert [q.code for q in run.quality.issues] == ["llm.gap_page_mismatch"]
        assert "量值0为" not in result
        assert len(run.messages) == 1
    finally:
        await run.card.close()


async def test_missing_neighbour_does_not_substitute_the_next_available_page(
    tmp_path: Path,
) -> None:
    from unittest.mock import Mock

    pages = _pages(tmp_path)
    order = [p.image_path.name for p in pages]
    mapping = dict(zip(order, pages, strict=True))
    del mapping[order[1]]
    gaps = [Gap(order[n], "start", "end") for n in (0, 2)]
    pipe = Pipeline(PipelineConfig(debug=False))
    calls = AsyncMock(return_value="standalone")
    pipe.set_ocr_engine(Mock(reocr_page=calls))
    report = QualityReport()
    with flow.executing(flow.Window(gap_pages=4)):
        result, count = await pipe._fill_gaps(
            MergedDocument(_make_doc_with_markers(order)), gaps, mapping,
            order, None, Mock(fill_gap=AsyncMock(return_value="standalone")),
            lambda *a, **kw: None, pii_cfg=PIIConfig(enable=False), quality=report,
        )
    assert count == 1
    assert [q.page for q in report.issues] == [order[0]]
    assert [call.args[0] for call in calls.await_args_list] == [
        p.ocr_input_path for p in pages[2:]
    ]
    assert result.markdown.index("standalone") > result.markdown.index(order[2])


@pytest.mark.parametrize("concurrent", [True, False])
async def test_same_names_and_engine_keep_evidence_per_document(
    tmp_path: Path, *, concurrent: bool,
) -> None:
    from unittest.mock import Mock

    pipe = Pipeline(PipelineConfig(debug=False))
    lock = asyncio.Lock()
    calls: list[Path] = []

    async def read(path: Path, *, expected_sha256: str) -> str:
        assert lock.locked()
        calls.append(path)
        await asyncio.sleep(0)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha256
        return path.parent.name + "/" + path.name

    pipe.set_ocr_engine(Mock(reocr_page=read))

    async def process(label: str) -> str:
        pages = _pages(tmp_path / label)
        order = [page.image_path.name for page in pages]
        source = MergedDocument(_make_doc_with_markers(order))
        gaps = [Gap(order[n], f"{label}-{n}", "end") for n in (0, 1, 2)]

        async def fill(gap: Gap, first: str, nxt: str, name: str) -> str:
            await asyncio.sleep(0)
            i = order.index(gap.after_image)
            assert gap.context_before == f"{label}-{i}"
            assert first == f"{label}/crop-{i}.png"
            assert nxt == f"{label}/crop-{i + 1}.png"
            return first

        with flow.executing(flow.Window(gap_pages=4)):
            result, count = await pipe._fill_gaps(
                source, gaps, dict(zip(order, pages, strict=True)), order,
                lock, Mock(fill_gap=fill), lambda *a, **kw: None,
                pii_cfg=PIIConfig(enable=False),
            )
        assert count == 3
        return result.markdown

    results: dict[str, str] = {}
    forward = "AB"
    for order in (forward, forward[::-1], forward + "A"):
        for start in range(0, len(order), 2):
            group = order[start:start + 2]
            values = (await asyncio.gather(*(process(k) for k in group))
                      if concurrent else [await process(k) for k in group])
            for k, result in zip(group, values, strict=True):
                assert results.setdefault(k, result) == result
                assert f"{k}/crop-2.png" in result
    assert len(calls) == 7 * 4
    assert not lock.locked()
