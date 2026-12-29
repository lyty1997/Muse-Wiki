# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: Apache-2.0

"""用同一份合成裁图验证多阶段精修的记录归属和私有缓存复核。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from docrestore.models import LayoutRegion, PageOCR
from docrestore.output.doc_meta_sidecar import load_doc_meta
from docrestore.output.layout_sidecar import load_doc_layout
from docrestore.output.markdown_refs import image_references
from docrestore.pipeline import pipeline as pipeline_mod
from docrestore.pipeline.config import PIIConfig, PowerPointRestoreConfig
from docrestore.privacy import document as document_mod
from docrestore.privacy import guard as guard_mod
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


@pytest.mark.parametrize("equivalent", [True, False])
async def test_old_final_evidence_survives_rejected_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, equivalent: bool,
) -> None:
    """真实写入两层缓存。只在建样本时模拟旧判定，整篇键必须来自旧段的实际改写。"""
    detector = _ReplyContextDetector()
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
            return text.replace(_ADDRESS, prior)
        return f"{text}\n\n{detector.clue}"

    pipe, llm, sent, engine = _review_pipeline(
        [page()], monkeypatch, transform=historical,
    )
    llm.enable_cache = llm.enable_final_refine = True
    pii = PIIConfig(enable=True, redact_person_name=True, redact_org_name=False)
    with monkeypatch.context() as old:
        old.setattr(pipeline_mod, "_preserves_protected_records", lambda *a, **k: True)
        old.setattr(pipeline_mod, "_preserves_document", lambda *a, **k: True)
        await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    assert len(sent) == 2
    assert _ADDRESS in sent[0][1]
    assert prior in sent[1][1]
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
        for text in (result.markdown, result.output_path.read_text("utf-8")):
            assert detector.name not in text
            assert detector.clue not in text
            assert pii.person_name_placeholder in text
            assert (prior if equivalent else _ADDRESS) in text
        meta = load_doc_meta(out)
        assert meta is not None
        for warnings in (result.warnings, meta.warnings):
            codes = {item.code for item in warnings}
            assert "pii_reply_redaction_fallback" in codes
            assert ("pii_record_preservation_fallback" in codes) is not equivalent
