# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""用同一份合成裁图验证多阶段精修的记录归属和私有缓存复核。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from docrestore.llm.egress_gate import CloudEgressPolicy, egress_scope
from docrestore.models import LayoutRegion, PageOCR
from docrestore.output.doc_meta_sidecar import load_doc_meta
from docrestore.output.layout_sidecar import load_doc_layout
from docrestore.output.markdown_refs import image_references
from docrestore.pipeline import pipeline as pipeline_mod
from docrestore.pipeline.config import PIIConfig, PowerPointRestoreConfig
from docrestore.privacy import document as document_mod
from docrestore.privacy import guard as guard_mod
from docrestore.privacy.ner import EntityOccurrence
from docrestore.privacy.patterns import RedactionSpan
from tests.pipeline.test_pii_early_window import (
    _ReplyContextDetector, _make_page, _review_pipeline,
)

pytestmark = pytest.mark.usefixtures("stub_canvas_stages")

_ADDRESS = "/a+b&#64;a.b"
_IMAGE = "![尾](images/0.png)"


def _page(out: Path, body: str) -> PageOCR:
    item = _make_page(out, "sample", body)
    assert item.output_dir is not None
    with Image.new("RGB", (4, 4), "green") as crop:
        crop.save(item.output_dir / "images/0.png")
    return item


def _table(first: str, second: str) -> str:
    return (
        "| 项 | 说明 |\n|---|---|\n"
        f"| 前<a hidden>甲 {_ADDRESS} 丙{first}</a>丁 | 值{second} |"
    )


@pytest.mark.parametrize(("first", "second", "revised", "accepted"), [
    (_IMAGE, "", _table("", _IMAGE), False),
    (_IMAGE, "", _table(_IMAGE.replace("尾", "头"), ""), False),
    ("", _IMAGE, _table("", _IMAGE).replace("+", ""), False),
    ("", "", _table("", "").replace("+", ""), False),
    (_IMAGE, "", _table(_IMAGE, "").replace("&#64;", "@"), True),
])
async def test_slide_table_preserves_records_and_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    first: str, second: str, revised: str, *, accepted: bool,
) -> None:
    """同一附件字节正确也可能错格，另验无图表与允许的实体改写。"""
    out = tmp_path / "out"
    source = _table(first, second)
    ppt = PowerPointRestoreConfig(enable=True, rectify=False)

    def change(text: str) -> str:
        # 按页精修收到带目录的目标。
        assert text == source.replace("images/", "sample_OCR/images/")
        return revised.replace("images/", "sample_OCR/images/")

    pipe, llm, sent, engine = _review_pipeline(
        [_page(out, source)], monkeypatch, transform=change,
    )
    llm.enable_cache = True
    for rerun in (False, True):
        engine.ocr = AsyncMock(side_effect=[_page(out, source)])
        sent.clear()
        result = await pipe.process_many(
            tmp_path, out, llm=llm, pii=PIIConfig(enable=False), ppt=ppt,
        )
        assert len(sent) == int(not rerun or not accepted)
        body = result.output_path.read_text("utf-8")
        if first or second:
            (_, path, _), = image_references(body)
            assert (out / path).read_bytes() == (
                out / "sample_OCR/images/0.png"
            ).read_bytes()
            body = body.replace(path, "images/0.png")
        assert body.strip() == (revised if accepted else source)
        codes = {w.code for w in result.warnings}
        assert ("pii_record_preservation_fallback" in codes) is not accepted
        assert bool(list(out.glob(".llm_cache/slide_*.json"))) is accepted


class _TwoStageDetector(_ReplyContextDetector):
    """分段回复多出一个名字，整篇回复才提供来源姓名的识别线索。"""

    added = "穹沄澜"

    def detect(self, text: str) -> tuple[list[str], list[str]]:
        return [text[m.start:m.end] for m in self.detect_occurrences(text)], []

    def detect_occurrences(self, text: str) -> tuple[EntityOccurrence, ...]:
        hits = super().detect_occurrences(text)
        start = text.find(self.added)
        if self.active and start >= 0:
            extra = EntityOccurrence(start, start + len(self.added), "person_name")
            return (*hits, extra)
        return hits


