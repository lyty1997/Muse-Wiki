# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""同源精修的确定性工作量与启用、关闭复用的行为对照。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest
from markdown_it.parser_inline import ParserInline

from docrestore.output.markdown_refs import MarkdownDocument, rendered_inline_text
from docrestore.output.renderer import strip_page_markers
from docrestore.pipeline import pipeline as flow
from docrestore.pipeline.quality_report import QualityReport
from docrestore.processing.refinement_structure import CheckDocuments
from tests.recovery.bench import Refinement, counts
from tests.recovery.samples import changes, manuscript

_A, _B = "<!-- page: a.jpg -->", "<!-- page: b.jpg -->"
_NAMES = ["a.jpg", "b.jpg"]
_FIG = "![图](images/1.png)"


async def test_final_call_budget(tmp_path: Path) -> None:
    """计数包括下载稿的分块，墙钟在同机单测。"""
    run = Refinement(tmp_path)
    source = manuscript()
    candidate = source.replace("保留约", "**保留约**")
    names = [f"frame-{i:03}.jpg" for i in range(1, 81)]
    try:
        with (
            counts() as work,
            patch.object(
                ParserInline, "parse", autospec=True, side_effect=ParserInline.parse,
            ) as inline,
        ):
            assert await run.apply(source, candidate, names) == candidate
        assert work["parse"] <= 4
        assert work["inline"] == 0
        # 标题、正文、插图和图注各一次。下载稿只需重判块，不重复跑行内语法。
        assert inline.call_count <= 2 * len(names) * 4
    finally:
        await run.pipeline.shutdown()


@pytest.mark.parametrize("part", [
    "步骤😀\n请**读数**并记录\n正文", "a\n\ufeff**a**a\nb", "\ufeff**首句**",
    "a\n**跨行\n不能闭合**b", r"反斜杠\*和&amp;实体", "[ ] **单项**",
    "a**b**c\n**d**e", "x\n\u3000**空格**\n尾", "&#65;**标题**", "a\n***b***",
    "[图][标签]\n\n[标签]: images/2.jpg", _FIG, "a\n<!-- 标注 -->**b**",
    "甲 /a+b@example.org 丙", "甲**乙**\n丙**丁**", "**甲** **乙**",
])
def test_projected_lines_match_standalone_grammar(part: str) -> None:
    for line, visible in MarkdownDocument(part).independent_lines():
        assert line == line.strip().removeprefix("\ufeff")
        assert " ".join(visible.split()) == rendered_inline_text(line)


@pytest.mark.parametrize("source", [
    f"{_A}\n\n## 章节\n\n正文\n\n{_B}\n\n{_FIG}",
    f"{_A}\r\n## 标题\r\n\r\n{_FIG}\r\n{_B}\r\n\r\n正文",
    f"{_A}\n\n开头\n{_B}\n后半段",
    f"{_A}\n\n[引用]:\n{_B}\n images/2.png\n\n![图][引用]",
    f"{_A}\n\n![图][x]\n\n{_B}\n\n[x]: images/1.png",
    f"{_A}\n\n- [x] 已完成\n\n{_B}\n\n- [ ] 未完成",
    f"{_A}\n\n~~~\n{_B}\n~~~\n\n## 正文",
    f"{_A}\n\n<div hidden>\n\n内容\n{_B}\n\n## 标题\n\n</div>",
    f"{_A}\n\n> { _FIG }\n\n{_B}\n\n|名称|值|\n|---|---|\n|x|{_FIG}|",
    f"{_A}\n\n<details>\n\n## 私有\n\n{_B}\n\n</details>\n\n## 公开",
    f"[^n]: { _FIG }\n\n{_A}\n\n脚注[^n]\n\n{_B}",
])
def test_projection_keeps_its_own_structure(source: str) -> None:
    clean = strip_page_markers(source, _NAMES)
    read = CheckDocuments()
    previous = read(source)
    old = [b.as_dict() for b in previous.blocks]
    read.project(source, clean, source, clean)
    got, fresh = read(clean), MarkdownDocument(clean)
    assert got.env == fresh.env
    assert [b.as_dict() for b in got.blocks] == [b.as_dict() for b in fresh.blocks]
    assert list(got.records()) == list(fresh.records())
    assert list(got.visible_headings()) == list(fresh.visible_headings())
    assert got.render() == fresh.render()
    for b in got.blocks:
        if b.children:
            b.children[0].attrs["title"] = "改动"
            b.children[0].meta.clear()
            b.children.clear()
    assert [b.as_dict() for b in previous.blocks] == old


@pytest.mark.parametrize("protected", [True, False])
def test_positions_and_identity_with_and_without_reuse(*, protected: bool) -> None:
    table = "<table><tr><td hidden>隐<td>42 mL</table>"
    original = f"{_A}\n\n## 甲\n\n{table}\n\n{_FIG}\n\n{_B}\n\n## 乙\n\n正文"
    for candidate in [
        original.replace("正文", "**正文**"), original.replace("42", "12"),
        original.replace("hidden", ""), original.replace(_FIG, ""),
        original.replace(_FIG, "示例").replace("正文", _FIG),
        original.replace(_B, ""), original.replace("## 乙", "## 甲"),
        original.replace("## 乙", "<div hidden>\n\n## 乙"),
    ]:
        results = [
            flow._preserves_document(
                original, candidate, _NAMES, protected=protected, reuse=enabled,
            ) for enabled in (False, True)
        ]
        assert results == [candidate == original.replace("正文", "**正文**")] * 2


@pytest.mark.parametrize("protected", [True, False])
def test_scope_ends_at_each_check(*, protected: bool) -> None:
    good = f"{_A}\n\n![图][x]\n\n{_B}\n\n[x]: images/1.png"
    bad = good.replace("1.png", "2.png")
    pairs = [(good, good + "\n"), (good, bad), (bad, bad + "\n"), (bad, good)]

    def verify(i: int, *, reuse: bool = True) -> bool:
        return flow._preserves_document(
            *pairs[i], _NAMES, protected=protected, reuse=reuse,
        )

    sequence = [0, 1, 2, 3, 3, 2, 1, 0, 1, 0]
    expected = [verify(i, reuse=False) for i in sequence]
    assert expected == [i in (0, 2) for i in sequence]
    with ThreadPoolExecutor(5) as pool:
        assert list(pool.map(verify, sequence)) == expected
    assert [verify(i) for i in sequence[::-1]] == expected[::-1]


async def test_fallback_with_and_without_reuse() -> None:
    original = flow._preserves_document
    for change in changes():
        results = []
        for enabled in (False, True):
            report = QualityReport()
            with patch.object(
                flow, "_preserves_document",
                side_effect=partial(original, reuse=enabled),
            ):
                body = change.reply
                if not flow._preserves_document(
                    change.source, body, None, protected=False,
                ):
                    body = await flow._rollback_document(
                        change.source, body, None, report, "final", protected=False,
                    )
            results.append((body, [x.metadata for x in report.issues]))
        assert results[0] == results[1]
        assert results[0][0] == change.expected
