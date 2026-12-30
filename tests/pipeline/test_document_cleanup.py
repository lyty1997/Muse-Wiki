# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""精修只能按来源位置消除冗余。相同文字或模型回复不构成许可。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from docrestore.models import LayoutRegion, PageOCR, TextLine
from docrestore.output.layout_sidecar import load_doc_layout
from docrestore.output.renderer import ANCHORED_DOCUMENT_FILENAME, aligned_page_starts
from docrestore.pipeline.config import CustomWord, PIIConfig
from docrestore.pipeline.rate_controller import RateController
from tests.pipeline.test_pii_early_window import _make_page, _review_pipeline

pytestmark = pytest.mark.usefixtures("stub_canvas_stages")
_HEAD = "操作手册"
_FOOT = "内部资料"
_LOOP = "按顺序记录结果"
_PROOF = "llm.source_cleanup"
_REVIEW = "llm.source_cleanup_review"


def _sheet(
    out: Path, number: int, blocks: list[tuple[str, str, int]],
) -> PageOCR:
    """每页不同像素，显式指定文字的物理位置。"""
    page = _make_page(out, f"p{number}", "\n\n".join(text for _, text, _ in blocks))
    with Image.new("RGB", page.image_size, (number, 100, 200)) as image:
        image.save(page.image_path, format="PNG")
    page.ocr_input_sha256 = page.geometry_sha256 = hashlib.sha256(
        page.image_path.read_bytes(),
    ).hexdigest()
    page.layout_regions = [
        LayoutRegion((30, y, 320, y + 22), label, value)
        for label, value, y in blocks
    ]
    return page


def _evidence(out: Path, code: str) -> list[dict[str, object]]:
    report = json.loads((out / ".quality_report.json").read_text("utf-8"))
    return [i["metadata"] for i in report["issues"] if i["code"] == code]


def _parts(out: Path, count: int) -> list[str]:
    plain = (out / "document.md").read_text("utf-8")
    preview = (out / ANCHORED_DOCUMENT_FILENAME).read_text("utf-8")
    starts = aligned_page_starts(plain, preview)
    assert len(starts) == count
    assert [name for _, name in starts] == [f"p{i}.jpg" for i in range(1, count + 1)]
    offsets = [start for start, _ in starts] + [len(plain)]
    return [plain[x:y].strip() for x, y in zip(offsets[:-1], offsets[1:], strict=True)]


@pytest.mark.parametrize("mode", [
    "echo", "partial", "segment", "final", "wrong", "retry",
])
async def test_template_is_scoped_to_physical_occurrence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    out = tmp_path / "out"
    title = "## 核对\n\n" if mode == "retry" else ""
    expected = [
        f"{title}正文甲\n\n{_FOOT}\n\n结尾甲", f"{title}正文乙\n\n{_FOOT}\n\n结尾乙",
    ]

    def pages() -> list[PageOCR]:
        return [
            _sheet(out, i, [
                ("header", _HEAD, 10 + i),
                *([("paragraph_title", "## 核对", 55)] if title else []),
                ("text", f"正文{tag}", 120), ("text", _FOOT, 220),
                ("text", f"结尾{tag}", 330), ("footer", _FOOT, 560 + i),
            ])
            for i, tag in enumerate("甲乙", 1)
        ]

    def respond(text: str) -> str:
        if mode == "partial" and len(sent) == 1:
            return text.replace(f"{_HEAD}\n\n", "")
        if mode == "segment" and len(sent) == 1:
            for body in expected:
                text = text.replace(f"{_HEAD}\n\n{body}\n\n{_FOOT}", body)
        if mode == "final" and len(sent) == 2:
            assert _HEAD not in text
            assert text.count(_FOOT) == 2
        if mode == "wrong":
            return text.replace(_FOOT, "")
        if mode == "retry" and "重试调用" in sent[-1][0]:
            return text.replace(expected[1], "")
        return text

    pipe, llm, sent, engine = _review_pipeline(pages(), monkeypatch, transform=respond)
    llm.enable_cache = llm.enable_final_refine = True
    for warm in (False, True):
        inputs = pages()
        originals = [p.raw_text for p in inputs]
        sent.clear()
        engine.ocr = AsyncMock(side_effect=inputs)
        result = await pipe.process_many(
            tmp_path, out, llm=llm, pii=PIIConfig(enable=False),
        )
        assert _parts(out, 2) == expected
        assert [p.raw_text for p in inputs] == originals
        layout = load_doc_layout(out)
        assert layout is not None
        assert all(p.blocks[-1].text == _FOOT for p in layout.pages)
        evidence = _evidence(out, _PROOF)
        assert [entry["count"] for entry in evidence] == [2, 2]
        assert _FOOT not in json.dumps(evidence, ensure_ascii=False)
        rejected = any("preservation" in w.code for w in result.warnings)
        assert rejected is (mode in {"wrong", "retry"})
        _check_requests(mode, sent, warm=warm)


