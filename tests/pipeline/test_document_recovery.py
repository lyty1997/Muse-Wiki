# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""同一批合法编辑、误删和混合回复贯穿分段、整稿、重试和旧缓存。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from docrestore.llm.cache import LLMCache
from docrestore.models import MergedDocument, RefinedResult
from docrestore.pipeline.config import CustomWord, PIIConfig
from docrestore.pipeline.pipeline import _preserves_document
from docrestore.pipeline.quality_report import QualityReport
from tests.pipeline.test_document_cleanup import _evidence, _parts
from tests.pipeline.test_pii_early_window import _make_page, _report, _review_pipeline
from tests.recovery.bench import Refinement

pytestmark = pytest.mark.usefixtures("stub_canvas_stages")
_BODY = "请保留原始读数。"
_BOLD = f"**{_BODY}**"
_LAST = "流量：36 mL"
_SOURCE = f"操作步骤\n\n{_BODY}\n\n流量：12 mL\n\n{_LAST}"
_REPORT = "llm.source_rollback"


def _reply(text: str, mode: str) -> str:
    if mode in {"valid", "mixed"}:
        text = text.replace(_BODY, _BOLD)
    if mode in {"invalid", "mixed"}:
        text = text.replace("\n\n" + _LAST, "")
    return text


@pytest.mark.parametrize("phase", ["segment", "final", "retry"])
@pytest.mark.parametrize("mode", ["valid", "mixed", "invalid"])
async def test_independent_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, mode: str,
) -> None:
    out = tmp_path / "out"
    source = _SOURCE
    if phase == "retry":
        source = "## 记录\n\n前言\n\n## 记录\n\n" + source
    page = _make_page(out, "p1", source)
    at = {"segment": 1, "final": 2, "retry": 3}[phase]

    def reply(text: str) -> str:
        return _reply(text, mode) if len(sent) == at else text

    pipe, llm, sent, _ = _review_pipeline([page], monkeypatch, transform=reply)
    llm.enable_cache = llm.enable_final_refine = True
    await pipe.process_many(tmp_path, out, llm=llm, pii=PIIConfig())
    assert len(sent) == (3 if phase == "retry" else 2)
    if phase == "retry":
        assert "重试调用" in sent[-1][0]
    expected = source if mode == "invalid" else source.replace(_BODY, _BOLD)
    assert _parts(out, 1) == [expected]
    if phase == "segment":
        assert expected in sent[1][1]
        assert expected in sent[1][0]
    cache = out / ".llm_cache"
    for name, prefix in [("segment", "seg"), ("final", "final")]:
        assert len(list(cache.rglob(prefix + "_*.json"))) == int(
            phase != name or mode == "valid"
        )
    evidence = _evidence(out, _REPORT)
    if mode == "valid":
        assert not evidence
        return
    [entry] = evidence
    assert entry["phase"] == phase
    assert entry["reason"]
    assert entry["whole"] is (mode == "invalid")
    assert entry["kept_count"] == int(mode == "mixed")
    assert entry["restored_count"] == 1
    assert all(s not in json.dumps(entry, ensure_ascii=False) for s in [_BODY, _LAST])
    if mode == "mixed":
        for key, value in [("kept", _BODY), ("restored", _LAST)]:
            ranges = entry[key]
            assert isinstance(ranges, list)
            [span] = ranges
            assert sent[at - 1][1][slice(*span)] == value


@pytest.mark.parametrize("kind", ["seg", "final"])
@pytest.mark.parametrize("mode", ["valid", "mixed", "invalid"])
async def test_recheck_disk_cache_without_extra_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, mode: str,
) -> None:
    out = tmp_path / "out"
    page = _make_page(out, "p1", _SOURCE)
    pipe, llm, sent, engine = _review_pipeline([page], monkeypatch)
    llm.enable_cache = True
    llm.enable_final_refine = kind == "final"
    await pipe.process_many(tmp_path, out, llm=llm, pii=PIIConfig())
    [path] = (out / ".llm_cache").rglob(f"{kind}_*.json")
    payload = json.loads(path.read_bytes())
    payload["markdown"] = _reply(payload["markdown"], mode)
    path.write_text(json.dumps(payload), encoding="utf-8")
    engine.ocr = AsyncMock(return_value=_make_page(out, "p1", _SOURCE))
    sent.clear()
    await pipe.process_many(tmp_path, out, llm=llm, pii=PIIConfig())
    assert not sent
    expected = _SOURCE if mode == "invalid" else _SOURCE.replace(_BODY, _BOLD)
    assert _parts(out, 1) == [expected]
    assert path.exists() is (mode == "valid")
    evidence = _evidence(out, _REPORT)
    assert len(evidence) == int(mode != "valid")
    if evidence:
        assert evidence[0]["phase"] == ("segment" if kind == "seg" else "final_cache")
        assert evidence[0]["whole"] is (mode == "invalid")


