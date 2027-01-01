# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""正文硬边界与实际传输上下文分别验收，使用合成长文和可核对计数的隔离模型。"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import ValidationError

from docrestore.api.schemas import LLMConfigRequest
from docrestore.llm.base import BaseLLMRefiner
from docrestore.llm.cache import LLMCache
from docrestore.llm.code_refine import CodeLLMRefiner
from docrestore.llm.local import LocalLLMRefiner
from docrestore.llm.request_budget import (
    GUARD, BudgetError, Count, authorize, collect, fixed_slot,
)
from docrestore.models import Gap, PageOCR, RefineContext, RefinedResult
from docrestore.pipeline.config import LLMConfig, PIIConfig, PipelineConfig
from docrestore.pipeline.pipeline import Pipeline
from docrestore.pipeline.rate_controller import RateController
from docrestore.processing.segmenter import StreamSegmentExtractor
from tests.llm.test_code_refine import _make_source
from tests.pipeline.test_scheduler_baseline import TwoBooks


@pytest.mark.parametrize("ceiling", [3000, 8000])
async def test_long_stream_task_overrides_rate_target(
    tmp_path: Path, ceiling: int,
) -> None:
    # #299 的两页输入。消费实际分段和重组，独立计算新增正文。
    cfg = LLMConfig(model="example", enable_final_refine=False,
                    enable_gap_fill=False, enable_cache=False,
                    max_chars_per_segment=ceiling)
    pipe = Pipeline(PipelineConfig(llm=cfg.model_copy(update={
        "max_chars_per_segment": 11_000, "segment_overlap_lines": 2,
    })))
    queue: asyncio.Queue[PageOCR | None] = asyncio.Queue()
    pages = []
    for j, n in enumerate([365, 12]):
        passage = "\n".join(f"A-{j}-{i:04} " + "abcdef0123456789" * 2
                            for i in range(n))
        page = PageOCR(image_path=tmp_path / f"p{j}.jpg", image_size=(500, 700),
                       raw_text=passage, cleaned_text=passage)
        queue.put_nowait(page)
        pages.append(page)
    queue.put_nowait(None)
    bodies: list[str] = []
    requests: list[int] = []

    async def send(text: str, ctx: RefineContext) -> RefinedResult:
        overlap = ctx.overlap_before
        body = text.removeprefix(overlap + "\n") if overlap else text
        bodies.append(body)
        requests.append(len(text))
        return RefinedResult(markdown=body)

    ref = MagicMock(refine=AsyncMock(side_effect=send))
    result = await pipe._stream_process(
        queue, pages, tmp_path / "out", cfg, None, PIIConfig(),
        RateController(cfg), lambda *a, **kw: None, refiner=ref,
    )
    assert len(bodies) >= 3
    assert all(0 < len(body) <= ceiling for body in bodies), list(map(len, bodies))
    if ceiling == 8000:
        assert (requests[2], len(bodies[2])) == (5040, 4830)
    assert "".join(bodies) + "\n" == result.markdown
    for page in pages:
        assert page.raw_text in result.markdown


@pytest.mark.parametrize("bad", [0, -1])
def test_nonpositive_limits_cannot_start_or_loop(bad: int) -> None:
    for cls in (LLMConfigRequest, LLMConfig):
        with pytest.raises(ValidationError):
            cls(max_chars_per_segment=bad)


@pytest.mark.parametrize("length", [2999, 3000, 3001])
async def test_boundary_guard_keeps_source_and_exempts_slides(
    tmp_path: Path, length: int,
) -> None:
    body = "字" * (length - 1) + "🖼"
    cfg = LLMConfig(model="example", max_chars_per_segment=3000)
    refiner = MagicMock(refine=AsyncMock(return_value=RefinedResult(markdown=body)))
    cache = LLMCache(tmp_path, enabled=False)
    for slide in (False, True):
        refiner.refine.reset_mock()
        result, used = await Pipeline._refine_segment_with_cache(
            refiner, body, 0, 1, cache, cfg, slide_mode=slide,
        )
        assert result.markdown == body
        assert used == (slide or length <= 3000)
        assert refiner.refine.await_count == int(used)