def _check_requests(mode: str, sent: list[tuple[str, str]], *, warm: bool) -> None:
    for prompt, _ in sent:
        assert "按原位置保留每次出现的内容" in prompt
        assert "重复的标题必须合并" not in prompt
        assert "删除重复页眉页脚" not in prompt
    if mode == "retry":
        assert len(sent) == (1 if warm else 3)
        assert "重试调用" in sent[-1][0]
    elif mode != "wrong":
        # 一次删掉两页的模板后行数从 21 降到 13，收齐证据前仍要执行截断保护。
        expected = 3 if mode == "segment" else 2
        assert len(sent) == (0 if warm else expected)
        if not warm and mode == "segment":
            assert "重试调用" in sent[1][0]
            assert "截断" in sent[1][0]
            assert sent[1][1] == sent[0][1]
    if not warm:
        assert _HEAD not in sent[-1][1]
        assert sent[-1][1].count(_FOOT) == 2


@pytest.mark.parametrize("reason", [
    "role", "shift", "value", "number", "field", "hidden", "missing", "headline",
])
async def test_refuse_unconfirmed_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    out = tmp_path / "out"
    tail = {
        "number": "样品 12 mL", "field": "签字：甲", "headline": "## 内部资料",
        "hidden": "<span hidden>内部资料</span>",
    }.get(reason, _FOOT)
    pages = [
        _sheet(out, i, [
            ("text", "正文" + str(i), 125),
            ("text" if reason == "role" else "footer",
             tail + "甲" if reason == "value" and i == 2 else tail,
             345 if reason == "shift" and i == 2 else 570),
        ]) for i in (1, 2)
    ]
    if reason == "missing":
        pages[1].layout_regions = []
    pipe, llm, _, _ = _review_pipeline(
        pages, monkeypatch, transform=lambda text: text.replace(tail, ""),
    )
    result = await pipe.process_many(
        tmp_path, out, llm=llm, pii=PIIConfig(enable=False),
    )
    assert _parts(out, 2) == [page.raw_text for page in pages]
    assert not _evidence(out, _PROOF)
    assert any("preservation" in w.code for w in result.warnings)
    if reason not in {"role", "missing"}:
        assert len(_evidence(out, _REVIEW)) == 2


@pytest.mark.parametrize("case", ["physical", "independent", "unknown", "conflict"])
async def test_physical_repeat_and_independent_paragraphs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    out = tmp_path / "out"
    lines = ["开始测量", _LOOP, _LOOP, _LOOP, "记录完毕"]
    page = _sheet(out, 1, [
        ("text", text, 110 if case != "independent" and text == _LOOP else 50 + i * 60)
        for i, text in enumerate(lines)
    ])
    if case in {"physical", "conflict"}:
        page.text_lines = [TextLine((30, 110, 320, 132), _LOOP, 0.97)]
    if case == "conflict":
        page.text_lines.append(TextLine((30, 116, 320, 129), "不同记录", 0.95))
    pipe, llm, _, _ = _review_pipeline([page], monkeypatch)
    await pipe.process_many(tmp_path, out, llm=llm, pii=PIIConfig(enable=False))
    expected = [lines[0], _LOOP, lines[-1]] if case == "physical" else lines
    assert _parts(out, 1) == ["\n\n".join(expected)]
    assert page.raw_text == "\n\n".join(lines)
    assert len(page.layout_regions) == 5
    records = _evidence(out, _PROOF)
    assert [r["count"] for r in records] == ([2] if case == "physical" else [])
    if case != "physical":
        assert _evidence(out, "cleaner.paragraph_repeat_review")
    if case in {"unknown", "conflict"}:
        assert [r["count"] for r in _evidence(out, _REVIEW)] == [2]


async def test_accepted_overlap_is_counted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = tmp_path / "out"
    front = "需要保留的第一行材料说明"
    back = "需要保留的第二行材料说明"
    pages = [
        _make_page(out, "p1", f"开始\n{front}\n{back}"),
        _make_page(out, "p2", f"{front}\n{back}\n结束"),
    ]
    pipe, llm, _, _ = _review_pipeline([*pages], monkeypatch)
    result = await pipe.process_many(
        tmp_path, out, llm=llm, pii=PIIConfig(enable=False),
    )
    clean = result.output_path.read_text("utf-8")
    assert pages[1].source_overlap_before == 2
    assert clean.count(front) == clean.count(back) == 1
    assert "开始" in clean
    assert "结束" in clean
    assert [r["matched_lines"] for r in _evidence(out, "merger.overlap_applied")] == [2]