@pytest.mark.parametrize("refresh", [True, False])
@pytest.mark.parametrize("equivalent", [True, False])
async def test_old_final_evidence_survives_rejected_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, equivalent: bool, refresh: bool,
) -> None:
    """保真拒绝和命中后重写都不能让下次复核失去原整篇键。"""
    detector = _TwoStageDetector()
    monkeypatch.setattr(guard_mod, "get_detector", lambda _: detector)
    monkeypatch.setattr(document_mod, "get_detector", lambda _: detector)
    out = tmp_path / "out"
    body = f"## {detector.name}\n\nNotes.\n\n{_table(_IMAGE, '')}"
    prior = "/a+b@a.b" if equivalent else _ADDRESS.replace("+", "")

    def page() -> PageOCR:
        item = _page(out, body)
        item.layout_regions = [LayoutRegion((0, 0, 200, 20), "text", detector.name)]
        return item

    def historical(text: str) -> str:
        if detector.active:
            return text
        if len(sent) == 1:
            reply = text.replace(_ADDRESS, prior)
            return f"{reply}\n\n{detector.added}" if refresh else reply
        return f"{text}\n\n{detector.clue}"

    pipe, llm, sent, engine = _review_pipeline(
        [page()], monkeypatch, transform=historical,
    )
    llm.enable_cache = llm.enable_final_refine = True
    pii = PIIConfig(enable=True, redact_person_name=True, redact_org_name=False)
    with monkeypatch.context() as old:
        # 等价组从生成、写入到复核均使用实际判定。仅坏段样本需模拟旧版误放。
        if not equivalent:
            old.setattr(
                pipeline_mod, "_preserves_protected_records", lambda *a, **k: True,
            )
            old.setattr(pipeline_mod, "_preserves_document", lambda *a, **k: True)
        await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    assert len(sent) == 2
    assert _ADDRESS in sent[0][1]
    assert prior in sent[1][1]
    assert (detector.added in sent[1][1]) is refresh
    folder = out / ".llm_cache_private_v2"
    before = {p: p.read_bytes() for p in folder.rglob("*.json")}
    assert len(before) == 2
    detector.active = True
    for _ in range(3):
        engine.ocr = AsyncMock(side_effect=[page()])
        sent.clear()
        result = await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
        assert not sent
        assert {p: p.read_bytes() for p in folder.rglob("*.json")} == before
        layout = load_doc_layout(out)
        assert layout is not None
        assert detector.name not in str(layout)
        assert detector.added not in str(layout)
        for text in (result.markdown, result.output_path.read_text("utf-8")):
            assert detector.name not in text
            assert detector.clue not in text
            assert pii.person_name_placeholder in text
            assert detector.added not in text
            assert (prior if equivalent and not refresh else _ADDRESS) in text
        meta = load_doc_meta(out)
        assert meta is not None
        for warnings in (result.warnings, meta.warnings):
            codes = {item.code for item in warnings}
            assert "pii_reply_redaction_fallback" in codes
            assert ("pii_record_preservation_fallback" in codes) is not equivalent


class _SplitEvidenceDetector(_ReplyContextDetector):
    """两条证据依赖不同的语境，单次检测不能同时找全。"""

    first = "Mindy Grale"
    first_clue = "joined the meeting"

    def detect(self, text: str) -> tuple[list[str], list[str]]:
        return [text[m.start:m.end] for m in self.detect_occurrences(text)], []

    def detect_occurrences(self, text: str) -> tuple[EntityOccurrence, ...]:
        if not self.active or self.clue in text:
            return super().detect_occurrences(text)
        start = text.find(self.first)
        if self.first_clue in text and start >= 0:
            return (EntityOccurrence(start, start + len(self.first), "person_name"),)
        return ()