@pytest.mark.parametrize("phase", ["segment", "final", "retry"])
async def test_protected_input_is_never_patched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    word = "合成代号"
    out = tmp_path / "out"
    prefix = "## 记录\n\n序言\n\n## 记录\n\n" if phase == "retry" else ""
    source = prefix + word + "\n\n" + _SOURCE
    at = {"segment": 1, "final": 2, "retry": 3}[phase]

    def reply(text: str) -> str:
        return _reply(text, "mixed") if len(sent) == at else text

    pipe, llm, sent, _ = _review_pipeline(
        [_make_page(out, "p1", source)], monkeypatch, transform=reply,
    )
    llm.enable_cache = llm.enable_final_refine = True
    pii = PIIConfig(
        enable=True, redact_person_name=False, redact_org_name=False,
        custom_sensitive_words=[CustomWord(word=word, code="通用名称")],
    )
    result = await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    plain = result.output_path.read_text("utf-8")
    assert len(sent) == (3 if phase == "retry" else 2)
    assert _BOLD not in plain
    assert _SOURCE in plain
    assert "通用名称" in plain
    assert word not in str(sent) + plain
    for path in (out / ".llm_cache_private_v2").rglob("*.json"):
        assert word not in path.read_text("utf-8")
    [entry] = _evidence(out, _REPORT)
    assert entry["whole"] is True
    assert entry["reason"] == "protected"
    assert word not in str(entry)
    assert _BODY not in str(entry)


async def test_cross_stage_rejection_keeps_verified_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """分段合法恢复标题，终稿单看可采纳，合到最初来源后无法证明，保留核验过的整稿。"""
    out = tmp_path / "out"
    draft = "## " + _SOURCE
    proposed = draft + "\n\n新增段落"
    assert _preserves_document(_SOURCE, draft, None, protected=False)
    assert _preserves_document(draft, proposed, None, protected=False)
    assert not _preserves_document(_SOURCE, proposed, None, protected=False)

    def reply(text: str) -> str:
        if draft in text:
            return text.replace(draft, proposed)
        return text.replace(_SOURCE, draft)

    pipe, llm, sent, engine = _review_pipeline(
        [_make_page(out, "p1", _SOURCE)], monkeypatch, transform=reply,
    )
    llm.enable_cache = llm.enable_final_refine = True
    for calls in (2, 1):
        sent.clear()
        engine.ocr = AsyncMock(return_value=_make_page(out, "p1", _SOURCE))
        await pipe.process_many(tmp_path, out, llm=llm, pii=PIIConfig())
        assert len(sent) == calls
        assert draft in sent[-1][1]
        assert _parts(out, 1) == [draft]
        assert not list((out / ".llm_cache").rglob("final_*.json"))
        assert len(list((out / ".llm_cache").rglob("seg_*.json"))) == 1
        [entry] = _evidence(out, _REPORT)
        assert entry["phase"] == "publish"
        assert entry["reason"] == "verified_draft"
        assert entry["whole"] is True


@pytest.mark.parametrize("other", [
    _BODY, "[引用][a]\n\n[a]: images/a.jpg", "[未定引用]", "![图](images/a.png)",
    "<table><tr><td>数据</td></tr></table>", "a|b\n---|---\n1|2",
    "~~~\n示例\n~~~", "> 引用", "<div hidden>\n\n文字\n\n</div>", "第三段\n续行",
])
async def test_ambiguous_mixed_edits_restore_entire_input(
    tmp_path: Path, other: str,
) -> None:
    source = other + "\n\n" + _SOURCE
    run = Refinement(tmp_path)
    try:
        damaged = other + "\n\n" + _reply(_SOURCE, "mixed")
        assert await run.apply(source, damaged) == source
    finally:
        await run.pipeline.shutdown()