@pytest.mark.parametrize("case", [
    "stale_body", "drift", "disabled", "same_body", "intersect", "pii", "identical",
])
async def test_same_edges_need_independent_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    out = tmp_path / "out"
    names = ("代号丙", "代号丁")
    pages = [
        _sheet(out, i, [
            ("header", _HEAD, 8 + (7 * i if case == "drift" else 0)),
            # 避免归并器先按相邻整页重拍移除完全相同的下一页。
            *([("paragraph_title", f"## 章节{i}", 84)] if case == "same_body" else []),
            ("text", "主体" if case == "same_body" else f"数据{i}", 130),
            ("text", names[(i - 1) % 2] if case == "pii" else "独立正文", 250),
        ]) for i in range(1, 4 if case == "drift" else 3)
    ]
    if case == "stale_body":
        for page in pages:
            page.layout_regions[1].content = "未出现在本页" + page.image_path.stem
    if case == "intersect":
        pages[0].layout_regions[1].bbox = (30, 20, 320, 142)
    if case == "identical":
        pages[1].image_path.write_bytes(pages[0].image_path.read_bytes())
        pages[1].ocr_input_sha256 = pages[1].geometry_sha256 = pages[0].geometry_sha256
    pii = PIIConfig(
        enable=case == "pii", redact_person_name=False, redact_org_name=False,
        custom_sensitive_words=[CustomWord(word=n, code="替代文本") for n in names],
    )
    pipe, llm, sent, _ = _review_pipeline(
        pages, monkeypatch, refine=case != "disabled",
    )
    result = await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    plain = result.output_path.read_text("utf-8")
    assert plain.count(_HEAD) == len(pages)
    assert not _evidence(out, _PROOF)
    if case == "pii":
        assert plain.count("替代文本") == 2
        assert sent
        assert all(n not in plain + str(sent) for n in names)
    elif case == "disabled":
        assert not sent
    else:
        assert [x["count"] for x in _evidence(out, _REVIEW)] == [1] * len(pages)


async def test_cached_omission_cannot_borrow_previous_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = tmp_path / "out"

    def sheets(*, template: bool) -> list[PageOCR]:
        return [
            _sheet(out, i, [
                ("header" if template else "text", _HEAD, 10),
                ("text", f"正文{i}", 160), ("text", "记录", 320),
            ]) for i in (1, 2)
        ]

    pipe, llm, sent, engine = _review_pipeline(
        sheets(template=True), monkeypatch,
        transform=lambda text: text.replace(f"{_HEAD}\n\n", ""),
    )
    llm.enable_cache = True
    for template, calls in [(True, 1), (True, 0), (False, 0), (True, 1)]:
        pages = sheets(template=template)
        engine.ocr = AsyncMock(side_effect=pages)
        sent.clear()
        result = await pipe.process_many(tmp_path, out, llm=llm, pii=PIIConfig())
        assert len(sent) == calls
        assert _parts(out, 2) == [
            f"正文{i}\n\n记录" if template else page.raw_text
            for i, page in enumerate(pages, 1)
        ]
        assert bool(_evidence(out, _PROOF)) is template
        assert any("preservation" in w.code for w in result.warnings) is not template
        assert len(list((out / ".llm_cache").rglob("seg_*.json"))) == int(template)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("overlap", [0, 1])
async def test_multiple_segments_preserve_body_and_page_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reverse: bool, overlap: int,
) -> None:
    out = tmp_path / "out"
    monkeypatch.setattr(RateController, "target_segment_chars", lambda _: 1500)
    ids = ("乙", "甲") if reverse else ("甲", "乙")
    bodies = [
        "\n".join(f"{tag} 记录 {i} 仍需逐项核对所需材料和说明。" for i in range(68))
        for tag in ids
    ]
    pages = [
        _sheet(out, i, [
            ("header", _HEAD, 10), ("text", body, 130),
            ("text", _FOOT, 220), ("text", f"尾段{i}", 280), ("footer", _FOOT, 565),
        ]) for i, body in enumerate(bodies, 1)
    ]
    pipe, llm, sent, _ = _review_pipeline(pages, monkeypatch, overlap_lines=overlap)
    llm.enable_final_refine = True
    await pipe.process_many(tmp_path, out, llm=llm, pii=PIIConfig())
    assert len(sent) >= 3
    assert _HEAD in sent[0][1]
    assert _HEAD not in sent[-1][1]
    assert sent[-1][1].count(_FOOT) == 2
    assert _parts(out, 2) == [
        f"{body}\n\n{_FOOT}\n\n尾段{i}" for i, body in enumerate(bodies, 1)
    ]
    assert [i["count"] for i in _evidence(out, _PROOF)] == [2, 2]