@pytest.mark.parametrize("limit", [1, 2, 5, 23, 100])
def test_every_cut_advances_and_preserves_source(limit: int) -> None:
    source = "中🧮\r\n![图注](images/a.png)\n1.04 V\n" * 4
    extractor = StreamSegmentExtractor(0, limit=limit)
    extractor.register_page(source, 0, ())
    parts = []
    offset = 0
    while offset < len(source):
        part, end = (extractor.try_extract(source, offset, 1500)
                     or extractor.extract_remaining(source, offset))
        assert end > offset
        assert source[end - 1:end + 1] != "\r\n"
        parts.append(part)
        offset = end
    assert "".join(parts) == source
    assert sum(p.count("![图注](images/a.png)") for p in parts) == 4


def test_unbreakable_reference_and_marker_do_not_break_previous_text() -> None:
    source = "开始\n" + "记录 41.5 °C\r\n" * 131
    link = "![原图](images/" + "x" * 200 + ".jpg)"
    source += link + "\n\n<!-- page: p1.jpg -->\n\n" + "后文\n" * 310
    cut = source.index(link)
    extractor = StreamSegmentExtractor(0)
    extractor.register_ranges(((cut, cut + len(link)),))
    first = extractor.try_extract(source, 0, 1650)
    assert first is None or not cut < first[1] < cut + len(link)


@pytest.mark.parametrize("change", [(0, 2, 0), (1, 2, 1), (0, 0, 1)])
async def test_same_text_different_prompt_never_reuses_revision(
    tmp_path: Path, change: tuple[int, int, int],
) -> None:
    config = LLMConfig(model="unit")
    cache = LLMCache(tmp_path)
    text = "相邻上下文\n读数 42.0 V"
    refiner = AsyncMock()
    refiner.refine.side_effect = [
        RefinedResult(markdown="读数 42.0 V"), RefinedResult(markdown=text),
    ]
    for args, called in [((0, 2, 1), True), ((0, 2, 1), False), (change, True)]:
        i, total, overlap = args
        result, used = await Pipeline._refine_segment_with_cache(
            refiner, text, i, total, cache, config, overlap_lines=overlap,
        )
        assert used is called
        assert result.markdown == ("读数 42.0 V" if overlap else text)
    assert refiner.refine.await_count == 2


def _capture(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    message = SimpleNamespace(content="读数 42.0 V")
    choice = SimpleNamespace(finish_reason="stop", message=message)
    send = AsyncMock(return_value=SimpleNamespace(choices=[choice]))
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(acompletion=send))
    return send


@pytest.mark.usefixtures("explicit_unredacted_egress")
@pytest.mark.parametrize("margin", [-1, 0, 1])
@pytest.mark.parametrize("kind", ["body", "retry", "slide", "final", "gap", "code"])
async def test_final_envelope_and_output_are_reserved_per_slot(
    monkeypatch: pytest.MonkeyPatch, kind: str, margin: int,
) -> None:
    text = "混合文档 🧮\nint main() {return 42;}\n"
    overlap = "重叠区 " + "头" * 10
    send = _capture(monkeypatch)
    seen = []
    booked = []
    cfg = LLMConfig(model="unit", enable_prediction=True, max_chars_per_segment=4)
    refiner = BaseLLMRefiner(cfg)

    async def meter(payload: dict[str, object]) -> Count:
        # 合成槽的词表按字节计，另有首尾特殊标记。独立核对实发载荷及显式生成预留。
        seen.append(payload)
        assert set(payload) <= {"model", "prediction", "messages", "max_tokens"}
        size = len(json.dumps(payload, ensure_ascii=False).encode()) + 2
        output = payload.get("max_tokens", 128)
        assert isinstance(output, int)
        booked.append(output)
        return Count(size, size + output + GUARD + margin, output)

    monkeypatch.setattr(refiner, "_counter", lambda: meter)
    with collect() as reasons:
        rejection = margin < 0 and kind != "code"
        with pytest.raises(BudgetError) if rejection else nullcontext():
            if kind == "code":
                await CodeLLMRefiner(refiner).refine(_make_source(text))
            elif kind == "gap":
                await refiner.fill_gap(Gap("p1", "甲", "乙"), text, "续行", "p2")
            elif kind == "final":
                await refiner.final_refine(text, retry_hint="保留记录")
            else:
                ctx = RefineContext(
                    2, 3, overlap, "", retry_hint="请补全" if kind == "retry" else "",
                    is_slide=kind == "slide",
                )
                await refiner.refine(overlap + "\n" + (
                    text if kind == "slide" else "满额四字"
                ), ctx)
        assert reasons == ({"context_exceeded"} if margin < 0 else set())
    assert len(seen) == 1
    rendered = str(seen[0]["messages"])
    if kind in {"retry", "final"}:
        assert ("请补全" if kind == "retry" else "保留记录") in rendered
    if kind in {"body", "retry", "slide"}:
        assert overlap in rendered
        assert "prediction" in seen[0]
    if margin < 0:
        send.assert_not_awaited()
    else:
        send.assert_awaited_once()
        assert send.await_args is not None
        actual = send.await_args.kwargs
        assert actual["max_tokens"] == booked[0]
        assert {k: v for k, v in actual.items() if k not in {
            "num_retries", "timeout", "max_tokens",
        }} == {k: v for k, v in seen[0].items() if k != "max_tokens"}


