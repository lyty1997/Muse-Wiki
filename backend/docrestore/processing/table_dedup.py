# Copyright 2026 @lyty1997
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file contains material from the public DocRestore baseline at
# 19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
# DocRestore Pro modified this file after 2026-07-03.

"""HTML <table> 程序化去重（post-final_refine 兜底）。

场景：
- 拍照跨页重叠会让同一张表格在 OCR 后被识别两次（前页末尾 + 后页开头）
- 每张表的 HTML 字面很长（数百到数千字符），跨段被分到不同 LLM segment 时
  互相看不到，final_refine 看整篇时又被 30k+ token 压力下漏判重复
- LLM 去重不稳定（gpt-5.4-mini 两轮实测：U-Boot 稳定有 4-8 对重复表）

策略：
- 表格是结构化的，可以用 cell 纯文本两两 SequenceMatcher 精确比对
- sim ≥ threshold（默认 0.95）视为重复，保留更长（更完整）的那份
- 相邻 table 之间的正文保持原样不改
- 0 LLM 成本，100% 可重现

关键约束：
- 只用表格单元格的纯文本作为 signature，规避 LLM 改写 HTML 属性/空白
- 保留最长版本：拍照重叠场景下，后识别的版本往往更完整（前页末尾只拍到
  表头几行，后页才拍到完整表）—— 取长能修复这类"半截 + 完整并存"
- 相似度仅产生删除候选，不足以证明来源记录重复；成稿调用方必须对照来源记录计数。
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from urllib.parse import unquote

from docrestore.output.html_visibility import HTMLScope
from docrestore.output.markdown_refs import (
    HTMLTableRows,
    MarkdownDocument,
    TableText,
    html_image_attributes,
    local_image_reference,
    table_contents,
)

logger = logging.getLogger(__name__)


@dataclass
class _TableEntry:
    start: int
    end: int
    text: str
    sig: str
    cell_count: int


class HTMLTableRecords(HTMLTableRows):
    """表题和行格共享开闭事件。表题归属当前表，不占单元格。"""

    def __init__(self) -> None:
        super().__init__(image_alt=False)
        self.captions: list[tuple[int, str, int | str | None]] = []
        self.images: list[tuple[str | None, str]] = []
        self.caption: TableText | None = None

    def _boundary(self, tag: str, index: int | str) -> None:
        if self.caption is not None:
            self.captions.append((len(self.nested), self.caption.text(), index))
            self.caption.parts.clear()
        elif self.cell is not None:
            self._nested_boundary(tag)

    def feed_task(self, parser: HTMLScope, checked: bool, html: str) -> None:
        """首段两端都要定位。图片索引为整数，不能与任务边界相撞。"""
        state = "checked" if checked else "unchecked"
        self._boundary(state, state)
        parser.feed(html)
        self._boundary("/task", "/task")

    def opened(self, tag: str, attrs: list[tuple[str, str | None]], /) -> None:
        super().opened(tag, attrs)
        if tag == "img":
            # 每次出现都占位，包括缺图。表题与行格按相同顺序绑定目标和替代文字。
            values = html_image_attributes(attrs)
            src = values.get("src") or ""
            local = local_image_reference(src, include_ocr=True)
            target = unquote(src) if local else None
            self.images.append((target, values.get("alt") or ""))
            self._boundary(tag, len(self.images) - 1)
        elif tag == "caption":
            self.caption = TableText()
        elif self.caption is not None:
            self.caption.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if self.caption is not None:
            self.caption.handle_data(data)

    def closing(self, tag: str, explicit: bool, /) -> None:
        if tag == "caption" and self.caption is not None:
            if text := self.caption.text():
                # 内表的开始事件在外格中唯一定位该表。外表的表题在首行之前。
                self.captions.append((len(self.nested), text, None))
            self.caption = None
        elif self.caption is not None:
            self.caption.handle_endtag(tag)
        super().closing(tag, explicit)

    def signature(self) -> str:
        """无表题和内表时仍与 Markdown 表格签名互通。"""
        if self.captions or self.nested or self.images:
            return json.dumps(
                {"captions": self.captions, "rows": self.rows, "nested": self.nested,
                 "images": self.images},
                ensure_ascii=False, separators=(",", ":"),
            )
        return _record_signature(self.rows)


def _record_signature(rows: list[list[tuple[str, str, str]]]) -> str:
    """区分行、空单元格与跨度，避免拼接字符串产生歧义。"""
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


def _table_signature(table_html: str) -> str:
    """把一个 <table>...</table> 压成单元格纯文本串，用于相似度比对。

    去所有 HTML 标签 + 压缩空白。两张表格如果单元格内容相同（哪怕属性不同、
    空白不同），signature 相同 → sim=1.0。
    """
    parser = HTMLTableRows(image_alt=False)
    parser.feed(table_html)
    parser.close()
    return " | ".join(value for row in parser.rows for value, _, _ in row if value)


def _build_entries(markdown: str) -> list[_TableEntry]:
    entries: list[_TableEntry] = []
    for m, html in table_contents(markdown):
        sig = _table_signature(html)
        cell_count = sig.count(" | ") + 1 if sig else 0
        entries.append(_TableEntry(
            start=m.start(),
            end=m.end(),
            text=m.group(0),
            sig=sig,
            cell_count=cell_count,
        ))
    return entries


class _SourceTables(HTMLScope):
    """计数保留原表全部行格，包括隐藏内容。只在外表闭合后登记一次。"""

    def __init__(self) -> None:
        super().__init__()
        self.table: HTMLTableRecords | None = None
        self.counts: Counter[str] = Counter()

    def opened(self, tag: str, attrs: list[tuple[str, str | None]], /) -> None:
        if tag == "table" and self.table is None:
            self.table = HTMLTableRecords()
        if self.table is not None:
            self.table.opened(tag, attrs)

    def closing(self, tag: str, explicit: bool, /) -> None:
        if self.table is None:
            return
        self.table.closing(tag, explicit)
        if self.table.depth == 0:
            if self.table.rows or self.table.captions or self.table.images:
                self.counts[self.table.signature()] += 1
            self.table = None

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if self.table is not None:
            self.table.handle_data(data)


def table_signature_counts(markdown: str) -> Counter[str]:
    """表内可能跨段引用表外定义，先解析整篇，再按实际出现位置计数。"""
    parser = _SourceTables()
    for checked, html in MarkdownDocument(markdown).records():
        if checked is not None and parser.table is not None:
            parser.table.feed_task(parser, checked, html)
        else:
            parser.feed(html)
    parser.close()
    return parser.counts


def _find_similar_pairs(
    entries: list[_TableEntry],
    *,
    sim_threshold: float,
    min_cells: int,
) -> list[tuple[int, int, float]]:
    """两两比 entries，返回 sim ≥ threshold 的 (i, j, ratio)。"""
    pairs: list[tuple[int, int, float]] = []
    n = len(entries)
    for i in range(n):
        ent_i = entries[i]
        if not ent_i.sig or ent_i.cell_count < min_cells:
            continue
        for j in range(i + 1, n):
            ent_j = entries[j]
            if not ent_j.sig or ent_j.cell_count < min_cells:
                continue
            # 快路径：长度差超过阈值范围不可能 ≥ 阈值
            len_i, len_j = len(ent_i.sig), len(ent_j.sig)
            if min(len_i, len_j) / max(len_i, len_j) < sim_threshold - 0.05:
                continue
            ratio = SequenceMatcher(None, ent_i.sig, ent_j.sig).ratio()
            if ratio >= sim_threshold:
                pairs.append((i, j, ratio))
    return pairs


def _group_by_union_find(
    n: int, pairs: list[tuple[int, int, float]],
) -> dict[int, list[int]]:
    """并查集：把相似对连通成组。"""
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j, _ in pairs:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    groups: dict[int, list[int]] = {}
    for x in range(n):
        groups.setdefault(find(x), []).append(x)
    return groups


def dedup_html_tables(
    markdown: str,
    *,
    sim_threshold: float = 0.95,
    min_cells: int = 3,
) -> tuple[str, list[dict[str, object]]]:
    """扫 markdown 中所有 <table>，删除重复副本（保留最长的）。

    Args:
        markdown: 含 <table> 的完整 markdown 文本
        sim_threshold: 两表 signature 相似度 ≥ 此值判为重复（默认 0.95）
        min_cells: 单元格数 < 此值的表跳过（短表 false positive 风险高）

    Returns:
        `(new_markdown, removed_records)`
        removed_records 每条形如
        `{"kept_index": int, "removed_index": int, "sim": float,
          "preview": str}`，供 quality report 记录。
    """
    entries = _build_entries(markdown)
    if len(entries) < 2:
        return markdown, []

    pairs_similar = _find_similar_pairs(
        entries, sim_threshold=sim_threshold, min_cells=min_cells,
    )
    if not pairs_similar:
        return markdown, []

    groups = _group_by_union_find(len(entries), pairs_similar)
    to_remove, removed_records = _select_dups_per_group(
        entries, groups, pairs_similar,
    )
    if not to_remove:
        return markdown, []

    new_md = _excise_tables(
        markdown,
        sorted(
            ((entries[idx].start, entries[idx].end) for idx in to_remove),
            reverse=True,
        ),
    )

    logger.info(
        "HTML 表格去重：从 %d 张表中移除了 %d 张重复表",
        len(entries), len(to_remove),
    )
    return new_md, removed_records


def _select_dups_per_group(
    entries: list[_TableEntry],
    groups: dict[int, list[int]],
    pairs_similar: list[tuple[int, int, float]],
) -> tuple[set[int], list[dict[str, object]]]:
    """各组内排序保留最长，其余记入 to_remove + records。"""
    to_remove: set[int] = set()
    records: list[dict[str, object]] = []
    for member_list in groups.values():
        if len(member_list) < 2:
            continue
        # 排序：cell_count 大优先；tie 时 index 小（先出现）优先
        member_list.sort(
            key=lambda idx: (-entries[idx].cell_count, idx),
        )
        keeper = member_list[0]
        for dup in member_list[1:]:
            to_remove.add(dup)
            sim = next(
                (r for a, b, r in pairs_similar
                 if {a, b} == {keeper, dup}),
                0.0,
            )
            records.append({
                "kept_index": keeper,
                "removed_index": dup,
                "sim": round(sim, 3),
                "kept_cells": entries[keeper].cell_count,
                "removed_cells": entries[dup].cell_count,
                "preview": entries[dup].sig[:60],
            })
    return to_remove, records


def _excise_tables(
    markdown: str, removal_spans: list[tuple[int, int]],
) -> str:
    """从 markdown 中按 (start, end) 范围抠掉，清理多余空白行。"""
    new_md = markdown
    for start, end in removal_spans:
        left = start
        while left > 0 and new_md[left - 1] in (" ", "\t"):
            left -= 1
        while left > 0 and new_md[left - 1] == "\n":
            left -= 1
        right = end
        while right < len(new_md) and new_md[right] in (" ", "\t"):
            right += 1
        while right < len(new_md) and new_md[right] == "\n":
            right += 1
        replacement = "\n\n" if (left > 0 and right < len(new_md)) else ""
        new_md = new_md[:left] + replacement + new_md[right:]
    return new_md
