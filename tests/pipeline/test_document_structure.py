# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""按固定回复核对整篇结果、图片和页标，包含能改变读数的结构修改。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from docrestore.llm.cache import LLMCache
from docrestore.models import PageOCR, RefinedResult
from docrestore.output.markdown_refs import image_references
from docrestore.output.renderer import ANCHORED_DOCUMENT_FILENAME, aligned_page_starts
from docrestore.pipeline.config import PIIConfig
from docrestore.pipeline.pipeline import _preserves_document
from docrestore.processing.refinement_structure import (
    comparison_text, structure_changes,
)
from tests.pipeline.test_pii_early_window import _make_page, _review_pipeline
from tests.pipeline.test_refinement_chain import _page
from tests.recovery.bench import Refinement
from tests.recovery.samples import changes

pytestmark = pytest.mark.usefixtures("stub_canvas_stages")
_CASES = {c.name: c for c in changes()}
_TABLE = _CASES["code"].source
_FENCE = _CASES["code"].reply
_FIRST = "<!-- page: a.png -->\n\n"
_NEXT = "<!-- page: b.png -->\n\n"
_FIGURE = "![裁图](images/0.png)"
_CONFIG = (
    "<table border=1><tr><td>1</td><td>CONFIG_I2C=y</td></tr>"
    "<tr><td>2</td><td>CONFIG_SPI=m</td></tr></table>"
)
_CONFIG_BLOCK = "```text\nCONFIG_I2C=y\nCONFIG_SPI=m\n```"
_CALLS = (
    "<table><tbody><tr><td>f(x &lt; y);</td></tr>"
    "<tr><td>\tg(x &amp; y);  </td></tr></tbody></table>"
)
_CALL_BLOCK = "~~~c\nf(x < y);\n\tg(x & y);  \n~~~"


def _book(edited: bool) -> str:
    def item(label: str) -> str:
        c = _CASES[label]
        return c.reply if edited else c.source

    return _FIRST + "\n\n".join((item("heading"), _FIGURE, _NEXT + item("code")))


@pytest.mark.parametrize(("source", "candidate"), [
    *((c.source, c.reply) for c in changes() if c.reply == c.expected),
    (_book(False), _book(True)),
    ("标题\n\n正文", "## 标题\n\n**正文**"),
    ("first\nstep", "first step"),
    ("记录\n第一行", "**记录**\n第一行"),
    ("共同说明第 0 项。\n其余说明。", "普通说明第 0 项。\n其余说明。"),
    ("流量：12 mL\n备注区域", "流量：**12 mL**\n备注区域"),
    ("标题\n\n记录\n第一行", "## 标题\n\n**记录**\n第一行"),
    (_CONFIG, _CONFIG_BLOCK), (_CALLS, _CALL_BLOCK),
])
async def test_verified_changes(
    tmp_path: Path, source: str, candidate: str,
) -> None:
    run = Refinement(tmp_path)
    try:
        assert await run.apply(source, candidate, ["a.png", "b.png"]) == candidate
    finally:
        await run.pipeline.shutdown()


@pytest.mark.parametrize("newline", ["\r", "\n", "\r\n"])
def test_multiple_mappings_are_original_character_ranges(newline: str) -> None:
    original = ["小节😀", "逐行\n恢复", "甲\n乙", _TABLE, _FIGURE]
    edited = ["## 小节😀", "逐行恢复", "- 甲\n- 乙", _FENCE, _FIGURE]

    def combine(parts: list[str]) -> str:
        return (_FIRST + "\n\n".join(parts)).replace("\n", newline)

    source, output = combine(original), combine(edited)
    records = structure_changes(source, output)
    assert records is not None
    assert [r.kind for r in records] == ["heading", "join", "list", "code"]
    for idx, change in enumerate(records):
        raw = source[slice(*change.original)]
        new = output[slice(*change.proposed)]
        assert raw.encode() == original[idx].replace("\n", newline).encode()
        assert new.encode() == edited[idx].replace("\n", newline).encode()
    assert comparison_text(source, output) == source