@pytest.mark.parametrize("provider", ["local", "cloud"])
@pytest.mark.usefixtures("stub_canvas_stages")
async def test_uncertified_endpoint_keeps_document_and_reports_no_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    run = TwoBooks(monkeypatch, tmp_path, books="A", direct=True, provider=provider)
    for cls in BaseLLMRefiner, LocalLLMRefiner:
        monkeypatch.setattr(cls, "_counter", lambda _: None)
    result = await run.pipe.process_many(
        run.source, tmp_path / "out", llm=run.cfg, gpu_lock=run.scheduler.gpu_lock,
    )
    assert run.log.counts["requestA"] == run.log.counts["sampleA"] == 0
    assert "A record" in result.output_path.read_text("utf-8")
    assert "llm_context_unknown" in {w.code for w in result.warnings}
    assert "llm.context_unknown" in (tmp_path / "out/.quality_report.json").read_text()
    assert not list((tmp_path / "out").rglob("seg_*.json"))


@pytest.mark.parametrize("error", [
    "none", "small", "different", "missing", "malformed", "zero", "tools",
    "prediction", "wrong-model", "server-failure",
])
async def test_bound_service_template_and_special_tokens(  # noqa: C901
    error: str,
) -> None:
    props = {
        "total_slots": 4, "default_generation_settings": {
            "n_ctx": 117 if error == "small" else 118, "params": {"n_predict": 80},
        }, "chat_template": "test",
    }
    visits = []
    messages = [{"role": "user", "content": "原文"}]
    payload: dict[str, object] = {"model": "openai/local", "messages": messages}
    if error in ("tools", "prediction"):
        payload[error] = {}
    if error == "wrong-model":
        payload["model"] = "openai/other"

    def serve(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        visits.append(path)
        if path == "/props":
            if error == "different" and len(visits) > 1:
                props["chat_template"] = "changed"
            if error == "missing":
                props.pop("total_slots", None)
            if error == "zero":
                props["total_slots"] = 0
            return httpx.Response(200, json=props)
        if path == "/apply-template":
            assert json.loads(request.content) == {"messages": messages}
            if error == "server-failure":
                return httpx.Response(503, text="must not leak")
            return httpx.Response(200, json={"prompt": "【原文】"})
        assert path == "/tokenize"
        assert json.loads(request.content) == {
            "content": "【原文】", "add_special": True, "parse_special": True,
        }
        tokens = [2, 3, 4, 5, 6, 7] if error != "malformed" else [False]
        return httpx.Response(200, json={"tokens": tokens})

    async with httpx.AsyncClient(
        base_url="http://slot.invalid", transport=httpx.MockTransport(serve),
    ) as client:
        async def meter(body: dict[str, object]) -> Count:
            return await fixed_slot(client, "local", body)

        if error == "none":
            assert await authorize(meter, payload) == 80
            assert visits == ["/props", "/apply-template", "/tokenize", "/props"]
        else:
            with pytest.raises(BudgetError) as failure:
                await authorize(meter, payload)
            assert failure.value.code == (
                "context_exceeded" if error == "small" else "context_unknown"
            )
            assert "must not leak" not in str(failure.value)
            if error in {"tools", "prediction", "wrong-model"}:
                assert visits == []


@pytest.mark.usefixtures("stub_canvas_stages")
@pytest.mark.parametrize("stored", ["legacy", "changed"])
async def test_incompatible_evidence_still_precedes_missing_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str,
) -> None:
    from tests.pipeline.resume_cases import FIRST, SECOND, ResumeCase, install_transport

    install_transport(monkeypatch)
    case = ResumeCase(tmp_path, 1, True, fail_first=True)
    await case.run(protected=())
    path, = (p for p in case.entries() if p.name.startswith("seg_"))
    data = json.loads(path.read_bytes())
    assert data.pop("segment") == [1, 0, 1]
    if stored == "changed":
        data["segment"] = [1, 0, 0]
    path.write_text(json.dumps(data), "utf-8")
    original = case.entries()
    case.fail_first = False
    case.recognize = True
    case.seed_context = "none"
    for _ in range(2):
        codes = await case.run(protected=(FIRST, SECOND))
        assert "pii_reply_redaction_fallback" in codes
        assert not case.calls
        assert case.entries() == original