def test_final_evidence_requires_alignment_for_both_drafts() -> None:
    """唯一同名也不能替代逐字对应、完整词边界和已核验稿件。"""
    name = _ReplyContextDetector.name
    anchor = "unchanged paragraph from the source"
    line = f"{_ADDRESS.replace('&#64;', '@')} {name}"
    source = f"{_ADDRESS} {name}\n{anchor}"
    draft = f"{line}\n{anchor}"
    edit = RedactionSpan(line.index(name), len(line), "person_name", "[姓名]")
    policy = CloudEgressPolicy(reply_source_edits=[(line, edit)])
    with egress_scope(policy):
        assert pipeline_mod._protect_reply_source(
            source, checked_draft=draft,
        ) == source.replace(name, edit.placeholder)
        for original, reviewed in (
            (source, ""), (source, draft + f"\n{name}"),
            (f"{anchor}\n{_ADDRESS} {name}", draft),
            (source.replace(name, name + "X"), draft),
            (draft.replace(name, name + "X"), draft),
            (draft.replace(name, name + "X"), ""),
        ):
            with pytest.raises(
                pipeline_mod.PrivateProcessingFailure,
                match="pii_reply_mapping_ambiguous",
            ):
                pipeline_mod._protect_reply_source(original, checked_draft=reviewed)


@pytest.mark.parametrize("shape", ["table", "before", "after", "duplicate"])
@pytest.mark.parametrize("rewrite", [True, False])
async def test_final_evidence_maps_between_checked_drafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, *, rewrite: bool,
) -> None:
    """同行另一处改写不应切断来源定位，重复姓名仍须拒绝。"""
    detector = _ReplyContextDetector()
    monkeypatch.setattr(guard_mod, "get_detector", lambda _: detector)
    monkeypatch.setattr(document_mod, "get_detector", lambda _: detector)
    out = tmp_path / "out"
    name = detector.name
    link = f"前<a hidden>甲 {_ADDRESS} 丙{_IMAGE}</a>丁"
    if shape in {"table", "duplicate"}:
        body = "## Notes\n\n" + _table(_IMAGE, "").replace("值", name)
        if shape == "duplicate":
            body += f"\n\nThe {name} protocol."
    else:
        title = f"{link} — {name}" if shape == "before" else f"{name} — {link}"
        body = f"## {title}\n\nNotes."
    target = _ADDRESS.replace("&#64;", "@") if rewrite else _ADDRESS

    def page() -> PageOCR:
        item = _page(out, body)
        item.layout_regions = [LayoutRegion((0, 0, 200, 20), "text", name)]
        return item

    def refine(text: str) -> str:
        if len(sent) == 1:
            return text.replace(_ADDRESS, target)
        return f"{text}\n\n{detector.clue}"

    pipe, llm, sent, engine = _review_pipeline([page()], monkeypatch, transform=refine)
    llm.enable_cache = llm.enable_final_refine = True
    llm.enable_gap_fill = False
    pii = PIIConfig(enable=True, redact_person_name=True, redact_org_name=False)
    await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    assert len(sent) == 2
    assert target in sent[1][1]
    folder = out / ".llm_cache_private_v2"
    before = {p: p.read_bytes() for p in folder.rglob("*.json")}
    assert len(before) == 2
    detector.active = True
    for _ in range(2):
        sent.clear()
        engine.ocr = AsyncMock(side_effect=[page()])
        if shape == "duplicate":
            with pytest.raises(
                pipeline_mod.PrivateProcessingFailure,
                match="pii_reply_mapping_ambiguous",
            ):
                await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
        else:
            result = await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
            layout = load_doc_layout(out)
            assert layout is not None
            assert layout.pages[0].blocks[0].text == pii.person_name_placeholder
            for text in (result.markdown, result.output_path.read_text("utf-8")):
                assert name not in text
                assert detector.clue not in text
                assert target in text
                assert pii.person_name_placeholder in text
        assert not sent
        assert {p: p.read_bytes() for p in folder.rglob("*.json")} == before