@pytest.mark.parametrize(("source", "bad"), [
    ("标题\n\n正文", "## 非原标题\n\n正文"),
    ("标题\n\n正文", "## <i hidden>标题</i>\n\n正文"),
    ("标题\n\n正文", "## 标题\n\n<i hidden>正文</i>"),
    ("<div hidden>\n\n标题\n\n</div>", "<div hidden>\n\n## 标题\n\n</div>"),
    ("读数：12 mL\n备注区域", "- 读数：12 L\n- 备注区域"),
    ("测定\n读数 12 mL", "测定读数 12 L"),
    ("编号 12\n36", "编号 1236"),
    ("ab\ncd", "abcd"),
    ("文字  \n换行", "文字换行"),
    ("项目一\n项目二", "- 项目二\n- 项目一"),
    ("项目一\n项目二", "- 项目一\n- [x] 项目二"),
    ("流量 12 mL", "流量 12 L"),
    ("容量 12 毫升", "容量 12 升"),
    ("变化量 .5°C", "变化量 .5°F"),
    ("读数：12 mL\r备注区域", "读数：12 L 备注区域"),
    ("测量：12 mL\n流量：36 mL", "测量：12 mL 流量：36 mL"),
    ("单位\n换算\n\n其他", "单位错误换算\n\n其\n他"),
    ("单位\n换算", "单位错误换算\n\n"),
    ("操作\n步骤", "1. 操作\n2. 删除"),
    ("标题\n小节\n\n- 甲\n- 乙", "- 非标题\n- 小节\n\n甲\n乙"),
    (_TABLE, _FENCE[:-3]),
    (_TABLE, _FENCE.replace("    ", "   ")),
    (_TABLE, _FENCE.replace("    return value * 2\n", "")),
    (_TABLE, _FENCE.replace("2", "3")),
    (_TABLE, _FENCE.replace("def scale(value):\n    return value * 2",
                            "    return value * 2\ndef scale(value):")),
    (_TABLE, _TABLE + "\n\n" + _FENCE),
    (_TABLE + "\n\n" + _FENCE, _FENCE + "\n\n" + _TABLE),
    (_TABLE + "\n\n" + _FENCE,
     _TABLE + "\n\n" + _FENCE.replace("* 2", "* 3")),
    (_TABLE.replace("def scale(value):", "V(mV)").replace(
        "    return value * 2", "I(mA)"),
     "```text\nV(mV)\nI(mA)\n```"),
    (_TABLE.replace("def scale(value):", "return home").replace(
        "    return value * 2", "return to the office"),
     "```text\nreturn home\nreturn to the office\n```"),
    (_TABLE.replace(">2<", ">3<"), _FENCE),
    (_TABLE.replace("<td>", "<td hidden>", 1), _FENCE),
    (_TABLE.replace("<tr>", "<caption>说明</caption><tr>", 1), _FENCE),
    (_TABLE.replace("def scale(value):", "12 mL"),
     _FENCE.replace("def scale(value):", "12 mL")),
    (_TABLE.replace("def scale(value):", "12").replace("    return value * 2", "36"),
     "```text\n12\n36\n```"),
    (_book(False),
     _book(True).replace(_FIGURE + "\n\n" + _NEXT, _NEXT + _FIGURE + "\n\n")),
    (_book(False), _book(True).replace("images/0.png", "images/1.png")),
    ("## 甲\n\n" + _TABLE + "\n\n## 乙", "## 甲\n\n## 乙\n\n" + _FENCE),
])
async def test_structure_cannot_lend_authority(
    tmp_path: Path, source: str, bad: str,
) -> None:
    run = Refinement(tmp_path)
    try:
        assert await run.apply(source, bad, ["a.png", "b.png"]) == source
    finally:
        await run.pipeline.shutdown()


@pytest.mark.parametrize("case", ["heading", "code", "list", "join"])
def test_protected_mode_is_unchanged(case: str) -> None:
    change = _CASES[case]
    assert not _preserves_document(change.source, change.reply, None, protected=True)