@pytest.mark.usefixtures("explicit_unredacted_egress")
async def test_abort_meter_then_retry_checks_new_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    send = _capture(monkeypatch)
    semaphore = asyncio.Semaphore(1)
    ref = BaseLLMRefiner(LLMConfig(model="retry"), semaphore=semaphore)
    ready = asyncio.Event()
    seen: list[str] = []

    async def meter(data: dict[str, object]) -> Count:
        seen.append(str(data["messages"]))
        if len(seen) == 1:
            ready.set()
            await asyncio.Future[None]()
        return Count(40, 112 if len(seen) == 2 else 111, 40)

    monkeypatch.setattr(ref, "_counter", lambda: meter)
    task = asyncio.create_task(ref.final_refine("第一份"))
    await asyncio.wait_for(ready.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not semaphore.locked()
    send.assert_not_awaited()
    await ref.final_refine("第二份")
    with pytest.raises(BudgetError):
        await ref.final_refine("第二份", retry_hint="保留单位")
    assert len(seen) == 3
    assert "保留单位" not in seen[1]
    assert "保留单位" in seen[2]
    assert not semaphore.locked()
    send.assert_awaited_once()


@pytest.mark.usefixtures("explicit_unredacted_egress")
async def test_dedicated_budget_belongs_to_the_actual_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docrestore.llm import request_budget
    from docrestore.pipeline import llama_swap
    from tests.support.llm_slot import bind_unit

    swap = llama_swap.LlamaSwap(MagicMock(), "bound")
    ref = LocalLLMRefiner(swap.config())
    ref.swap = swap
    send = _capture(monkeypatch)
    swap._loaded = True
    swap._unit = bind_unit(monkeypatch)
    captured = []

    async def read(
        client: httpx.AsyncClient, model: str, payload: dict[str, object],
    ) -> Count:
        assert swap._inference.locked()
        assert not client.trust_env
        assert not client.follow_redirects
        assert model == "bound"
        captured.append(payload)
        return Count(1000, 2144)

    monkeypatch.setattr(request_budget, "fixed_slot", read)
    await ref.final_refine("正文")
    assert send.await_args is not None
    actual = send.await_args.kwargs
    assert actual["max_tokens"] == 1112
    assert actual["base_url"] == llama_swap.BASE
    assert captured == [{"model": "openai/bound", "messages": actual["messages"]}]
    for field, other in (("base_url", "https://example.invalid/v1"),
                         ("model", "openai/other"), ("num_retries", 1)):
        with pytest.raises(BudgetError):
            await ref._call_llm({**actual, field: other})
    assert not swap._inference.locked()
    assert len(captured) == 1
    send.assert_awaited_once()