@pytest.mark.parametrize("kind", ["seg", "final"])
@pytest.mark.parametrize("private", [False, True])
async def test_cache_refusal_never_replays_or_resends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, *, private: bool,
) -> None:
    out = tmp_path / "out"
    original = _SOURCE.replace("操作步骤", "合成代号")
    expected = original.replace("合成代号", "通用名称") if private else original
    pipe, llm, sent, engine = _review_pipeline(
        [_make_page(out, "p1", original)], monkeypatch,
    )
    llm.enable_cache = True
    llm.enable_final_refine = kind == "final"
    pii = PIIConfig(
        enable=private, redact_person_name=False, redact_org_name=False,
        custom_sensitive_words=[CustomWord(word="合成代号", code="通用名称")],
    )
    await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    folder = out / (".llm_cache_private_v2" if private else ".llm_cache")
    [path] = folder.rglob(f"{kind}_*.json")
    data = json.loads(path.read_bytes())
    if private:
        assert "合成代号" not in str(sent) + str(data)
    content = data["markdown"]
    if isinstance(content, list):
        data["markdown"] = [
            _reply(v, "mixed") if isinstance(v, str) else v for v in content
        ]
    else:
        data["markdown"] = _reply(content, "mixed")
    # 旧磁盘内容可能与当前写入契约不同；标为截断的回复不能得到局部编辑权限。
    data["truncated"] = not private
    path.write_text(json.dumps(data), encoding="utf-8")
    sent.clear()
    engine.ocr = AsyncMock(return_value=_make_page(out, "p1", original))
    result = await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    assert not sent
    assert result.output_path.read_text("utf-8").strip() == expected
    [entry] = _evidence(out, _REPORT)
    assert entry["whole"] is True
    assert entry["reason"] == ("protected" if private else "truncated_cache")
    assert not path.exists()


@pytest.mark.parametrize("attempt", ["first", "retry"])
async def test_no_reply_excerpts_in_failure_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, attempt: str,
) -> None:
    run = Refinement(tmp_path)
    doc = MergedDocument(markdown=_SOURCE, images=[], gaps=[])
    hint = "再次检查" if attempt == "retry" else ""
    try:
        run.model.final_refine.side_effect = ValueError(_BODY)
        delivered, _ = await run.pipeline._final_refine(
            run.model, doc, tmp_path, _report, run.cache, run.config, retry_hint=hint,
        )
        assert delivered == doc
        assert _BODY not in caplog.text
        assert "ValueError" in caplog.text
        run.model.final_refine.side_effect = None
        run.model.final_refine.return_value = RefinedResult(
            markdown=_reply(_SOURCE, "mixed"),
        )
        delivered, _ = await run.pipeline._final_refine(
            run.model, doc, tmp_path, _report, run.cache, run.config, retry_hint=hint,
        )
        assert delivered == replace(doc, markdown=_SOURCE.replace(_BODY, _BOLD))
    finally:
        await run.pipeline.shutdown()


async def test_cancelled_final_isolated_from_concurrent_publication(
    tmp_path: Path,
) -> None:
    run = Refinement(tmp_path)
    entered = asyncio.Event()
    resume = asyncio.Event()
    other = _SOURCE.replace("操作步骤", "另一份文档")
    cache = LLMCache(tmp_path / "shared")
    first, second = QualityReport(), QualityReport()

    async def reply(text: str, **_: object) -> RefinedResult:
        if text == _SOURCE:
            entered.set()
            await resume.wait()
            return RefinedResult(markdown=_reply(text, "mixed"))
        return RefinedResult(markdown=_reply(text, "valid"))

    async def publish(text: str, quality: QualityReport) -> str:
        value, _ = await run.pipeline._final_refine(
            run.model, MergedDocument(markdown=text, images=[], gaps=[]),
            tmp_path, _report, cache, run.config, quality=quality,
        )
        return value.markdown

    run.model.final_refine.side_effect = reply
    task = asyncio.create_task(publish(_SOURCE, first))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert await publish(other, second) == _reply(other, "valid")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not first.issues
        resume.set()
        assert await publish(_SOURCE, first) == _reply(_SOURCE, "valid")
        assert await publish(other, second) == _reply(other, "valid")
        assert not second.issues
        assert [issue.code for issue in first.issues] == [_REPORT]
        assert run.model.final_refine.await_count == 3
        [only] = (tmp_path / "shared").glob("final_*.json")
        assert json.loads(only.read_bytes())["markdown"] == _reply(other, "valid")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await run.pipeline.shutdown()


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
async def test_page_assignment_and_exact_ranges(
    tmp_path: Path, ending: str, order: tuple[str, str],
) -> None:
    first, second = [f"<!-- page: {page}.jpg -->" for page in order]
    sep = ending * 2
    pages = [page + ".jpg" for page in order]
    raw = _SOURCE.replace("\n", ending)
    source = sep.join([first, "第一段😀", second, raw])
    run = Refinement(tmp_path)
    try:
        candidate = source.replace("第一段😀", "**第一段😀**").replace(_BODY, _BOLD)
        damaged = candidate.removesuffix(sep + _LAST)
        assert await run.apply(source, damaged, pages) == candidate
        moved = damaged.replace(second + sep + "操作步骤", "操作步骤" + sep + second)
        assert await run.apply(source, moved, pages) == source
        assert await run.apply(source, damaged.replace(second, first), pages) == source
        lost = damaged.replace(_BOLD, "")
        restored = source.replace("第一段😀", "**第一段😀**")
        assert await run.apply(source, lost, pages) == restored
    finally:
        await run.pipeline.shutdown()