@pytest.mark.parametrize("phase", ["segment", "final"])
@pytest.mark.parametrize("case", ["heading", "code", "join", "list", "bold"])
async def test_delivery_and_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, case: str,
) -> None:
    out = tmp_path / "out"
    change = _CASES[case]
    body = change.source + "\n\n" + _FIGURE
    stage = 1 if phase == "segment" else 2

    def revise(text: str) -> str:
        return text.replace(change.source, change.reply) if len(sent) == stage else text

    pipe, llm, sent, engine = _review_pipeline(
        [_page(out, body)], monkeypatch, transform=revise,
    )
    llm.enable_cache = llm.enable_final_refine = True
    for count in (2, 0):
        sent.clear()
        engine.ocr = AsyncMock(side_effect=[_page(out, body)])
        result = await pipe.process_many(
            tmp_path, out, llm=llm, pii=PIIConfig(enable=False),
        )
        assert len(sent) == count
        assert not any("preservation" in w.code for w in result.warnings)
        clean = result.output_path.read_text("utf-8")
        preview = (out / ANCHORED_DOCUMENT_FILENAME).read_text("utf-8")
        assert aligned_page_starts(clean, preview) == [(0, "sample.jpg")]
        (_, path, _), = image_references(clean)
        original = (out / "sample_OCR/images/0.png").read_bytes()
        assert (out / path).read_bytes() == original
        assert clean.replace(path, "images/0.png").strip() == (
            change.reply + "\n\n" + _FIGURE
        )


@pytest.mark.parametrize("reverse", [False, True])
async def test_two_pages_and_two_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reverse: bool,
) -> None:
    """两张同名裁图、两种表示变化，按最后的页序逐个回读实际内容。"""
    out = tmp_path / "out"
    order = ["heading", "code"]
    if reverse:
        order.reverse()

    def pages() -> list[PageOCR]:
        result = []
        for name in order:
            item = _make_page(out, name, _CASES[name].source + "\n\n" + _FIGURE)
            color = "red" if name == "code" else "blue"
            with Image.new("RGB", (4, 4), color) as image:
                image.save(out / f"{name}_OCR/images/0.png")
            result.append(item)
        return result

    def revise(text: str) -> str:
        c = _CASES[order[len(sent) - 1]]
        return text.replace(c.source, c.reply)

    pipe, llm, sent, engine = _review_pipeline(pages(), monkeypatch, transform=revise)
    llm.enable_cache = llm.enable_final_refine = True
    for count in (2, 0):
        sent.clear()
        engine.ocr = AsyncMock(side_effect=pages())
        result = await pipe.process_many(
            tmp_path, out, llm=llm, pii=PIIConfig(enable=False),
        )
        assert len(sent) == count
        assert not any("preservation" in w.code for w in result.warnings)
        clean = result.output_path.read_text("utf-8")
        preview = (out / ANCHORED_DOCUMENT_FILENAME).read_text("utf-8")
        anchors = aligned_page_starts(clean, preview)
        assert [name for _, name in anchors] == [f"{name}.jpg" for name in order]
        for idx, (start, _) in enumerate(anchors):
            name = order[idx]
            end = len(clean) if idx else anchors[1][0]
            part = clean[start:end].strip()
            (_, path, _), = image_references(part)
            assert (out / path).read_bytes() == (
                out / f"{name}_OCR/images/0.png"
            ).read_bytes()
            assert part.replace(path, "images/0.png") == (
                _CASES[name].reply + "\n\n" + _FIGURE
            )


@pytest.mark.parametrize("final", [False, True])
async def test_recheck_unverified_disk_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, final: bool,
) -> None:
    """相同提示指纹下若存在越界回复，复核拒绝且不能继续作为已验稿命中。"""
    out = tmp_path / "out"
    source = _TABLE + "\n\n" + _FIGURE
    pipe, llm, sent, engine = _review_pipeline([_page(out, source)], monkeypatch)
    llm.enable_final_refine = final
    llm.enable_cache = True
    pii = PIIConfig(enable=False)
    await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    assert len(sent) == (2 if final else 1)
    key = sent[-1][1]
    assert _TABLE in key
    bad = RefinedResult(markdown=key.replace(_TABLE, _FENCE.replace("* 2", "* 3")))
    folder = out / ".llm_cache"
    store = LLMCache(folder)
    if final:
        store.put_final(
            model=llm.model, api_base=llm.api_base, markdown=key, result=bad,
        )
    else:
        store.put_segment(model=llm.model, api_base=llm.api_base, text=key, result=bad,
                          boundary=(0, 0, 0))
    sent.clear()
    engine.ocr = AsyncMock(side_effect=[_page(out, source)])
    result = await pipe.process_many(tmp_path, out, llm=llm, pii=pii)
    assert not sent
    assert any("preservation" in w.code for w in result.warnings)
    clean = result.output_path.read_text("utf-8")
    (_, path, _), = image_references(clean)
    assert clean.replace(path, "images/0.png").strip() == source
    assert not list(folder.glob("final_*.json" if final else "seg_*.json"))