@pytest.mark.parametrize("clue_segment", [1, 2])
@pytest.mark.parametrize(("overlap", "repeat", "same_line"), [
    (0, False, False), (0, True, False), (1, False, False), (1, True, False),
    (0, False, True),
])
async def test_complete_cache_reviews_both_names_before_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clue_segment: int, overlap: int,
    *, repeat: bool, same_line: bool,
) -> None:
    """首段或拼接后发现第一处证据，都必须再从旧整篇回复复核另一处。"""
    detector = _SplitEvidenceDetector()
    monkeypatch.setattr(guard_mod, "get_detector", lambda _: detector)
    monkeypatch.setattr(document_mod, "get_detector", lambda _: detector)
    out = tmp_path / "out"
    first, second = detector.first, detector.name
    # 让第一段实际切在姓名后，开启重叠时下段首行正是同一个姓名。
    prefix = "\n".join(f"line {i} discussion about home." for i in range(46))
    titles = "\n\n## Repeat\n\nX1\n\n## Repeat\n\nX2." if repeat else ""
    pair = f"{first} and {second}"
    names = f"{pair}\n\n## Follow" if same_line else f"{first}\n\n## {second}"
    body = f"{prefix}\n\n{names}\n\nNotes.{titles}\n\n{_table(_IMAGE, '')}"

    def page() -> PageOCR:
        item = _page(out, body)
        item.layout_regions = [
            LayoutRegion((0, top, 200, top + 20), "text", value)
            for top, value in ([(0, pair)] if same_line else [(0, first), (30, second)])
        ]
        return item

    def echo(text: str) -> str:
        if detector.active:
            return text
        if len(sent) == clue_segment:
            if clue_segment == 2 and overlap:
                text = text.removeprefix(first + "\n")
            return f"{text}\n\n{detector.first_clue}\n"
        if len(sent) == 3:
            return f"{text}\n\n{detector.clue}"
        return text

    pipe, llm, sent, engine = _review_pipeline(
        [page()], monkeypatch, transform=echo, overlap_lines=overlap,
    )
    llm.enable_cache = llm.enable_final_refine = True
    llm.enable_gap_fill = False
    pii = PIIConfig(enable=True, redact_person_name=True, redact_org_name=False)
    ppt = PowerPointRestoreConfig(enable=False, rectify=False)
    await pipe.process_many(tmp_path, out, llm=llm, pii=pii, ppt=ppt)
    assert first in sent[0][1]
    assert (second in sent[0][1]) is same_line
    assert (first in sent[1][1]) is bool(overlap)
    assert (second in sent[1][1]) is not same_line
    assert detector.first_clue in sent[2][1]
    folder = out / ".llm_cache_private_v2"
    before = {p: p.read_bytes() for p in folder.rglob("*.json")}
    assert sum(p.name.startswith("seg_") for p in before) == 2
    final, = folder.rglob("final_*.json")
    assert detector.clue in final.read_text("utf-8")
    detector.active = True
    for _ in range(3):
        sent.clear()
        engine.ocr = AsyncMock(side_effect=[page()])
        result = await pipe.process_many(tmp_path, out, llm=llm, pii=pii, ppt=ppt)
        assert not sent
        layout = load_doc_layout(out)
        assert layout is not None
        saved = result.output_path.read_text("utf-8")
        for text in (result.markdown, saved, str(layout)):
            assert first not in text
            assert second not in text
        assert result.markdown.count(pii.person_name_placeholder) == 2
        if same_line:
            placeholder = pii.person_name_placeholder
            expected = pair.replace(first, placeholder).replace(second, placeholder)
            assert expected in saved
            assert [block.text for block in layout.pages[0].blocks] == [expected]
        assert {p: p.read_bytes() for p in folder.rglob("*.json")} == before
        assert "pii_reply_redaction_fallback" in {w.code for w in result.warnings}
